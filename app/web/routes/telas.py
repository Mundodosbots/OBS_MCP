"""Programas e telas em HTML. Quem cria e muda é o agente, pelo chat: aqui dá para conferir, começar um programa e desfazer."""

from __future__ import annotations

from collections import Counter
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app import ops, settings_store
from app.auth.permissions import Principal
from app.obs.client import ObsError
from app.obs.items import scenes_inside
from app.programs import items as lists
from app.programs import service as programs
from app.screens import service as screens
from app.screens import studio
from app.services import get_services
from app.web.actions import run_action
from app.web.deps import number, render, require

router = APIRouter()

PAGE, SCREENS, PROGRAMS = require("telas", "programas"), require("telas"), require("programas")
VERSIONS = 6  # quantas aparecem por tela
BACK = "/telas"


@router.get("/telas")
async def screens_page(request: Request, _p: Principal = Depends(PAGE)) -> Response:
    services, shown, error = get_services(), screens.list_screens(), ""
    places: dict[int, list[Any]] = {}
    on_air: set[str] = set()
    try:
        on_air = await scenes_inside(services.obs, (await services.obs.fresh()).program)
        for screen in shown:
            places[screen.id] = [scene for scene, _item in await studio.scenes_with(services.obs, screen.source_uuid)]
    except ObsError as exc:
        error = str(exc)
    listed = [{**studio.screen_data(screen), "cenas": [scene.name for scene in places.get(screen.id, [])],
               "no_ar": any(scene.uuid in on_air for scene in places.get(screen.id, [])),
               "defeitos": services.screens.problems(screen), "versoes": screens.versions(screen.id)[:VERSIONS]}
              for screen in shown]
    count = Counter((item["lista"], item["programa"] or "todos os programas", item["situacao"])
                    for item in ops.items_list(lists.list_items()))
    return render(request, "telas.html", obs_erro=error, telas=listed, agora=ops.program_now(services),
                  programas=[ops.program_dict(program) for program in programs.list_programs()],
                  automatica=settings_store.programs().troca_automatica, listas=sorted(count.items()))


@router.post("/telas/automatica")
async def programs_automatic(request: Request, principal: Principal = Depends(PROGRAMS)) -> Response:
    def work(d: dict[str, str]) -> str:
        on = ops.configure_programs({"troca_automatica": d.get("ligada") == "1"}).troca_automatica
        return "Troca automática ligada: a cena de cada programa entra no horário dele." if on else \
            "Troca automática desligada: a cena só muda quando alguém pedir."

    return await run_action(request, principal, "configurar_programas", work, back=BACK)


@router.post("/telas/programa")
async def program_start(request: Request, principal: Principal = Depends(PROGRAMS)) -> Response:
    async def work(d: dict[str, str]) -> str:
        program = programs.get(number(d.get("programa")) or 0)
        if program is None:
            return await ops.finish_program(get_services())
        return await ops.start_program(get_services(), program)

    return await run_action(request, principal, "iniciar_programa", work, back=BACK)


@router.post("/telas/{screen_id}/restaurar")
async def screen_restore(screen_id: int, request: Request, principal: Principal = Depends(SCREENS)) -> Response:
    async def work(d: dict[str, str]) -> str:
        screen = screens.get(screen_id)
        if screen is None:
            raise ops.OpError("Esta tela não existe mais.")
        return (await studio.restore(get_services(), screen, number(d.get("versao")), by=principal.username)).text

    return await run_action(request, principal, "restaurar_tela", work, back=BACK)
