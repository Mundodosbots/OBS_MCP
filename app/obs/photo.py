"""Foto de uma cena, esteja ela no ar ou não.

O OBS só desenha uma página enquanto ela aparece: uma tela nova, fotografada fora do ar, sairia vazia. Com o modo estúdio
ligado, a cena passa um instante pelo preview, que o público não vê, e a que estava lá volta.
"""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING

from app.obs.client import ObsError
from app.obs.items import scenes_inside, shown_sources
from app.obs.service import ObsService
from app.obs.state import Scene, Source
from app.screens import service as screens

if TYPE_CHECKING:
    from app.services import Services

OTHER_PAGE_S = 1.2  # página que não é nossa não avisa quando ficou pronta
PREVIEW_S = 1.0  # espera máxima pela troca do preview
BUSY = "Há uma notícia ou um patrocinador entrando no ar agora. Tente a foto de novo em alguns segundos."


async def shot(services: Services, what: Scene | Source, *, width: int) -> bytes:
    data = await services.obs.call("GetSourceScreenshot", sourceUuid=what.uuid, imageFormat="jpg", imageWidth=width,
                                   imageCompressionQuality=80)
    return base64.b64decode(data["imageData"].partition(",")[2])


async def of_scene(services: Services, scene: Scene, *, width: int = 1280) -> tuple[bytes, str]:
    """A foto e um aviso, se ela puder não estar completa."""
    obs, watch = services.obs, services.screens
    async with watch.photo:
        await services.switcher.idle()  # numa troca de cena, o preview é parte dela
        state, since = await obs.fresh(), asyncio.get_running_loop().time()
        pages = [s.source for s in await shown_sources(obs, scene.uuid) if s.source.kind == "browser_source"]
        if not pages:
            return await shot(services, scene, width=width), ""
        ours = [screen for screen in screens.list_screens() if any(page.uuid == screen.source_uuid for page in pages)]
        if scene.uuid in await scenes_inside(obs, state.program):
            await watch.painted(ours, since=since - 5)
            return await shot(services, scene, width=width), ""
        if not state.studio_mode:
            return await shot(services, scene, width=width), (
                "O modo estúdio do OBS está desligado: fora do ar, a parte em HTML pode sair vazia na foto.")
        if services.engine.busy or services.engine.airing.mark:
            raise ObsError(BUSY)
        before = state.preview
        if before != scene:
            await _preview(obs, scene)
        try:
            answered = await watch.painted(ours, since=since)
            if len(ours) < len(pages):
                await asyncio.sleep(OTHER_PAGE_S)
            return await shot(services, scene, width=width), "" if answered else (
                "A página não respondeu a tempo: a foto pode estar incompleta. Peça outra em alguns segundos.")
        finally:
            now = await obs.refresh()
            if before and before != scene and now.preview == scene and now.scene_by_uuid(before.uuid):
                await _preview(obs, before)


async def _preview(obs: ObsService, scene: Scene) -> None:
    """Põe a cena no preview e espera ela chegar lá: o OBS responde antes de trocar."""
    await obs.call("SetCurrentPreviewScene", sceneUuid=scene.uuid)
    deadline = asyncio.get_running_loop().time() + PREVIEW_S
    while (await obs.refresh()).preview != scene and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
