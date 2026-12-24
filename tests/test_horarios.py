"""Horários dos blocos da automação."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import ops, settings_store
from app.automation import scheduler
from app.settings_store import AutomationConfig

TZ = ZoneInfo("America/Cuiaba")


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime(2026, 12, 4, hour, minute, second, tzinfo=TZ)


def test_inicio_do_bloco():
    assert scheduler.block_start(at(10, 47, 12), 10) == at(10, 40)
    assert scheduler.block_start(at(10, 0), 10) == at(10, 0)
    assert scheduler.block_start(at(10, 19, 59), 20) == at(10, 0)
    assert scheduler.block_start(at(23, 59), 30) == at(23, 30)


def test_horarios_da_radio_no_padrao():
    """Bloco de 10 minutos: notícia aos 2, patrocinador aos 7, e quem não entrou até os 9 fica para o próximo."""
    news = scheduler.slot_times(at(10, 40), "noticia", AutomationConfig())
    sponsor = scheduler.slot_times(at(10, 40), "patrocinador", AutomationConfig())
    assert (news.due, news.deadline) == (at(10, 42), at(10, 49))
    assert (sponsor.due, sponsor.deadline) == (at(10, 47), at(10, 49))


def test_proximos_em_ordem_e_atravessando_a_hora():
    events = scheduler.upcoming(at(10, 53), AutomationConfig(), count=3)
    assert [(e.kind, e.due) for e in events] == [
        ("patrocinador", at(10, 57)), ("noticia", at(11, 2)), ("patrocinador", at(11, 7))]


def test_tipo_desativado_nao_aparece():
    events = scheduler.upcoming(at(10, 0), AutomationConfig(patrocinador_ativo=False), count=3)
    assert [(e.kind, e.due) for e in events] == [("noticia", at(10, m)) for m in (2, 12, 22)]


@pytest.mark.parametrize(("changes", "reason"), [
    ({"noticia_offset_min": 12}, "maior que o minuto da notícia"),
    ({"bloco_minutos": 5}, "caber no bloco"),
    ({"limite_tentativa_min": 6}, "maior que o minuto do patrocinador"),
    ({"bloco_minutos": 1}, "bloco_minutos"),
])
def test_horario_que_nunca_entraria_no_ar_e_recusado(env, changes, reason):
    with pytest.raises(ops.OpError, match=reason):
        ops.configure_automation(changes)
    assert settings_store.automation() == AutomationConfig()


def test_bloco_que_nao_divide_o_dia(env):
    """De 50 em 50 minutos, o último bloco do dia é mais curto: começa às 23:20 e o seguinte é à meia-noite."""
    cfg = AutomationConfig(bloco_minutos=50, patrocinador_ativo=False)
    midnight = at(0, 0) + timedelta(days=1)
    assert scheduler.next_block(at(23, 20), 50) == midnight
    assert scheduler.previous_block(midnight, 50) == at(23, 20)
    assert [e.due for e in scheduler.upcoming(at(23, 21), cfg, count=3)] == [
        at(23, 22), midnight + timedelta(minutes=2), midnight + timedelta(minutes=52)]


def test_o_que_vai_entrar_em_uma_frase():
    assert scheduler.describe(AutomationConfig()) == (
        "a cada 10 minutos: 1 notícia no minuto 2 e 1 patrocinador no minuto 7")
    assert "nada" in scheduler.describe(AutomationConfig(noticia_ativa=False, patrocinador_ativo=False))


def test_horario_de_um_tipo_desligado_nao_atrapalha(env):
    cfg = ops.configure_automation({"patrocinador_ativo": False, "bloco_minutos": 5, "limite_tentativa_min": 5})
    assert cfg.bloco_minutos == 5
