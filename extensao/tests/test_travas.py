"""Segredos mascarados e confirmação."""

import asyncio

import pytest

from obs_controller import safety


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"server": "rtmp://a/live", "key": "abc"}, {"server": "rtmp://a/live", "key": "***"}),
        ({"input": "rtsp://admin:senha@10.0.0.5/ch1"}, {"input": "rtsp://***@10.0.0.5/ch1"}),
        ({"input": "rtsp://admin:p@ssw0rd@10.0.0.5:554/ch1"}, {"input": "rtsp://***@10.0.0.5:554/ch1"}),
        ({"input": "http://admin:a/b?c#d@10.0.0.5/ch1"}, {"input": "http://***@10.0.0.5/ch1"}),
        ({"input": "rtsp://senha@10.0.0.5/ch1"}, {"input": "rtsp://***@10.0.0.5/ch1"}),
        ({"input": "rtsp://10.0.0.5/user=admin_password=abc_channel=1"}, {"input": "rtsp://10.0.0.5/user=admin_password=***"}),
        ({"url": "https://rede.exemplo.test/@radio?monkey=1"}, {"url": "https://rede.exemplo.test/@radio?monkey=1"}),
        ({"url": "srt://a:9000?mode=caller&passphrase=abc&latency=20"}, {"url": "srt://a:9000?mode=caller&passphrase=***&latency=20"}),
        ({"lista": [{"password": "x"}]}, {"lista": [{"password": "***"}]}),
        ({"key": "", "text": "e-mail: a@b.com", "key_color": 5}, {"key": "", "text": "e-mail: a@b.com", "key_color": 5}),
    ],
)
def test_mascara_segredos(value, expected):
    assert safety.mask(value) == expected


def test_reconhece_a_propria_mascara():
    for secret in ({"key": "abc"}, {"input": "rtsp://u:s@h/1"}, {"input": "rtsp://u:s@s@h/1"}, {"url": "srt://a?passphrase=abc"}):
        assert not safety.has_mask(secret)
        assert safety.has_mask(safety.mask(secret))
    assert not safety.has_mask({"text": "promoção *** imperdível"})


@pytest.fixture
def guarded():
    calls = []

    async def remove_scene(scene_name: str) -> dict:
        calls.append(scene_name)
        return {}

    fn = safety.require_confirmation(remove_scene, "APAGAR a cena {scene_name}")
    return calls, lambda **kwargs: asyncio.run(fn(**kwargs))


def test_primeiro_pergunta_depois_executa_uma_vez(guarded):
    calls, call = guarded
    assert call(scene_name="A")["pergunta"] == "Confirma APAGAR a cena A?"
    assert calls == []
    call(scene_name="A", confirmado=True)
    assert calls == ["A"]
    assert call(scene_name="A", confirmado=True)["precisa_confirmar"]  # o sim vale uma vez só
    assert calls == ["A"]


def test_confirmar_sem_perguntar_ou_para_outra_cena_nao_vale(guarded):
    calls, call = guarded
    assert call(scene_name="A", confirmado=True)["precisa_confirmar"]
    assert call(scene_name="B", confirmado=True)["precisa_confirmar"]
    assert calls == []


def test_confirmacao_vence(guarded, monkeypatch):
    calls, call = guarded
    now = [1000.0]
    monkeypatch.setattr(safety.time, "monotonic", lambda: now[0])
    call(scene_name="A")
    now[0] += safety.CONFIRM_TTL_S + 1
    assert call(scene_name="A", confirmado=True)["precisa_confirmar"]
    assert calls == []
