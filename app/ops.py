"""Notícias, patrocinadores, exibições e configurações: o que o painel e o Claude têm em comum.

Permissão, confirmação e auditoria ficam com quem chama. Os comandos do OBS ficam em `app/control.py`.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select

from app import settings_store
from app.arts import service as arts
from app.arts.service import ArtError, base_url, get_art
from app.auth.passwords import WeakPassword
from app.auth.tokens import TokenError
from app.auth.users import UserError
from app.automation import scheduler
from app.automation.engine import PreconditionFailed
from app.backup import BackupError
from app.db.models import Art, AuditLog, DisplayLog, Item, NewsItem, Program, Sponsor
from app.db.session import db_session
from app.news.collector import ordered_candidates, shown_today
from app.news.images import ImageError
from app.obs.client import ObsError
from app.programs import items
from app.programs import service as programs
from app.programs.service import ProgramError
from app.screens import service as screens
from app.screens import song
from app.screens.service import ScreenError
from app.screens.song import SongError
from app.services import Services
from app.settings_store import (
    AutomationConfig,
    CameraRole,
    ObsRef,
    ProgramsConfig,
    RadioConfig,
    ScreensConfig,
    SongConfig,
    WeatherConfig,
)
from app.sponsors import service as sponsors
from app.sponsors.service import SponsorError
from app.timeutil import local_tz, now_local, now_utc, to_local
from app.validation import explain


C = TypeVar("C", bound=BaseModel)


class OpError(Exception):
    """Erro com texto pronto para mostrar ao usuário."""


# Erros que já trazem o texto certo: o painel e o MCP só repassam.
FRIENDLY_ERRORS = (OpError, ObsError, PreconditionFailed, SponsorError, ArtError, ImageError, BackupError, UserError,
                   WeakPassword, TokenError, ScreenError, ProgramError, SongError)


# ------------------------------------------------------------------ notícias
def news_list(limit: int = 30) -> list[dict[str, Any]]:
    cfg = settings_store.automation()
    today = now_local().date()
    since = now_utc() - timedelta(hours=cfg.noticia_janela_horas)
    candidates = {item.id for item in ordered_candidates()}
    with db_session() as session:
        items = list(session.scalars(select(NewsItem).order_by(NewsItem.published_at.desc()).limit(limit)))
    return [{
        "id": item.id,
        "titulo": item.title,
        "publicada_em": to_local(item.published_at).strftime("%d/%m %H:%M") if item.published_at else None,
        "link": item.link,
        "imagem": item.image_url or None,
        "exibida_hoje": shown_today(item, today),
        "exibicoes": item.show_count,
        "bloqueada": item.blocked,
        "dentro_da_janela": bool(item.published_at and item.published_at >= since),
        "elegivel": item.id in candidates,
    } for item in items]


def news_set_blocked(news_id: int, blocked: bool, username: str) -> str:
    with db_session() as session:
        item = session.get(NewsItem, news_id)
        if item is None:
            raise OpError(f"Notícia {news_id} não encontrada.")
        item.blocked = blocked
        item.blocked_by = username if blocked else ""
        title = item.title
    return f"Notícia {'bloqueada' if blocked else 'desbloqueada'}: {title}"


async def collect_news(services: Services) -> str:
    """Busca as notícias agora, sem esperar a próxima volta."""
    collector = services.collector
    before = collector.status.last_success_at
    new = await collector.collect_once()
    status = collector.status
    if status.last_success_at == before:
        raise OpError(f"A coleta falhou: {status.last_error}.")
    source = " pela fonte reserva" if status.last_source.endswith("(reserva)") else ""
    return f"Coleta feita{source}: {new} notícia(s) nova(s)." + (
        f" Problema em {status.last_error}." if status.last_error else "")


# --------------------------------------------------------------------- artes
def art_uses(art_id: int) -> list[str]:
    """Onde uma arte aparece: apagar uma dessas deixaria um buraco na tela."""
    uses = [f"a tela '{name}'" for name in screens.using_art(art_id)]
    uses += [f"o programa '{program.name}'" for program in programs.list_programs() if program.image_id == art_id]
    uses += [f"o item '{item.title}'" for item in items.list_items() if art_id in items.arts_in(item)]
    return uses + (["o logo da rádio"] if settings_store.radio().logo == art_id else [])


def unused_art(art_id: int) -> Art:
    """A arte, se nada precisa dela."""
    art = get_art(art_id)
    if uses := art_uses(art_id):
        raise OpError(f"A arte '{art.name}' está em uso: {', '.join(uses[:5])}{' e outros' if len(uses) > 5 else ''}. "
                      "Troque a imagem lá antes de apagar esta.")
    return art


def delete_art(art_id: int) -> str:
    return arts.delete_art(unused_art(art_id).id)


# ------------------------------------------------------------ patrocinadores
def delete_sponsor(sponsor_id: int) -> str:
    sponsor = sponsors.get_sponsor(sponsor_id)
    if sponsor is None:
        raise OpError("Patrocinador não encontrado.")
    sponsors.delete_sponsor(sponsor_id)
    return f"Patrocinador '{sponsor.name}' excluído. O histórico de exibições continua guardado."


def sponsor_status(sponsor: Sponsor) -> str:
    """Por que entra, ou não entra, em tela cheia: ok, inativo, fora da validade, só nos cards, sem arquivo ou com defeito."""
    if not sponsor.active:
        return "inativo"
    if not sponsors.is_valid_on(sponsor, now_local().date()):
        return "fora da validade"
    if not sponsor.on_full:
        return "só nos cards"
    if sponsor.material_type == "arquivo" and not sponsor.file_path:
        return "sem arquivo"
    return "com defeito" if sponsor.last_failure else "ok"


def sponsor_dict(sponsor: Sponsor) -> dict[str, Any]:
    aside = sponsor.aside_until if sponsor.aside_until and sponsor.aside_until > now_utc() else None
    return {
        "id": sponsor.id,
        "nome": sponsor.name,
        "ativo": sponsor.active,
        "situacao": sponsor_status(sponsor),
        "defeito": sponsor.last_failure or None,
        "fora_do_rodizio_ate": f"{to_local(aside):%H:%M}" if aside else None,
        "frase": sponsor.phrase,
        "telefone": sponsor.phone,
        "instagram": sponsor.instagram,
        "tipo_material": sponsor.material_type,
        "cena": sponsor.scene_name or None,
        "nivel": sponsor.level,
        "no_card": sponsor.on_card,
        "tela_cheia": sponsor.on_full,
        "programas": [p.name for p in programs.list_programs() if p.id in sponsor.program_ids] or "todos",
        "a_cada_min": sponsor.gap_min,
        "arquivo": Path(sponsor.file_path).name or None,
        "logo": bool(sponsor.logo_path),
        "duracao_s": sponsor.duration_s,
        "validade": {
            "inicio": sponsor.valid_from.isoformat() if sponsor.valid_from else None,
            "fim": sponsor.valid_until.isoformat() if sponsor.valid_until else None,
        },
        "exibicoes": sponsor.show_count,
        "ultima_exibicao": to_local(sponsor.last_shown_at).strftime("%d/%m %H:%M") if sponsor.last_shown_at else None,
    }


# ----------------------------------------------------------------- histórico
def display_history(start: date, end: date, *, sponsor_id: int | None = None, kind: str | None = None,
                    limit: int | None = None) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """As exibições do período, da mais nova para a mais velha (até `limit`), e quantas houve de cada resultado (todas)."""
    midnight, tz = datetime.min.time(), local_tz()
    end = min(end, date.max - timedelta(days=1))
    where = [DisplayLog.started_at >= datetime.combine(start, midnight, tz),
             DisplayLog.started_at < datetime.combine(end + timedelta(days=1), midnight, tz)]
    if sponsor_id is not None:
        where.append(DisplayLog.sponsor_id == sponsor_id)
    if kind:
        where.append(DisplayLog.kind == kind)
    with db_session() as session:
        rows = list(session.scalars(select(DisplayLog).where(*where).order_by(DisplayLog.started_at.desc()).limit(limit)))
        totals = {result: count for result, count in session.execute(
            select(DisplayLog.result, func.count()).where(*where).group_by(DisplayLog.result))}
    return [{
        "id": r.id,
        "inicio": to_local(r.started_at).strftime("%d/%m/%Y %H:%M:%S"),
        "fim": to_local(r.ended_at).strftime("%d/%m/%Y %H:%M:%S") if r.ended_at else None,
        "tipo": r.kind,
        "origem": r.trigger,
        "item": r.item_title,
        "patrocinador": r.sponsor_name or None,
        "programa": r.program_name or None,
        "resultado": r.result,
        "motivo": r.reason or None,
        "duracao_s": r.duration_s,
    } for r in rows], totals


def audit_history(limit: int, *, offset: int = 0, user: str = "", action: str = "", source: str = "", result: str = "",
                  skip: Collection[str] = ()) -> list[AuditLog]:
    """O que foi feito no sistema, do mais novo para o mais antigo. `skip`: ações que não interessam agora."""
    query = select(AuditLog).order_by(AuditLog.id.desc())
    for column, wanted in ((AuditLog.source, source), (AuditLog.result, result), (AuditLog.username, user.lower())):
        if wanted:
            query = query.where(column == wanted)
    if action:
        query = query.where(AuditLog.action.contains(action, autoescape=True))
    if skip:
        query = query.where(AuditLog.action.not_in(skip))
    with db_session() as session:
        return list(session.scalars(query.offset(offset).limit(limit)))


# ------------------------------------------------------------- configurações
def configure_automation(changes: dict[str, Any]) -> AutomationConfig:
    """Muda só os campos dados e guarda. Nada é guardado se um deles for inválido."""
    if unknown := set(changes) - set(AutomationConfig.model_fields):
        raise OpError(f"Campos que não existem: {', '.join(sorted(unknown))}.")
    current = settings_store.automation().model_dump()
    for key, value in changes.items():
        both = isinstance(value, dict) and isinstance(current[key], dict)
        current[key] = current[key] | value if both else value
    try:
        cfg = AutomationConfig.model_validate(current)
    except ValidationError as exc:
        raise OpError(f"Nada foi salvo. {explain(exc)}.") from exc
    if problem := scheduler.conflict(cfg):
        raise OpError(f"Nada foi salvo: {problem}.")
    settings_store.save(settings_store.KEY_AUTOMATION, cfg, changed=changes)
    return cfg


def save_cameras(cameras: list[CameraRole], default: ObsRef) -> str:
    """Quais cenas são as câmeras da rádio, e qual delas entra na emergência ou quando nenhuma outra serve."""
    roles = settings_store.roles()
    roles.cameras, roles.camera_padrao = cameras, default
    settings_store.save(settings_store.KEY_ROLES, roles, changed=("cameras", "camera_padrao"))
    settings_store.set_raw(settings_store.KEY_SOUND_CHECK, None)  # as câmeras são outras: o som precisa de nova medição
    return f"Câmeras salvas: {', '.join(camera.nome for camera in cameras)}."


def _configure(key: str, current: C, changes: dict[str, Any]) -> C:
    """Muda só os campos dados. Se um deles for inválido, nada é guardado."""
    try:
        cfg = type(current).model_validate(current.model_dump() | changes)
    except ValidationError as exc:
        raise OpError(f"Nada foi salvo. {explain(exc)}.") from exc
    settings_store.save(key, cfg, changed=changes)
    return cfg


async def configure_gc(services: Services, changes: dict[str, Any]) -> str:
    _configure(settings_store.KEY_GC, settings_store.gc(), changes)
    if await services.gc.publish():
        return "GC atualizado."
    return f"Guardado, mas ainda não chegou na tela: {services.gc.error or services.obs.state.error}"


def configure_programs(changes: dict[str, Any]) -> ProgramsConfig:
    return _configure(settings_store.KEY_PROGRAMS, settings_store.programs(), changes)


def configure_screens(changes: dict[str, Any]) -> ScreensConfig:
    return _configure(settings_store.KEY_SCREENS, settings_store.screens(), changes)


def configure_radio(changes: dict[str, Any]) -> RadioConfig:
    if changes.get("logo") == 0:
        changes["logo"] = None
    elif changes.get("logo"):
        get_art(changes["logo"])
    return _configure(settings_store.KEY_RADIO, settings_store.radio(), changes)


async def configure_weather(services: Services, changes: dict[str, Any]) -> WeatherConfig:
    cfg = _configure(settings_store.KEY_WEATHER, settings_store.weather(), changes)
    await services.weather.look()
    return cfg


async def configure_song(services: Services, changes: dict[str, Any], *, new_link: bool = False,
                         superadmin: bool = False) -> tuple[SongConfig, str]:
    """Diz de onde vem o nome da música. Devolve também o link novo por onde outro programa avisa, se for o caso."""
    if not superadmin and (changes.get("arquivo") or changes.get("rede_local")):
        raise OpError("Ler um arquivo do PC ou outro computador da rede: só o superadmin pode escolher.")
    now = settings_store.song()
    if not superadmin and now.rede_local and changes.get("endereco"):
        changes = changes | {"rede_local": False}
    source = changes.get("origem", now.origem)
    if source in ("arquivo", "endereco") and not changes.get(source, getattr(now, source)):
        raise OpError(f"Falta dizer o {'arquivo de texto' if source == 'arquivo' else 'endereço'} onde está o nome da música.")
    link = ""
    if new_link or (source == "envio" and not now.codigo):
        raw, kept = song.new_code()
        changes, link = changes | {"origem": "envio", "codigo": kept}, f"{base_url()}/musica/{raw}"
    cfg = _configure(settings_store.KEY_SONG, now, changes)
    if cfg.origem != now.origem:
        services.song.tell(None)  # a que estava na tela veio de outro lugar
    await services.song.look()
    return cfg, link


# ------------------------------------------------------------- programas e itens
def program_dict(program: Program) -> dict[str, Any]:
    return {
        "id": program.id, "nome": program.name, "ativo": program.active,
        "apresentador": program.presenter or None, "descricao": program.description or None,
        "horarios": programs.slots_text(program) or None, "cena": program.scene_name or None,
        "padrao": program.is_default, "na_programacao": program.in_schedule,
        "noticias": program.news, "patrocinadores": program.sponsors,
        "edicao": program.edition, "imagem": program.image_id, "itens": programs.item_count(program.id),
    }


def program_now(services: Services) -> dict[str, Any]:
    """O programa que vale agora, por que e o que vem depois."""
    showing, following = programs.current(), programs.next_start(now_local())
    return {
        "nome": showing.program.name if showing.program else None, "por": showing.origin,
        "termina": f"{showing.end:%d/%m %H:%M}" if showing.end else None,
        "tela_esperando": services.director.waiting or None,
        "proximo": f"{following[1].name}, {following[0]:%d/%m %H:%M}" if following else None,
    }


async def start_program(services: Services, program: Program, *, until: datetime | None = None, switch: bool = True) -> str:
    showing = programs.begin(program, until=until)
    happened = await services.director.start(program, switch=switch)
    end = f"até {showing.end:%H:%M}" if showing.end else "até alguém encerrar"
    return f"Programa '{program.name}' valendo {end}. {happened}".strip()


async def finish_program(services: Services, *, switch: bool = True) -> str:
    ended = programs.current().program
    if ended is None:
        raise ProgramError("Nenhum programa está valendo agora.")
    following = programs.finish().program
    happened = await services.director.start(following, switch=switch)
    now = f"Agora vale '{following.name}'." if following else ""
    return " ".join(filter(None, [f"'{ended.name}' encerrado.", now, happened]))


def items_list(shown: list[Item]) -> list[dict[str, Any]]:
    """Os itens para ler, com a situação de cada um hoje. As datas podem vir do grupo dele: por isso olha a lista inteira."""
    names = {program.id: program.name for program in programs.list_programs()}
    now, later = items.place(items.list_items(), now_local().date())
    situation = {placed.item.id: "vale hoje" for placed in now} | {placed.item.id: "ainda vem" for placed in later}
    return [{
        "id": item.id, "programa": names.get(item.program_id, "todos"), "lista": item.list_name, "titulo": item.title,
        "subtitulo": item.subtitle or None, "texto": item.text or None, "preco": item.price or None,
        "grupo": item.group or None, "contato": item.contact or None, "imagem": item.image_id, "campos": item.extra or None,
        "inicio": item.starts_on.isoformat() if item.starts_on else None,
        "fim": item.ends_on.isoformat() if item.ends_on else None, "destaque": item.highlight, "ordem": item.position,
        "situacao": situation.get(item.id, "já passou") if item.active else "desativado",
    } for item in shown]
