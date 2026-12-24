"""Transmissão: o que fica anotado quando ela começa, cai, volta e para, e o resumo da saúde."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.db.models import AuditLog
from app.db.session import db_session
from app.obs.state import ObsState, StreamStatus
from app.obs.stream import StreamMonitor
from tests.conftest import eventually


def noted() -> list[tuple[str, str]]:
    with db_session() as session:
        rows = session.scalars(select(AuditLog).where(AuditLog.source == "obs").order_by(AuditLog.id))
        return [(row.action, row.result) for row in rows]


@pytest.fixture
def monitor(obs):
    return StreamMonitor(obs)


async def test_queda_e_volta(monitor, simulator):
    for state, action in (("STARTED", "transmissao_no_ar"), ("RECONNECTING", "transmissao_caiu"),
                          ("RECONNECTED", "transmissao_voltou"), ("STOPPED", "transmissao_parou")):
        simulator.run(lambda state=state: simulator.sim.set_stream(state))
        await eventually(lambda action=action: noted() and noted()[-1][0] == action)
        if state == "RECONNECTING":
            assert monitor.health().level == "problema"
    assert [result for _, result in noted()] == ["ok", "erro", "ok", "ok"]
    assert monitor.health().text == "Fora do ar"


async def test_queda_que_nao_volta(monitor, simulator):
    for state in ("STARTED", "RECONNECTING", "STOPPED"):
        simulator.run(lambda state=state: simulator.sim.set_stream(state))
        await eventually(lambda state=state: monitor.obs.state.stream == _expected(state))
    await eventually(lambda: noted()[-1] == ("transmissao_parou", "erro"))


def _expected(state: str) -> StreamStatus:
    active = state != "STOPPED"
    return StreamStatus(active=active, reconnecting=state == "RECONNECTING", seconds=60 if active else 0,
                        total_frames=1800 if active else 0)


async def test_obs_fechado_com_a_transmissao_no_ar(monitor, simulator):
    simulator.run(lambda: simulator.sim.set_stream("STARTED"))
    await eventually(lambda: noted())
    await asyncio.to_thread(simulator.close)
    await eventually(lambda: noted()[-1] == ("transmissao_sem_noticia", "erro"))
    simulator.open()
    await eventually(lambda: noted()[-1] == ("transmissao_voltou", "ok"))


async def test_saude_olha_so_o_ultimo_minuto(monitor, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.obs.stream.time.monotonic", lambda: clock[0])

    def read(seconds: float, skipped: int, total: int) -> None:
        clock[0] += seconds
        monitor.obs.state = ObsState(connected=True, stream=StreamStatus(active=True, skipped_frames=skipped, total_frames=total))
        monitor._on_state(ObsState(), monitor.obs.state)

    read(0, 900, 1800)  # começou muito mal, há mais de um minuto
    read(61, 900, 3600)
    read(30, 900, 4500)
    assert (monitor.health().level, monitor.health().text) == ("ok", "No ar, 0,0% de quadros perdidos no último minuto")
    read(20, 930, 5100)
    assert monitor.health().level == "atencao"
    read(5, 1100, 5250)
    assert monitor.health().level == "problema"
    read(1, 0, 30)  # outra transmissão, contagem do zero
    assert monitor.health().level == "ok"
