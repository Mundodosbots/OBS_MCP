"""Câmeras, microfones, NDI, telas e janelas que o PC do OBS enxerga, e como cada um vira uma fonte.

A lista é a mesma das propriedades de uma fonte no OBS, e só uma fonte do tipo a entrega. Quando não há nenhuma, uma
provisória entra escondida numa cena e sai em seguida.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.obs import resolver
from app.obs.client import ObsError
from app.obs.items import delete_source
from app.obs.service import ObsService
from app.obs.state import Source
from app.redact import has_hidden

if TYPE_CHECKING:
    from app.services import Services

SEARCH_S = 2.5  # o plugin NDI entrega a lista de antes e procura na rede enquanto isso, um segundo por rodada
PROBE = "Procurando aparelhos"
PROTOCOLS = ("rtsp", "rtsps", "rtmp", "rtmps", "srt", "rist", "rtp", "udp", "http", "https")


@dataclass(frozen=True)
class Kind:
    obs: str  # tipo da fonte no OBS
    setting: str  # ajuste que diz qual é o aparelho
    label: str  # no feminino: "não existe câmera...", "mais de uma janela..."
    settings: dict[str, Any] = field(default_factory=dict)  # o resto, numa fonte nova
    image: bool = True
    hidden: bool = True  # a imagem chega mesmo com a fonte escondida
    check: str = ""  # o que conferir quando não chega imagem


ADDRESS = "camera_ip"  # esta o OBS não procura: quem pede manda o endereço
NDI = "ndi_source"
KINDS = {
    "camera": Kind("dshow_input", "video_device_id", "câmera ou placa de captura",
                   check="Confira se está ligada e se outro programa não está usando a mesma."),
    "ndi": Kind(NDI, "ndi_source_name", "fonte NDI", {"ndi_behavior": 0}, hidden=False,  # sempre conectada: entra sem demora
                check="Confira se o programa que manda esse NDI está aberto."),
    # Conectada o tempo todo, pelo mesmo motivo. Sem log_changes, a senha da câmera não vai para o registro do OBS.
    ADDRESS: Kind("ffmpeg_source", "input", "câmera IP", {
        "is_local_file": False, "restart_on_activate": False, "close_when_inactive": False, "reconnect_delay_sec": 5,
        "log_changes": False}, check="Confira se está ligada, o endereço, o usuário e a senha. Não insista com a senha errada: "
                                     "depois de algumas tentativas, muitas câmeras bloqueiam o acesso por um tempo."),
    "microfone": Kind("wasapi_input_capture", "device_id", "entrada de som", image=False),
    "som_do_pc": Kind("wasapi_output_capture", "device_id", "saída de som", image=False),
    "som_de_programa": Kind("wasapi_process_output_capture", "window", "janela de programa", image=False),
    "tela_do_pc": Kind("monitor_capture", "monitor_id", "tela do PC", {"capture_cursor": False}, hidden=False,
                       check="O monitor pode estar desligado."),
    "janela": Kind("window_capture", "window", "janela", {"cursor": False}, hidden=False,
                   check="A janela pode estar fechada ou minimizada."),
}
SHOWN_ONLY = {kind.obs for kind in KINDS.values() if kind.image and not kind.hidden}
PRIVATE = {"janela", "som_de_programa"}  # os títulos das janelas abertas podem ser particulares


class NoSuchKind(ObsError):
    """O OBS desse PC não tem esse tipo de fonte: falta um plugin."""


@dataclass(frozen=True)
class Device:
    uuid: str  # o valor que vai na configuração da fonte
    name: str
    source: str = ""  # a fonte do OBS que já o usa


# ------------------------------------------------------------------------ ver
async def listed(services: Services, name: str) -> list[Device]:
    """O que o PC do OBS enxerga agora deste tipo."""
    kind, obs = KINDS[name], services.obs
    state = await obs.fresh()
    if kind.obs not in (await obs.call("GetInputKindList", unversioned=True))["inputKinds"]:
        plugin = " Falta instalar o plugin NDI nele." if kind.obs == NDI else ""
        raise NoSuchKind(f"O OBS desse PC não trabalha com {kind.label}.{plugin}")
    if known := next((source for source in state.sources if source.kind == kind.obs), None):
        found = await _options(obs, known, kind)
    else:
        async with services.building:
            async with probe(obs, kind) as hidden:
                found = await _options(obs, hidden, kind)
    used = {value: source.name for source, value in await _in_use(obs, kind)}
    return [Device(option["itemValue"], option["itemName"], used.get(option["itemValue"], ""))
            for option in found if option["itemEnabled"] and option["itemValue"]]


@asynccontextmanager
async def probe(obs: ObsService, kind: Kind, settings: dict[str, Any] | None = None) -> AsyncIterator[Source]:
    """Fonte provisória, desligada e de preferência numa cena que ninguém está vendo. Some no fim, dê certo ou não."""
    state = await obs.fresh()
    for left in [source for source in state.sources if source.name.startswith(PROBE)]:  # o OBS caiu no meio de uma procura
        await delete_source(obs, left)
    hidden = [scene for scene in state.scenes if scene not in (state.program, state.preview)]
    # nome próprio a cada vez: o OBS demora a soltar o de uma fonte apagada
    name = f"{PROBE} {uuid4().hex[:8]}"
    made = await obs.call("CreateInput", sceneUuid=[*hidden, *state.scenes][0].uuid, inputName=name, inputKind=kind.obs,
                          inputSettings=settings or {}, sceneItemEnabled=False)
    source = Source(made["inputUuid"], name, kind.obs)
    try:
        yield source
    finally:
        await delete_source(obs, source)
        await obs.refresh()


async def _options(obs: ObsService, source: Source, kind: Kind) -> list[dict[str, Any]]:
    async def ask() -> list[dict[str, Any]]:
        return (await obs.call("GetInputPropertiesListPropertyItems", inputUuid=source.uuid,
                               propertyName=kind.setting))["propertyItems"]

    found = await ask()
    if kind.obs == NDI:
        for _again in range(2):
            await asyncio.sleep(SEARCH_S)
            if found := await ask():
                break
    return found


async def _in_use(obs: ObsService, kind: Kind) -> list[tuple[Source, str]]:
    """As fontes deste tipo que já estão no OBS, com o aparelho de cada uma."""
    sources = [source for source in obs.state.sources if source.kind == kind.obs]
    replies = await obs.batch(*(("GetInputSettings", {"inputUuid": s.uuid}) for s in sources)) if sources else []
    # o OBS não informa o que está no padrão dele
    standard = "default" if kind.setting == "device_id" else ""
    return [(source, reply.data["inputSettings"].get(kind.setting) or standard)
            for source, reply in zip(sources, replies, strict=True) if reply.ok and not _is_file(source, reply.data)]


def _is_file(source: Source, data: dict[str, Any]) -> bool:
    """A fonte de mídia é a mesma para um vídeo do PC e para uma câmera IP."""
    return source.kind == KINDS[ADDRESS].obs and data["inputSettings"].get("is_local_file", True)


# -------------------------------------------------------------------- escolher
async def choose(services: Services, name: str, ref: str) -> Device:
    """O aparelho pedido, pelo nome, por um pedaço dele ou pelo id."""
    kind, devices = KINDS[name], await listed(services, name)
    if not devices:
        raise ObsError(f"O PC do OBS não enxerga nenhuma {kind.label} agora. Confira se está ligada e tente de novo.")
    try:
        return resolver.find(devices, ref, kind.label)
    except ObsError as exc:
        seen = ", ".join(f"'{device.name}'" for device in devices[:12])
        raise ObsError(f"{exc} O PC do OBS enxerga agora: {seen}. Com nomes iguais, use o id de listar_aparelhos.") from exc


def address(text: str) -> str:
    """O endereço de uma câmera IP, conferido. Nunca vai numa mensagem: costuma levar a senha dela."""
    text = text.strip()
    protocol, separator, rest = text.partition("://")
    if not separator or protocol.lower() not in PROTOCOLS or not rest or len(text.split()) > 1:
        raise ObsError("Mande o endereço completo da câmera, sem espaços. Ele costuma começar com rtsp://.")
    if has_hidden(text):
        raise ObsError("Esse endereço veio com a senha escondida: mande o endereço completo da câmera.")
    return text


def settings(name: str, value: str) -> dict[str, Any]:
    """A configuração de uma fonte nova para este aparelho."""
    chosen = {**KINDS[name].settings, KINDS[name].setting: value}
    if name == ADDRESS and value.lower().startswith("rtsp"):
        chosen["ffmpeg_options"] = "rtsp_flags=prefer_tcp"  # por UDP, que é o padrão, a imagem se desmancha na rede cheia
    return chosen


async def using(obs: ObsService, name: str, value: str) -> Source | None:
    """A fonte que já usa este aparelho: aberto duas vezes, ele falha (câmera), soa dobrado (som) ou pesa na rede (NDI)."""
    return next((source for source, device in await _in_use(obs, KINDS[name]) if device == value), None)


async def same_kind(obs: ObsService, source: Source, name: str) -> bool:
    """A fonte é mesmo deste tipo? Um vídeo do PC não é uma câmera IP."""
    return source.kind == KINDS[name].obs and any(found == source for found, _value in await _in_use(obs, KINDS[name]))


async def of(obs: ObsService, source: Source) -> Kind | None:
    """De que aparelho vem a imagem desta fonte. Nenhum, se for um vídeo do PC, uma arte ou um texto."""
    for name, kind in KINDS.items():
        if kind.image and kind.obs == source.kind and await same_kind(obs, source, name):
            return kind
    return None


async def maybe_doubled(obs: ObsService, name: str, value: str) -> str:
    """Nome da fonte que talvez já capte este som: uma no aparelho padrão do Windows e outra no mesmo, pelo nome."""
    if KINDS[name].setting != "device_id":
        return ""
    return next((source.name for source, device in await _in_use(obs, KINDS[name])
                 if device != value and "default" in (device, value)), "")
