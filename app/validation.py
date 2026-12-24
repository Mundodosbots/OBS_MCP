"""Erros de validação do pydantic em português."""

from __future__ import annotations

from pydantic import ValidationError

_TEXTS = {
    "missing": "é obrigatório",
    "extra_forbidden": "não existe",
    "greater_than_equal": "o mínimo é {ge}",
    "less_than_equal": "o máximo é {le}",
    "string_too_long": "pode ter até {max_length} caracteres",
    "string_pattern_mismatch": "está num formato que não é aceito",
    "too_short": "precisa de pelo menos {min_length}",
    "literal_error": "use {expected}",
    "bool_parsing": "use true ou false",
    "bool_type": "use true ou false",
}
_KINDS = {"int": "precisa ser um número inteiro", "float": "precisa ser um número", "string": "precisa ser um texto",
          "date": "use uma data AAAA-MM-DD", "list": "precisa ser uma lista", "dict": "precisa ser um objeto",
          "model": "precisa ser um objeto"}


def explain(error: ValidationError) -> str:
    """Um texto só, com o campo e o que está errado nele."""
    problems = []
    for item in error.errors():
        field = ".".join(str(part) for part in item["loc"]) or "argumentos"
        text = _TEXTS.get(item["type"]) or _KINDS.get(item["type"].split("_")[0]) or item["msg"]
        problems.append(f"{field}: {text.format(**item.get('ctx', {})).replace(' or ', ' ou ')}")
    return "; ".join(problems)
