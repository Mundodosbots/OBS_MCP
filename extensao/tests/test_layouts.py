"""Layouts HTML: campos, imagens e endereço montado."""

import asyncio
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from obs_controller import layouts


@pytest.fixture(scope="module")
def options():
    layouts.install()
    return layouts.available()


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, kind = {"/foto": (200, "image/webp"), "/pagina": (200, "text/html")}.get(self.path, (404, "text/html"))
            self.send_response(code)
            self.send_header("content-type", kind)
            self.end_headers()
            self.wfile.write(b"dados")

        def log_message(self, *args):
            pass

    web = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=web.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{web.server_port}"
    web.shutdown()


def query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query, keep_blank_values=True).items()}


def test_layouts_do_pacote(options):
    assert options["noticia"].fields == ["titulo", "imagem", "chamada", "sem_camera"]
    assert options["noticia"].window == (1400, 694, 480, 270)
    assert options["patrocinio_card"].window is None
    for item in options.values():
        page = item.path.read_text(encoding="utf-8")
        assert '<body class="go">' in page and 'src="arte.js"' in page
        assert "innerHTML" not in page  # texto da notícia nunca vira código na página
        for name in item.fields:
            assert f'"{name}"' in page
    assert (layouts.FOLDER / "arte.js").is_file()


def test_reinstalar_atualiza_os_do_pacote_e_preserva_os_seus(options):
    mine = layouts.FOLDER / "meu.html"
    mine.write_text("meu", encoding="utf-8")
    (layouts.FOLDER / "noticia.html").write_text("velho", encoding="utf-8")
    layouts.install()
    assert mine.read_text(encoding="utf-8") == "meu"
    assert (layouts.FOLDER / "noticia.html").read_bytes() == (layouts.PACKAGED / "noticia.html").read_bytes()
    mine.unlink()


def test_acentos_e_simbolos_chegam_inteiros(options):
    title = 'Câmara aprova "R$ 5 mi" & obra #2 às 8h? <b>Sim</b> 100% + água'
    assert query(asyncio.run(layouts.url_for(options["noticia"], {"titulo": title})))["titulo"] == title


def test_imagem_do_pc_vira_endereco_de_arquivo(options, tmp_path):
    photo = tmp_path / "foto da praça.jpg"
    photo.write_bytes(b"x")
    url = asyncio.run(layouts.url_for(options["noticia"], {"imagem": str(photo)}))
    assert query(url)["imagem"] == photo.resolve().as_uri()


def test_imagem_da_internet_e_baixada_antes(options, site):
    url = asyncio.run(layouts.url_for(options["patrocinio_card"], {"logo": f"{site}/foto"}))
    saved = query(url)["logo"]
    assert saved.startswith("file:///") and saved.endswith(".webp")
    assert next((layouts.FOLDER.parent / "imagens").glob("*.webp")).read_bytes() == b"dados"


@pytest.mark.parametrize(("path", "error"), [("/pagina", "não é de uma imagem"), ("/sumiu", "Não consegui baixar")])
def test_endereco_ruim_avisa(options, site, path, error):
    with pytest.raises(ValueError, match=error):
        asyncio.run(layouts.url_for(options["noticia"], {"imagem": site + path}))


def test_pasta_dos_layouts_fica_fora_do_appdata():
    """O Claude da loja da Microsoft pode enxergar um AppData só dele; o OBS não acharia os arquivos lá."""
    env = {k: v for k, v in os.environ.items() if k != "OBS_LAYOUTS_DIR"}
    code = "from obs_controller import layouts; print(layouts.FOLDER)"
    folder = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True).stdout
    assert folder.strip() == str(Path.home() / "OBS controller" / "layouts")
