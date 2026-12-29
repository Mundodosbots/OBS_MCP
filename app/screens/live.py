"""O que as telas mostram ao vivo: programa, grade, patrocinadores, listas, notícias, música e tempo.

Cada tela pergunta a cada 2 s em /dados. Tudo o que muda sozinho sai daqui, para ninguém precisar mexer no HTML.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

from PIL import Image

from app import settings_store
from app.arts import service as library
from app.config import get_settings
from app.db.models import Art, Program, Screen, Sponsor
from app.news import collector as news
from app.programs import items as lists
from app.programs import service as programs
from app.programs.items import Placed
from app.programs.service import Showing
from app.sponsors import service as sponsors
from app.timeutil import fmt_local, now_local

if TYPE_CHECKING:
    from app.services import Services

HEADLINES = 12


# --------------------------------------------------------------------- endereços
def art_url(art_id: int | None) -> str:
    return f"/midia/{art_id}" if art_id else ""


def contact_link(contact: str) -> str:
    """Endereço que o QR Code abre: a conversa no WhatsApp, se for telefone do Brasil, ou o próprio site."""
    contact = contact.strip()
    digits = re.sub(r"\D", "", contact)
    if re.fullmatch(r"[\d\s()+.\-]+", contact) and 10 <= len(digits) <= 13:
        return f"https://wa.me/{digits if len(digits) > 11 else f'55{digits}'}"
    if " " in contact or "." not in contact or "@" in contact:
        return ""
    return contact if urlsplit(contact).scheme in ("http", "https") else f"https://{contact}"


def qr_url(contact: str) -> str:
    link = contact_link(contact)
    return f"/qr?d={quote(link, safe='')}" if link else ""


# ------------------------------------------------------------------------- logos
WHITE, DARK = 1.0, 0.02  # a luz de um cartão branco e a do fundo escuro das telas


@lru_cache(maxsize=256)
def is_light(path: str) -> bool:
    """O logo é claro e sem fundo: some num cartão branco e aparece num escuro. Assim a tela escolhe o fundo certo."""
    found = library.safe_file(path) if path else None
    if found is None:
        return False
    try:
        with Image.open(found) as image:
            small = image.convert("RGBA")
    except OSError:
        return False
    small.thumbnail((64, 64))
    pixels = [pixel for pixel in small.getdata() if pixel[3] > 127]
    if not pixels or len(pixels) > 0.97 * small.width * small.height:  # tem o próprio fundo: qualquer cartão serve
        return False
    light = sum(0.2126 * (r / 255) ** 2.2 + 0.7152 * (g / 255) ** 2.2 + 0.0722 * (b / 255) ** 2.2 for r, g, b, _a in pixels)
    light /= len(pixels)
    return (light + 0.05) / (DARK + 0.05) > (WHITE + 0.05) / (light + 0.05)  # o contraste de cada fundo


# ------------------------------------------------------------------------ partes
def _radio() -> dict[str, Any]:
    cfg = settings_store.radio()
    art = lists.arts_by_id({cfg.logo}).get(cfg.logo) if cfg.logo else None
    return {**cfg.model_dump(exclude={"logo", "avisos"}), "logo": art_url(cfg.logo),
            "logo_claro": is_light(art.file_path) if art else False, "whatsapp_qr": qr_url(cfg.whatsapp)}


def _program(showing: Showing) -> dict[str, Any] | None:
    program = showing.program
    if program is None:
        return None
    return {
        "nome": program.name, "apresentador": program.presenter, "descricao": program.description,
        "imagem": art_url(program.image_id), "edicao": program.edition,
        "inicio": f"{showing.start:%H:%M}" if showing.start else "", "fim": f"{showing.end:%H:%M}" if showing.end else "",
        "progresso": None if showing.origin == "previa" else showing.progress(now_local()),
    }


def _next() -> dict[str, Any] | None:
    following = programs.next_start(now_local(), [p for p in programs.active_programs() if p.in_schedule])
    if following is None:
        return None
    start, program = following
    return {"nome": program.name, "apresentador": program.presenter, "inicio": f"{start:%H:%M}"}


def card_sponsors(program: Program | None) -> list[Sponsor]:
    """Quem aparece nos cards agora: os masters primeiro."""
    today = now_local().date()
    shown = [s for s in sponsors.list_sponsors(active_only=True) if s.on_card and sponsors.is_valid_on(s, today)
             and sponsors.in_program(s, program.id if program else None)]
    return sorted(shown, key=lambda s: (s.level != "master", s.name))


def _sponsor(sponsor: Sponsor) -> dict[str, Any]:
    def stored(kind: str, path: str) -> str:  # com o nome do arquivo, a página percebe quando ele é trocado
        return f"/patrocinador/{sponsor.id}/{kind}?{quote(Path(path).name)}" if path else ""

    return {
        "nome": sponsor.name, "frase": sponsor.phrase, "telefone": sponsor.phone, "instagram": sponsor.instagram,
        "nivel": sponsor.level, "logo": stored("logo", sponsor.logo_path), "logo_claro": is_light(sponsor.logo_path),
        "arte": stored("arte", sponsor.file_path) if sponsor.file_kind == "imagem" else "",
        "video": stored("arte", sponsor.file_path) if sponsor.file_kind == "video" else "",
    }


def _item(placed: Placed, arts: dict[int, Art]) -> dict[str, Any]:
    item, owner = placed.item, placed.owner

    def stored(image_id: int | None, kind: str = "imagem") -> str:
        art = arts.get(image_id or 0)
        return art_url(art.id) if art and art.kind == kind else ""

    def field(value: Any) -> Any:
        found = lists.ART.fullmatch(value) if isinstance(value, str) else None
        return value if found is None else art_url(int(found[1]) if int(found[1]) in arts else None)

    return {name: field(value) for name, value in (item.extra or {}).items()} | {
        "titulo": item.title, "subtitulo": item.subtitle, "texto": item.text, "preco": item.price,
        "grupo": item.group, "grupo_subtitulo": owner.subtitle if owner else "",
        "grupo_imagem": stored(owner.image_id) if owner else "",
        "contato": placed.contact, "zap": contact_link(placed.contact).startswith("https://wa.me/"),
        "qr": qr_url(placed.contact), "periodo": lists.period(placed.start, placed.end),
        "destaque": item.highlight, "imagem": stored(item.image_id), "video": stored(item.image_id, "video"),
    }


def _lists(program: Program | None) -> tuple[dict[str, list], dict[str, list]]:
    """As listas do programa e as gerais: o que vale hoje e o que ainda vem."""
    # sem programa no ar, só as que valem para todos: nenhum programa tem o número 0
    found = lists.list_items(program_id=program.id if program else 0, active_only=True)
    arts = lists.arts_of(found)
    result: tuple[dict[str, list], dict[str, list]] = ({}, {})
    for group, chosen in zip(result, lists.place(found, now_local().date()), strict=True):
        for placed in chosen:
            group.setdefault(placed.item.list_name, []).append(_item(placed, arts))
    return result


def _news() -> list[dict[str, str]]:
    return [{"titulo": item.title, "hora": fmt_local(item.published_at, "%H:%M")} for item in news.recent(HEADLINES)]


# --------------------------------------------------------------- o que falta nela
_USED = re.compile(r"""data-(?:vivo(?:-(?:src|qr|fundo|barra))?|lista|letreiro|se)\s*=\s*["']([^"']+)["']""")


def gaps(html: str, known: dict[str, Any]) -> tuple[list[str], list[str]]:
    """O que a tela usa e ainda está vazio, e o que ela usa e não existe: quem a escreveu errou o nome."""
    empty, wrong = set(), set()
    for path in {path.strip() for paths in _USED.findall(html) for path in paths.split("|")}:
        root, _, rest = path.partition(".")
        name = rest.split(".")[0]
        if not root or root == "textos":  # do item de uma lista, ou uma frase da própria tela
            continue
        fixed = root not in ("listas", "proximos") and isinstance(known.get(root), dict)  # estes têm sempre os mesmos campos
        if root not in known or fixed and name and name not in known[root]:
            near = next((f" (use {place}.{lists.key(root)})" for place in ("listas", "proximos") if lists.key(root) in known[place]), "")
            wrong.add(path + near)
        elif root in ("radio", "listas", "proximos"):
            if not (known[root].get(name) or known[root].get(lists.key(name))) and name != "whatsapp_qr":
                empty.add(f"{root}.{name}")
        elif not known[root]:
            empty.add(root)
    return sorted(empty), sorted(wrong)


# ------------------------------------------------------------------------- tudo
def data(services: Services, screen: Screen) -> dict[str, Any]:
    """Os dados de uma tela. Quem for mudar um nome daqui, mude também o app/screens/guide.py."""
    showing = programs.showing_of(screen.program_id) if screen.program_id else programs.current()
    today, later = _lists(showing.program)
    cards = [_sponsor(sponsor) for sponsor in card_sponsors(showing.program)]
    headlines, song, radio = _news(), services.song.current(), _radio()
    return {
        "tela": {"id": screen.id, "nome": screen.name, "versao": screen.version},
        "fuso": get_settings().timezone,
        "radio": radio,
        "programa": _program(showing),
        "proximo": _next(),
        "grade": programs.schedule(),
        "patrocinadores": cards,
        "masters": [card for card in cards if card["nivel"] == "master"],
        "apoios": [card for card in cards if card["nivel"] != "master"],
        "troca_s": settings_store.screens().patrocinador_troca_s,
        "noticias": headlines,
        "letreiro": [*settings_store.radio().avisos, *(item["titulo"] for item in headlines)],
        "musica": {"titulo": song.title, "artista": song.artist, "desde": fmt_local(song.since, "%H:%M")} if song else None,
        "tempo": services.weather.current(),
        "listas": today,
        "proximos": later,
        "textos": screen.texts,
    }
