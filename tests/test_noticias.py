"""Notícias: leitura do feed, títulos, coleta (com cache e fonte reserva) e a escolha da próxima."""

from __future__ import annotations

import asyncio
import os
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app import net
from app.db.models import NewsItem
from app.db.session import db_session
from app.news import collector as news
from app.news.images import download_to_jpeg
from app.news.parser import extract_og_image, normalize_title, parse_feed
from app.timeutil import now_utc
from tests.conftest import configure, fixture_bytes
from tests.test_artes import image_bytes

FEED_URL = "https://portal.exemplo.test/category/destaques/feed"
FALLBACK_URL = "https://portal.exemplo.test/feed"


# --------------------------------------------------------------------- feed
def test_leitura_do_feed_pega_a_maior_imagem():
    first, second, third = parse_feed(fixture_bytes("destaques_feed.xml"), FEED_URL)
    assert first.guid == "https://portal.exemplo.test/?p=101"
    assert first.title.startswith("Prefeitura anuncia nova ponte sobre o rio “Cuiabá”")
    assert first.image_url == "https://portal.exemplo.test/wp-content/uploads/ponte-1024x683.jpg"
    assert "Destaques" in first.categories
    assert first.published_at.tzinfo is not None and first.published_at.hour == 14
    assert second.image_url == ""  # pixel 1x1 não é foto
    assert third.image_url == "https://portal.exemplo.test/wp-content/uploads/feira.jpg"  # lazy-load e endereço relativo


def test_foto_da_pagina():
    page = '<html><head><meta property="og:image" content="/img/capa.jpg"></head></html>'
    assert extract_og_image(page.encode(), "https://portal.exemplo.test/n") == "https://portal.exemplo.test/img/capa.jpg"


@pytest.mark.parametrize(("title", "limit", "expected"), [
    ("Prefeitura  anuncia\nnova ponte", 90, "PREFEITURA ANUNCIA NOVA PONTE"),
    ("Título com reticências [&#8230;]", 90, "TÍTULO COM RETICÊNCIAS"),
    ("Água &amp; esgoto", 90, "ÁGUA & ESGOTO"),
    ("Um título bem comprido que passa do limite definido", 30, "UM TÍTULO BEM COMPRIDO QUE..."),
    ("palavra " * 40, 45, "PALAVRA PALAVRA PALAVRA PALAVRA PALAVRA..."),
])
def test_titulo_para_a_tela(title, limit, expected):
    assert normalize_title(title, limit) == expected and len(expected) <= limit


# -------------------------------------------------------------------- coleta
def feed_server(calls: list[httpx.Request], *, main_status: int = 200) -> httpx.MockTransport:
    feed = fixture_bytes("destaques_feed.xml")

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if str(request.url) == FALLBACK_URL:
            return httpx.Response(200, content=feed)
        if main_status != 200:
            return httpx.Response(main_status)
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=feed, headers={"ETag": '"v1"'})

    return httpx.MockTransport(handler)


@pytest.fixture
def feeds(env):
    configure(feeds=[FEED_URL], feed_reserva=FALLBACK_URL, feed_reserva_categoria="destaques")


async def test_coleta_nao_baixa_de_novo_o_que_nao_mudou(feeds):
    calls: list[httpx.Request] = []
    collector = news.NewsCollector(transport=feed_server(calls))
    assert await collector.collect_once() == 3
    assert await collector.collect_once() == 0
    assert calls[-1].headers["if-none-match"] == '"v1"'
    assert collector.status.last_error == ""
    with db_session() as session:
        assert session.query(NewsItem).count() == 3


async def test_fonte_reserva_quando_a_principal_cai(feeds):
    collector = news.NewsCollector(transport=feed_server([], main_status=500))
    assert await collector.collect_once() == 2  # só as da categoria, com ou sem acento e maiúscula
    assert "reserva" in collector.status.last_source and "500" in collector.status.last_error
    with db_session() as session:
        assert not any("Feira" in n.title for n in session.query(NewsItem))


async def test_site_fora_do_ar_mantem_as_que_ja_tem(feeds):
    status = {"up": True}

    def handler(_request: httpx.Request) -> httpx.Response:
        if not status["up"]:
            raise httpx.ConnectError("sem rede")
        return httpx.Response(200, content=fixture_bytes("destaques_feed.xml"))

    collector = news.NewsCollector(transport=httpx.MockTransport(handler))
    await collector.collect_once()
    last_success = collector.status.last_success_at
    status["up"] = False
    assert await collector.collect_once() == 0
    assert "conectar" in collector.status.last_error and collector.status.last_success_at == last_success
    with db_session() as session:
        assert session.query(NewsItem).count() == 3


async def test_banco_ocupado_na_hora_de_guardar_nao_perde_a_noticia(feeds, monkeypatch):
    """A versão do feed só vale depois de guardar: senão, a próxima coleta receberia "nada mudou"."""
    collector = news.NewsCollector(transport=feed_server([]))
    with monkeypatch.context() as broken:
        broken.setattr(collector, "_store", lambda _entries: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            await collector.collect_once()
    assert await collector.collect_once() == 3


@pytest.mark.parametrize("body", ["<html><body>Site em manutenção</body></html>", ""])
async def test_pagina_que_nao_e_feed_conta_como_falha(feeds, body):
    feed = fixture_bytes("destaques_feed.xml")
    collector = news.NewsCollector(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, content=feed if str(request.url) == FALLBACK_URL else body.encode(), headers={"ETag": '"x"'})))
    assert await collector.collect_once() == 2  # veio da reserva
    assert "não é um feed" in collector.status.last_error


async def test_feed_sem_nenhuma_noticia_nao_e_falha(feeds):
    empty = '<?xml version="1.0"?><rss version="2.0"><channel><title>Destaques</title></channel></rss>'
    collector = news.NewsCollector(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=empty.encode())))
    assert await collector.collect_once() == 0
    assert collector.status.last_error == "" and "reserva" not in collector.status.last_source


async def test_um_endereco_errado_nao_impede_os_outros(feeds):
    configure(feeds=["http://[endereço errado", FEED_URL])
    collector = news.NewsCollector(transport=feed_server([]))
    assert await collector.collect_once() == 3
    assert "endereço errado" in collector.status.last_error

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    collector = news.NewsCollector(transport=httpx.MockTransport(slow))
    assert await collector.collect_once() == 0
    assert "o site não respondeu a tempo" in collector.status.last_error


# ------------------------------------------------------------------- escolha
def add_news(title: str, minutes_ago: int, *, image: str = "https://img.test/x.jpg", blocked: bool = False) -> int:
    with db_session() as session:
        item = NewsItem(guid=f"guid-{title}", title=title, link=f"https://portal.exemplo.test/{minutes_ago}",
                        published_at=now_utc() - timedelta(minutes=minutes_ago), image_url=image, blocked=blocked,
                        categories=["Destaques"])
        session.add(item)
        session.flush()
        return item.id


@pytest.fixture
def photos(monkeypatch, env) -> Path:
    async def download(url: str, dest: Path) -> Path:
        if "quebrada" in url:
            raise net.DownloadError("O site respondeu com erro 404.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"foto")
        return dest

    monkeypatch.setattr(news, "download_to_jpeg", download)
    return env.media_dir


async def chosen(media: Path) -> int:
    prepared, reason = await news.prepare_news(media)
    assert reason == "" and Path(prepared.image_path).is_file()
    return prepared.news_id


async def test_a_mais_nova_ainda_nao_exibida_hoje(photos):
    old, recent = add_news("Antiga", 60), add_news("Recente", 5)
    add_news("Bloqueada", 1, blocked=True)
    add_news("Velha demais", 60 * 30)
    assert await chosen(photos) == recent
    news.mark_shown(recent)
    assert await chosen(photos) == old
    news.mark_shown(old)
    assert await chosen(photos) == recent  # todas já foram: repete a mais nova


async def test_pula_a_que_esta_com_a_foto_quebrada(photos):
    good = add_news("Com foto boa", 30)
    broken = add_news("Foto quebrada", 2, image="https://img.test/quebrada.jpg")
    assert await chosen(photos) == good
    prepared, reason = await news.prepare_news(photos, broken)
    assert prepared is None and "erro 404" in reason


async def test_escolher_a_noticia_tem_hora_para_acabar(photos, monkeypatch):
    async def stuck(_url, _dest):
        await asyncio.Event().wait()

    monkeypatch.setattr(news, "download_to_jpeg", stuck)
    monkeypatch.setattr(news, "PREPARE_LIMIT_S", 0.05)
    add_news("Foto que nunca chega", 5)
    prepared, reason = await news.prepare_news(photos)
    assert prepared is None and "demorou demais" in reason


async def test_sem_noticia_diz_o_motivo(photos):
    prepared, reason = await news.prepare_news(photos)
    assert prepared is None and "nenhuma notícia" in reason


async def test_foto_que_so_existe_na_pagina(photos, monkeypatch):
    async def fetch(url, *, max_bytes):
        assert url == "https://portal.exemplo.test/3"
        return b'<meta property="og:image" content="/capa.jpg">'

    monkeypatch.setattr(news, "fetch_public", fetch)
    news_id = add_news("Sem foto no feed", 3, image="")
    assert await chosen(photos) == news_id
    with db_session() as session:
        assert session.get(NewsItem, news_id).image_url == "https://portal.exemplo.test/capa.jpg"


def test_fotos_antigas_saem_do_disco(env):
    folder = env.media_dir / "noticias"
    folder.mkdir(parents=True, exist_ok=True)
    for name, days in (("noticia_1_velha.jpg", 40), ("noticia_2_nova.jpg", 1), ("outra.jpg", 40)):
        (folder / name).write_bytes(b"x")
        os.utime(folder / name, (time.time() - days * 86400,) * 2)
    assert news.cleanup_media(env.media_dir, 7) == 1
    assert sorted(p.name for p in folder.iterdir()) == ["noticia_2_nova.jpg", "outra.jpg"]


# ------------------------------------------------------------------ download
async def test_foto_vem_pelo_download_seguro(tmp_path, monkeypatch):
    """O endereço da foto vem de uma página da internet: não pode abrir a rede interna em nome do servidor."""
    with pytest.raises(net.DownloadError, match="rede interna"):
        await download_to_jpeg("http://192.168.0.1/foto.jpg", tmp_path / "a.jpg")

    async def resolve(_host, _port):
        return ["2606:4700::1", "104.16.132.229"]

    monkeypatch.setattr(net, "resolve_host", resolve)
    tried = []

    def handler(request: httpx.Request) -> httpx.Response:
        tried.append(request.url.host)
        if len(tried) == 1:
            raise httpx.ConnectTimeout("este IP não atende")
        return httpx.Response(200, content=image_bytes())

    data = await net.fetch_public("https://img.exemplo.com/a.png", max_bytes=10**6, transport=httpx.MockTransport(handler))
    assert data == image_bytes() and tried == ["104.16.132.229", "2606:4700::1"]  # IPv4 antes; se falhar, o outro
