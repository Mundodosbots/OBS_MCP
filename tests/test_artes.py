"""Biblioteca de artes: receber arquivos, criar e ajustar, entregar ao patrocinador, e as travas de segurança."""

from __future__ import annotations

import base64
import io
import json
import re
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image
from sqlalchemy import select

from app import control, net, settings_store
from app.arts import render
from app.arts import service as arts
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.db.models import Art, AuditLog, UploadLink, User
from app.db.session import db_session
from app.obs.client import ObsError
from app.programs import items
from app.programs import service as programs
from app.screens import service as screens
from app.settings_store import RadioConfig
from app.sponsors import service as sponsors
from app.timeutil import now_utc
from app.web.deps import EXPIRED
from app.web.routes import artes
from tests.conftest import Gate, act, configure, csrf_from, eventually, make_token, make_user, prepare_obs
from tests.test_mcp import PENDING, call, text_of

SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1920 1080">{}</svg>'
HTML = {"Accept": "text/html"}


def image_bytes(size=(600, 900), color=(200, 30, 30), fmt="PNG", mode="RGB") -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, fmt)
    return out.getvalue()


def no_images(_art_id: int) -> tuple[bytes, str]:
    raise AssertionError("não devia carregar imagem")


@pytest.fixture
def agent(app_client):
    """Cliente sem login no painel e um token de superadmin para as ferramentas."""
    app_client.token = make_token(make_user("diretora", "superadmin"))
    return app_client


def ask_link(client) -> str:
    text = text_of(call(client, client.token, "pedir_imagem", {"motivo": "logo da Ótica Exemplo"}))
    return re.search(r"https?://[^/\s]+(/enviar/\S+)", text).group(1)


# ------------------------------------------------------------- download seguro
@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.9", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fe80::1",
                                "::ffff:127.0.0.1", "64:ff9b::7f00:1", "224.0.0.1", "100.64.0.1"])
def test_ip_interno_nao_e_publico(ip):
    assert not net.is_public_ip(ip)


def test_ip_da_internet_e_publico():
    assert net.is_public_ip("104.16.132.229") and net.is_public_ip("2606:4700::6810:84e5")


@pytest.mark.parametrize("url", ["http://127.0.0.1:4455/", "http://localhost/x.png", "http://[::1]/x.png",
                                 "http://192.168.0.1/x.png", "http://2130706433/x.png", "file:///C:/Windows/win.ini",
                                 "ftp://exemplo.com/x.png", "http://u:s@exemplo.com/x.png", "https://exemplo.com:4455/x.png"])
async def test_link_interno_e_recusado_sem_conectar(url):
    def handler(_request):
        raise AssertionError("não devia conectar")

    with pytest.raises(net.DownloadError):
        await net.fetch_public(url, max_bytes=1000, transport=httpx.MockTransport(handler))


async def test_download_usa_o_ip_conferido_e_confere_redirecionamento(monkeypatch):
    names = {"fotos.exemplo.com": ["104.16.132.229"], "interno.exemplo.com": ["10.0.0.9"]}

    async def resolve(host, _port):
        return names[host]

    monkeypatch.setattr(net, "resolve_host", resolve)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        if request.url.path == "/interno":
            return httpx.Response(302, headers={"Location": "https://interno.exemplo.com/x.png"})
        return httpx.Response(200, content=b"x" * 500)

    transport = httpx.MockTransport(handler)
    assert len(await net.fetch_public("https://fotos.exemplo.com/a.png", max_bytes=1000, transport=transport)) == 500
    assert seen == [("104.16.132.229", "fotos.exemplo.com", "fotos.exemplo.com")]
    with pytest.raises(net.DownloadError, match="rede interna"):
        await net.fetch_public("https://fotos.exemplo.com/interno", max_bytes=1000, transport=transport)
    with pytest.raises(net.DownloadError, match="grande demais"):
        await net.fetch_public("https://fotos.exemplo.com/a.png", max_bytes=100, transport=transport)


async def test_importar_de_um_link_publico(env, monkeypatch):
    async def fetch(_url, *, max_bytes):
        assert max_bytes == arts.MAX_FILE_BYTES
        return image_bytes()

    monkeypatch.setattr(arts, "fetch_public", fetch)
    art = await arts.add_from_url("https://fotos.exemplo.com/a.png", "Fachada", principal=SYSTEM_PRINCIPAL)
    assert (art.name, art.kind, arts.ORIGINS[art.origin]) == ("Fachada", "imagem", "Baixada de um link")


def test_anexos_da_conversa_do_chatgpt(agent, monkeypatch):
    """O ChatGPT manda o endereço de cada anexo. Um que não serve não estraga os outros."""
    async def fetch(url, *, max_bytes):  # noqa: ARG001
        if "ruim" in url:
            raise net.DownloadError("O servidor respondeu 403.")
        return image_bytes()

    monkeypatch.setattr(arts, "fetch_public", fetch)
    files = [{"download_url": f"https://files.exemplo.com/{name}?se=2026&sig=AbreOArquivo%3D", "file_id": name,
              "mime_type": "image/png", "file_name": name} for name in ("fachada.png", "ruim.png")]
    result = call(agent, agent.token, "receber_arquivos", {"arquivos": files})
    assert "'fachada'" in text_of(result) and "ruim: " in text_of(result) and "403" in text_of(result)
    assert [c["type"] for c in result["content"]] == ["text", "image"] and [a.name for a in arts.list_arts()] == ["fachada"]
    named = text_of(call(agent, agent.token, "receber_arquivos", {"arquivos": files[:1], "nome": "Loja"}))
    assert "'Loja'" in named
    refused = call(agent, agent.token, "receber_arquivos", {"arquivos": files[1:]})
    assert refused["isError"] and "pedir_imagem" in text_of(refused)
    for only_name in ("/mnt/data/fundo.png", {"download_url": "sandbox:/mnt/data/fundo.png", "file_id": "x"}):
        refused = call(agent, agent.token, "receber_arquivos", {"arquivos": [only_name]})  # uma imagem gerada que não veio
        assert refused["isError"] and "só o nome" in text_of(refused) and "colar na conversa" in text_of(refused)
    with db_session() as session:  # a assinatura do endereço é o que abre o anexo: não fica na auditoria
        rows = session.scalars(select(AuditLog).where(AuditLog.action == "receber_arquivos")).all()
        assert len(rows) == 5 and not any("AbreOArquivo" in json.dumps(row.args) for row in rows)


async def test_imagem_do_obs_so_da_internet_ou_deste_pc(env, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_file", lambda self: pytest.fail(f"não devia olhar {self}"))
    for value in ("\\\\outro-pc\\pasta\\x.png", "//outro-pc/pasta/x.png", "http://127.0.0.1:8770/logo.png"):
        with pytest.raises(ObsError):
            await control.image_file(tmp_path, value)


# ------------------------------------------------------------------------ SVG
@pytest.mark.parametrize("content", [
    '<image href="C:/Windows/Web/Wallpaper/Windows/img0.jpg" width="10" height="10"/>',
    '<image href="segredo.png" width="10" height="10"/>',
    '<image xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="file:///C:/x.png" width="10" height="10"/>',
    '<image href="http://127.0.0.1:4455/" width="10" height="10"/>',
    '<image href="data:image/svg+xml;base64,AAAA" width="10" height="10"/>',
    '<rect width="10" height="10" style="fill:url(C:/x.svg#a)"/>',
    '<rect width="10" height="10" fill="url(\'http://x/y#a\')"/>',
    "<style>@import 'C:/x.css';</style>",
    "<script>1</script>",
    "<foreignObject/>",
    '<g id="a"/><use href="#a"/>',
    '<svg width="1" height="1"/>',
    '<x:rect xmlns:x="http://outro" width="1"/>',
])
def test_svg_com_referencia_externa_ou_elemento_proibido(content):
    with pytest.raises(render.RenderError):
        render.prepare_svg(SVG.format(content), no_images)


@pytest.mark.parametrize("svg", [
    '<!DOCTYPE svg [<!ENTITY a "b">]>' + SVG.format("&a;"), "<html/>", "não é svg", '<svg width="10" height="10"/>',
    SVG.format("<g/>" * (render.MAX_ELEMENTS + 1))])
def test_svg_invalido(svg):
    with pytest.raises(render.RenderError):
        render.prepare_svg(svg, no_images)


def test_desenho_sai_em_1920x1080_com_texto_e_imagem():
    photo = image_bytes((300, 300), (0, 0, 255))
    svg = SVG.format('<rect width="1920" height="1080" fill="#ff0000"/>'
                     '<image href="arte:7" x="0" y="0" width="960" height="1080" preserveAspectRatio="xMidYMid slice"/>'
                     '<text x="1000" y="500" font-family="Arial" font-size="200" fill="#ffffff">Ação</text>')
    png = render.render_svg(render.prepare_svg(svg, lambda art_id: (photo, "image/png") if art_id == 7 else None))
    img = Image.open(io.BytesIO(png)).convert("RGB")
    assert img.size == (1920, 1080)
    assert img.getpixel((400, 500)) == (0, 0, 255) and img.getpixel((1800, 1000)) == (255, 0, 0)
    assert (255, 255, 255) in {c for _, c in img.crop((1000, 300, 1500, 520)).getcolors(100_000)}


def test_desenho_travado_e_interrompido(monkeypatch):
    monkeypatch.setattr(render, "RENDER_TIMEOUT_S", 0.001)
    with pytest.raises(render.RenderError, match="demorou demais"):
        render.render_svg(SVG.format("<rect/>"))


@pytest.mark.parametrize(("framing", "corner"), [("preencher", (200, 30, 30)), ("fundo_cor", (0, 255, 0))])
def test_ajustar_imagem_em_pe_para_a_tela(framing, corner):
    img = Image.open(io.BytesIO(render.adjust_image(image_bytes(), framing=framing, color="#00ff00")))
    assert img.size == (1920, 1080) and img.getpixel((5, 5)) == corner and img.getpixel((960, 540)) == (200, 30, 30)


def test_fundo_desfocado_mostra_a_imagem_inteira():
    img = Image.open(io.BytesIO(render.adjust_image(image_bytes())))
    red, *_ = img.getpixel((5, 5))
    assert img.size == (1920, 1080) and 60 < red < 160 and img.getpixel((960, 540)) == (200, 30, 30)


def test_previa_cabe_no_limite_do_claude(tmp_path):
    Image.effect_noise((1920, 1080), 120).convert("RGB").save(tmp_path / "ruido.png")
    assert len(render.preview_jpeg(tmp_path / "ruido.png")) <= 90_000


# ------------------------------------------------------------------- arquivos
async def test_formatos_recebidos(env):
    async def add(data: bytes):
        return await arts.add_file(data, "Teste", principal=SYSTEM_PRINCIPAL)

    received = [await add(data) for data in (
        image_bytes(fmt="JPEG"), image_bytes((50, 50), (0, 0, 0, 0), mode="RGBA"),
        b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64, b"\x00\x00\x00\x14ftypqt  " + b"\x00" * 64)]
    assert [Path(a.file_path).suffix for a in received] == [".jpg", ".png", ".mp4", ".mov"]
    assert [a.kind for a in received] == ["imagem", "imagem", "video", "video"]
    for data, message in ((b"\x00\x00\x00\x18ftypheic" + b"\x00" * 64, "HEIC"), (b"MZ" + b"\x00" * 64, "Não reconheci"),
                          (SVG.format("").encode(), "Não reconheci"), (b"", "vazio")):
        with pytest.raises(arts.ArtError, match=message):
            await add(data)


# ------------------------------------------------------------- fluxo completo
def test_do_link_de_envio_ate_o_ar(agent):
    """O caminho todo, como o Claude faz: pede a foto, cria a arte, o usuário aprova e ela vai ao ar."""
    path = ask_link(agent)
    page = agent.get(path, headers=HTML)
    assert page.status_code == 200 and "logo da Ótica Exemplo" in page.text and "Sair" not in page.text
    sent = agent.post(path, files={"arquivo": ("fachada.jpg", image_bytes(fmt="JPEG"), "image/jpeg")}, headers=HTML)
    assert sent.status_code == 200 and "Recebido" in sent.text

    listed = call(agent, agent.token, "listar_artes")["structuredContent"]["artes"]
    assert [(a["nome"], a["origem"]) for a in listed] == [("fachada", "Enviada")]
    svg = SVG.format(f'<image href="arte:{listed[0]["id"]}" width="1920" height="1080" preserveAspectRatio="xMidYMid slice"/>'
                     '<text x="100" y="900" font-size="120" fill="#fff">30% de desconto</text>')
    created = call(agent, agent.token, "criar_arte", {"nome": "Ótica Exemplo 30%", "svg": svg})
    assert not created.get("isError"), text_of(created)
    images = [c for c in created["content"] if c["type"] == "image"]
    assert len(images) == 1 and Image.open(io.BytesIO(base64.b64decode(images[0]["data"]))).size == (1280, 720)
    art_id = created["structuredContent"]["arte"]["id"]
    assert "30% de desconto" in text_of(call(agent, agent.token, "ver_arte", {"id": art_id, "com_svg": True}))

    call(agent, agent.token, "cadastrar_patrocinador", {"nome": "Ótica Exemplo", "tipo_material": "arquivo", "ativo": True})
    sponsor = sponsors.list_sponsors()[0]
    assert sponsor.active is False and sponsors.next_in_rotation() is None  # ainda sem arte
    args = {"arte_id": art_id, "patrocinador_id": sponsor.id}
    pending = text_of(call(agent, agent.token, "usar_arte_no_patrocinador", args | {"confirmado": True}))
    assert PENDING in pending and "aprovada" in pending and sponsors.get_sponsor(sponsor.id).file_path == ""
    assert "rodízio" in text_of(call(agent, agent.token, "usar_arte_no_patrocinador", args | {"confirmado": True}))
    sponsor = sponsors.next_in_rotation()
    assert sponsor.name == "Ótica Exemplo" and Path(sponsor.file_path).is_file()

    prepare_obs(agent)
    configure(transicao_entrada={"tipo": "cut"}, transicao_saida={"tipo": "cut"})
    engine = agent.services.engine
    gate = engine.airing.sleep = Gate()
    assert not call(agent, agent.token, "inserir_patrocinador_agora").get("isError")
    agent.portal.call(eventually, lambda: gate.waiting)
    assert agent.sim.on_screen == "PATROCINIO AUTO"
    assert sponsor.file_path in {i.settings.get("file") for i in agent.sim.inputs.values()}
    agent.portal.call(gate.release)
    agent.portal.call(eventually, lambda: not engine.busy)


def test_auditoria_nao_guarda_o_link_de_envio(agent):
    code = ask_link(agent).rsplit("/", 1)[1]
    agent.post(f"/enviar/{code}", files={"arquivo": ("a.png", image_bytes(), "image/png")})
    with db_session() as session:
        rows = session.scalars(select(AuditLog)).all()
        dump = json.dumps([[r.action, r.args, r.detail] for r in rows], ensure_ascii=False)
        assert [r.username for r in rows if r.action == "enviar_arte"] == ["diretora"]
    assert "pedir_imagem" in dump and code not in dump


def test_link_aceita_curl_e_responde_json(agent):
    response = agent.post(ask_link(agent), files=[("arquivo", ("a.png", image_bytes(), "image/png")),
                                                  ("arquivo", ("virus.exe", b"MZ" + b"\x00" * 50, "image/png"))])
    body = response.json()
    assert response.status_code == 200 and [a["nome"] for a in body["recebidos"]] == ["a"]
    assert len(body["erros"]) == 1 and body["erros"][0].startswith("virus:")


def test_link_vencido_lotado_ou_de_usuario_sem_permissao(agent):
    png = {"arquivo": ("a.png", image_bytes(), "image/png")}
    assert agent.post("/enviar/inventado-" + "x" * 30, files=png).status_code == 404

    def change(model, **values):
        with db_session() as session:
            row = session.scalar(select(model).order_by(model.id.desc()))
            for key, value in values.items():
                setattr(row, key, value)

    path = ask_link(agent)
    assert agent.post(path, files=png).status_code == 200
    change(UploadLink, file_count=arts.LINK_MAX_FILES)
    assert agent.post(path, files=png).status_code == 404
    path = ask_link(agent)
    change(UploadLink, expires_at=now_utc() - timedelta(seconds=1))
    assert agent.get(path).status_code == 404 and agent.post(path, files=png).status_code == 404
    path = ask_link(agent)
    change(User, role="operador", permissions=["ver_estado"])
    assert agent.post(path, files=png).status_code == 404
    change(User, role="superadmin", active=False)
    assert agent.post(path, files=png).status_code == 404
    assert len(arts.list_arts()) == 1


def test_envio_grande_demais_e_recusado(agent, monkeypatch):
    monkeypatch.setattr(arts, "MAX_FILE_BYTES", 2000)
    path, big = ask_link(agent), 1024 * 1024 + 5000  # 1 MB é a folga dos cabeçalhos do formulário
    sent = agent.post(path, files={"arquivo": ("a.png", b"x" * big, "image/png")})
    assert sent.status_code == 400 and "grande demais" in sent.json()["erros"][0]

    def chunks():  # sem Content-Length
        yield b'--lim\r\nContent-Disposition: form-data; name="arquivo"; filename="a.png"\r\n\r\n'
        for _ in range(12):
            yield b"x" * 100_000
        yield b"\r\n--lim--\r\n"

    response = agent.post(path, content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=lim"})
    assert response.status_code == 400 and "grande demais" in response.json()["erros"][0]
    assert arts.list_arts() == []


def test_link_para_ver_a_arte(agent):
    agent.post(ask_link(agent), files={"arquivo": ("a.png", image_bytes(), "image/png")})
    link = call(agent, agent.token, "ver_arte", {"id": 1})["structuredContent"]["link_para_ver"]
    path = "/ver-arte/" + link.rsplit("/", 1)[1]
    assert agent.get(path).headers["content-type"] == "image/jpeg"
    art_id, expires, signature = path.rsplit("/", 1)[1].split("-")
    for code in (f"2-{expires}-{signature}", f"{art_id}-{int(expires) + 1}-{signature}", f"{art_id}-1-{signature}", "x"):
        assert agent.get(f"/ver-arte/{code}").status_code == 404


def test_ferramentas_de_arte_exigem_permissao(agent):
    token = make_token(make_user("operador1", "operador", ["ver_estado", "textos_imagens"]))
    for name, args in (("pedir_imagem", {}), ("listar_artes", {}), ("criar_arte", {"nome": "x", "svg": SVG.format("")})):
        result = call(agent, token, name, args)
        assert result["isError"] and "Sem permissão" in text_of(result)


def test_arte_da_biblioteca_numa_fonte_de_imagem(agent):
    agent.sim.add_input("Foto", "image_source", agent.sim.scene("CAM FRENTE"), file="")
    agent.post(ask_link(agent), files={"arquivo": ("a.png", image_bytes(), "image/png")})
    result = call(agent, agent.token, "definir_imagem", {"fonte": "Foto", "imagem": "arte:1"})
    assert not result.get("isError"), text_of(result)
    copied = Path(agent.sim.input("Foto").settings["file"])
    arts.delete_art(1)
    assert copied.is_file()  # a que está no OBS não some junto
    for bad in ("arte:1", "arte:abc"):
        assert call(agent, agent.token, "definir_imagem", {"fonte": "Foto", "imagem": bad})["isError"]


# --------------------------------------------------------------------- painel
def test_tela_de_artes(panel):
    files = {"arquivo": ("Logo Exemplo.png", image_bytes((50, 50), (0, 0, 0, 0), mode="RGBA"), "image/png")}
    assert EXPIRED in panel.post("/artes/enviar", files=files).text  # sem o código do formulário
    assert arts.list_arts() == []
    assert act(panel, "/artes/enviar", files=files) == "ok: Recebido: Logo Exemplo."
    assert "Logo Exemplo" in panel.get("/artes").text
    assert panel.get("/artes/1/miniatura").headers["content-type"] == "image/jpeg"
    assert panel.get("/artes/1/arquivo").headers["content-type"] == "image/png"
    assert "/enviar/" in panel.post("/artes/link", data={"csrf": csrf_from(panel.get("/artes").text)}).text

    sponsor = sponsors.create_sponsor({"name": "Ótica Exemplo", "material_type": "card"})
    assert act(panel, "/artes/1/usar", {"patrocinador": str(sponsor.id), "como": "logo"}).startswith("ok")
    stored = Path(arts.get_art(1).file_path)
    assert act(panel, "/artes/1/excluir").startswith("ok")
    assert arts.list_arts() == [] and not stored.exists()
    assert Path(sponsors.get_sponsor(sponsor.id).logo_path).is_file()


def test_arte_em_uso_nao_e_apagada(panel):
    """A tela lê a imagem na biblioteca: apagada, ficaria um buraco no ar."""
    token = make_token(1)

    def add(name: str) -> int:
        return arts._store(image_bytes(), name, origin="enviada", principal=SYSTEM_PRINCIPAL).id

    free, on_screen, of_item, of_program, logo = (add(name) for name in ("Livre", "Fundo", "Produto", "Feira", "Marca"))
    screen = screens.create("Ao vivo", html=f'<img src="arte:{on_screen}">')
    items.save([(None, {"list_name": "produtos", "title": "Mel", "image_id": of_item})])
    programs.save(None, {"name": "Feira", "image_id": of_program})
    settings_store.save(settings_store.KEY_RADIO, RadioConfig(logo=logo))
    for number, place in ((on_screen, "a tela 'Ao vivo'"), (of_item, "o item 'Mel'"), (of_program, "o programa 'Feira'"),
                          (logo, "o logo da rádio")):
        refused = call(panel, token, "remover_arte", {"id": number})
        assert refused["isError"] and f"está em uso: {place}" in text_of(refused)  # antes de perguntar
        assert act(panel, f"/artes/{number}/excluir").startswith("erro") and arts.get_art(number)
    screens.save_version(screen.id, "<p>sem imagem</p>")
    assert act(panel, f"/artes/{on_screen}/excluir").startswith("ok")
    assert PENDING in text_of(call(panel, token, "remover_arte", {"id": free}))
    assert "excluída" in text_of(call(panel, token, "remover_arte", {"id": free, "confirmado": True}))
    assert {art.id for art in arts.list_arts()} == {of_item, of_program, logo}


async def test_o_que_falta_para_a_arte_aparecer(env):
    """A resposta diz o que ainda impede de aparecer: desativado, ou só dos cards."""
    art = arts._store(image_bytes(), "Oferta", origin="criada", principal=SYSTEM_PRINCIPAL).id
    sponsor = sponsors.create_sponsor({"name": "Mercado Exemplo", "active": False}).id
    assert "desativado" in await arts.use_in_sponsor(art, sponsor, as_logo=True)
    assert "entra no rodízio" in await arts.use_in_sponsor(art, sponsor)
    sponsors.update_sponsor(sponsor, {"on_full": False})
    assert "só dos cards" in await arts.use_in_sponsor(art, sponsor)
    assert (await arts.use_in_sponsor(art, sponsor, as_logo=True)).endswith("'Mercado Exemplo'.")


def test_artes_antigas_ficam_na_pagina_seguinte(panel, monkeypatch):
    monkeypatch.setattr(artes, "ARTS_PAGE", 2)
    with db_session() as session:
        session.add_all(Art(name=f"Arte {n}", kind="imagem", origin="enviada", file_path="") for n in range(1, 4))
    newest, oldest = panel.get("/artes").text, panel.get("/artes?pagina=2").text
    assert "Arte 3" in newest and "Arte 1" not in newest and 'href="/artes?pagina=2"' in newest
    assert "Arte 1" in oldest and "Arte 2" not in oldest and 'href="/artes?pagina=1"' in oldest and "pagina=3" not in oldest
