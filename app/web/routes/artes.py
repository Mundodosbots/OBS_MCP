"""Biblioteca de artes no painel e as páginas sem login (enviar arquivo por link e ver arte)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.datastructures import FormData, UploadFile

from app import ops
from app.arts import service as arts
from app.audit import log as audit
from app.auth.permissions import Principal
from app.db.models import Art
from app.ratelimit import RateLimiter
from app.sponsors import service as sponsors
from app.urls import configured_public_url
from app.web.actions import run_action
from app.web.deps import (
    EXPIRED,
    UPLOAD_ROUTE,
    BadUpload,
    client_ip,
    number,
    read_upload,
    redirect,
    render,
    require,
    verify_csrf,
)

router = APIRouter()

ALLOWED = require(arts.PERMISSION)
NO_REFERRER = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
ARTS_PAGE = 60  # quantas aparecem por página
_link_limiter = RateLimiter(60, 60)


async def _read_form(request: Request) -> FormData:
    return await read_upload(request, max_bytes=arts.MAX_FILE_BYTES, max_files=arts.LINK_MAX_FILES)


def _files(form: FormData) -> list[UploadFile]:
    return [f for f in form.getlist("arquivo") if isinstance(f, UploadFile) and f.filename]


async def _save_all(files: list[UploadFile], principal: Principal, source: str,
                    link_id: int | None = None) -> tuple[list[Art], list[str]]:
    done, errors = [], []
    for upload in files:
        name = Path(upload.filename.replace("\\", "/")).stem or "Arquivo enviado"
        if link_id is not None and not arts.count_upload(link_id):
            errors.append(f"{name}: este link já recebeu {arts.LINK_MAX_FILES} arquivos.")
            continue
        try:
            art = await arts.add_file(await upload.read(), name, principal=principal)
        except arts.ArtError as exc:
            errors.append(f"{name}: {exc}")
            audit.record(source=source, action="enviar_arte", result="erro", principal=principal, args={"nome": name},
                         detail=str(exc))
            continue
        done.append(art)
        audit.record(source=source, action="enviar_arte", result="ok", principal=principal,
                     args={"id": art.id, "nome": art.name})
    return done, errors


# -------------------------------------------------------------------- painel
def _page(request: Request, **extra: object) -> Response:
    page = number(request.query_params.get("pagina")) or 1
    found = arts.list_arts(ARTS_PAGE + 1, offset=(page - 1) * ARTS_PAGE)
    return render(request, "artes.html", artes=found[:ARTS_PAGE], tem_mais=len(found) > ARTS_PAGE, pagina=page,
                  origens=arts.ORIGINS, patrocinadores=sponsors.list_sponsors(), **extra)


@router.get("/artes")
async def arts_page(request: Request, _p: Principal = Depends(ALLOWED)) -> Response:
    return _page(request)


@router.post("/artes/link")
async def arts_link(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    if not verify_csrf(request, await request.form()):
        return redirect("/artes", erro=EXPIRED)
    link = arts.create_upload_link(principal)
    audit.record(source="painel", action="criar_link_envio", result="ok", principal=principal)
    response = _page(request, link_envio=link, link_minutos=arts.LINK_MINUTES, link_local=not configured_public_url())
    response.headers.update(NO_REFERRER)
    return response


@router.post("/artes/enviar", max_body_size=UPLOAD_ROUTE)
async def arts_upload(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    try:
        form = await _read_form(request)
    except BadUpload as exc:
        return redirect("/artes", erro=str(exc))
    if not verify_csrf(request, form):
        return redirect("/artes", erro=EXPIRED)
    files = _files(form)
    if not files:
        return redirect("/artes", erro="Escolha um arquivo.")
    done, errors = await _save_all(files, principal, "painel")
    return redirect("/artes", ok=f"Recebido: {', '.join(a.name for a in done)}." if done else "", erro=" ".join(errors))


@router.post("/artes/{art_id}/usar")
async def arts_use(art_id: int, request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    async def work(d: dict[str, str]) -> str:
        sponsor = number(d.get("patrocinador"))
        if sponsor is None:
            raise arts.ArtError("Escolha o patrocinador.")
        return await arts.use_in_sponsor(art_id, sponsor, as_logo=d.get("como") == "logo")

    return await run_action(request, principal, "usar_arte_no_patrocinador", work, back="/artes")


@router.post("/artes/{art_id}/excluir")
async def arts_delete(art_id: int, request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    return await run_action(request, principal, "excluir_arte", lambda _d: ops.delete_art(art_id), back="/artes",
                            audit_args={"id": art_id})


def _serve(path: Path | None) -> Response:
    return FileResponse(path, headers=NO_REFERRER) if path else Response(status_code=404)


@router.get("/artes/{art_id}/miniatura")
async def arts_thumb(art_id: int, _p: Principal = Depends(ALLOWED)) -> Response:
    try:
        return _serve(arts.safe_file(arts.thumb_path(arts.get_art(art_id))))
    except arts.ArtError:
        return Response(status_code=404)


@router.get("/artes/{art_id}/arquivo")
async def arts_file(art_id: int, _p: Principal = Depends(ALLOWED)) -> Response:
    try:
        return _serve(arts.safe_file(arts.get_art(art_id).file_path))
    except arts.ArtError:
        return Response(status_code=404)


# ------------------------------------------------------- páginas sem login
def _too_many(request: Request) -> Response | None:
    if _link_limiter.allow(client_ip(request)):
        return None
    return JSONResponse({"erro": "Muitas tentativas. Espere um minuto."}, status_code=429)


def _upload_page(request: Request, status: int = 200, **context: object) -> Response:
    response = render(request, "enviar.html", status_code=status, max_arquivos=arts.LINK_MAX_FILES,
                      max_mb=arts.MAX_FILE_BYTES // (1024 * 1024), **context)
    response.headers.update(NO_REFERRER)
    return response


def _invalid_link(request: Request) -> Response:
    return _upload_page(request, 404, invalido="Este link venceu ou já foi usado. Peça um novo.")


@router.get("/enviar/{code}")
async def upload_page(code: str, request: Request) -> Response:
    if refused := _too_many(request):
        return refused
    found = arts.open_upload_link(code)
    return _upload_page(request, motivo=found[0].label, codigo=code) if found else _invalid_link(request)


@router.post("/enviar/{code}", max_body_size=UPLOAD_ROUTE)
async def upload_by_link(code: str, request: Request) -> Response:
    """Quem tem o link envia sem login. Aceita o formulário da página e `curl -F arquivo=@foto.jpg <link>`."""
    if refused := _too_many(request):
        return refused
    wants_html = "text/html" in request.headers.get("accept", "")
    found = arts.open_upload_link(code, client_ip(request))
    if found is None:  # antes de ler o corpo: sem link válido, nada é recebido
        if wants_html:
            return _invalid_link(request)
        return JSONResponse({"erro": "Este link venceu ou já foi usado. Peça um novo."}, status_code=404,
                            headers=NO_REFERRER)
    link, principal = found
    done: list[Art] = []
    try:
        files = _files(await _read_form(request))
        done, errors = await _save_all(files, principal, "link", link.id) if files else ([], ["Escolha um arquivo."])
    except BadUpload as exc:
        errors = [str(exc)]
    status = 200 if done else 400
    if not wants_html:
        return JSONResponse({"recebidos": [arts.art_dict(a) for a in done], "erros": errors}, status_code=status,
                            headers=NO_REFERRER)
    return _upload_page(request, status, motivo=link.label, codigo=code, recebidos=done, erros=errors)


@router.get("/ver-arte/{code}")
async def view_by_link(code: str, request: Request) -> Response:
    if refused := _too_many(request):
        return refused
    art = arts.art_from_view_link(code)
    return _serve(arts.safe_file(art.file_path)) if art else _upload_page(
        request, 404, invalido="Este link venceu. Peça um novo.")
