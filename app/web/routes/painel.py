"""Início: o que está no ar, primeiros passos e os botões do modo automático."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from app import control, settings_store
from app.auth.permissions import Principal
from app.automation import scheduler
from app.obs.client import ObsError
from app.services import get_services
from app.web.actions import run_action
from app.web.deps import first_allowed_page, fragment, load_principal, render, require
from app.web.primeiros_passos import list_steps

router = APIRouter()

SEE, SETUP, AUTO = require("ver_estado"), require("automacao_config"), require("modo_automatico")


@router.get("/")
async def home(request: Request) -> Response:
    principal = await load_principal(request)
    if principal is None:
        return RedirectResponse("/login", status_code=303)
    if not principal.has("ver_estado"):
        return RedirectResponse(first_allowed_page(principal) or "/conta", status_code=303)
    services = get_services()
    steps = await list_steps(services) if principal.has("automacao_config") else []
    return render(request, "inicio.html", estado=control.general_state(services), auto=services.engine.status(),
                  plano=scheduler.describe(settings_store.automation()), passos=steps)


@router.get("/painel/estado")
async def fragment_state(request: Request, _p: Principal = Depends(SEE)) -> Response:
    return fragment(request, "_estado.html", estado=control.general_state(get_services()))


@router.get("/painel/automacao")
async def fragment_automation(request: Request, _p: Principal = Depends(SEE)) -> Response:
    return fragment(request, "_automacao.html", auto=get_services().engine.status())


@router.get("/painel/primeiros-passos")
async def fragment_steps(request: Request, _p: Principal = Depends(SETUP)) -> Response:
    return fragment(request, "_passos.html", passos=await list_steps(get_services()))


@router.get("/painel/snapshot.jpg")
async def snapshot(_p: Principal = Depends(SEE)) -> Response:
    try:
        data, _label = await control.capture_image(get_services(), width=960)
    except ObsError as exc:
        return Response(str(exc), status_code=503, media_type="text/plain; charset=utf-8")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------- modo automático
@router.post("/automacao/ligar")
async def auto_on(request: Request, principal: Principal = Depends(AUTO)) -> Response:
    return await run_action(request, principal, "ligar_modo_automatico",
                            lambda _d: get_services().engine.turn_on(principal), back="/")


@router.post("/automacao/desligar")
async def auto_off(request: Request, principal: Principal = Depends(AUTO)) -> Response:
    return await run_action(request, principal, "desligar_modo_automatico",
                            lambda _d: get_services().engine.turn_off(principal), back="/")


@router.post("/automacao/panico")
async def auto_panic(request: Request, principal: Principal = Depends(AUTO)) -> Response:
    return await run_action(request, principal, "botao_panico", lambda _d: get_services().engine.panic(principal), back="/")
