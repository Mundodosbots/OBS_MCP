"""MCP da rádio para o OBS: o obs-mcp pronto, com as travas da rádio e duas ferramentas nossas."""

from __future__ import annotations

import asyncio
import base64
import functools
import os
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from obs_mcp.main import client
from obs_mcp.tool_registry import register_all_tools

from obs_controller import layouts, sound
from obs_controller.policy import CONFIRM, HIDDEN
from obs_controller.safety import has_mask, mask, require_confirmation

mcp = FastMCP(
    "obs-controller",
    instructions=(
        "Opera o OBS Studio da rádio. Responda em português. Nomes de cenas e fontes têm de ser iguais aos do OBS: "
        "consulte get_scene_list e get_input_list antes de agir, e use ver_imagem para conferir o resultado. "
        "Com a transmissão ligada (get_stream_status), não faça testes nem mude nada que o usuário não tenha pedido. "
        "Quando a resposta trouxer precisa_confirmar, faça a pergunta ao usuário e espere o sim dele. "
        "Nunca peça nem mostre senhas ou chaves de transmissão; *** no lugar de uma senha é de propósito."
    ),
)


def _protect(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def protected(**kwargs: Any) -> Any:
        if has_mask(kwargs):
            raise ValueError("Há *** no lugar de uma senha. Mande só os campos que mudam: a senha atual fica como está.")
        return mask(await fn(**kwargs))

    return protected


class _Registrar:
    """Fica no lugar do FastMCP quando o obs-mcp registra as ferramentas dele, e aplica a política da rádio."""

    def tool(self) -> Callable[[Callable], Callable]:
        def register(fn: Callable) -> Callable:
            name = fn.__name__
            if name not in HIDDEN:
                safe = _protect(fn)
                mcp.add_tool(
                    require_confirmation(safe, CONFIRM[name]) if name in CONFIRM else safe,
                    name=name,
                    description=fn.__doc__,
                    annotations=ToolAnnotations(
                        readOnlyHint=name.startswith("get_") or name == "diagnose_av_health",
                        destructiveHint=name in CONFIRM,
                    ),
                )
            return fn

        return register


register_all_tools(_Registrar())  # type: ignore[arg-type]
layouts.install()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
async def ver_imagem(nome: str = "") -> Image:
    """Mostra a imagem de uma cena ou fonte do OBS. Sem nome, mostra a cena que está no ar."""
    # pela lista: sem cena no ar (alguém a apagou no modo estúdio), o OBS nunca responde a GetCurrentProgramScene
    if not (nome := nome or (await client.execute("GetSceneList"))["currentProgramSceneName"]):
        raise ValueError("O OBS está sem nenhuma cena no ar.")
    shot = await client.execute(
        "GetSourceScreenshot", sourceName=nome, imageFormat="jpg", imageWidth=1280, imageCompressionQuality=80
    )
    return Image(data=base64.b64decode(shot["imageData"].split(",", 1)[1]), format="jpeg")


GROUND_COLOR = 0xFF2D0E1C  # roxo do fundo dos layouts (#1c0e2d), na ordem do OBS: alfa, azul, verde, vermelho
PAGE_READY_S = 2.5  # a página abre e a animação de entrada termina
OLD_OVERRIDE_MS = 500


def _fit(x: float, y: float, width: float, height: float) -> dict[str, Any]:
    return {
        "positionX": x, "positionY": y, "alignment": 5, "boundsType": "OBS_BOUNDS_SCALE_INNER",
        "boundsAlignment": 0, "boundsWidth": width, "boundsHeight": height,
    }


async def _items(scene: str) -> list[dict[str, Any]]:
    return (await client.execute("GetSceneItemList", sceneName=scene))["sceneItems"]


async def _prepare_scene(scene: str, ground: str, art: str, settings: dict[str, Any], *, new: bool, inputs: set[str]) -> None:
    """Deixa a cena com o fundo e a arte."""
    if new:
        await client.execute("CreateScene", sceneName=scene)
    elif (await client.execute("GetSceneSceneTransitionOverride", sceneName=scene))["transitionDuration"] == OLD_OVERRIDE_MS:
        # Posta pela versão 0.1.0. No OBS, cortar no meio da transição própria de uma cena congela a imagem que vai ao ar.
        await client.execute("SetSceneSceneTransitionOverride", sceneName=scene, transitionName=None, transitionDuration=None)
    if ground not in inputs:  # cobre o instante em que a página ainda está abrindo
        await client.execute("CreateInput", sceneName=scene, inputName=ground, inputKind="color_source_v3",
                             inputSettings={"color": GROUND_COLOR, "width": 1920, "height": 1080})
    if art in inputs:
        await client.execute("SetInputSettings", inputName=art, inputSettings=settings, overlay=True)
    else:
        await client.execute("CreateInput", sceneName=scene, inputName=art, inputKind="browser_source", inputSettings=settings)


async def _look(scene: str, on_air: str) -> Image | None:
    """Foto de como a arte ficou. Fora do ar, a página só abre no preview: depois da foto ele volta ao que o operador tinha."""
    before = ""
    if scene != on_air:
        if not (await client.execute("GetStudioModeEnabled"))["studioModeEnabled"]:
            return None
        before = (await client.execute("GetCurrentPreviewScene"))["currentPreviewSceneName"]
        await client.execute("SetCurrentPreviewScene", sceneName=scene)
    try:
        await asyncio.sleep(PAGE_READY_S)
        return await ver_imagem(scene)
    finally:
        if before and (await client.execute("GetCurrentPreviewScene"))["currentPreviewSceneName"] == scene:
            await client.execute("SetCurrentPreviewScene", sceneName=before)


async def usar_layout(cena: str, layout: str, campos: dict[str, str], camera: str = "") -> list:
    if os.environ.get("OBS_HOST", "localhost") not in {"localhost", "127.0.0.1"}:
        raise ValueError("Os layouts ficam neste PC, então só funcionam com o OBS neste mesmo PC.")
    options = layouts.available()
    if layout not in options:
        raise ValueError(f"Não existe o layout {layout}. Layouts: {', '.join(options)}.")
    chosen = options[layout]
    if camera and not chosen.window:
        raise ValueError(f"O layout {layout} não tem janela de câmera.")
    if camera and camera == cena:
        raise ValueError("A câmera e a cena do layout não podem ser a mesma.")

    url, listed = await layouts.url_for(chosen, campos), await client.execute("GetSceneList")
    on_air, scenes = listed["currentProgramSceneName"], {s["sceneName"] for s in listed["scenes"]}
    inputs = {i["inputName"] for i in (await client.execute("GetInputList"))["inputs"]}
    if camera and camera not in scenes | inputs:
        raise ValueError(f"Não existe no OBS a câmera {camera}. Use o nome da fonte ou da cena, igual ao do OBS.")
    inside = {i["sourceName"] for i in await _items(cena)} if cena in scenes else set()
    ground, art = (next((n for n in inside if n.endswith(part)), f"{cena} {part}") for part in ("(fundo)", "(arte)"))
    if art not in inside and inside - {ground}:  # é do operador: a arte taparia a imagem dele
        raise ValueError(f"A cena {cena} já existe e não foi feita com um layout: escolha outro nome.")
    needed = await sound.audible(on_air) if on_air else set()  # antes de mexer: com a cena no ar, é o que não pode parar

    await _prepare_scene(cena, ground, art, {
        "url": url, "is_local_file": False, "width": 1920, "height": 1080, "css": "",
        # A página só existe enquanto aparece: assim nenhum quadro da arte anterior vaza na entrada.
        "shutdown": True, "restart_when_active": False,
    }, new=cena not in scenes, inputs=inputs)

    video = await client.execute("GetVideoSettings")
    scale_x, scale_y = video["baseWidth"] / 1920, video["baseHeight"] / 1080
    items = [i for i in await _items(cena) if not sound.only_sound(i)]
    changes: dict[int, bool] = {}  # o que ligar e desligar, tudo junto no fim

    async def place(source: str, box: dict[str, Any]) -> None:
        item_id = next((i["sceneItemId"] for i in items if i["sourceName"] == source), None)
        if item_id is None:
            item_id = await sound.place(cena, source, box)
        else:
            await client.execute("SetSceneItemTransform", sceneName=cena, sceneItemId=item_id, sceneItemTransform=box)
        changes[item_id] = True

    for source in (ground, art):
        await place(source, _fit(0, 0, video["baseWidth"], video["baseHeight"]))
    if camera and chosen.window:
        x, y, width, height = chosen.window
        box = _fit(x * scale_x, y * scale_y, width * scale_x, height * scale_y)
        for item in items:  # sai a câmera que estava antes na janela
            if item["sourceName"] != camera and all(
                    abs(item["sceneItemTransform"][k] - box[k]) < 1 for k in ("positionX", "positionY")):
                changes[item["sceneItemId"]] = False
        await place(camera, box)
    await sound.carry(needed, cena, changes)

    heard = ", ".join(sorted(needed)) or "nenhuma fonte (só os aparelhos de Configurações > Áudio)"
    reply = {"cena": cena, "layout": layout}
    if cena == on_air:
        reply["som"] = f"A cena está no ar, e o que já soava nela continua: {heard}."
    else:
        reply |= {
            "som": f"Igual ao da cena no ar, {on_air}: {heard}.",
            "por_no_ar": f"set_current_program_scene com esta cena. Se até lá a cena no ar não for mais {on_air}, chame "
                         "usar_layout de novo antes, para o som acompanhar.",
        }
    image = await _look(cena, on_air)
    if image is None:
        reply["conferir"] = "A arte só abre no preview ou no ar. Para ver antes, ligue o modo estúdio e chame usar_layout de novo."
    return [reply] if image is None else [reply, image]


mcp.add_tool(
    usar_layout,
    description=(
        "Monta ou atualiza uma cena com uma arte animada da rádio (cria a cena se não existir; uma cena do operador é "
        "recusada) e devolve uma imagem de como ficou, se o modo estúdio estiver ligado. A animação começa quando a cena entra "
        "no ar; se ela já estiver no ar, a arte muda na hora (com o modo estúdio ligado, a câmera nova só aparece no próximo "
        "corte). A cena leva o som da que está no ar. Imagens: caminho completo no PC ou endereço https. "
        "`camera` é a fonte ou cena da câmera que aparece na janela do layout.\nLayouts e campos: "
        + "; ".join(f"{name} ({', '.join(item.fields)}{', aceita camera' if item.window else ''})" for name, item in layouts.available().items())
    ),
    structured_output=False,
)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
