"""Mantém o GC atualizado: letreiro de notícias, relógio e cartão do programa (`layouts/gc.html`).

O GC é uma página só, dentro da cena GC, que entra por cima das câmeras e das cenas do sistema: assim o letreiro não
recomeça a cada corte. A página recebe sempre o estado inteiro por um aviso que o OBS repassa a ela. Se o sistema parar,
ela segue com o que recebeu por último.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app import settings_store
from app.config import get_settings
from app.news import collector as news
from app.obs import layouts, resolver, scenes
from app.obs.client import ObsError
from app.obs.items import read_items
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene
from app.programs import service as programs

log = logging.getLogger(__name__)

EVENT = "obsAgenteGc"  # o mesmo nome está no gc.html
WIPE_EVENT = "obsAgenteVinheta"  # idem
WIPE_LABELS = {"noticia": "NOTÍCIA", "patrocinio": "PATROCÍNIO", "card": "PATROCÍNIO"}
SMALL = 0.1  # parte da tela que um logotipo por cima do GC pode ocupar sem estragar a vinheta
EVERY_S = 10.0
EAGER_EVERY_S, EAGER_FOR_S = 2.0, 10.0  # a página pode estar abrindo: logo depois de uma mudança, repete mais
HEADLINES = 12


class GcPublisher:
    def __init__(self, obs: ObsService) -> None:
        self.obs = obs
        self.error = ""
        self._insertion = False
        self._soon = asyncio.Event()
        self._eager_until = 0.0
        obs.add_state_listener(self._on_state)

    def payload(self) -> dict[str, Any]:
        cfg = settings_store.gc()
        program = programs.current().program if cfg.acompanhar_grade else None
        return {
            "mostrar": cfg.visivel, "relogio": cfg.relogio, "letreiro": cfg.letreiro, "cartao": cfg.cartao,
            "insercao": self._insertion and settings_store.automation().esconder_cartao,
            "programa": program.name if program else cfg.programa,
            "apresentador": program.presenter if program else cfg.apresentador, "frase": cfg.frase,
            "noticias": news.headlines(HEADLINES), "fuso": get_settings().timezone,
        }

    async def set_insertion(self, on: bool) -> None:
        """Avisa a página que uma inserção entrou ou saiu do ar, para o cartão do programa sair da frente."""
        self._insertion = on
        await self.publish()

    async def publish(self) -> bool:
        """Manda o estado para a página. Uma falha aqui fica só anotada: não pode derrubar uma inserção."""
        if not self.obs.state.connected:
            return False
        try:
            await self._fix_page()
            # vai como texto: no caminho até a página, o OBS joga fora listas que não sejam de objetos
            await self._emit(EVENT, {"estado": json.dumps(self.payload(), ensure_ascii=False)})
        except ObsError as exc:
            if self.error != str(exc):
                log.warning("Não deu para atualizar o GC: %s", exc)
            self.error = str(exc)
            return False
        self.error = ""
        return True

    async def can_wipe(self, leaving: Scene, entering: Scene) -> bool:
        """Dá para passar a vinheta nesta troca? Quem a desenha é a página do GC, que segue aberta de uma cena para a outra:
        por isso ele tem de estar por cima das duas."""
        return not self.error and await self._covers(leaving) and await self._covers(entering)

    async def wipe(self, entering: Scene, given_up: asyncio.Event) -> bool:
        """Começa a vinheta e volta quando ela cobre a tela toda: é a hora de cortar. Se falhar, fica só o corte seco.
        Devolve False se quem pediu desistiu antes disso (o PÂNICO, por exemplo): ela sai da tela na hora."""
        role = resolver.role_of(self.obs.state, settings_store.roles(), entering)
        try:
            await self._emit(WIPE_EVENT, {"rotulo": WIPE_LABELS.get(role or "", "")})
        except ObsError as exc:
            log.warning("Não deu para passar a vinheta: %s", exc)
            return True
        try:
            await asyncio.wait_for(given_up.wait(), settings_store.WIPE_COVERS_S)
        except TimeoutError:
            return True
        await self.stop_wipe()
        return False

    async def stop_wipe(self) -> None:
        """Tira a vinheta da tela, se ela ainda estiver passando."""
        try:
            await self._emit(WIPE_EVENT, {"parar": "1"})
        except ObsError as exc:
            log.warning("Não deu para tirar a vinheta: %s", exc)

    async def _covers(self, scene: Scene) -> bool:
        """O GC está ligado na cena, em tela cheia, com a página dentro dele e nada maior que um logotipo por cima?"""
        gc = resolver.system_scene(self.obs.state, settings_store.roles(), "gc")
        if gc is None:
            return False
        over = scenes.cover_over_gc(await read_items(self.obs, scene.uuid), gc, self.obs.state.canvas)
        page = scenes.part_of(await read_items(self.obs, gc.uuid), scenes.GC_PAGE)
        return over is not None and over < SMALL and page is not None and page.enabled

    async def _emit(self, event: str, data: dict[str, str]) -> None:
        await self.obs.call("CallVendorRequest", vendorName="obs-browser", requestType="emit_event",
                            requestData={"event_name": event, "event_data": data})

    async def _fix_page(self) -> None:
        """Corrige o endereço da página se ela veio de outra pasta ou de uma versão anterior do sistema."""
        scene = resolver.system_scene(self.obs.state, settings_store.roles(), "gc")
        page = scenes.part_of(await read_items(self.obs, scene.uuid), scenes.GC_PAGE) if scene else None
        if page is None:
            return
        current = (await self.obs.call("GetInputSettings", inputUuid=page.uuid))["inputSettings"].get("url")
        if current != layouts.gc_url():
            await self.obs.call("SetInputSettings", inputUuid=page.uuid, inputSettings={"url": layouts.gc_url()},
                                overlay=True)
            self._publish_often()

    def _publish_often(self) -> None:
        self._eager_until = asyncio.get_running_loop().time() + EAGER_FOR_S
        self._soon.set()

    def _on_state(self, previous: ObsState, state: ObsState) -> None:
        if state.connected and (not previous.connected or previous.signature != state.signature):
            self._publish_often()

    async def run_forever(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            self._soon.clear()
            try:
                await self.publish()
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado ao atualizar o GC")
            try:
                await asyncio.wait_for(self._soon.wait(), EAGER_EVERY_S if loop.time() < self._eager_until else EVERY_S)
            except TimeoutError:
                pass
