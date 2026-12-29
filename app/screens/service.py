"""Telas em HTML que aparecem no OBS por uma fonte "Navegador": cadastro, versões e o que a página pode ter.

Cada gravação vira um arquivo novo em media/telas/<número>/, e dá para voltar a qualquer versão guardada. O OBS nunca abre
esse arquivo direto do disco: uma página aberta assim poderia ler outros arquivos do PC. Quem entrega a página é o
app/screens/server.py, num endereço separado do painel e sem acesso a ele.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, select

from app import settings_store
from app.config import get_settings
from app.db.models import Art, Screen, ScreenVersion
from app.db.session import db_session
from app.obs.resolver import fold
from app.redact import HIDDEN

MAX_HTML = 1_000_000  # letras; imagem e vídeo entram pela biblioteca, não dentro do HTML
KEEP_VERSIONS = 30
HOST = "telas.localhost"  # o navegador do OBS resolve qualquer nome terminado em .localhost para este PC
TEMPLATES = Path(__file__).resolve().parents[2] / "layouts" / "telas"  # modelos prontos
FONT_SITES = ("https://fonts.googleapis.com", "https://fonts.gstatic.com")

_ART = re.compile(r"\barte:(\d{1,9})\b")
_WINDOW = re.compile(r"""<meta\s[^>]*name=["']janela["'][^>]*>""", re.IGNORECASE)
_ABOUT = re.compile(r'<meta name="descricao" content="([^"]*)"')
_CONTENT = re.compile(r"""content=["']([^"']*)["']""", re.IGNORECASE)
_OUTSIDE = re.compile(
    r"""(?:\b(?:src|srcset|poster)\s*=\s*["']?|<link\b[^>]*?\bhref\s*=\s*["']?|url\(\s*["']?|@import\s+["']|"""
    r"""\b(?:fetch|import|EventSource|WebSocket)\(\s*["'`])\s*((?:(?:https?|wss?):)?//[^\s"'`<>)]+)""", re.IGNORECASE)
_PLACES = [re.compile(pattern, re.IGNORECASE) for pattern in (r"<head\b[^>]*>", r"<html\b[^>]*>", r"^\s*<!doctype[^>]*>")]


class ScreenError(ValueError):
    """Mensagem amigável (pt-BR)."""


Box = tuple[int, int, int, int]  # x, y, largura, altura


@dataclass(frozen=True)
class Checked:
    """HTML pronto para guardar, os lugares que ele reserva para a câmera e o que não vai funcionar nele."""

    html: str
    windows: list[Box]
    warnings: list[str]


@dataclass(frozen=True)
class Change:
    """Troca de um trecho do HTML."""

    old: str
    new: str
    everywhere: bool = False


# ------------------------------------------------------------------ conferência
def _clean(html: str) -> str:
    return html.replace("\r\n", "\n").removeprefix("\ufeff").strip()


def windows(html: str) -> list[Box]:
    """Lugares da câmera, declarados na página: <meta name="janela" content="x,y,largura,altura">."""
    found = []
    for tag in _WINDOW.findall(html):
        content = _CONTENT.search(tag)
        numbers = [part.strip() for part in content[1].split(",")] if content else []
        if len(numbers) != 4 or not all(re.fullmatch(r"\d{1,5}", n) for n in numbers) or "0" in numbers[2:]:
            raise ScreenError('A moldura da câmera precisa ser assim: <meta name="janela" content="x,y,largura,altura">, '
                              "só com números inteiros.")
        found.append(tuple(int(n) for n in numbers))
    return found


def art_ids(text: str) -> set[int]:
    return {int(number) for number in _ART.findall(text)}


def allowed_sites() -> list[str]:
    return [*FONT_SITES, *settings_store.screens().sites]


def outside_addresses(html: str) -> list[str]:
    """Endereços de fora que a página pede e que a regra de segurança bloqueia."""
    allowed = {urlsplit(site).netloc for site in allowed_sites()}
    return sorted({address for address in _OUTSIDE.findall(html)
                   if urlsplit(address if "://" in address else f"https:{address}").netloc.lower() not in allowed})


def check(html: str) -> Checked:
    html = _clean(html)
    if "<" not in html:
        raise ScreenError("Mande o HTML completo da tela, com o CSS e o JavaScript dentro.")
    if len(html) > MAX_HTML:
        raise ScreenError(f"HTML grande demais: o máximo é {MAX_HTML:,} letras.".replace(",", ".") +
                          " Tire imagens embutidas: mande para a biblioteca e use arte:número.")
    if HIDDEN in html:
        raise ScreenError(f"Há um '{HIDDEN}' no HTML, posto no lugar de algo parecido com uma senha. Escreva o texto certo.")
    wanted = art_ids(html)
    with db_session() as session:
        missing = wanted - set(session.scalars(select(Art.id).where(Art.id.in_(wanted))))
    if missing:
        raise ScreenError(f"A tela usa artes que não estão na biblioteca: {', '.join(f'arte:{n}' for n in sorted(missing))}.")
    warnings = []
    if blocked := outside_addresses(html):
        shown = ", ".join(address[:120] for address in blocked[:5]) + (" e outros" if len(blocked) > 5 else "")
        warnings.append(f"Endereços de fora que não vão carregar: {shown}. Imagem e vídeo: traga com importar_arte_url e "
                        "use arte:número. Outro caso: um administrador pode liberar o site em liberar_site_nas_telas.")
    return Checked(html, windows(html), warnings)


def edited(html: str, changes: list[Change]) -> str:
    """O HTML com os trechos trocados. Um trecho que não existe, ou que serve para mais de um lugar, cancela tudo."""
    for number, change in enumerate(changes, 1):
        old, new = change.old.replace("\r\n", "\n"), change.new.replace("\r\n", "\n")
        count = html.count(old) if old else 0
        if not count:
            raise ScreenError(f"Troca {number}: não achei este trecho na tela: «{old[:100]}». Nada foi mudado. Veja o HTML "
                              "atual em ver_tela.")
        if count > 1 and not change.everywhere:
            raise ScreenError(f"Troca {number}: o trecho «{old[:100]}» aparece {count} vezes. Nada foi mudado. Mande um "
                              "pedaço maior, que só exista uma vez, ou use todas=true.")
        html = html.replace(old, new)
    return html


# ---------------------------------------------------------------------- consulta
def list_screens() -> list[Screen]:
    with db_session() as session:
        return list(session.scalars(select(Screen).order_by(Screen.name)))


def get(screen_id: int) -> Screen | None:
    with db_session() as session:
        return session.get(Screen, screen_id)


def templates() -> dict[str, str]:
    """Modelos prontos: nome e para que serve, escrito no próprio HTML."""
    return {path.stem: found[1] if (found := _ABOUT.search(path.read_text(encoding="utf-8"))) else ""
            for path in sorted(TEMPLATES.glob("*.html"))}


def template(name: str) -> str | None:
    return (TEMPLATES / f"{fold(name)}.html").read_text(encoding="utf-8") if fold(name) in templates() else None


def by_name(name: str) -> Screen | None:
    return next((s for s in list_screens() if fold(s.name) == fold(name)), None)


def find(ref: str) -> Screen:
    """Pelo número, pelo nome ou por um pedaço do nome que só exista em uma."""
    text, options = ref.strip(), list_screens()
    if not text:
        raise ScreenError("Diga qual tela.")
    for match in ([s for s in options if str(s.id) == text], [s for s in options if fold(s.name) == fold(text)],
                  [s for s in options if fold(text) in fold(s.name)]):
        if len(match) == 1:
            return match[0]
        if match:
            raise ScreenError(f"'{text}' serve para mais de uma tela: {', '.join(repr(s.name) for s in match[:8])}.")
    names = ", ".join(repr(s.name) for s in options) or "nenhuma ainda"
    raise ScreenError(f"Não existe a tela '{text}'. Telas: {names}.")


def versions(screen_id: int) -> list[ScreenVersion]:
    """Da mais nova para a mais antiga."""
    with db_session() as session:
        return list(session.scalars(select(ScreenVersion).where(ScreenVersion.screen_id == screen_id)
                                    .order_by(ScreenVersion.number.desc())))


def _folder(screen_id: int) -> Path:
    return get_settings().media_dir / "telas" / str(screen_id)


def html_of(screen: Screen, number: int | None = None) -> str:
    number = number or screen.version
    try:
        return (_folder(screen.id) / f"{number}.html").read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        kept = ", ".join(str(v.number) for v in versions(screen.id)) or "nenhuma"
        raise ScreenError(f"A versão {number} da tela '{screen.name}' não está guardada. Versões: {kept}.") from exc


def address(screen: Screen) -> str:
    """O que vai na fonte do OBS. O endereço não muda com a versão: a própria página percebe a nova e se recarrega."""
    return screen.url or f"http://{HOST}:{get_settings().port}/{screen.id}"


# ---------------------------------------------------------------------- gravação
def _write(session, screen: Screen, html: str, by: str, note: str) -> None:  # noqa: ANN001
    screen.version += 1
    path = _folder(screen.id) / f"{screen.version}.html"
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".parcial")
    partial.write_text(html, encoding="utf-8", newline="\n")
    partial.replace(path)
    session.add(ScreenVersion(screen_id=screen.id, number=screen.version, note=note[:300], created_by=by[:64]))
    session.flush()
    old = session.scalars(select(ScreenVersion).where(ScreenVersion.screen_id == screen.id)
                          .order_by(ScreenVersion.number.desc()).offset(KEEP_VERSIONS))
    for version in list(old):
        (_folder(screen.id) / f"{version.number}.html").unlink(missing_ok=True)
        session.delete(version)


def create(name: str, *, html: str = "", url: str = "", by: str = "", **options: Any) -> Screen:
    """`html` já conferido por `check`, ou `url` de uma página de fora."""
    if by_name(name):
        raise ScreenError(f"Já existe uma tela chamada '{name}'.")
    with db_session() as session:
        screen = Screen(**{"texts": {}, **options}, name=name, url=url, version=0, created_by=by[:64])
        session.add(screen)
        session.flush()
        if html:
            _write(session, screen, html, by, "primeira versão")
        return screen


def save_version(screen_id: int, html: str, *, by: str = "", note: str = "") -> Screen:
    with db_session() as session:
        screen = session.get(Screen, screen_id)
        screen.url = ""
        _write(session, screen, html, by, note)
        return screen


def drop_version(screen_id: int, number: int, back_to: int) -> None:
    """Desfaz uma gravação que não chegou ao OBS."""
    with db_session() as session:
        session.execute(delete(ScreenVersion).where(ScreenVersion.screen_id == screen_id, ScreenVersion.number == number))
        session.get(Screen, screen_id).version = back_to
    (_folder(screen_id) / f"{number}.html").unlink(missing_ok=True)


def update(screen_id: int, **fields: object) -> Screen:
    with db_session() as session:
        screen = session.get(Screen, screen_id)
        for key, value in fields.items():
            setattr(screen, key, value)
        return screen


def remove(screen_id: int) -> None:
    with db_session() as session:
        session.execute(delete(Screen).where(Screen.id == screen_id))
    shutil.rmtree(_folder(screen_id), ignore_errors=True)


def using_art(art_id: int) -> list[str]:
    """Telas que mostram esta arte na versão que está valendo."""
    return [screen.name for screen in list_screens() if screen.version and art_id in art_ids(html_of(screen))]


# ------------------------------------------------------------------------ página
# A troca para uma versão nova é uma passagem suave, em vez de a tela piscar no ar.
_STYLE = ("html,body{margin:0;overflow:hidden}[hidden]{display:none!important}@view-transition{navigation:auto}"
          "::view-transition-group(root){animation-duration:.5s}")


def page(screen: Screen, data: dict[str, Any]) -> str:
    """O HTML como o OBS recebe: com os dados e o vivo.js na frente dos scripts da página, e as artes no lugar."""
    html = _ART.sub(r"/midia/\1", html_of(screen))
    style = _STYLE if screen.transparent else f"{_STYLE}html{{background:#000}}"
    first = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")  # nenhum texto fecha o script antes da hora
    own = f'data-tela="{screen.id}" data-versao="{screen.version}" data-fuso="{escape(get_settings().timezone)}"'
    start = (f'<meta charset="utf-8"><style>{style}</style><script type="application/json" id="vivo-dados">{first}</script>'
             f'<script src="/vivo.js" {own}{" data-som" if screen.sound else ""}></script>')
    place = next((match.end() for pattern in _PLACES if (match := pattern.search(html))), 0)
    html = html[:place] + start + html[place:]
    return html if _PLACES[2].match(html) else f"<!DOCTYPE html>{html}"
