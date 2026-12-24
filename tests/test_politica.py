"""Pedidos ao OBS: só os que existem no obs-websocket, e nunca os que mostram a chave da transmissão."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.obs import policy
from app.obs.client import ObsError
from app.obs.simulator import SimulatedObs
from tests.conftest import fixture_bytes

OFFICIAL = set(fixture_bytes("pedidos_obs_websocket_5.7.4.txt").decode().split())  # GetVersion do OBS 32.2.2
SOURCES = {p: p.read_text(encoding="utf-8") for p in Path("app").rglob("*.py")}
VERBS = ("Get", "Set", "Create", "Remove", "Start", "Stop", "Toggle", "Trigger", "Save", "Call", "Open", "Press")


def used_requests() -> set[str]:
    found = {name for text in SOURCES.values() for name in re.findall(r'"([A-Z][a-z]+(?:[A-Z][A-Za-z]*)+)"', text)}
    return {name for name in found if name.startswith(VERBS)}


def test_todo_pedido_usado_existe_no_obs():
    assert used_requests() - OFFICIAL == set()
    assert {name[2:] for name in dir(SimulatedObs) if name.startswith("r_")} - OFFICIAL == set()


def test_listas_da_politica_so_tem_pedidos_que_existem():
    assert policy.FORBIDDEN - OFFICIAL == set()
    assert set(policy.HIGH_IMPACT) - OFFICIAL == set()
    assert policy.FORBIDDEN & set(policy.HIGH_IMPACT) == set()


@pytest.mark.parametrize("request_name", sorted(policy.FORBIDDEN))
def test_proibidos(request_name):
    with pytest.raises(ObsError, match="não é permitido"):
        policy.check_allowed(request_name)


def test_so_o_gc_usa_pedido_de_plugin():
    """Os outros proibidos não aparecem em lugar nenhum do código além da própria política."""
    users = {(path.name, name) for path, text in SOURCES.items() for name in policy.FORBIDDEN if f'"{name}"' in text}
    assert {user for user in users if user[0] != "policy.py"} == {("gc.py", "CallVendorRequest")}
