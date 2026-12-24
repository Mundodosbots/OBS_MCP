"""Processo separado que desenha um SVG: lê o SVG na entrada padrão e devolve o PNG na saída padrão.

Fica fora do processo do serviço de propósito: se um desenho travar ou estourar a memória, só este processo morre.
É executado como arquivo solto (`python -I worker.py`), por isso não importa nada de `app`.
"""

from __future__ import annotations

import sys


def main() -> int:
    import resvg_py

    svg = sys.stdin.buffer.read().decode("utf-8")
    try:
        # Fonte desconhecida cai na serifada padrão do desenhista: por isso ela também é Arial.
        png = resvg_py.svg_to_bytes(svg_string=svg, font_family="Arial", sans_serif_family="Arial",
                                    serif_family="Arial", monospace_family="Consolas")
    except ValueError as exc:
        sys.stderr.buffer.write(str(exc).encode("utf-8", "replace"))
        return 2
    sys.stdout.buffer.write(bytes(png))
    return 0


if __name__ == "__main__":
    sys.exit(main())
