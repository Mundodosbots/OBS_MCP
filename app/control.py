"""Comandos do OBS usados pelo painel e pelo Claude.

Cada função devolve a frase que a pessoa vai ler. O que não der para fazer vira ObsError, também com texto pronto.
Permissão, confirmação e auditoria ficam com quem chama.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from app import settings_store
from app.arts import service as arts
from app.automation import content
from app.db.models import AuditLog, Sponsor
from app.db.session import db_session
from app.net import DownloadError
from app.news.images import ImageError, download
from app.obs import layouts, photo, policy, resolver, scenes, sound
from app.obs.client import ObsError
from app.obs.items import delete_source, enable_item, read_items, scenes_inside, shown_sources
from app.obs.state import ObsState, Scene, Source
from app.obs.switcher import DRY_CUT
from app.programs import service as programs
from app.redact import has_hidden, mask_data
from app.settings_store import SoundMeasure, TransitionConfig
from app.sponsors.service import IMAGE_EXT
from app.timeutil import fmt_local, now_local

if TYPE_CHECKING:
    from app.services import Services

OUTPUT_WAIT_S = 15.0  # quanto o OBS pode levar para começar ou parar de transmitir ou gravar

KIND_LABELS = {
    "dshow_input": "Câmera ou placa de captura", "ffmpeg_source": "Vídeo ou áudio", "vlc_source": "Lista de vídeos",
    "image_source": "Imagem", "slideshow": "Apresentação de imagens", "browser_source": "Página",
    "text_gdiplus": "Texto", "text_ft2_source": "Texto", "color_source": "Cor",
    "wasapi_input_capture": "Entrada de som", "wasapi_output_capture": "Saída de som",
    "wasapi_process_output_capture": "Som de um programa", "monitor_capture": "Tela do PC",
    "window_capture": "Janela", "game_capture": "Jogo", "ndi_source": "NDI",
}
TEXT_KINDS = {"text_gdiplus", "text_ft2_source"}
MEDIA_KINDS = {"ffmpeg_source", "vlc_source"}
MEDIA_ACTIONS = {"tocar": "PLAY", "pausar": "PAUSE", "reiniciar": "RESTART", "parar": "STOP"}


def kind_label(source: Source) -> str:
    return KIND_LABELS.get(source.kind, source.kind)


def clock(seconds: int) -> str:
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


# ------------------------------------------------------------------ leitura
def general_state(services: Services) -> dict[str, Any]:
    state, roles, conn = services.obs.state, settings_store.roles(), services.obs.connection
    health, stats, backup = services.stream.health(), state.stats, services.backup.status()

    def scene(found: Scene | None) -> dict[str, Any] | None:
        return {"cena": found.name, "papel": resolver.role_of(state, roles, found)} if found else None

    return {
        "obs": {
            "conectado": state.connected, "erro": state.error or None, "versao": services.obs.version or None,
            "endereco": f"{conn.host}:{conn.port}", "colecao_de_cenas": state.collection or None,
            "modo_estudio": state.studio_mode,
        },
        "program": scene(state.program),
        "preview": scene(state.preview),
        "transmissao": {
            "no_ar": state.stream.active if state.connected else None, "nivel": health.level, "situacao": health.text,
            "tempo": clock(state.stream.seconds) if state.stream.active else None,
        },
        "gravacao": {
            "gravando": state.record.active if state.connected else None, "pausada": state.record.paused,
            "tempo": clock(state.record.seconds) if state.record.active else None,
        },
        "computador": {
            "quadros_por_segundo": round(stats.fps, 1), "cpu_do_obs": round(stats.cpu, 1),
            "disco_livre_gb": round(stats.free_disk_mb / 1024, 1),
        } if state.connected else None,
        "gc": {**settings_store.gc().model_dump(), "erro": services.gc.error or None},
        "modo_automatico": services.engine.status(),
        "copia_seguranca": {key: backup[key] for key in ("situacao", "ultima")},
        "hora_local": now_local().strftime("%d/%m/%Y %H:%M:%S"),
    }


async def list_scenes(services: Services) -> list[dict[str, Any]]:
    """Cenas na ordem do OBS, com o que há dentro de cada uma (de cima para baixo)."""
    state, roles = await services.obs.fresh(), settings_store.roles()
    return [{
        "nome": scene.name, "papel": resolver.role_of(state, roles, scene), "no_ar": scene == state.program,
        "no_preview": scene == state.preview,
        "fontes": [{"nome": item.name, "visivel": item.enabled, "so_o_som": item.off_screen}
                   for item in reversed(await read_items(services.obs, scene.uuid))],
    } for scene in state.scenes]


async def list_sources(services: Services) -> list[dict[str, Any]]:
    """Todas as fontes, com volume e mudo das que têm som e o texto das de texto."""
    state = await services.obs.fresh()
    listed = {s.uuid: {"nome": s.name, "tipo": kind_label(s), "som_global": s.name in state.global_audio}
              for s in state.sources}
    audio = [s for s in state.sources if s.has_audio]
    texts = [s for s in state.sources if s.kind in TEXT_KINDS]
    requests = [("GetInputVolume", s) for s in audio] + [("GetInputMute", s) for s in audio] + \
               [("GetInputSettings", s) for s in texts]
    if requests:
        replies = await services.obs.batch(*((name, {"inputUuid": s.uuid}) for name, s in requests))
        for (name, source), reply in zip(requests, replies, strict=True):
            if not reply.ok:  # apagada neste instante
                continue
            if name == "GetInputVolume":
                listed[source.uuid]["volume_db"] = round(reply.data["inputVolumeDb"], 1)
            elif name == "GetInputMute":
                listed[source.uuid]["mudo"] = reply.data["inputMuted"]
            else:
                listed[source.uuid]["texto"] = reply.data["inputSettings"].get("text", "")
    return list(listed.values())


async def capture_image(services: Services, target: str | None = None, *, width: int = 1280,
                        settled: bool = False) -> tuple[bytes, str]:
    """Imagem (JPEG) da cena no ar, ou da cena ou fonte pedida, e a legenda dela. `settled`: já com o que acabou de mudar."""
    state = await services.obs.fresh()
    shown = resolver.find([*state.scenes, *state.sources], target, "cena ou fonte") if target else state.program
    if shown is None:
        raise ObsError("O OBS está sem cena no ar.")
    if isinstance(shown, Scene) and (settled or shown != state.program):
        data, notice = await photo.of_scene(services, shown, width=width)
    else:
        still = photo.shot if isinstance(shown, Scene) else photo.of_source
        data, notice = await still(services, shown, width=width), ""
    what = "Cena no ar" if shown == state.program else "Cena" if isinstance(shown, Scene) else "Fonte"
    return data, f"{what}: {shown.name}, às {now_local():%H:%M:%S}.{f' {notice}' if notice else ''}"


# --------------------------------------------------------------- cena no ar
async def cut_to(services: Services, ref: str, *, transition: str = "cut", duration_ms: int | None = None) -> str:
    """`transition`: cut, fade ou atual (a que está escolhida no OBS)."""
    scene = resolver.find_scene(await services.obs.fresh(), ref)
    chosen = None if transition == "atual" else TransitionConfig(tipo=transition, duracao_ms=duration_ms or 500)
    await services.switcher.cut(scene, chosen)
    return f"No ar: {scene.name}."


async def choose_transition(services: Services, name: str = "", duration_ms: int | None = None) -> dict[str, Any]:
    """Escolhe a transição do OBS, a que vale para quem troca de cena por ele. Sem nada, só mostra as que existem."""
    obs = services.obs
    await services.switcher.idle()  # uma troca em andamento põe a dela e devolve a do operador no fim
    if name or duration_ms:
        found = (await obs.call("GetSceneTransitionList"))["transitions"]
        options = [Source(t["transitionUuid"], t["transitionName"], t["transitionKind"]) for t in found]
        if name:
            await services.switcher.select(resolver.find(options, name, "transição").name)
        if duration_ms:
            if (await obs.call("GetCurrentSceneTransition"))["transitionFixed"]:
                raise ObsError("Essa transição tem duração própria, que não muda por aqui.")
            await obs.call("SetCurrentSceneTransitionDuration", transitionDuration=duration_ms)
    now = await obs.call("GetCurrentSceneTransition")
    return {"transicao": now["transitionName"], "duracao_ms": now["transitionDuration"],
            "opcoes": [t["transitionName"] for t in (await obs.call("GetSceneTransitionList"))["transitions"]]}


async def set_preview(services: Services, ref: str) -> str:
    state = await services.obs.fresh()
    scene = resolver.find_scene(state, ref)
    if not state.studio_mode:
        raise ObsError("O modo estúdio do OBS está desligado, então não existe preview.")
    await services.obs.call("SetCurrentPreviewScene", sceneUuid=scene.uuid)
    return f"No preview: {scene.name}."


async def show_now(services: Services, scene: Scene) -> None:
    """No modo estúdio, o que muda dentro da cena no ar só aparece no próximo corte: corta para ela mesma."""
    state = services.obs.state
    if state.studio_mode and state.program == scene:
        await services.switcher.cut(scene, DRY_CUT, give_back_preview=True)


# ----------------------------------------------------------- cenas do sistema
async def prepare_scenes(services: Services) -> str:
    async with services.building:
        done = await scenes.prepare(services.obs)
        await services.obs.refresh()
    await services.gc.publish()
    return f"Pronto: {'; '.join(done)}." if done else "As cenas do sistema já estavam prontas. Nada foi mudado."


async def put_gc(services: Services, ref: str = "") -> str:
    """Põe o GC por cima da cena pedida ou, sem pedir, de todas as câmeras."""
    state = await services.obs.fresh()
    chosen = [resolver.find_scene(state, ref)] if ref else resolver.cameras(state, settings_store.roles())
    if not chosen:
        raise ObsError("Nenhuma câmera escolhida: marque em Automação quais cenas são câmeras.")
    added = await put_gc_on(services, chosen)
    return f"GC colocado em: {', '.join(added)}." if added else "O GC já estava em todas. Nada foi mudado."


async def raise_gc(services: Services, scene: Scene) -> bool:
    """Traz o GC para cima do que o esconde na cena. Diz se precisou."""
    async with services.building:
        if not await scenes.raise_gc(services.obs, scene):
            return False
        await show_now(services, scene)
        return True


async def put_gc_on(services: Services, chosen: list[Scene]) -> list[str]:
    """Põe o GC nestas cenas e devolve o nome das que ainda não o tinham."""
    added = []
    async with services.building:
        for scene in chosen:
            if await scenes.put_gc(services.obs, scene):
                added.append(scene.name)
                await show_now(services, scene)
    return added


def radio_camera(state: ObsState, target: Scene | None = None) -> Scene | None:
    """Cena que serve de referência do som da rádio: a câmera (ou a tela de programa) no ar, a câmera padrão ou, sem câmeras, a
    que estiver no ar. `target` é a cena que vai receber o som: não serve de referência para ela mesma."""
    roles = settings_store.roles()
    on_air = state.program if state.program in programs.base_scenes(state) else None
    options = (on_air, resolver.default_camera(state, roles), state.program)
    return next((scene for scene in options if scene is not None and scene != target), None)


async def carry_sound(services: Services, ref: str) -> str:
    """Põe na cena o som da rádio que falta nela, sem mudar a imagem."""
    state = await services.obs.fresh()
    scene = resolver.find_scene(state, ref)
    camera = radio_camera(state, target=scene)
    if camera is None:
        raise ObsError(f"'{scene.name}' é a única cena com o som da rádio: não há de onde copiar.")
    absent = await sound.missing(services.obs, camera.uuid, scene.uuid)
    measured = settings_store.sound()
    if known := measured.faltam.pop(scene.name, None):  # o que a medição viu faltar, com outra cena no ar
        present = [*await sound.audible(services.obs, scene.uuid), *(source.uuid for source in absent)]
        absent += [source for source in state.sources if source.name in known and source.uuid not in present]
    await sound.place(services.obs, scene.uuid, absent)
    if known:
        settings_store.save(settings_store.KEY_SOUND_CHECK, measured)
    if not absent:
        return f"A cena '{scene.name}' já tinha o mesmo som de '{camera.name}'."
    await show_now(services, scene)
    return f"Som da rádio colocado na cena '{scene.name}': {', '.join(source.name for source in absent)}."


async def use_layout(services: Services, name: str, fields: dict[str, str], *, scene_name: str, camera: str = "") -> str:
    """Monta (ou atualiza) uma cena com um layout pronto. Não põe no ar. Ela leva o som da rádio e o da câmera da janelinha;
    se já estiver no ar, nada do que está soando nela para."""
    obs, layout, state, wanted = services.obs, layouts.get(name), await services.obs.fresh(), scene_name.strip()
    if not wanted:
        raise ObsError("Diga o nome da cena.")
    scene = state.scene_by_name(wanted)
    if scene and (resolver.role_of(state, settings_store.roles(), scene) or not await scenes.is_layout(obs, scene)):
        raise ObsError(f"A cena '{scene.name}' já existe e não foi feita com um layout: escolha outro nome.")
    # o que puder estar errado no pedido aparece antes de mexer no OBS
    chosen = resolver.find_scene(state, camera) if camera else None
    if chosen and chosen == scene:
        raise ObsError("A câmera da janelinha e a cena do layout não podem ser a mesma.")
    media_dir = services.settings.media_dir
    url = layout.url({k: await image_file(media_dir, v) if k in layouts.IMAGE_FIELDS else v for k, v in fields.items()})
    if scene is None:
        scene = Scene((await obs.call("CreateScene", sceneName=wanted))["sceneUuid"], wanted)
    radio = radio_camera(state, target=scene)
    heard = [cut for cut in (radio, chosen) if cut]
    if scene.uuid in await scenes_inside(obs, state.program):
        heard.append(scene)
    needed = {uuid: source for cut in heard for uuid, source in (await sound.audible(obs, cut.uuid)).items()}
    await scenes.ensure_parts(obs, scene, (scenes.GROUND, scenes.ART))
    await scenes.set_art(obs, scene, url)
    box, shown = layout.window_box(state.canvas), chosen or radio
    window = await scenes.window_changes(obs, scene, shown, box) if box and shown else {}
    await sound.carry(obs, needed, scene.uuid, window)
    await show_now(services, scene)
    return f"A cena '{scene.name}' está pronta com o layout {layout.name}."


# ------------------------------------------------------------------- fontes
async def show_source(services: Services, scene_ref: str, source_ref: str, visible: bool) -> str:
    scene = resolver.find_scene(await services.obs.fresh(), scene_ref)
    items = await read_items(services.obs, scene.uuid)
    chosen = resolver.find(list({item.uuid: item for item in items}.values()), source_ref, f"fonte na cena '{scene.name}'")
    for item in items:
        if item.uuid == chosen.uuid:
            await enable_item(services.obs, scene.uuid, item.id, visible)
    await show_now(services, scene)
    return f"'{chosen.name}' {'aparece' if visible else 'ficou escondida'} na cena '{scene.name}'."


async def _source(services: Services, ref: str, kinds: set[str], what: str) -> Source:
    source = resolver.find_source(await services.obs.fresh(), ref)
    if source.kind not in kinds:
        raise ObsError(f"'{source.name}' não é {what}: é do tipo {kind_label(source)}.")
    return source


async def set_text(services: Services, ref: str, text: str) -> str:
    source = await _source(services, ref, TEXT_KINDS, "um texto")
    await services.obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings={"text": text}, overlay=True)
    return f"Texto de '{source.name}' trocado."


async def set_image(services: Services, ref: str, value: str) -> str:
    source = await _source(services, ref, {"image_source"}, "uma imagem")
    path = await image_file(services.settings.media_dir, value)
    await services.obs.call("SetInputSettings", inputUuid=source.uuid, inputSettings={"file": path}, overlay=True)
    return f"Imagem de '{source.name}' {'trocada' if path else 'retirada'}."


async def image_file(media_dir: Path, value: str) -> str:
    """Caminho de uma imagem dada como arte:ID, link público ou arquivo deste PC. Vazio continua vazio."""
    value, folder = value.strip(), media_dir / "imagens"
    if not value:
        return ""
    stamp = now_local().strftime("%Y%m%d_%H%M%S_%f")
    if value.lower().startswith("arte:"):
        return str(await asyncio.to_thread(_copy_art, value[5:].strip(), folder, stamp))
    if value.lower().startswith(("http://", "https://")):
        try:
            return str(await download(value, folder / f"{stamp}.png", "PNG"))
        except (DownloadError, ImageError) as exc:
            raise ObsError(f"A imagem desse link não serviu. {exc}") from exc
    path = Path(value)
    if path.drive.startswith("\\\\"):  # só de olhar, o Windows entregaria a credencial deste PC ao outro computador
        raise ObsError("A imagem precisa estar neste PC, e não em outro computador da rede.")
    if path.suffix.lower() not in IMAGE_EXT or not path.is_file():
        raise ObsError(f"Não achei essa imagem neste PC: {value}")
    return str(path)


def _copy_art(art_id: str, folder: Path, stamp: str) -> Path:
    """Cópia própria: excluir a arte da biblioteca não apaga a imagem que está em uso no OBS."""
    if not (art_id.isdecimal() and len(art_id) < 10):
        raise ObsError("Use arte: e o número, por exemplo arte:12.")
    try:
        art = arts.get_art(int(art_id))
        if art.kind != "imagem":
            raise ObsError("Essa arte é um vídeo, e aqui só entra imagem.")
        source = arts.art_file(art)
    except arts.ArtError as exc:
        raise ObsError(str(exc)) from exc
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copyfile(source, folder / f"{stamp}{source.suffix}"))


async def control_media(services: Services, ref: str, action: str) -> str:
    source = await _source(services, ref, MEDIA_KINDS, "um vídeo ou áudio")
    if action not in MEDIA_ACTIONS:
        raise ObsError(f"Ação inválida. Use: {', '.join(MEDIA_ACTIONS)}.")
    await services.obs.call("TriggerMediaInputAction", inputUuid=source.uuid,
                            mediaAction=f"OBS_WEBSOCKET_MEDIA_INPUT_ACTION_{MEDIA_ACTIONS[action]}")
    return f"'{source.name}': {action}."


# ---------------------------------------------------------------------- som
async def adjust_audio(services: Services, ref: str, *, volume_db: float | None = None, on: bool | None = None) -> str:
    source = resolver.find_source(await services.obs.fresh(), ref)
    if not source.has_audio:
        raise ObsError(f"'{source.name}' não tem som.")
    done = []
    if volume_db is not None:
        if not -100 <= volume_db <= 0:
            raise ObsError("O volume vai de -100 (nada) a 0 dB (cheio).")
        await services.obs.call("SetInputVolume", inputUuid=source.uuid, inputVolumeDb=volume_db)
        done.append(f"volume {volume_db:g} dB")
    if on is not None:
        await services.obs.call("SetInputMute", inputUuid=source.uuid, inputMuted=not on)
        done.append("som ligado" if on else "som desligado")
    if not done:
        raise ObsError("Diga o volume, ou se o som deve ficar ligado ou desligado.")
    return f"'{source.name}': {', '.join(done)}."


async def measure_sound(services: Services, seconds: float = 1.5) -> SoundMeasure:
    """Mede o som que está no ar e vê em que câmeras e telas de programa ele falta: ao cortar para elas, esse som pararia. O
    resultado fica guardado, e o painel mostra em "Primeiros passos"."""
    check = await sound.measure(services.obs, seconds)
    state = await services.obs.fresh()
    reference, silent = radio_camera(state), {}  # havendo câmera, há referência
    for camera in programs.base_scenes(state):
        if camera != reference and (absent := await sound.missing(services.obs, reference.uuid, camera.uuid)):
            silent[camera.name] = [source.name for source in absent]
    result = SoundMeasure(ok=check.ok, texto=check.text, faltam=silent)
    settings_store.save(settings_store.KEY_SOUND_CHECK, result)
    return result


def sound_text(measured: SoundMeasure) -> str:
    silent = "; ".join(f"{camera} (sem {', '.join(names)})" for camera, names in measured.faltam.items())
    return measured.texto + (
        f" Falta som em: {silent}. Se alguma dessas fontes não devia ter som, silencie no OBS." if silent else "")


async def sponsor_scene_problem(services: Services, sponsor: Sponsor) -> str:
    """O que impede a cena escolhida para o patrocinador de ir ao ar agora ('' = nada)."""
    try:
        if (camera := radio_camera(await services.obs.fresh())) is None:
            return "O OBS está sem cena no ar."
        await content.ready_scene(services.obs, camera, sponsor)
    except (content.MaterialError, ObsError) as exc:
        return str(exc)
    return ""


# ------------------------------------------------------ transmissão e gravação
async def _wait(services: Services, check: Callable[[ObsState], bool]) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + OUTPUT_WAIT_S
    while not check(await services.obs.fresh()):
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.2)
    return True


async def streaming(services: Services, *, start: bool) -> str:
    if (await services.obs.fresh()).stream.active == start:
        raise ObsError("A transmissão já está no ar." if start else "A transmissão já está parada.")
    await services.obs.call("StartStream" if start else "StopStream")
    if await _wait(services, lambda state: state.stream.active == start):
        return "A transmissão está no ar." if start else "A transmissão parou."
    if start:
        raise ObsError(f"O OBS não entrou no ar em {OUTPUT_WAIT_S:.0f} s. Confira a internet e, no OBS, "
                       "Configurações > Transmissão.")
    raise ObsError(f"O OBS ainda não parou a transmissão depois de {OUTPUT_WAIT_S:.0f} s. Confira no OBS.")


async def recording(services: Services, *, start: bool) -> str:
    if (await services.obs.fresh()).record.active == start:
        raise ObsError("Já está gravando." if start else "A gravação já está parada.")
    reply = await services.obs.call("StartRecord" if start else "StopRecord")
    if not await _wait(services, lambda state: state.record.active == start):
        raise ObsError("O OBS não começou a gravar. Confira no OBS: Configurações > Saída > Gravação." if start else
                       "O OBS ainda não parou a gravação. Confira no OBS.")
    return "Gravando." if start else f"Gravação parada. Arquivo: {Path(reply['outputPath']).name}."


def stream_report(services: Services) -> dict[str, Any]:
    """Saúde da transmissão e o que aconteceu com ela por último."""
    state, health = services.obs.state, services.stream.health()
    stream, stats = state.stream, state.stats
    with db_session() as session:
        events = list(session.scalars(select(AuditLog).where(AuditLog.source == "obs").order_by(AuditLog.id.desc()).limit(10)))
    return {
        "nivel": health.level,
        "situacao": health.text,
        "tempo_no_ar": clock(stream.seconds) if stream.active else None,
        "quadros_perdidos_ultimo_minuto_pct": round(health.lost_percent, 2),
        "quadros_perdidos_total_pct": round(stream.lost_percent, 2),
        "congestionamento_pct": round(100 * stream.congestion, 1),
        "quadros_por_segundo": round(stats.fps, 1),
        "cpu_do_obs_pct": round(stats.cpu, 1),
        "ultimas_ocorrencias": [f"{fmt_local(event.created_at, '%d/%m %H:%M:%S')}: {event.detail}" for event in events],
    }


# ------------------------------------------------------------------ remoção
async def removable_scene(services: Services, ref: str) -> Scene:
    """A cena, se puder ser apagada sem afetar o ar nem a automação."""
    state = await services.obs.fresh()
    scene = resolver.find_scene(state, ref)
    if resolver.role_of(state, settings_store.roles(), scene):
        raise ObsError(f"A cena '{scene.name}' é usada pelo sistema e não pode ser apagada por aqui.")
    if used := programs.with_scene(scene.uuid, scene.name):
        raise ObsError(f"A cena '{scene.name}' é a tela do programa '{used[0].name}': troque a cena dele antes de apagar.")
    if scene.uuid in await scenes_inside(services.obs, state.program):
        raise ObsError(f"A cena '{scene.name}' está no ar: troque de cena antes de apagar.")
    return scene


async def remove_scene(services: Services, ref: str) -> str:
    scene = await removable_scene(services, ref)
    await services.obs.call("RemoveScene", sceneUuid=scene.uuid)
    return f"Cena '{scene.name}' apagada do OBS."


async def removable_source(services: Services, ref: str) -> Source:
    """A fonte, se puder ser apagada sem afetar o ar nem a automação."""
    state = await services.obs.fresh()
    source = resolver.find_source(state, ref)
    if source.name in state.global_audio:
        raise ObsError(f"'{source.name}' é o som global do OBS: só dá para tirar em Configurações > Áudio.")
    if state.program and any(s.source == source for s in await shown_sources(services.obs, state.program.uuid)):
        raise ObsError(f"'{source.name}' está no ar: esconda ou troque de cena antes de apagar.")
    roles = settings_store.roles()
    for role, parts in scenes.RECIPES.items():
        if scene := resolver.system_scene(state, roles, role):
            items = await read_items(services.obs, scene.uuid)
            if any((item := scenes.part_of(items, part)) and item.uuid == source.uuid for part in parts):
                raise ObsError(f"'{source.name}' faz parte da cena '{scene.name}', que é do sistema.")
    return source


async def remove_source(services: Services, ref: str) -> str:
    source = await removable_source(services, ref)
    await delete_source(services.obs, source)
    return f"Fonte '{source.name}' apagada de todas as cenas do OBS."


# ----------------------------------------------------------- pedido avançado
async def with_names(services: Services, data: dict[str, Any]) -> dict[str, Any]:
    """Os campos de um pedido com o nome ao lado de cada identificador do OBS, para quem vai responder sim ou não."""
    state = services.obs.state
    names = {thing.uuid: thing.name for thing in (*state.scenes, *state.sources)}
    shown = {key: f"{names[value]} ({value})" if isinstance(value, str) and value in names else value
             for key, value in data.items()}
    if "sceneItemId" in data:
        scene = {key: data[key] for key in ("sceneName", "sceneUuid") if key in data}
        try:
            item = await services.obs.call("GetSceneItemSource", **scene, sceneItemId=data["sceneItemId"])
            shown["sceneItemId"] = f"{item['sourceName']} ({data['sceneItemId']})"
        except ObsError:
            pass  # não existe: quem responde é o OBS, na hora de executar
    return shown


async def raw_request(services: Services, name: str, data: dict[str, Any]) -> dict[str, Any]:
    """Qualquer pedido do obs-websocket, menos os que mostram a chave da transmissão ou gravam arquivo no PC."""
    policy.check_allowed(name)
    if has_hidden(data):
        raise ObsError("Há um '(oculto)' nos dados. Mande só os campos que mudam: o que está oculto fica como está.")
    return mask_data((await services.obs.batch((name, data)))[0].get())
