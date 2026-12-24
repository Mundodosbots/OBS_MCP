"""Controle do OBS pelo painel: cenas, fontes, som, transmissão e gravação."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app import control, settings_store
from app.auth.permissions import Principal
from app.obs import resolver
from app.obs.client import ObsError
from app.obs.items import read_items
from app.services import Services, get_services
from app.web.actions import run_action
from app.web.deps import back_to, render, require

router = APIRouter()

PAGE = require("cortar_cameras", "cenas_fontes", "transmissao", "gravacao", "audio")
CUT, SOURCES, AUDIO = require("cortar_cameras"), require("cenas_fontes"), require("audio")


async def _page_data(services: Services) -> dict[str, Any]:
    state, roles = await services.obs.fresh(), settings_store.roles()
    return {
        "cameras": resolver.cameras(state, roles),
        "papeis": {scene.uuid: resolver.role_of(state, roles, scene) for scene in state.scenes},
        "itens": reversed(await read_items(services.obs, state.program.uuid)) if state.program else [],
        "sons": [s for s in await control.list_sources(services) if "volume_db" in s],
        "transmissao": control.stream_report(services),
    }


@router.get("/controle")
async def control_page(request: Request, _p: Principal = Depends(PAGE)) -> Response:
    services = get_services()
    try:
        data, error = await _page_data(services), ""
    except ObsError as exc:
        data, error = {}, str(exc)
    return render(request, "controle.html", state=services.obs.state, obs_erro=error, clock=control.clock, **data)


@router.post("/controle/cortar")
async def control_cut(request: Request, principal: Principal = Depends(CUT)) -> Response:
    return await run_action(request, principal, "cortar_para",
                            lambda d: control.cut_to(get_services(), d.get("cena", ""),
                                                     transition="fade" if d.get("transicao") == "fade" else "cut"),
                            back="/controle")


@router.post("/controle/preview")
async def control_preview(request: Request, principal: Principal = Depends(CUT)) -> Response:
    return await run_action(request, principal, "colocar_preview",
                            lambda d: control.set_preview(get_services(), d.get("cena", "")), back="/controle")


@router.post("/controle/fonte")
async def control_source(request: Request, principal: Principal = Depends(SOURCES)) -> Response:
    return await run_action(request, principal, "mostrar_fonte",
                            lambda d: control.show_source(get_services(), d.get("cena", ""), d.get("fonte", ""),
                                                          d.get("mostrar") == "1"), back="/controle")


@router.post("/controle/transmissao")
async def control_stream(request: Request, principal: Principal = Depends(require("transmissao"))) -> Response:
    return await run_action(request, principal, "transmissao",
                            lambda d: control.streaming(get_services(), start=d.get("acao") == "iniciar"), back="/controle")


@router.post("/controle/gravacao")
async def control_record(request: Request, principal: Principal = Depends(require("gravacao"))) -> Response:
    return await run_action(request, principal, "gravacao",
                            lambda d: control.recording(get_services(), start=d.get("acao") == "iniciar"), back="/controle")


@router.post("/controle/audio")
async def control_audio(request: Request, principal: Principal = Depends(AUDIO)) -> Response:
    async def work(d: dict[str, str]) -> str:
        volume, on = d.get("volume", "").strip().replace(",", "."), d.get("ligado", "")
        try:
            volume_db = float(volume) if volume else None
        except ValueError as exc:
            raise ObsError("O volume precisa ser um número, em dB.") from exc
        return await control.adjust_audio(get_services(), d.get("fonte", ""), volume_db=volume_db,
                                          on=on == "1" if on else None)

    return await run_action(request, principal, "ajustar_audio", work, back="/controle")


@router.post("/controle/medir-som")
async def control_measure(request: Request, principal: Principal = Depends(require("ver_estado"))) -> Response:
    async def work(_d: dict[str, str]) -> str:
        return control.sound_text(await control.measure_sound(get_services()))

    return await run_action(request, principal, "medir_som", work, back=back_to(request, "/controle"))


@router.post("/controle/levar-som")
async def control_carry(request: Request, principal: Principal = Depends(AUDIO)) -> Response:
    return await run_action(request, principal, "levar_som_para_cena",
                            lambda d: control.carry_sound(get_services(), d.get("cena", "")),
                            back=back_to(request, "/controle"))
