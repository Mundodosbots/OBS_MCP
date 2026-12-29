"""Motor da automação: decide quando entram a notícia e o patrocinador. Roda sozinho, neste PC (sem IA no caminho).

Estados: DESLIGADO → LIGADO → (EXECUTANDO_INSERCAO) → LIGADO
         LIGADO → PAUSADO_MANUAL (alguém trocou a cena no OBS) → volta a LIGADO sozinho depois de
                  `retomar_pausa_manual_min` sem mexida (0 = só quando alguém religar)
         ERRO: uma inserção terminou mal e ainda não deu para voltar para a câmera; continua tentando

ERRO e EXECUTANDO_INSERCAO só aparecem na situação: o modo guardado é sempre um dos três de `Mode`. Depois que o
serviço reinicia, a automação volta ao modo guardado, se `retomar_apos_reinicio` deixar; senão fica desligada.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any

from app import settings_store
from app.audit import log as audit
from app.auth.permissions import SYSTEM_PRINCIPAL, Principal
from app.automation import content, scheduler
from app.automation.airing import Airing, Step
from app.automation.content import MaterialError
from app.db.models import DisplayLog, Sponsor
from app.db.session import db_session
from app.news import collector as news
from app.news.collector import PreparedNews
from app.obs import resolver
from app.obs.client import ObsError, ObsOffline
from app.obs.manual_detector import ManualChange
from app.obs.scenes import NotPrepared
from app.obs.service import ObsService
from app.obs.state import ObsState, Scene
from app.obs.switcher import DRY_CUT, OperatorTookOver
from app.programs import service as programs
from app.sponsors import service as sponsors
from app.tasks import BackgroundTasks
from app.timeutil import now_local, now_utc

log = logging.getLogger(__name__)

CLOCK_BACK = timedelta(minutes=1)  # relógio do PC acertado para trás além disso: refaz os horários
RECOVERY_EVERY_S = 10.0
STOP_TIMEOUT_S = 8.0
CLEANUP_EVERY_S = 3600.0
KIND_LABELS = {"noticia": "Notícia", "patrocinador": "Patrocinador"}
RESULT_TEXTS = {"pulado": "não entrou", "falhou": "a exibição falhou", "interrompido": "a exibição foi interrompida"}


class Mode(StrEnum):
    DESLIGADO = "DESLIGADO"
    LIGADO = "LIGADO"
    PAUSADO_MANUAL = "PAUSADO_MANUAL"


MODE_LABELS = {
    "DESLIGADO": "Desligado",
    "LIGADO": "Ligado",
    "EXECUTANDO_INSERCAO": "Ligado: inserção no ar",
    "PAUSADO_MANUAL": "Pausado: alguém trocou a cena no OBS",
    "ERRO": "Erro: tentando voltar para a câmera",
}


class PreconditionFailed(Exception):
    """Agora não dá para exibir. O texto diz por quê."""


@dataclass
class Insertion:
    """A inserção que está sendo preparada ou exibida."""

    kind: str
    trigger: str  # automatico | manual
    block: datetime | None = None
    title: str = ""
    news_id: int | None = None
    sponsor: Sponsor | None = None
    program: str | None = None  # o de quando ela começou: no fim, já pode ser outro
    started_at: datetime = field(default_factory=now_utc)


@dataclass
class Slot:
    """Um horário do bloco: uma notícia ou um patrocinador."""

    status: str = "pendente"  # pendente | executando | concluido
    last_attempt: datetime | None = None
    reason: str = ""
    prepared: PreparedNews | None = None
    preparing: bool = False
    since: datetime | None = None  # patrocinador com intervalo próprio: de quando se conta o primeiro


@dataclass(frozen=True)
class Event:
    at: datetime
    text: str
    level: str  # info | alerta


class AutomationEngine:
    def __init__(self, obs: ObsService, airing: Airing, *, media_dir: Path) -> None:
        self.obs, self.airing, self.media_dir = obs, airing, media_dir
        self.mode = Mode.DESLIGADO
        self.last_error = ""
        self.stuck = ""  # por que ainda não deu para desfazer a última inserção
        self.last_manual_change: tuple[datetime, str] | None = None
        self.last_manual_at: datetime | None = None  # relógio do motor (self.now), para a volta sozinha
        self.paused_at: datetime | None = None
        self.pauses: list[tuple[datetime, datetime]] = []  # pausas já encerradas (início, fim)
        self.activated_at: datetime | None = None
        self.last_insertion_end: datetime | None = None
        self.current: Insertion | None = None
        self.events: list[Event] = []
        self.slots: dict[tuple[datetime, str], Slot] = {}
        self.timed: dict[int, Slot] = {}  # patrocinadores (id) com intervalo próprio, fora do rodízio do bloco
        self.on_panic: Callable[[], Awaitable[Any]] | None = None  # o que mais tem de sair do ar no botão de pânico
        self.now = now_local  # substituível nos testes
        self._last_tick: datetime | None = None
        self._abort_reason = ""
        self._abort_to: Scene | None = None
        self._insertion: asyncio.Task | None = None
        self._loop_task: asyncio.Task | None = None
        self._tasks = BackgroundTasks()
        self._retry_at = 0.0
        self._just_opened = False  # o OBS, ou outra coleção de cenas, acabou de abrir: falta olhar o que veio no ar
        self._at_rest: dict[str, str] = {}  # coleção → cena que estava no ar na última leitura sem inserção
        self._cleaned_at = float("-inf")
        obs.add_manual_listener(self._on_manual_change)
        obs.add_state_listener(self._on_state)

    # ---------------------------------------------------------------- ciclo
    async def start(self) -> None:
        self.airing.load()
        self._restore_mode()
        self._loop_task = self._tasks.spawn(self._loop(), "automacao")

    def _restore_mode(self) -> None:
        """Volta ao modo de antes de o serviço reiniciar, se a configuração deixar, e conta o que aconteceu."""
        saved = settings_store.get_raw(settings_store.KEY_ENGINE_STATE, {}).get("mode")
        if saved not in (Mode.LIGADO, Mode.PAUSADO_MANUAL):
            return
        if settings_store.automation().retomar_apos_reinicio:
            self.mode = Mode(saved)
            # `activated_at`: o que venceu antes do reinício não entra, pode já ter ido ao ar.
            # `paused_at`: a contagem sem mexida recomeça, porque ninguém viu o OBS com o serviço parado.
            self.activated_at = self.paused_at = self.now()
        self._persist()
        if self.mode == Mode.LIGADO:
            text = "O serviço reiniciou e o modo automático foi religado"
        elif self.mode == Mode.DESLIGADO:
            text = "O serviço reiniciou e o modo automático ficou desligado (em Automação dá para fazer ele religar sozinho)"
        elif at := self.resume_at():
            text = f"O serviço reiniciou durante a pausa: a automação volta sozinha às {at:%H:%M} se ninguém trocar a cena"
        else:
            text = "O serviço reiniciou durante a pausa: a automação só volta quando alguém religar"
        self._event(text, "info" if self.mode == Mode.LIGADO else "alerta")
        audit.record(source="automacao", action="modo_apos_reinicio", result="ok", principal=SYSTEM_PRINCIPAL, detail=text)

    async def stop(self) -> None:
        """Encerra. Se houver uma inserção no ar, volta para a câmera antes (com prazo)."""
        if self._loop_task is not None:
            self._loop_task.cancel()
        await self._abort_and_wait("o serviço foi encerrado")
        await self._tasks.cancel()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - o agendador não pode parar
                log.exception("Erro no agendador da automação")
            await asyncio.sleep(1)

    def _persist(self) -> None:
        settings_store.set_raw(settings_store.KEY_ENGINE_STATE, {"mode": str(self.mode)})

    def _event(self, text: str, level: str = "info") -> None:
        self.events = [*self.events[-49:], Event(now_utc(), text, level)]
        log.log(logging.INFO if level == "info" else logging.WARNING, "Automação: %s", text)

    def note(self, text: str) -> None:
        """Anota nos acontecimentos do painel algo que outra parte do sistema fez sozinha."""
        self._event(text)

    @property
    def busy(self) -> bool:
        return self._insertion is not None and not self._insertion.done()

    # ----------------------------------------------------------------- modo
    def _set_mode(self, mode: Mode, reason: str = "", *, resumed: bool = False) -> None:
        if mode == self.mode:
            return
        self.mode = mode
        if mode == Mode.PAUSADO_MANUAL:
            self.paused_at = self.now()
        elif mode == Mode.LIGADO and not resumed:
            self.activated_at = self.now()
            self.slots.clear()
            self.timed.clear()
        self._persist()
        self._event(f"Modo: {MODE_LABELS[mode]}" + (f" ({reason})" if reason else ""),
                    "alerta" if mode == Mode.PAUSADO_MANUAL else "info")

    def turn_on(self, principal: Principal) -> str:
        self._set_mode(Mode.LIGADO)
        audit.record(source="automacao", action="ligar_modo_automatico", result="ok", principal=principal)
        upcoming = self.next_events(1)
        return "Modo automático LIGADO." + (f" Próximo evento: {upcoming[0]}." if upcoming else "")

    def turn_off(self, principal: Principal, reason: str = "") -> str:
        self._set_mode(Mode.DESLIGADO, reason)
        audit.record(source="automacao", action="desligar_modo_automatico", result="ok", principal=principal, detail=reason)
        running = f" A inserção em andamento ({self.current.title}) termina normalmente." if self.current else ""
        return "Modo automático DESLIGADO." + running

    def _pause(self, reason: str) -> None:
        if self.mode == Mode.LIGADO:
            self._set_mode(Mode.PAUSADO_MANUAL, reason)
            audit.record(source="automacao", action="pausa_intervencao_manual", result="ok", principal=SYSTEM_PRINCIPAL,
                         detail=reason)

    def resume_at(self) -> datetime | None:
        """Hora em que a pausa termina sozinha. None: não está pausado, ou só volta quando alguém religar."""
        minutes = settings_store.automation().retomar_pausa_manual_min
        if self.mode != Mode.PAUSADO_MANUAL or not minutes or self.paused_at is None:
            return None
        return max(t for t in (self.paused_at, self.last_manual_at) if t) + timedelta(minutes=minutes)

    def _resume_if_quiet(self) -> None:
        at = self.resume_at()
        if at is None or self.now() < at or self.busy:
            return
        assert self.paused_at is not None
        self.pauses = [*self.pauses[-4:], (self.paused_at, self.now())]
        minutes = settings_store.automation().retomar_pausa_manual_min
        # os horários já cumpridos continuam cumpridos; o que venceu na pausa e ainda está no prazo entra agora
        self._set_mode(Mode.LIGADO, f"{minutes} min sem ninguém trocar a cena", resumed=True)
        audit.record(source="automacao", action="retomada_automatica", result="ok", principal=SYSTEM_PRINCIPAL,
                     detail=f"{minutes} min sem mexida manual")

    def _paused_during(self, when: datetime) -> bool:
        return any(start <= when < end for start, end in self.pauses)

    # ---------------------------------------------------- mudanças no OBS
    def _on_manual_change(self, change: ManualChange) -> None:
        self.last_manual_change, self.last_manual_at = (now_utc(), change.description), self.now()
        if not change.collection:
            self._just_opened = False  # o que está no ar agora foi escolha de alguém
        self._pause(change.description)
        self._abort(f"intervenção manual ({change.description})")

    def _on_state(self, previous: ObsState, state: ObsState) -> None:
        if not state.connected:
            return
        if not previous.connected or previous.collection != state.collection:
            self._retry_at, self._just_opened = 0.0, True  # se nesta coleção ficou algo por desfazer, é agora
        if state.program is None:
            return
        # Corte feito pelo painel ou pelo Claude com a inserção no ar: ela acabou, mas a automação segue ligada.
        if self.airing.step == Step.NO_AR and state.program.uuid != self.airing.target:
            self._abort(f"a cena no ar passou para '{state.program.name}'")
        if not (self._just_opened or self.busy or self.airing.mark):
            self._at_rest[state.collection] = state.program.uuid

    def _abort(self, reason: str, camera: Scene | None = None) -> None:
        """Interrompe a inserção. Quem desfaz tudo é ela mesma. Se já está voltando para a câmera, deixa terminar."""
        if self.busy and not self._abort_reason and self.airing.step != Step.SAINDO:
            self._abort_reason, self._abort_to = reason, camera
            # por último na fila: cancelada antes de começar, a tarefa não chegaria a anotar nada
            asyncio.get_running_loop().call_soon(self._cancel, self._insertion)

    def _cancel(self, insertion: asyncio.Task) -> None:
        if self.airing.step != Step.SAINDO:  # ela pode ter percebido a mesma mudança e já estar voltando: aí termina sozinha
            insertion.cancel()

    async def _abort_and_wait(self, reason: str, camera: Scene | None = None) -> None:
        if self.busy:
            self._abort(reason, camera)
            await asyncio.wait({self._insertion}, timeout=STOP_TIMEOUT_S)

    async def panic(self, principal: Principal) -> str:
        """Desliga a automação, tira a inserção do ar e corta para a câmera padrão. NÃO para a transmissão."""
        self._set_mode(Mode.DESLIGADO, "botão de pânico")
        steps, problem = ["automação desligada"], ""
        try:
            state = await self.obs.refresh()
            camera = resolver.default_camera(state, settings_store.roles())
            if self.busy:
                await self._abort_and_wait("botão de pânico", camera)
                steps.append("inserção interrompida")
            elif self.airing.mark:
                await self._settle(camera)
            if not state.connected:
                raise ObsOffline(state.error)
            if camera is not None:
                if (await self.obs.refresh()).program != camera:
                    await self.airing.switcher.cut(camera, DRY_CUT, give_back_preview=True)
                steps.append(f"no ar: {camera.name}")
            if self.on_panic:  # depois da câmera: um erro aqui não pode segurá-la
                await self.on_panic()
            if camera is None:
                raise ObsError("nenhuma câmera padrão disponível no OBS")
        except Exception as exc:  # noqa: BLE001 - o que já foi feito precisa ser dito
            log.exception("Problema no botão de pânico")
            problem = str(exc)
        detail = "; ".join(steps + ([f"ERRO: {problem}"] if problem else []))
        audit.record(source="automacao", action="botao_panico", result="erro" if problem else "ok", principal=principal,
                     detail=detail)
        self._event(f"PÂNICO: {detail}", "alerta")
        if problem:
            return f"Pânico executado com problema: {detail}."
        return f"Pânico executado: {detail}. A transmissão NÃO foi parada."

    # ------------------------------------------------------------- situação
    def display_state(self) -> str:
        if self.stuck:
            return "ERRO"
        return "EXECUTANDO_INSERCAO" if self.mode == Mode.LIGADO and self.current else str(self.mode)

    def next_events(self, count: int = 3) -> list[str]:
        if self.mode != Mode.LIGADO:
            return []
        upcoming = scheduler.upcoming(self.now(), settings_store.automation(), count=count)
        return [f"{KIND_LABELS[slot.kind].lower()} às {slot.due:%H:%M}" for slot in upcoming]

    def status(self) -> dict[str, Any]:
        state, resume, now = self.display_state(), self.resume_at(), self.current
        text = MODE_LABELS[state] + (f". Volta sozinho às {resume:%H:%M}" if resume else "")
        return {
            "estado": state,
            "estado_texto": f"{text}: {self.stuck}" if self.stuck else text,
            "retomada_automatica": f"{resume:%H:%M}" if resume else None,
            "proximos_eventos": self.next_events(3),
            "insercao_atual": {"tipo": now.kind, "titulo": now.title, "etapa": self.airing.step or "preparando",
                               "origem": now.trigger, "inicio": now.started_at.isoformat()} if now else None,
            "ultimo_erro": self.last_error or None,
            "ultima_intervencao_manual": {"quando": self.last_manual_change[0].isoformat(),
                                          "descricao": self.last_manual_change[1]} if self.last_manual_change else None,
            "alertas_papeis": resolver.role_problems(self.obs.state, settings_store.roles()),
            "alertas_configuracao": settings_store.problems(),
            "patrocinadores_com_defeito": {s.name: s.last_failure for s in sponsors.failing_sponsors()},
            "eventos_recentes": [{"quando": e.at.isoformat(), "texto": e.text, "nivel": e.level}
                                 for e in self.events[:-9:-1]],
        }

    # ------------------------------------------------------------- horários
    async def tick(self) -> None:
        clock = asyncio.get_running_loop().time()
        if self.obs.state.connected and not self.busy:
            if self._just_opened:
                self._just_opened = False
                self._adopt_leftover()
            if self.airing.mark and clock >= self._retry_at:
                await self._recover()
        if clock - self._cleaned_at > CLEANUP_EVERY_S:
            self._cleaned_at = clock
            await asyncio.to_thread(news.cleanup_media, self.media_dir, settings_store.automation().limpeza_midia_dias)
        cfg, now = settings_store.automation(), self.now()
        if self._last_tick is not None and now < self._last_tick - CLOCK_BACK:
            self._clock_went_back(now)
        self._last_tick = now
        self._resume_if_quiet()
        if self.mode != Mode.LIGADO:
            return
        block = scheduler.block_start(now, cfg.bloco_minutos)
        # o bloco anterior também: o que ficou pendente nele ainda precisa virar registro
        previous = scheduler.previous_block(block, cfg.bloco_minutos)
        self.slots = {key: slot for key, slot in self.slots.items() if key[0] >= previous}
        for start in (previous, block):
            for kind in scheduler.KINDS:
                times = scheduler.slot_times(start, kind, cfg)
                if scheduler.enabled(kind, cfg) and (self.activated_at is None or times.due >= self.activated_at):
                    self._handle_slot(times, self.slots.setdefault((start, kind), Slot()), now, cfg)
        self._handle_timed(now, cfg)

    def _clock_went_back(self, now: datetime) -> None:
        """O PC estava adiantado e o relógio foi acertado: os horários que vêm agora já constavam como feitos, e as
        esperas contadas pela hora errada durariam até ela chegar de novo."""
        self.slots.clear()
        self.timed.clear()
        self.pauses = []
        self.last_insertion_end = self.last_manual_at = None
        self.activated_at, self.paused_at = self.activated_at and now, self.paused_at and now
        self._event("O relógio do PC foi acertado para trás: os horários da automação foram refeitos", "alerta")

    def _handle_slot(self, times: scheduler.SlotTimes, slot: Slot, now: datetime,
                     cfg: settings_store.AutomationConfig) -> None:
        if slot.status != "pendente":
            return
        if now >= times.due and not self._wanted(times.kind, now):
            slot.status = "concluido"  # é assim que a rádio quer: não é falha, e não vira registro
            return
        if now >= times.deadline:
            slot.status = "concluido"
            late = "a preparação da notícia demorou demais" if slot.preparing else ""
            paused = "a automação estava pausada por mexida manual" if self._paused_during(times.due) else ""
            reason = slot.reason or late or paused or "o prazo do bloco acabou"
            self._record(Insertion(times.kind, "automatico", times.block), "pulado", reason)
            self._event(f"{KIND_LABELS[times.kind]} das {times.due:%H:%M} não entrou: {reason}", "alerta")
            return
        ready = times.kind != "noticia" or (slot.prepared is not None and news.still_good(slot.prepared))
        early = timedelta(seconds=0 if ready else cfg.preparacao_s)
        if now < times.due - early:
            return
        if slot.last_attempt and (now - slot.last_attempt).total_seconds() < cfg.intervalo_tentativa_s:
            return
        if not ready:
            if not slot.preparing:
                slot.last_attempt, slot.preparing = now, True
                self._tasks.spawn(self._prepare(slot), "preparar-noticia")
            return
        slot.last_attempt = now
        try:
            self._check(times.kind, automatic=True)
        except PreconditionFailed as exc:
            slot.reason = str(exc)
            return
        slot.status = "executando"
        self._start(Insertion(times.kind, "automatico", times.block), slot=slot, prepared=slot.prepared)

    @staticmethod
    def _wanted(kind: str, now: datetime) -> bool:
        """O programa de agora aceita esta inserção?"""
        program = programs.current(now).program
        if kind == "noticia":
            return program is None or program.news
        return (program is None or program.sponsors) and not sponsors.rotation_is_empty_on_purpose(now)

    def _handle_timed(self, now: datetime, cfg: settings_store.AutomationConfig) -> None:
        """Patrocinadores com intervalo próprio ("a cada 15 minutos"): cada um tem o relógio dele, que começa a contar quando o
        programa dele começa. Os do rodízio do bloco seguem à parte."""
        program = programs.current(now).program
        wanted = cfg.patrocinador_ativo and (program is None or program.sponsors)
        waiting = {s.id: s for s in sponsors.with_own_interval(now)} if wanted else {}
        self.timed = {number: self.timed.get(number) or Slot(since=now) for number in waiting}

        def due(sponsor: Sponsor) -> datetime:
            started = self.timed[sponsor.id].since
            shown = sponsor.last_shown_at if sponsor.last_shown_at and sponsor.last_shown_at <= now else started
            return max(started, shown) + timedelta(minutes=sponsor.gap_min)

        for sponsor in sorted(waiting.values(), key=due):
            slot = self.timed[sponsor.id]
            if now < due(sponsor) or slot.status == "executando":
                continue
            if slot.last_attempt and (now - slot.last_attempt).total_seconds() < cfg.intervalo_tentativa_s:
                continue
            slot.last_attempt = now
            try:
                self._check("patrocinador", automatic=True, sponsor=sponsor)
            except PreconditionFailed as exc:
                slot.reason = str(exc)
                continue
            slot.status = "executando"
            self._start(Insertion("patrocinador", "automatico", sponsor=sponsor), slot=slot)
            return

    async def _prepare(self, slot: Slot) -> None:
        """Escolhe a notícia e baixa a foto antes da hora."""
        try:
            slot.prepared, slot.reason = await news.prepare_news(self.media_dir)
            if slot.prepared:
                slot.last_attempt = None  # pronta: não precisa esperar o intervalo entre tentativas
        except Exception as exc:  # noqa: BLE001
            slot.reason = f"falha ao preparar a notícia: {exc}"
            log.exception("Falha ao preparar a notícia")
        finally:
            slot.preparing = False

    # -------------------------------------------------------- pré-condições
    def _check(self, kind: str, *, automatic: bool, sponsor: Sponsor | None = None) -> None:
        state, roles, cfg = self.obs.state, settings_store.roles(), settings_store.automation()
        if not state.connected:
            raise PreconditionFailed(f"OBS desconectado: {state.error}")
        if self.busy:
            raise PreconditionFailed("outra inserção está em andamento")
        if self.airing.mark:
            raise PreconditionFailed("a última inserção ainda está sendo desfeita")
        problems = resolver.role_problems(state, roles)
        needed = ["cameras"]
        if kind == "noticia":
            needed.append("noticia")
        elif sponsor is not None and sponsor.material_type != "cena":
            needed.append("card" if sponsor.material_type == "card" else "patrocinio")
        if found := [problems[role] for role in needed if role in problems]:
            raise PreconditionFailed("; ".join(found))
        if state.program not in programs.base_scenes(state):
            raise PreconditionFailed("a cena no ar não é uma câmera nem a tela de um programa (é "
                                     f"'{state.program.name if state.program else '—'}')")
        if not automatic:
            return
        if self.last_insertion_end is not None:
            wait = cfg.intervalo_minimo_entre_insercoes_s - (now_utc() - self.last_insertion_end).total_seconds()
            if wait > 0:
                raise PreconditionFailed(f"o intervalo mínimo entre inserções é de {cfg.intervalo_minimo_entre_insercoes_s} s")
        if kind == "patrocinador" and sponsor is None and sponsors.next_in_rotation(now=self.now()) is None:
            raise PreconditionFailed(self._no_sponsor())

    @staticmethod
    def _no_sponsor() -> str:
        failing = ", ".join(s.name for s in sponsors.failing_sponsors())
        return f"nenhum patrocinador pronto; com defeito no material: {failing}" if failing else \
            "nenhum patrocinador ativo, dentro da validade, com material e que possa entrar neste programa"

    def _camera_on_air(self) -> Scene:
        camera = self.obs.state.program
        if camera is None or camera not in programs.base_scenes(self.obs.state):
            raise PreconditionFailed("a cena no ar não é uma câmera nem a tela de um programa")
        return camera

    # ------------------------------------------------------------- inserção
    def insert_news_now(self, news_id: int | None = None) -> str:
        self._check("noticia", automatic=False)
        self._start(Insertion("noticia", "manual", news_id=news_id))
        return "A notícia vai entrar no ar (o resultado aparece em Exibições)."

    def ready_news(self, news_id: int | None = None) -> str:
        """Título da notícia que entraria agora, ou o motivo de não dar."""
        self._check("noticia", automatic=False)
        candidates, reason = news.choose_news(news_id)
        if not candidates:
            raise PreconditionFailed(reason)
        return candidates[0].title

    def ready_sponsor(self, sponsor_id: int | None = None) -> Sponsor:
        """O patrocinador que entraria agora, ou o motivo de não dar. Um escolhido entra mesmo que esteja de lado por
        defeito: pode ter sido consertado."""
        sponsor = sponsors.get_sponsor(sponsor_id) if sponsor_id else sponsors.next_in_rotation(now=self.now())
        if sponsor is None:
            raise PreconditionFailed("patrocinador não encontrado" if sponsor_id else self._no_sponsor())
        self._check("patrocinador", automatic=False, sponsor=sponsor)
        return sponsor

    def insert_sponsor_now(self, sponsor_id: int | None = None) -> str:
        sponsor = self.ready_sponsor(sponsor_id)
        self._start(Insertion("patrocinador", "manual", sponsor=sponsor if sponsor_id else None))
        return f"O patrocinador '{sponsor.name}' vai entrar no ar (o resultado aparece em Exibições)."

    def _start(self, item: Insertion, *, slot: Slot | None = None, prepared: PreparedNews | None = None) -> None:
        self.current, self._abort_reason, self._abort_to = item, "", None
        item.program = self._program_name()
        self.airing.reached_air = False
        work = self._air_news(item, prepared) if item.kind == "noticia" else self._air_sponsor(item)
        self._insertion = self._tasks.spawn(self._insert(item, work, slot), f"insercao-{item.kind}")

    async def _insert(self, item: Insertion, work: Awaitable[float], slot: Slot | None) -> None:
        """Exibe, e aconteça o que acontecer volta para a câmera e anota o resultado."""
        result, reason, seconds, again = "exibido", "", None, False
        try:
            seconds = await work
        except asyncio.CancelledError:
            if not self._abort_reason:
                raise
            asyncio.current_task().uncancel()
            result, reason = "interrompido", self._abort_reason
        except OperatorTookOver as exc:
            result, reason = "interrompido", f"intervenção manual ({exc})"
            self.last_manual_change, self.last_manual_at = (now_utc(), str(exc)), self.now()
            self._pause(str(exc))
        except PreconditionFailed as exc:
            result, reason, again = "pulado", str(exc), True
        except (MaterialError, ObsError) as exc:
            result, reason = "falhou", str(exc)
            again = isinstance(exc, MaterialError) or not self.airing.reached_air
        except Exception as exc:  # noqa: BLE001
            result, reason = "falhou", str(exc) or type(exc).__name__
            log.exception("Erro inesperado na inserção")
        try:
            await self._settle(self._abort_to)
        finally:
            self._close(item, slot if slot and again else None, result, reason, seconds)
            if slot is not None and slot.status == "executando":
                slot.status = "concluido"

    def _close(self, item: Insertion, retry: Slot | None, result: str, reason: str, seconds: float | None) -> None:
        self.current = None
        if self.airing.reached_air:
            self.last_insertion_end = now_utc()
        label = f"{KIND_LABELS[item.kind]} '{item.title}'" if item.title else KIND_LABELS[item.kind]
        if retry is not None:  # ainda dá para tentar neste bloco
            known, retry.status, retry.reason = retry.reason, "pendente", reason
            if not self.airing.reached_air:  # ninguém viu nada: só vira registro se o prazo acabar
                if known != reason:
                    self._event(f"{label}: não entrou ainda, vai tentar de novo ({reason})", "alerta")
                return
        self._record(item, result, reason, seconds)
        if result == "exibido":
            self._event(f"{label} no ar por {seconds:.0f} s")
            return
        self._event(f"{label}: {RESULT_TEXTS[result]} ({reason})", "alerta")
        if result == "falhou":
            self._failed(f"{label}: {reason}")
            audit.record(source="automacao", action=f"insercao_{item.kind}", result="erro", principal=SYSTEM_PRINCIPAL,
                         detail=reason)

    def _failed(self, text: str) -> None:
        self.last_error = f"{self.now():%d/%m %H:%M}, {text}"

    async def _air_news(self, item: Insertion, prepared: PreparedNews | None) -> float:
        if prepared is None:
            prepared, reason = await news.prepare_news(self.media_dir, item.news_id)
            if prepared is None:
                raise PreconditionFailed(reason)
        item.title, item.news_id = prepared.title, prepared.news_id
        camera = self._camera_on_air()
        seconds = await self.airing.run(await content.news(self.obs, camera, prepared), camera)
        news.mark_shown(prepared.news_id)
        return seconds

    async def _air_sponsor(self, item: Insertion) -> float:
        """Exibe o escolhido ou o próximo do rodízio. Quem não pode entrar não segura a fila: passa para o seguinte."""
        chosen = item.sponsor is not None
        waiting: dict[int, tuple[Sponsor, str]] = {}  # os que dependem de uma cena do sistema que falta no OBS
        while True:
            sponsor = item.sponsor if chosen else sponsors.next_in_rotation(skip=waiting, now=self.now())
            if sponsor is None:
                item.title, item.sponsor = "", None
                raise PreconditionFailed(next((reason for _s, reason in waiting.values()), "") or self._no_sponsor())
            item.title, item.sponsor = sponsor.name, sponsor
            camera = self._camera_on_air()
            try:
                seconds = await self.airing.run(await content.sponsor(self.obs, camera, sponsor), camera)
            except MaterialError as exc:
                sponsors.set_aside(sponsor.id, str(exc))
                if chosen or self.airing.reached_air:
                    raise
                self._record(item, "falhou", str(exc))
                self._event(f"Patrocinador '{sponsor.name}' ficou de lado por 1 h: {exc}", "alerta")
                continue
            except NotPrepared as exc:
                if chosen:
                    raise
                waiting[sponsor.id] = sponsor, str(exc)
                continue
            sponsors.mark_shown(sponsor.id)
            for other, reason in waiting.values():
                self._record(replace(item, title=other.name, sponsor=other), "pulado", reason)
                self._event(f"Patrocinador '{other.name}' não entrou na vez dele: {reason}", "alerta")
            return seconds

    # ------------------------------------------------------------- conserto
    async def _settle(self, camera: Scene | None = None) -> bool:
        """Desfaz o que a inserção deixou. Se não der agora, o agendador tenta de novo a cada 10 s."""
        try:
            back = await self.airing.settle(camera)
        except Exception as exc:  # noqa: BLE001
            self._retry_at = asyncio.get_running_loop().time() + RECOVERY_EVERY_S
            if self.stuck != str(exc):
                self._event(f"Ainda não deu para voltar para a câmera: {exc}", "alerta")
            self.stuck = str(exc)
            self._failed(f"volta para a câmera: {exc}")
            return False
        self.stuck = ""
        if back is not None:
            self._event(f"A imagem voltou para '{back.name}'", "alerta")
        return True

    async def _recover(self) -> None:
        """Uma inserção ficou pela metade: com ela no ar, o serviço caiu, o OBS fechou ou abriram outra coleção de cenas."""
        mark = self.airing.mark
        if await self._settle() and mark not in self.airing.marks:
            audit.record(source="automacao", action="recuperacao_apos_queda", result="ok", principal=SYSTEM_PRINCIPAL,
                         detail="a inserção que ficou pela metade foi desfeita")

    def _adopt_leftover(self) -> None:
        """O OBS guarda a cena do ar quando fecha ou troca de coleção. Se abriu com uma das do sistema, sem nada anotado, é
        sobra de uma exibição: volta para a câmera. Se ela já estava lá antes, foi alguém que quis: fica."""
        state, roles, scene = self.obs.state, settings_store.roles(), self.obs.state.program
        if self.airing.mark or scene is None or scene.uuid == self._at_rest.get(state.collection):
            return
        if resolver.role_of(state, roles, scene) in resolver.SYSTEM_ROLES and resolver.default_camera(state, roles):
            self._event(f"'{scene.name}' estava no ar sem nenhuma exibição em andamento", "alerta")
            self.airing.adopt(scene)

    # ------------------------------------------------------------- registro
    def _program_name(self) -> str:
        program = programs.current(self.now()).program
        return program.name if program else settings_store.gc().programa

    def _record(self, item: Insertion, result: str, reason: str, seconds: float | None = None) -> None:
        with db_session() as session:
            session.add(DisplayLog(
                started_at=item.started_at, ended_at=now_utc(), kind=item.kind, trigger=item.trigger,
                item_title=item.title[:500], news_id=item.news_id, sponsor_id=item.sponsor.id if item.sponsor else None,
                sponsor_name=item.sponsor.name if item.sponsor else "",
                program_name=self._program_name() if item.program is None else item.program,
                result=result, reason=reason[:2000], block_start=item.block, duration_s=round(seconds, 1) if seconds else None,
            ))
