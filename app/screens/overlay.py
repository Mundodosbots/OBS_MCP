"""Uma animação em HTML por cima do que está no ar, por alguns segundos.

A página entra como uma fonte a mais na cena que está no ar e sai sozinha no fim. A última fica anotada: se o serviço parar
no meio, ela sai assim que ele voltar. E o OBS nem sempre grava no disco que uma fonte saiu: se ele for derrubado, abre de
novo com a animação na cena, e ela sai outra vez.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from app import control, settings_store
from app.db.models import Screen
from app.obs.client import ObsError
from app.obs.items import read_items
from app.obs.state import Scene
from app.screens import service, studio
from app.screens.watch import refresh_page
from app.settings_store import KEY_OVERLAY
from app.tasks import BackgroundTasks

if TYPE_CHECKING:
    from app.services import Services

log = logging.getLogger(__name__)

NAME = "Animação por cima"  # a tela que guarda as animações avulsas: cada uma é uma versão


class Overlay:
    def __init__(self, services: Services) -> None:
        self.services = services
        self._task: asyncio.Task | None = None
        self._tasks = BackgroundTasks()
        self._removing = asyncio.Lock()

    @property
    def showing(self) -> bool:
        return self._task is not None and not self._task.done()

    async def show(self, seconds: float, *, html: str = "", screen: Screen | None = None, by: str = "") -> str:
        """Põe no ar uma animação nova, ou uma tela que já existe, e volta logo: quem a tira é o relógio."""
        services, obs = self.services, self.services.obs
        checked = service.check(html) if html else None
        if services.engine.busy or services.engine.airing.mark:
            raise ObsError("Há uma notícia ou um patrocinador no ar agora. Tente de novo em alguns segundos.")
        await self.stop()
        async with services.building, studio.Undo() as undo:
            state = await obs.fresh()
            scene = state.program
            if scene is None:
                raise ObsError("O OBS está sem cena no ar.")
            if checked:
                screen = service.by_name(NAME)
                screen = service.save_version(screen.id, checked.html, by=by, note="animação") if screen else \
                    service.create(NAME, html=checked.html, by=by, width=state.canvas[0], height=state.canvas[1], fps=30,
                                   transparent=True, sound=False, restart=True)
            source = state.source_by_uuid(screen.source_uuid)
            if source and any(item.uuid == source.uuid for item in await read_items(obs, scene.uuid)):
                raise ObsError(f"A tela '{screen.name}' já está na cena '{scene.name}', que está no ar.")
            undo.add(self._take_out)
            place = studio.Place(0, 0, *state.canvas)
            if source is None:
                item = await studio.new_source(services, screen, scene, place, undo)
            else:
                if not screen.restart:  # ela já andou enquanto ninguém via: começa de novo
                    await refresh_page(obs, source.uuid)
                item, _created = await studio.put(services, scene, source.uuid, place, undo)
            settings_store.set_raw(KEY_OVERLAY, {"colecao": state.collection, "cena": scene.uuid, "fonte": item.uuid,
                                                 "item": item.id})
            await control.show_now(services, scene)
        self._task = self._tasks.spawn(self._later(seconds), "animacao-por-cima")
        return f"'{screen.name}' está por cima de '{scene.name}', no ar, e sai sozinha em {seconds:g} s."

    async def _later(self, seconds: float) -> None:
        await asyncio.sleep(seconds)
        await self._take_out()

    async def stop(self) -> bool:
        """Tira agora. Diz se havia alguma."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        return await self._take_out()

    async def clean_up(self) -> None:
        """Tira a que ficou para trás: o serviço parou, ou o OBS fechou, com ela no ar ou sem gravar que ela saiu."""
        if not self.showing and self.services.obs.state.connected:
            await self._take_out()

    async def _take_out(self) -> bool:
        async with self._removing:
            mark, obs = settings_store.get_raw(KEY_OVERLAY), self.services.obs
            if not mark:
                return False
            gone = mark.get("saiu", False)
            state = obs.state if gone else await obs.fresh()
            if (scene := state.scene_by_uuid(mark["cena"])) is None and state.collection != mark["colecao"]:
                return False  # está noutra coleção de cenas: sai quando ela for aberta de novo
            if scene is None:  # a cena foi apagada, e a animação com ela
                settings_store.set_raw(KEY_OVERLAY, None)
                return False
            removed = await self._remove(scene, mark)
            if not gone:
                settings_store.set_raw(KEY_OVERLAY, mark | {"saiu": True})
            return removed or not gone

    async def _remove(self, scene: Scene, mark: dict) -> bool:
        """O número do item nunca se repete na cena: a mesma tela, posta ali de propósito depois, tem outro, e fica."""
        obs = self.services.obs
        for item in await read_items(obs, scene.uuid):
            if item.uuid == mark["fonte"] and item.id == mark.get("item", item.id):
                await obs.call("RemoveSceneItem", sceneUuid=scene.uuid, sceneItemId=item.id)
                await control.show_now(self.services, scene)
                await obs.refresh()
                return True
        return False

    async def close(self) -> None:
        """O serviço está parando: não deixa a animação para trás."""
        try:
            await self.stop()
        except ObsError as exc:
            log.warning("A animação ficou no ar: %s", exc)
        await self._tasks.cancel()
