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
from app.obs.state import ObsState

log = logging.getLogger(__name__)

EVENT = "obsAgenteGc"  # o mesmo nome está no gc.html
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
        return {
            "mostrar": cfg.visivel, "relogio": cfg.relogio, "letreiro": cfg.letreiro, "cartao": cfg.cartao,
            "insercao": self._insertion and settings_store.automation().esconder_cartao,
            "programa": cfg.programa, "apresentador": cfg.apresentador, "frase": cfg.frase,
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
            data = {"estado": json.dumps(self.payload(), ensure_ascii=False)}
            await self.obs.call("CallVendorRequest", vendorName="obs-browser", requestType="emit_event",
                                requestData={"event_name": EVENT, "event_data": data})
        except ObsError as exc:
            if self.error != str(exc):
                log.warning("Não deu para atualizar o GC: %s", exc)
            self.error = str(exc)
            return False
        self.error = ""
        return True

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
