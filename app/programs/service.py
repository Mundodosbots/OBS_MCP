"""Programas da rádio: cadastro, grade de horários e qual deles vale agora.

O programa atual sai, nesta ordem, de: um começado à mão, a grade e o programa padrão. O começado à mão vale até a hora
pedida ou, sem hora, até o próximo programa da grade começar: ninguém precisa lembrar de encerrar.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select, update

from app import settings_store
from app.db.models import Item, Program, Sponsor
from app.db.session import db_session
from app.obs import resolver
from app.obs.resolver import fold
from app.obs.state import ObsState, Scene
from app.settings_store import KEY_ON_AIR
from app.timeutil import local_tz, now_local, to_local

DAYS = ("segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo")
DAY_GROUPS = {"todos": range(7), "segunda_a_sexta": range(5), "fim_de_semana": (5, 6)}
DAY_LABELS = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")
AHEAD_DAYS = 8
_HOUR = re.compile(r"([01]?\d|2[0-3])[:h]([0-5]\d)?")


class ProgramError(ValueError):
    """Mensagem amigável (pt-BR)."""


@dataclass(frozen=True)
class Showing:
    """O programa que vale agora, desde quando, até quando (None: sem hora para acabar) e por quê."""

    program: Program | None = None
    start: datetime | None = None
    end: datetime | None = None
    origin: str = "nenhum"  # manual | grade | padrao | nenhum

    def progress(self, now: datetime) -> int | None:
        """Quanto do programa já passou, de 0 a 100."""
        if self.start is None or self.end is None or self.end <= self.start:
            return None
        return round(100 * min(max((now - self.start) / (self.end - self.start), 0), 1))


# ---------------------------------------------------------------------- horários
def hour(text: str) -> str:
    """`9h`, `9:00` e `09h30` viram HH:MM. Meia-noite no fim do dia pode vir como 24:00."""
    text = text.strip().lower()
    match = _HOUR.fullmatch("00:00" if text in ("24:00", "24h", "24h00") else text)
    if match is None:
        raise ProgramError(f"Hora inválida: '{text}'. Use HH:MM, por exemplo 09:00.")
    return f"{int(match[1]):02d}:{match[2] or '00'}"


def slot(days: Iterable[str], start: str, end: str) -> dict[str, Any]:
    chosen: set[int] = set()
    for day in days:
        chosen.update(DAY_GROUPS[day] if day in DAY_GROUPS else [DAYS.index(day)])
    if not chosen:
        raise ProgramError("Diga em que dias o programa acontece.")
    if hour(start) == hour(end) != "00:00":
        raise ProgramError("O começo e o fim do programa são a mesma hora.")
    return {"dias": sorted(chosen), "inicio": hour(start), "fim": hour(end)}


def _starting_on(program: Program, day: date) -> list[tuple[datetime, datetime]]:
    """Horários do programa que começam neste dia. O que passa da meia-noite termina no dia seguinte."""
    found, tz = [], local_tz()
    for item in program.slots:
        if day.weekday() in item["dias"]:
            start = datetime.combine(day, time.fromisoformat(item["inicio"]), tz)
            end = datetime.combine(day, time.fromisoformat(item["fim"]), tz)
            found.append((start, end if end > start else end + timedelta(days=1)))
    return found


def _on_schedule(programs: list[Program], now: datetime) -> Showing | None:
    """O da grade neste instante. Com dois no mesmo horário, vale o que começou por último."""
    running = [(start, end, program) for program in programs for day in (now.date() - timedelta(days=1), now.date())
               for start, end in _starting_on(program, day) if start <= now < end]
    if not running:
        return None
    start, end, program = max(running, key=lambda r: (r[0], -r[1].timestamp(), -r[2].id))
    return Showing(program, start, end, "grade")


def next_start(after: datetime, programs: list[Program] | None = None) -> tuple[datetime, Program] | None:
    """O próximo programa da grade a começar depois deste instante."""
    programs = active_programs() if programs is None else programs
    for ahead in range(AHEAD_DAYS):
        day = after.date() + timedelta(days=ahead)
        starts = [(start, program) for program in programs for start, _end in _starting_on(program, day) if start > after]
        if starts:
            return min(starts, key=lambda s: (s[0], s[1].id))
    return None


def slots_text(program: Program) -> str:
    """Os horários para ler: `seg, ter 09:00–12:00; sáb 10:00–12:00`."""
    def days(chosen: list[int]) -> str:
        if len(chosen) > 2 and chosen == list(range(chosen[0], chosen[-1] + 1)):
            return "todos os dias" if len(chosen) == 7 else f"{DAY_LABELS[chosen[0]]} a {DAY_LABELS[chosen[-1]]}"
        return ", ".join(DAY_LABELS[day] for day in chosen)

    return "; ".join(f"{days(item['dias'])} {item['inicio']}–{item['fim']}" for item in program.slots)


def overlaps(program: Program) -> list[str]:
    """Outros programas ativos no mesmo horário (vale sempre o que começou por último)."""
    monday = date(2024, 1, 1)
    week = [monday + timedelta(days=day) for day in range(-1, 7)]
    mine = [times for day in week for times in _starting_on(program, day)]
    return [other.name for other in active_programs() if other.id != program.id
            and any(start < my_end and my_start < end for day in week for start, end in _starting_on(other, day)
                    for my_start, my_end in mine)]


# ---------------------------------------------------------------------- consulta
def list_programs() -> list[Program]:
    """Na ordem do primeiro horário do dia; os sem horário no fim."""
    with db_session() as session:
        found = list(session.scalars(select(Program)))
    return sorted(found, key=lambda p: (min((s["inicio"] for s in p.slots), default="99"), p.name))


def active_programs() -> list[Program]:
    return [program for program in list_programs() if program.active]


def get(program_id: int) -> Program | None:
    with db_session() as session:
        return session.get(Program, program_id)


def find(ref: str) -> Program:
    text, options = ref.strip(), list_programs()
    if not text:
        raise ProgramError("Diga qual programa.")
    for match in ([p for p in options if str(p.id) == text], [p for p in options if fold(p.name) == fold(text)],
                  [p for p in options if fold(text) in fold(p.name)]):
        if len(match) == 1:
            return match[0]
        if match:
            raise ProgramError(f"'{text}' serve para mais de um programa: {', '.join(repr(p.name) for p in match[:8])}.")
    names = ", ".join(repr(p.name) for p in options) or "nenhum ainda"
    raise ProgramError(f"Não existe o programa '{text}'. Programas: {names}.")


def current(now: datetime | None = None) -> Showing:
    now, programs = now or now_local(), active_programs()
    if (manual := _manual(programs, now)) is not None:
        return manual
    default = next((program for program in programs if program.is_default), None)
    return _on_schedule(programs, now) or (Showing(default, origin="padrao") if default else Showing())


def _manual(programs: list[Program], now: datetime) -> Showing | None:
    saved = _state().get("manual")
    if not saved:
        return None
    start = to_local(datetime.fromisoformat(saved["desde"]))
    if saved["ate"]:
        end = to_local(datetime.fromisoformat(saved["ate"]))
    else:
        following = next_start(start, programs)
        end = following[0] if following else None
    if now < start - timedelta(minutes=5) or (end and now >= end):  # relógio do PC voltou, ou acabou
        return None
    program = next((p for p in programs if p.id == saved["programa_id"]), None)
    if program is None and saved["programa_id"] is not None:  # apagado ou desativado
        return None
    return Showing(program, start, end, "manual")


def showing_of(program_id: int, now: datetime | None = None) -> Showing:
    """Um programa certo, para a tela que é só dele: se não está valendo agora, com o horário de hoje ou o próximo."""
    now = now or now_local()
    showing = current(now)
    if showing.program is not None and showing.program.id == program_id:
        return showing
    program = get(program_id)
    if program is None:
        return Showing()
    today = _starting_on(program, now.date())
    if following := next_start(now, [program]):
        today = [*today, next(slot for slot in _starting_on(program, following[0].date()) if slot[0] == following[0])]
    return Showing(program, *today[0], "previa") if today else Showing(program, origin="previa")


def schedule(now: datetime | None = None) -> list[dict[str, Any]]:
    """Programação de hoje para as telas, na ordem. O que começou ontem e ainda está no ar vem primeiro."""
    now = now or now_local()
    showing, today = current(now), now.date()
    rows = []
    for program in active_programs():
        if not program.in_schedule:
            continue
        for start, end in _starting_on(program, today - timedelta(days=1)) + _starting_on(program, today):
            if start.date() < today and end <= now:
                continue
            rows.append((start, {
                "inicio": f"{start:%H:%M}", "fim": f"{end:%H:%M}", "nome": program.name, "apresentador": program.presenter,
                "descricao": program.description, "passou": end <= now,
                "atual": start <= now < end and showing.program is not None and showing.program.id == program.id,
            }))
    return [row for _start, row in sorted(rows, key=lambda r: r[0])]


# ------------------------------------------------------------- começar e encerrar
def _state() -> dict[str, Any]:
    return settings_store.get_raw(KEY_ON_AIR) or {}


def _save_state(**changes: Any) -> None:
    settings_store.set_raw(KEY_ON_AIR, _state() | changes)


def begin(program: Program | None, *, until: datetime | None = None) -> Showing:
    """Começa um programa agora, fora da grade. `None`: nenhum programa, até o próximo da grade."""
    now = now_local()
    showing, start = current(now), now
    if until and program and showing.start and showing.program and showing.program.id == program.id:
        start = showing.start  # só esticou a hora de acabar
    _save_state(manual={"programa_id": program.id if program else None, "desde": start.isoformat(),
                        "ate": until.isoformat() if until else None})
    return current(now)


def if_finished() -> Program | None:
    """O que fica valendo se o programa de agora for encerrado: o da grade ou, se é a própria grade que diz, o padrão."""
    showing, programs = current(), active_programs()
    if showing.program is None:
        return None
    default = next((p for p in programs if p.is_default), None)
    if showing.origin == "manual":
        scheduled = _on_schedule(programs, now_local())
        following = scheduled.program if scheduled else default
        if following is None or following.id != showing.program.id:
            return following
    return default


def finish() -> Showing:
    """Encerra o que está valendo (ver `if_finished`)."""
    following = if_finished()
    if current().origin == "manual":
        _save_state(manual=None)
    after = current()
    if (after.program.id if after.program else None) == (following.id if following else None):
        return after
    return begin(following)


def applied() -> int | None:
    """O último programa que o sistema deu como começado (ver app/programs/director.py)."""
    return _state().get("aplicado")


def pending() -> str:
    """A troca de cena que o começo de um programa ainda deve: `auto` (pela grade), `pedido` (alguém pediu) ou nenhuma."""
    return _state().get("trocar", "")


def mark_started(program: Program | None, *, switch: str = "") -> None:
    """Anota que este é o programa no ar e se a cena dele ainda tem de entrar."""
    _save_state(aplicado=program.id if program else None, trocar=switch)


def count_edition(showing: Showing) -> None:
    """Conta a edição do programa, uma por dia: a do dia em que ele começou, mesmo que passe da meia-noite."""
    if showing.program is None or showing.program.edition is None:
        return
    day = (showing.start or now_local()).date()
    if showing.program.edition_day == day:
        return
    with db_session() as session:
        row = session.get(Program, showing.program.id)
        if row is not None and row.edition is not None:
            row.edition += 1 if row.edition_day else 0  # o número informado vale para a primeira vez
            row.edition_day = day


# ------------------------------------------------------------------------ cenas
def scene_of(state: ObsState, program: Program | None) -> Scene | None:
    """A cena do programa no OBS: pelo identificador ou, se ela foi refeita, pelo nome."""
    if program is None or not program.scene_name:
        return None
    return state.scene_by_uuid(program.scene_uuid) or state.scene_by_name(program.scene_name)


def base_scenes(state: ObsState) -> list[Scene]:
    """Cenas em que a live fica: as câmeras e as telas dos programas. É delas que as inserções saem e para elas que voltam."""
    screens = (scene_of(state, program) for program in active_programs())
    return list(dict.fromkeys([*resolver.cameras(state, settings_store.roles()), *(scene for scene in screens if scene)]))


def sync_scenes(state: ObsState) -> None:
    """Guarda uuid e nome atuais das cenas de programas e patrocinadores: alguém pode ter renomeado ou refeito a cena."""
    with db_session() as session:
        for row in (*session.scalars(select(Program)), *session.scalars(select(Sponsor))):
            scene = (state.scene_by_uuid(row.scene_uuid) or state.scene_by_name(row.scene_name)) if row.scene_name else None
            if scene and (row.scene_uuid, row.scene_name) != (scene.uuid, scene.name):
                row.scene_uuid, row.scene_name = scene.uuid, scene.name


def with_scene(scene_uuid: str, scene_name: str = "") -> list[Program]:
    """Programas ativos que usam esta cena."""
    return [p for p in active_programs() if p.scene_name and (p.scene_uuid == scene_uuid or p.scene_name == scene_name)]


# ---------------------------------------------------------------------- gravação
def save(program_id: int | None, fields: dict[str, Any], *, by: str = "") -> Program:
    """Cria ou muda um programa. Só os campos dados mudam."""
    name = " ".join(fields.get("name", "").split())
    if program_id is None and not name:
        raise ProgramError("Diga o nome do programa.")
    if name:
        fields["name"] = name
        if any(fold(p.name) == fold(name) and p.id != program_id for p in list_programs()):
            raise ProgramError(f"Já existe um programa chamado '{name}'.")
    with db_session() as session:
        if program_id is None:
            program = Program(slots=[], created_by=by[:64])
            session.add(program)
        else:
            program = session.get(Program, program_id)
        for key, value in fields.items():
            setattr(program, key, value)
        if "edition" in fields:
            program.edition_day = None
        session.flush()
        if program.is_default:  # só um pode ser o padrão
            session.execute(update(Program).where(Program.id != program.id).values(is_default=False))
        return program


def exclusive_sponsors(program_id: int) -> list[str]:
    """Patrocinadores que só aparecem neste programa: sem ele, apareceriam em todos."""
    with db_session() as session:
        return [s.name for s in session.scalars(select(Sponsor)) if s.program_ids == [program_id]]


def item_count(program_id: int) -> int:
    with db_session() as session:
        return session.scalar(select(func.count()).select_from(Item).where(Item.program_id == program_id)) or 0


def remove(program_id: int) -> None:
    if names := exclusive_sponsors(program_id):
        raise ProgramError(f"Só neste programa aparece: {', '.join(names)}. Antes de apagar, escolha outro programa para "
                           "esses patrocinadores.")
    with db_session() as session:
        for sponsor in session.scalars(select(Sponsor)):
            if program_id in sponsor.program_ids:
                sponsor.program_ids = [n for n in sponsor.program_ids if n != program_id]
        program = session.get(Program, program_id)
        if program is not None:
            session.delete(program)
