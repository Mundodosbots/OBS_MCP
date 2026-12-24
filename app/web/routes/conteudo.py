"""Notícias e patrocinadores."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response
from starlette.datastructures import UploadFile

from app import control, ops
from app.audit import log as audit
from app.auth.permissions import Principal
from app.obs import resolver
from app.services import get_services
from app.settings_store import automation, roles
from app.sponsors import service as sponsors
from app.web.actions import run_action
from app.web.deps import (
    EXPIRED,
    UPLOAD_ROUTE,
    BadUpload,
    not_found,
    read_upload,
    redirect,
    render,
    require,
    verify_csrf,
)

router = APIRouter()

NEWS, SPONSORS = require("noticias"), require("patrocinadores")
MAX_UPLOAD = 1024 * 1024 * 1024


# ------------------------------------------------------------------ notícias
@router.get("/noticias")
async def news_page(request: Request, _p: Principal = Depends(NEWS)) -> Response:
    return render(request, "noticias.html", noticias=ops.news_list(40), coleta=get_services().collector.status,
                  cfg=automation())


@router.post("/noticias/coletar")
async def news_collect(request: Request, principal: Principal = Depends(NEWS)) -> Response:
    async def work(_d: dict[str, str]) -> str:
        collector = get_services().collector
        before = collector.status.last_success_at
        new = await collector.collect_once()
        status = collector.status
        if status.last_success_at == before:
            raise ops.OpError(f"A coleta falhou: {status.last_error}.")
        source = " pela fonte reserva" if status.last_source.endswith("(reserva)") else ""
        return f"Coleta feita{source}: {new} notícia(s) nova(s)." + (
            f" Problema em {status.last_error}." if status.last_error else "")

    return await run_action(request, principal, "coletar_noticias", work, back="/noticias")


@router.post("/noticias/inserir")
async def news_insert_next(request: Request, principal: Principal = Depends(NEWS)) -> Response:
    return await run_action(request, principal, "inserir_noticia_agora",
                            lambda _d: get_services().engine.insert_news_now(), back="/noticias")


@router.post("/noticias/{news_id}/bloquear")
async def news_block(news_id: int, request: Request, principal: Principal = Depends(NEWS)) -> Response:
    return await run_action(request, principal, "bloquear_noticia",
                            lambda _d: ops.news_set_blocked(news_id, True, principal.username), back="/noticias",
                            audit_args={"id": news_id})


@router.post("/noticias/{news_id}/desbloquear")
async def news_unblock(news_id: int, request: Request, principal: Principal = Depends(NEWS)) -> Response:
    return await run_action(request, principal, "desbloquear_noticia",
                            lambda _d: ops.news_set_blocked(news_id, False, principal.username), back="/noticias",
                            audit_args={"id": news_id})


@router.post("/noticias/{news_id}/inserir")
async def news_insert(news_id: int, request: Request, principal: Principal = Depends(NEWS)) -> Response:
    return await run_action(request, principal, "inserir_noticia_agora",
                            lambda _d: get_services().engine.insert_news_now(news_id), back="/noticias",
                            audit_args={"id": news_id})


# ------------------------------------------------------------ patrocinadores
def _fields(d: dict[str, str]) -> dict:
    scene = get_services().obs.state.scene_by_name(d.get("cena", ""))
    return {
        "name": d.get("nome", ""), "phrase": d.get("frase", ""), "phone": d.get("telefone", ""),
        "instagram": d.get("instagram", ""), "material_type": d.get("tipo_material", "arquivo"),
        "scene_name": d.get("cena", ""), "scene_uuid": scene.uuid if scene else "", "duration_s": d.get("duracao_s", ""),
        "valid_from": d.get("validade_inicio", ""), "valid_until": d.get("validade_fim", ""),
        "active": d.get("ativo") == "1", "notes": d.get("observacoes", ""),
    }


async def _form_page(request: Request, sponsor: sponsors.Sponsor | None = None, **extra: object) -> Response:
    services, problem = get_services(), ""
    state, current = services.obs.state, roles()
    if sponsor and sponsor.material_type == "cena" and state.connected:
        problem = await control.sponsor_scene_problem(services, sponsor)
    return render(request, "patrocinador_form.html", p=sponsor, tipos=sponsors.MATERIAL_TYPES, problema_cena=problem,
                  cenas=[s.name for s in state.scenes if resolver.role_of(state, current, s) is None],
                  info=ops.sponsor_dict(sponsor) if sponsor else None, padrao_s=automation().patrocinador_imagem_duracao_s,
                  **extra)


@router.get("/patrocinadores")
async def sponsors_page(request: Request, _p: Principal = Depends(SPONSORS)) -> Response:
    following = sponsors.next_in_rotation()
    return render(request, "patrocinadores.html", patrocinadores=[ops.sponsor_dict(s) for s in sponsors.list_sponsors()],
                  tipos=sponsors.MATERIAL_TYPES, proximo=following.name if following else None)


@router.get("/patrocinadores/novo")
async def sponsor_new(request: Request, _p: Principal = Depends(SPONSORS)) -> Response:
    return await _form_page(request)


@router.post("/patrocinadores/novo")
async def sponsor_create(request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    form = await request.form()
    if not verify_csrf(request, form):
        return redirect("/patrocinadores/novo", erro=EXPIRED)
    data = {k: v for k, v in form.items() if isinstance(v, str)}
    try:
        sponsor = sponsors.create_sponsor(_fields(data))
    except sponsors.SponsorError as exc:  # volta com o que a pessoa já tinha preenchido
        return await _form_page(request, dados=data, erro=str(exc))
    audit.record(source="painel", action="cadastrar_patrocinador", result="ok", principal=principal,
                 args={"nome": sponsor.name})
    wants_file = sponsor.material_type == "arquivo"
    return redirect(f"/patrocinadores/{sponsor.id}", ok="Patrocinador cadastrado." + (
        " Agora envie o vídeo ou a imagem: sem isso ele não entra no rodízio." if wants_file else ""))


@router.get("/patrocinadores/{sponsor_id}")
async def sponsor_edit(sponsor_id: int, request: Request, _p: Principal = Depends(SPONSORS)) -> Response:
    sponsor = sponsors.get_sponsor(sponsor_id)
    return await _form_page(request, sponsor) if sponsor else not_found(request, "Patrocinador não encontrado.")


@router.post("/patrocinadores/{sponsor_id}")
async def sponsor_update(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    return await run_action(request, principal, "editar_patrocinador",
                            lambda d: f"Patrocinador '{sponsors.update_sponsor(sponsor_id, _fields(d)).name}' salvo.",
                            back=f"/patrocinadores/{sponsor_id}")


@router.post("/patrocinadores/{sponsor_id}/ativo")
async def sponsor_toggle(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    def work(d: dict[str, str]) -> str:
        sponsor = sponsors.set_active(sponsor_id, d.get("ativo") == "1")
        return f"Patrocinador '{sponsor.name}' {'ativado' if sponsor.active else 'desativado'}."

    return await run_action(request, principal, "ativar_desativar_patrocinador", work, back="/patrocinadores")


@router.post("/patrocinadores/{sponsor_id}/tentar")
async def sponsor_try_again(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    return await run_action(request, principal, "tentar_patrocinador_de_novo",
                            lambda _d: f"'{sponsors.try_again(sponsor_id).name}' voltou para o rodízio.",
                            back=f"/patrocinadores/{sponsor_id}")


@router.post("/patrocinadores/{sponsor_id}/som")
async def sponsor_sound(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    def work(_d: dict[str, str]):  # noqa: ANN202
        sponsor = sponsors.get_sponsor(sponsor_id)
        if sponsor is None:
            raise ops.OpError("Patrocinador não encontrado.")
        return control.carry_sound(get_services(), sponsor.scene_name)

    return await run_action(request, principal, "levar_som_para_cena", work, back=f"/patrocinadores/{sponsor_id}")


@router.post("/patrocinadores/{sponsor_id}/excluir")
async def sponsor_delete(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    def work(_d: dict[str, str]) -> str:
        sponsor = sponsors.get_sponsor(sponsor_id)
        if sponsor is None:
            raise ops.OpError("Patrocinador não encontrado.")
        sponsors.delete_sponsor(sponsor_id)
        return f"Patrocinador '{sponsor.name}' excluído. O histórico de exibições continua guardado."

    return await run_action(request, principal, "excluir_patrocinador", work, back="/patrocinadores")


@router.post("/patrocinadores/{sponsor_id}/inserir")
async def sponsor_insert(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    return await run_action(request, principal, "inserir_patrocinador_agora",
                            lambda _d: get_services().engine.insert_sponsor_now(sponsor_id),
                            back=f"/patrocinadores/{sponsor_id}")


@router.post("/patrocinadores/{sponsor_id}/upload", max_body_size=UPLOAD_ROUTE)
async def sponsor_upload(sponsor_id: int, request: Request, principal: Principal = Depends(SPONSORS)) -> Response:
    back = f"/patrocinadores/{sponsor_id}"
    try:
        form = await read_upload(request, max_bytes=MAX_UPLOAD, max_files=2)
    except BadUpload as exc:
        return redirect(back, erro=str(exc))
    if not verify_csrf(request, form):
        return redirect(back, erro=EXPIRED)
    done, errors = [], []
    for name, save in (("material", sponsors.save_material_file), ("logo", sponsors.save_logo)):
        upload, problem = form.get(name), ""
        if not isinstance(upload, UploadFile) or not upload.filename:
            continue
        try:
            await save(sponsor_id, upload.filename, upload.file, get_services().settings.media_dir)
            done.append(name)
        except sponsors.SponsorError as exc:
            problem = str(exc)
            errors.append(f"{name.capitalize()}: {problem}")
        audit.record(source="painel", action="upload_patrocinador", result="erro" if problem else "ok", principal=principal,
                     args={"id": sponsor_id, "enviado": name}, detail=problem)
    if not done and not errors:
        errors.append("Escolha um arquivo.")
    return redirect(back, ok=f"Enviado: {' e '.join(done)}." if done else "", erro=" ".join(errors))


@router.get("/patrocinadores/{sponsor_id}/logo")
async def sponsor_logo(sponsor_id: int, _p: Principal = Depends(SPONSORS)) -> Response:
    sponsor = sponsors.get_sponsor(sponsor_id)
    path = Path(sponsor.logo_path) if sponsor and sponsor.logo_path else None
    if path is None or not path.is_file() or get_services().settings.media_dir.resolve() not in path.resolve().parents:
        return Response(status_code=404)
    return FileResponse(path)
