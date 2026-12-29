"""GC: letreiro de notícias, relógio e cartão do programa."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app import control, ops, settings_store
from app.auth.permissions import Principal
from app.services import get_services
from app.web.actions import run_action
from app.web.deps import back_to, render, require

router = APIRouter()

ALLOWED = require("gc")
SWITCHES = ("visivel", "relogio", "letreiro", "cartao", "acompanhar_grade")
TEXTS = ("programa", "apresentador", "frase")


@router.get("/gc")
async def gc_page(request: Request, _p: Principal = Depends(ALLOWED)) -> Response:
    services = get_services()
    return render(request, "gc.html", gc=settings_store.gc(), gc_erro=services.gc.error,
                  esconde_cartao=settings_store.automation().esconder_cartao)


@router.post("/gc")
async def gc_save(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    return await run_action(
        request, principal, "configurar_gc",
        lambda d: ops.configure_gc(get_services(), {name: d.get(name) == "1" for name in SWITCHES}
                                   | {name: d.get(name, "").strip() for name in TEXTS}), back="/gc")


@router.post("/gc/colocar")
async def gc_put(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    return await run_action(request, principal, "por_gc_na_cena", lambda _d: control.put_gc(get_services()),
                            back=back_to(request, "/gc"))
