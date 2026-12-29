"""Listas das telas: produtos, entidades, avisos ou o que o programa precisar, com foto, preço e datas.

Cada lista pode ter os próprios campos (`extra`): a idade de um animal, o placar de um time. Um item com datas aparece
sozinho no dia certo. Um item que pertence a outro (`group`: a entidade do produto) segue as
datas dele: cadastrada a agenda do mês, a tela troca de entidade e de produtos sem ninguém mexer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.db.models import Art, Item
from app.db.session import db_session
from app.obs.resolver import fold
from app.programs.service import ProgramError


ART = re.compile(r"arte:(\d{1,9})")  # um campo que aponta para a biblioteca: vira o endereço da imagem ou do vídeo
MAX_FIELDS, MAX_VALUE = 30, 2000
OWN_FIELDS = frozenset("""id lista programa situacao campos titulo subtitulo texto preco grupo grupo_subtitulo grupo_imagem contato zap
    qr periodo inicio fim destaque ordem ativo imagem video""".split())


def key(name: str) -> str:
    """Um nome como ele aparece no HTML: `Outros Produtos` vira `outros_produtos`. A página faz a mesma conta (vivo.js)."""
    return re.sub(r"[^a-z0-9]+", "_", fold(name)).strip("_")[:60]


def list_key(name: str) -> str:
    found = key(name)
    if not found or found[0].isdigit():
        raise ProgramError("Dê um nome à lista, começando por uma letra: produtos, entidades, avisos...")
    return found


def extra_fields(given: dict[str, Any]) -> dict[str, Any]:
    """Os campos que só esta lista tem, conferidos. Assim um programa novo não depende de campo novo no sistema."""
    fields = {}
    for name, value in given.items():
        found = key(name)
        if not found or found[0].isdigit():
            raise ProgramError(f"'{name}' não serve de nome de campo: comece por uma letra. Nada foi salvo.")
        if found in OWN_FIELDS:
            raise ProgramError(f"'{found}' é um campo do sistema: escolha outro nome. Nada foi salvo.")
        if value is not None and not isinstance(value, (str, int, float)):  # true e false também são números
            raise ProgramError(f"O campo '{found}' precisa ser um texto, um número ou true/false. Nada foi salvo.")
        if isinstance(value, str) and len(value) > MAX_VALUE:
            raise ProgramError(f"O campo '{found}' pode ter até {MAX_VALUE} letras. Nada foi salvo.")
        fields[found] = value
    return fields


def arts_in(item: Item) -> set[int]:
    """As artes que o item usa, também nos campos dele."""
    named = (ART.fullmatch(value) for value in (item.extra or {}).values() if isinstance(value, str))
    return {int(found[1]) for found in named if found} | ({item.image_id} if item.image_id else set())


def list_items(*, program_id: int | None = None, list_name: str = "", active_only: bool = False) -> list[Item]:
    """`program_id`: os dele e os que valem para todos."""
    query = select(Item).order_by(Item.list_name, Item.highlight.desc(), Item.position, Item.id)
    if program_id is not None:
        query = query.where(or_(Item.program_id == program_id, Item.program_id.is_(None)))
    if list_name:
        query = query.where(Item.list_name == list_key(list_name))
    if active_only:
        query = query.where(Item.active.is_(True))
    with db_session() as session:
        return list(session.scalars(query))


def get(item_id: int) -> Item:
    with db_session() as session:
        item = session.get(Item, item_id)
    if item is None:
        raise ProgramError(f"O item {item_id} não existe. Veja os números em listar_itens.")
    return item


def _twin(session: Session, fields: dict[str, Any]) -> Item | None:
    """O item igual que já existe: um agente repete o pedido quando a resposta demora, e isso não pode criar outro."""
    same_list = session.scalars(select(Item).where(Item.list_name == fields.get("list_name", ""),
                                                   Item.program_id.is_(None) if fields.get("program_id") is None else
                                                   Item.program_id == fields["program_id"]))
    return next((item for item in same_list if item.starts_on == fields.get("starts_on")
                 and (fold(item.title), fold(item.group)) == (fold(fields.get("title", "")), fold(fields.get("group", "")))), None)


def save(changes: list[tuple[int | None, dict[str, Any]]], *, by: str = "") -> list[Item]:
    """Cria (sem número) ou muda os itens; de cada um, só os campos dados. Se um não servir, nenhum é gravado."""
    with db_session() as session:
        saved = []
        for number, (item_id, fields) in enumerate(changes, 1):
            if "list_name" in fields:
                fields = fields | {"list_name": list_key(fields["list_name"])}
            item = (_twin(session, fields) or Item(created_by=by[:64])) if item_id is None else session.get(Item, item_id)
            if item is None:
                raise ProgramError(f"O item {item_id} não existe. Veja os números em listar_itens. Nada foi salvo.")
            if "extra" in fields:
                merged = (item.extra or {}) | extra_fields(fields["extra"])
                kept = {name: value for name, value in merged.items() if value is not None and value != ""}
                if len(kept) > MAX_FIELDS:
                    raise ProgramError(f"Um item pode ter até {MAX_FIELDS} campos próprios. Nada foi salvo.")
                fields = fields | {"extra": kept}
            for name, value in fields.items():
                setattr(item, name, value)
            if not item.title or not item.list_name:
                raise ProgramError(f"O {number}º item precisa da lista e do título. Nada foi salvo.")
            if item.starts_on and item.ends_on and item.ends_on < item.starts_on:
                raise ProgramError(f"'{item.title}': a data final é anterior à inicial. Nada foi salvo.")
            session.add(item)
            saved.append(item)
        session.flush()
        return saved


def remove(item_ids: list[int]) -> list[str]:
    names = [get(item_id).title for item_id in item_ids]
    with db_session() as session:
        session.execute(delete(Item).where(Item.id.in_(item_ids)))
    return names


def period(start: date | None, end: date | None) -> str:
    """`08 a 14/12`, `29/12 a 04/01`, `até 14/12`..."""
    if start and end:
        if start == end:
            return f"{start:%d/%m}"
        return f"{start:%d}{'' if (start.month, start.year) == (end.month, end.year) else f'/{start:%m}'} a {end:%d/%m}"
    return f"a partir de {start:%d/%m}" if start else f"até {end:%d/%m}" if end else ""


@dataclass(frozen=True)
class Placed:
    """Um item com as datas que valem para ele e o contato de quem responde por ele."""

    item: Item
    start: date | None
    end: date | None
    contact: str
    owner: Item | None = None  # o dono dele: a entidade do produto


def place(items: list[Item], today: date) -> tuple[list[Placed], list[Placed]]:
    """O que vale hoje e o que ainda vai valer, este na ordem das datas. O que já passou fica de fora."""
    named = {(item.program_id, fold(item.title)): item for item in items if not item.group}
    now, later = [], []
    for item in items:
        owner = named.get((item.program_id, fold(item.group))) or named.get((None, fold(item.group))) if item.group else None
        dated = item if item.starts_on or item.ends_on or owner is None else owner
        placed = Placed(item, dated.starts_on, dated.ends_on, item.contact or (owner.contact if owner else ""), owner)
        if placed.end and placed.end < today:
            continue
        (later if placed.start and placed.start > today else now).append(placed)
    return now, sorted(later, key=lambda placed: (placed.start, placed.item.position, placed.item.id))


def arts_of(items: list[Item]) -> dict[int, Art]:
    return arts_by_id(set().union(*map(arts_in, items)))


def arts_by_id(wanted: set[int]) -> dict[int, Art]:
    with db_session() as session:
        return {art.id: art for art in session.scalars(select(Art).where(Art.id.in_(wanted)))} if wanted else {}
