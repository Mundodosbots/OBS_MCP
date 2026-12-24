"""Configurações guardadas no banco: um valor inválido não derruba (nem apaga) os outros."""

from __future__ import annotations

import logging
from contextlib import contextmanager

import pytest
from pydantic import ValidationError

from app import ops, settings_store
from app.settings_store import KEY_AUTOMATION, KEY_GC, KEY_ROLES, KEY_SYSTEM, AutomationConfig, SystemConfig
from app.validation import explain
from tests.conftest import eventually

# Configuração de verdade com campos que esta versão não aceita (banco mexido à mão, volta de versão...)
MIXED = {"bloco_minutos": 500, "noticia_offset_min": 3, "patrocinador_offset_min": 6,
         "transicao_entrada": {"tipo": "cut", "duracao_ms": 900}, "transicao_saida": {"tipo": "explosão", "duracao_ms": 800}}


def test_campo_invalido_nao_derruba_os_outros(env):
    settings_store.set_raw(KEY_AUTOMATION, MIXED)
    cfg = settings_store.automation()
    assert (cfg.noticia_offset_min, cfg.patrocinador_offset_min, cfg.transicao_entrada.duracao_ms) == (3, 6, 900)
    # de dentro de um campo sai só o que não vale
    assert (cfg.transicao_saida.tipo, cfg.transicao_saida.duracao_ms) == ("fade", 800)
    assert cfg.bloco_minutos == AutomationConfig().bloco_minutos
    assert settings_store.get_raw(KEY_AUTOMATION) == MIXED  # ler não grava nada


@pytest.mark.parametrize(("key", "raw", "ok"), [
    (KEY_ROLES, {"cameras": [{"nome": 7}, {"nome": "CAM FRENTE"}, "?"], "camera_padrao": {"nome": "CAM FRENTE"}},
     lambda: [c.nome for c in settings_store.roles().cameras] == ["", "CAM FRENTE"]
     and settings_store.roles().camera_padrao.nome == "CAM FRENTE"),
    (KEY_GC, {"programa": "Manhã Total", "relogio": "talvez"},
     lambda: settings_store.gc().programa == "Manhã Total" and settings_store.gc().relogio is True),
    (KEY_SYSTEM, {"obs_port": 99999, "obs_host": "192.168.0.10"},
     lambda: settings_store.system().obs_host == "192.168.0.10" and settings_store.system().obs_port is None),
    (KEY_AUTOMATION, ["nada a ver"], lambda: settings_store.automation() == AutomationConfig()),
])
def test_vale_para_todas_as_partes(env, key, raw, ok):
    settings_store.set_raw(key, raw)
    assert ok()
    assert settings_store.problems()


def test_avisa_uma_vez_no_log_sem_mostrar_o_valor(env, caplog):
    settings_store.set_raw(KEY_SYSTEM, {"obs_password": {"segredo": "nao-pode-vazar"}})
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            settings_store.system()
    assert len([r for r in caplog.records if "obs_password" in r.getMessage()]) == 1
    assert "nao-pode-vazar" not in caplog.text and "nao-pode-vazar" not in str(settings_store.problems())


def test_salvar_outra_parte_mantem_o_que_estava_guardado(env):
    settings_store.set_raw(KEY_AUTOMATION, MIXED)
    ops.configure_automation({"noticia_offset_min": 4})
    stored = settings_store.get_raw(KEY_AUTOMATION)
    assert (stored["noticia_offset_min"], stored["bloco_minutos"], stored["transicao_saida"]) == (
        4, 500, MIXED["transicao_saida"])
    assert settings_store.problems() == ["Automação: transicao_saida.tipo", "Automação: bloco_minutos"]
    ops.configure_automation({"bloco_minutos": 10, "transicao_saida": {"tipo": "cut"}})
    assert settings_store.problems() == []
    assert settings_store.automation().transicao_saida.tipo == "cut"


async def test_sincronia_das_cenas_nao_apaga_o_guardado(obs):
    """O sistema regrava as câmeras sozinho quando as cenas mudam: um campo inválido não pode virar o padrão."""
    cameras = [{"nome": "CAM FRENTE"}, {"nome": 7}]
    settings_store.set_raw(KEY_ROLES, {"cameras": cameras, "camera_padrao": {"nome": "CAM FRENTE"}})
    await obs.call("CreateScene", sceneName="Cena nova")
    await eventually(lambda: settings_store.roles().camera_padrao.uuid)
    assert settings_store.get_raw(KEY_ROLES)["cameras"] == cameras


def test_leitura_que_demora_nao_desfaz_uma_gravacao(env, monkeypatch):
    settings_store.set_raw("chave", "antigo")
    settings_store.clear_cache()
    original, written = settings_store.db_session, []

    @contextmanager
    def slow():
        with original() as session:
            yield session
        if not written:  # outra tarefa grava entre a leitura do banco e a guarda no cache
            written.append(True)
            settings_store.set_raw("chave", "novo")

    monkeypatch.setattr(settings_store, "db_session", slow)
    settings_store.get_raw("chave")
    assert settings_store.get_raw("chave") == "novo"


@pytest.mark.parametrize("host", ["192.168.0.10:4455", "http://192.168.0.10", "pc da rádio", "a/b", "::1", "[::1"])
def test_endereco_do_obs_escrito_errado_e_recusado(host):
    with pytest.raises(ValidationError) as error:
        SystemConfig(obs_host=host)
    assert "sem http:// e sem a porta" in explain(error.value) and "Value error" not in explain(error.value)


@pytest.mark.parametrize("host", ["", "127.0.0.1", " pc-do-obs ", "obs.local", "[::1]"])
def test_enderecos_do_obs_que_valem(host):
    assert SystemConfig(obs_host=host).obs_host == host.strip()
