"""Pedidos ao OBS: só os que existem no obs-websocket, e nunca os que mostram a chave da transmissão."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.obs import policy
from app.obs.client import ObsError
from app.obs.simulator import SimulatedObs
from app.redact import has_hidden, mask_credentials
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


@pytest.mark.parametrize("password", ["segredo", "radio@99", "p@ssw0rd", "ab/cd", "ab/cd@ef", "ab?cd#ef"])
@pytest.mark.parametrize("scheme", ["rtsp", "http", "https", "srt"])
def test_senha_de_camera_ip_some_do_endereco(scheme, password):
    shown = mask_credentials(f"Câmera {scheme}://admin:{password}@192.0.2.9:554/ch1 ligada")
    assert shown.startswith("Câmera ") and "192.0.2.9:554" in shown and shown.endswith(" ligada") and has_hidden(shown)
    assert not any(piece in shown for piece in re.split("[@/?#]", password) if len(piece) > 1)


def test_endereco_sem_senha_fica_inteiro():
    for address in ("https://rede.exemplo.test/@radio", "http://192.0.2.9:8080/video", "contato: a@exemplo.test"):
        assert mask_credentials(address) == address


def test_so_o_gc_usa_pedido_de_plugin():
    """Os outros proibidos não aparecem em lugar nenhum do código além da própria política."""
    users = {(path.name, name) for path, text in SOURCES.items() for name in policy.FORBIDDEN if f'"{name}"' in text}
    assert {user for user in users if user[0] != "policy.py"} == {("gc.py", "CallVendorRequest")}
