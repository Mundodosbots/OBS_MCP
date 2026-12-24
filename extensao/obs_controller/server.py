"""MCP da rádio para o OBS: o obs-mcp pronto, com as travas da rádio e duas ferramentas nossas."""

from __future__ import annotations

import base64
import functools
import os
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from obs_mcp.main import client
from obs_mcp.tool_registry import register_all_tools

from obs_controller import layouts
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
    if not nome:
        nome = (await client.execute("GetCurrentProgramScene"))["currentProgramSceneName"]
    shot = await client.execute(
        "GetSourceScreenshot", sourceName=nome, imageFormat="jpg", imageWidth=1280, imageCompressionQuality=80
    )
    return Image(data=base64.b64decode(shot["imageData"].split(",", 1)[1]), format="jpeg")


GROUND_COLOR = 0xFF2D0E1C  # roxo do fundo dos layouts (#1c0e2d), na ordem do OBS: alfa, azul, verde, vermelho
FADE_MS = 500


def _fit(x: float, y: float, width: float, height: float) -> dict[str, Any]:
    return {
        "positionX": x, "positionY": y, "alignment": 5, "boundsType": "OBS_BOUNDS_SCALE_INNER",
        "boundsAlignment": 0, "boundsWidth": width, "boundsHeight": height,
    }


async def _prepare_scene(scene: str, art: str, settings: dict[str, Any]) -> None:
    """Deixa a cena com o fundo e a arte. A cena nova entra no ar esmaecendo, mesmo que o operador use corte."""
    if scene not in {s["sceneName"] for s in (await client.execute("GetSceneList"))["scenes"]}:
        await client.execute("CreateScene", sceneName=scene)
        for transition in (await client.execute("GetSceneTransitionList"))["transitions"]:
            if transition["transitionKind"] == "fade_transition":
                await client.execute("SetSceneSceneTransitionOverride", sceneName=scene,
                                     transitionName=transition["transitionName"], transitionDuration=FADE_MS)
    inputs = {i["inputName"] for i in (await client.execute("GetInputList"))["inputs"]}
    ground = f"{scene} (fundo)"
    if ground not in inputs:  # cobre o instante em que a página ainda está abrindo
        await client.execute("CreateInput", sceneName=scene, inputName=ground, inputKind="color_source_v3",
                             inputSettings={"color": GROUND_COLOR, "width": 1920, "height": 1080})
    if art in inputs:
        await client.execute("SetInputSettings", inputName=art, inputSettings=settings, overlay=True)
    else:
        await client.execute("CreateInput", sceneName=scene, inputName=art, inputKind="browser_source", inputSettings=settings)


async def usar_layout(cena: str, layout: str, campos: dict[str, str], camera: str = "") -> dict:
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

    art = f"{cena} (arte)"
    await _prepare_scene(cena, art, {
        "url": await layouts.url_for(chosen, campos), "is_local_file": False, "width": 1920, "height": 1080, "css": "",
        # A página só existe enquanto aparece: assim nenhum quadro da arte anterior vaza na entrada.
        "shutdown": True, "restart_when_active": False,
    })

    video = await client.execute("GetVideoSettings")
    scale_x, scale_y = video["baseWidth"] / 1920, video["baseHeight"] / 1080
    items = {i["sourceName"]: i for i in (await client.execute("GetSceneItemList", sceneName=cena))["sceneItems"]}

    async def place(source: str, box: dict[str, Any]) -> None:
        item_id = items[source]["sceneItemId"] if source in items else (
            await client.execute("CreateSceneItem", sceneName=cena, sourceName=source))["sceneItemId"]
        await client.execute("SetSceneItemTransform", sceneName=cena, sceneItemId=item_id, sceneItemTransform=box)
        await client.execute("SetSceneItemEnabled", sceneName=cena, sceneItemId=item_id, sceneItemEnabled=True)

    for source in (f"{cena} (fundo)", art):
        await place(source, _fit(0, 0, video["baseWidth"], video["baseHeight"]))
    if camera and chosen.window:
        x, y, width, height = chosen.window
        box = _fit(x * scale_x, y * scale_y, width * scale_x, height * scale_y)
        for source, item in items.items():  # esconde a câmera que estava antes na janela
            if source != camera and all(abs(item["sceneItemTransform"][k] - box[k]) < 1 for k in ("positionX", "positionY")):
                await client.execute("SetSceneItemEnabled", sceneName=cena, sceneItemId=item["sceneItemId"], sceneItemEnabled=False)
        await place(camera, box)
    return {
        "cena": cena,
        "layout": layout,
        "conferir": "A arte só aparece no preview ou no ar. Para ver antes: modo estúdio ligado, set_current_preview_scene "
                    "com esta cena, espere 2 segundos e use ver_imagem com o nome dela.",
        "por_no_ar": "trigger_studio_mode_transition (com ela no preview) ou set_current_program_scene.",
    }


mcp.add_tool(
    usar_layout,
    description=(
        "Monta ou atualiza uma cena com uma arte animada da rádio (cria a cena se não existir). A animação começa quando a "
        "cena entra no ar; se ela já estiver no ar, a troca aparece na hora. Imagens: caminho completo no PC ou endereço "
        "https. `camera` é a fonte ou cena da câmera que aparece na janela do layout.\nLayouts e campos: "
        + "; ".join(f"{name} ({', '.join(item.fields)}{', aceita camera' if item.window else ''})" for name, item in layouts.available().items())
    ),
)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
