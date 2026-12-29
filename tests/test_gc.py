"""GC: o que o sistema manda para a página, quando manda, e as regras da própria página."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from app import settings_store
from app.db.models import NewsItem
from app.db.session import db_session
from app.obs import layouts, scenes
from app.obs.gc import EVENT, WIPE_EVENT, GcPublisher
from app.programs import service as programs
from app.settings_store import WIPE_COVERS_S, AutomationConfig, GcConfig
from app.timeutil import now_utc
from tests.conftest import eventually

PAGE = (layouts.FOLDER / "gc.html").read_text(encoding="utf-8")


def last_sent(sim) -> dict:
    assert sim.vendor_events[-1]["event_name"] == EVENT
    return json.loads(sim.vendor_events[-1]["event_data"]["estado"])


@pytest.fixture
async def running(obs):
    gc = GcPublisher(obs)
    task = asyncio.create_task(gc.run_forever(asyncio.Event()))
    yield gc
    task.cancel()


async def test_manda_o_estado_inteiro(obs, simulator):
    with db_session() as session:
        session.add(NewsItem(guid="1", title="Notícia boa", published_at=now_utc()))
        session.add(NewsItem(guid="2", title="Notícia bloqueada", published_at=now_utc(), blocked=True))
    settings_store.save(settings_store.KEY_GC, GcConfig(programa="Manhã Total", letreiro=False))
    assert await GcPublisher(obs).publish() is True
    sent = last_sent(simulator.sim)
    assert sent["noticias"] == ["Notícia boa"]
    assert (sent["programa"], sent["letreiro"], sent["mostrar"], sent["insercao"]) == ("Manhã Total", False, True, False)


async def test_cartao_acompanha_a_programacao(obs, simulator):
    """Ligado, ele troca com a grade. Sem programa valendo, volta o que foi escrito à mão."""
    settings_store.save(settings_store.KEY_GC, GcConfig(programa="Escrito à mão", apresentador="Ana", frase="Bom dia"))
    feira = programs.save(None, {"name": "Feira", "presenter": "Bia", "is_default": True})
    gc = GcPublisher(obs)
    for follows, active, expected in ((False, True, ("Escrito à mão", "Ana")), (True, True, ("Feira", "Bia")),
                                      (True, False, ("Escrito à mão", "Ana"))):
        settings_store.save(settings_store.KEY_GC, settings_store.gc().model_copy(update={"acompanhar_grade": follows}))
        programs.save(feira.id, {"active": active})
        await gc.publish()
        sent = last_sent(simulator.sim)
        assert (sent["programa"], sent["apresentador"], sent["frase"]) == (*expected, "Bom dia")


async def test_cartao_sai_da_frente_so_durante_a_insercao_e_se_configurado(obs, simulator):
    gc = GcPublisher(obs)
    await gc.set_insertion(True)
    assert last_sent(simulator.sim)["insercao"] is True
    await gc.set_insertion(False)
    assert last_sent(simulator.sim)["insercao"] is False
    settings_store.save(settings_store.KEY_AUTOMATION, AutomationConfig(esconder_cartao=False))
    await gc.set_insertion(True)
    assert last_sent(simulator.sim)["insercao"] is False


async def test_manda_sozinho_quando_o_obs_abre(running, simulator):
    sim = simulator.sim
    await eventually(lambda: sim.vendor_events)
    await asyncio.to_thread(simulator.close)
    await eventually(lambda: not running.obs.state.connected)
    sim.vendor_events.clear()
    simulator.open()
    await eventually(lambda: sim.vendor_events)


async def test_corrige_o_endereco_da_pagina(running, simulator):
    sim = simulator.sim
    await scenes.prepare(running.obs)
    await eventually(lambda: sim.input("GC (página)").settings.get("url") == layouts.gc_url())
    sim.input("GC (página)").settings["url"] = "file:///D:/pasta/antiga/gc.html"
    await running.publish()
    assert sim.input("GC (página)").settings["url"] == layouts.gc_url()


async def test_falha_no_gc_nao_atrapalha_quem_chamou(obs, simulator):
    simulator.sim.fail["CallVendorRequest"] = 600
    gc = GcPublisher(obs)
    assert await gc.publish() is False
    assert "CallVendorRequest" in gc.error
    simulator.sim.fail.clear()
    assert await gc.publish() is True and gc.error == ""


def test_pagina_ouve_o_mesmo_aviso_e_nunca_interpreta_texto_como_html():
    assert f'addEventListener("{EVENT}"' in PAGE
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write", PAGE)
    assert "http://" not in PAGE and "https://" not in PAGE  # nada da internet: funciona sem rede


def test_vinheta_cobre_a_tela_na_hora_do_corte():
    assert f'addEventListener("{WIPE_EVENT}"' in PAGE
    seconds = float(re.search(r"#train { animation: train ([\d.]+)s", PAGE).group(1))
    covered, leaving = (int(n) / 100 * seconds for n in re.search(
        r"@keyframes train {.*? (\d+)% { transform: translateX\(-40px\).*? (\d+)% { transform: translateX\(40px\)", PAGE).groups())
    assert covered + 0.2 <= WIPE_COVERS_S <= leaving - 0.3  # folga para o aviso e para o corte atrasarem


def test_pagina_nao_aparece_na_lista_de_layouts():
    assert "gc" not in layouts.available()


def test_partes_do_gc_ficam_nos_lugares_combinados():
    def box(part: str) -> dict[str, int]:
        rule = re.search(rf"#{part} {{([^}}]+)}}", PAGE).group(1)
        return {k: int(v) for k, v in re.findall(r"(left|top|width|height): (\d+)", rule)}

    ticker, clock, card = box("ticker"), box("clock"), box("card")
    assert ticker["top"] - 6 >= 1000 and ticker["top"] + ticker["height"] == 1080  # 6: a linha colorida de cima
    assert clock["left"] + clock["width"] <= 320 and clock["top"] >= 930
    assert clock["top"] + clock["height"] <= ticker["top"] - 6
    assert (card["left"], card["left"] + card["width"]) == (640, 1360)
    assert card["top"] >= 680 and card["top"] + card["height"] <= 975
