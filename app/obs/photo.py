"""Foto de uma cena, esteja ela no ar ou não.

O OBS só desenha uma página, e só recebe um NDI, a tela ou uma janela do PC, enquanto isso aparece: fotografada fora do ar, a
cena sairia vazia. Com o modo estúdio ligado, ela passa um instante pelo preview, que o público não vê, e a que estava lá volta.
"""

from __future__ import annotations

import asyncio
import base64
from typing import TYPE_CHECKING

from app.obs import devices
from app.obs.client import ObsError
from app.obs.items import scenes_inside, shown_sources
from app.obs.service import ObsService
from app.obs.state import Scene, Source
from app.screens import service as screens

if TYPE_CHECKING:
    from app.services import Services

OTHER_PAGE_S = 1.2  # página que não é nossa não avisa quando ficou pronta
PREVIEW_S = 1.0  # espera máxima pela troca do preview
WAKE_S = 4.0  # espera máxima pela primeira imagem do que só funciona enquanto aparece
FRESH_S = 0.8  # o NDI que volta a aparecer mostra por um instante a última imagem de antes
LIVE = {"dshow_input", "ffmpeg_source", "vlc_source"}  # recebem quadros por conta própria, apareçam ou não
NEWEST_S = 0.4  # dá uns quatro quadros da câmera mais lenta que se usa, de 10 por segundo
BUSY = "Há uma notícia ou um patrocinador entrando no ar agora. Tente a foto de novo em alguns segundos."


async def shot(services: Services, what: Scene | Source, *, width: int) -> bytes:
    data = await services.obs.call("GetSourceScreenshot", sourceUuid=what.uuid, imageFormat="jpg", imageWidth=width,
                                   imageCompressionQuality=80)
    return base64.b64decode(data["imageData"].partition(",")[2])


async def of_source(services: Services, source: Source, *, width: int = 1280) -> bytes:
    if source.kind in LIVE:
        await _newest(services, source)
    return await shot(services, source, width=width)


async def of_scene(services: Services, scene: Scene, *, width: int = 1280) -> tuple[bytes, str]:
    """A foto e um aviso, se ela puder não estar completa."""
    obs, watch = services.obs, services.screens
    async with watch.photo:
        await services.switcher.idle()  # numa troca de cena, o preview é parte dela
        state, since = await obs.fresh(), asyncio.get_running_loop().time()
        sources = [shown.source for shown in await shown_sources(obs, scene.uuid, off_screen=False)]
        pages = [source for source in sources if source.kind == "browser_source"]
        ours = [screen for screen in screens.list_screens() if any(page.uuid == screen.source_uuid for page in pages)]
        asleep = any(source.kind in devices.SHOWN_ONLY for source in sources)
        if scene.uuid in await scenes_inside(obs, state.program):
            if ours:  # a página no ar busca os dados a cada 2 s: antes disso, a foto mostraria o que acabou de mudar como era
                await watch.painted(ours, since=since)
            return await _with_cameras(services, scene, width)
        if not state.studio_mode or not (pages or asleep):
            taken, notice = await _with_cameras(services, scene, width, showing=False)
            empty = ("O modo estúdio do OBS está desligado: fora do ar, a parte em HTML, o NDI e a captura de tela podem sair vazios "
                     "na foto. Para ver tudo, ligue-o com funcao_obs: SetStudioModeEnabled, {\"studioModeEnabled\": true}.")
            return taken, " ".join(filter(None, [empty if pages or asleep else "", notice]))
        if services.engine.busy or services.engine.airing.mark:
            raise ObsError(BUSY)
        before = state.preview
        if before != scene:
            await _preview(obs, scene)
        try:
            answered = await watch.painted(ours, since=since)
            if len(ours) < len(pages):
                await asyncio.sleep(OTHER_PAGE_S)
            elif asleep:
                await asyncio.sleep(FRESH_S)
            taken, notice = await _with_cameras(services, scene, width)
            late = "" if answered else ("A página não respondeu a tempo: a foto pode estar incompleta. Peça outra em alguns "
                                        "segundos.")
            return taken, " ".join(filter(None, [late, notice]))
        finally:
            now = await obs.refresh()
            if before and before != scene and now.preview == scene and now.scene_by_uuid(before.uuid):
                await _preview(obs, before)


async def _with_cameras(services: Services, scene: Scene, width: int, *, showing: bool = True) -> tuple[bytes, str]:
    """A foto e o nome das câmeras de que não vem imagem. `showing`: a cena está no ar ou no preview, e o que só funciona
    enquanto aparece vai acordar."""
    obs, clock = services.obs, asyncio.get_running_loop().time
    deadline = clock() + WAKE_S
    while True:
        shown = await shown_sources(obs, scene.uuid, off_screen=False)
        dark = {one.source.name: kind for one in shown if not one.image and (kind := await devices.of(obs, one.source))
                and (showing or kind.hidden)}
        if clock() >= deadline or all(kind.hidden for kind in dark.values()):
            break
        await asyncio.sleep(0.1)
    if any(one.source.kind in LIVE for one in shown):
        await _newest(services, scene)
    taken = await shot(services, scene, width=width)
    if not dark:
        return taken, ""
    names, checks = ", ".join(f"'{name}'" for name in dark), dict.fromkeys(kind.check for kind in dark.values())
    return taken, f"ATENÇÃO: não está chegando imagem de {names}. {' '.join(checks)}"


async def _newest(services: Services, what: Scene | Source) -> None:
    """Fora do ar, o OBS joga fora os quadros de uma câmera, menos o que chegar no instante de uma foto: a primeira sairia
    preta, ou com a imagem de outra hora. Umas miúdas, seguidas, pegam um quadro novo."""
    clock = asyncio.get_running_loop().time
    until = clock() + NEWEST_S
    while clock() < until:
        await shot(services, what, width=8)
        await asyncio.sleep(0.01)


async def _preview(obs: ObsService, scene: Scene) -> None:
    """Põe a cena no preview e espera ela chegar lá: o OBS responde antes de trocar."""
    await obs.call("SetCurrentPreviewScene", sceneUuid=scene.uuid)
    deadline = asyncio.get_running_loop().time() + PREVIEW_S
    while (await obs.refresh()).preview != scene and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
