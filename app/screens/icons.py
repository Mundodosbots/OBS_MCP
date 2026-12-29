"""Desenhos para as telas: o tempo, as redes sociais e o que é de rádio (SVG próprio, sem depender de site de fora)."""

from __future__ import annotations

_SUN = ('<g stroke="#f7b733" stroke-width="5" stroke-linecap="round"><circle cx="{x}" cy="{y}" r="{r}" fill="#fbc02d" stroke="none"/>'
        "{rays}</g>")
_CLOUD = '<path d="M30 78a17 17 0 0 1 2-34 24 24 0 0 1 46-3 19 19 0 0 1 2 37z" fill="{fill}"/>'
_MOON = '<path d="M60 16a34 34 0 1 0 26 50 28 28 0 0 1-26-50z" fill="#f4d58d" transform="{move}"/>'
_DROPS = ('<g stroke="#5fb3f5" stroke-width="6" stroke-linecap="round"><path d="M36 84l-5 11"/><path d="M54 84l-5 11"/>'
          '<path d="M72 84l-5 11"/></g>')
_BOLT = '<path d="M57 60L42 84h11l-5 14 18-24H55l6-14z" fill="#fbc02d"/>'


def _sun(x: int, y: int, r: int) -> str:
    near, far = r + 7, r + 15
    slant_near, slant_far = round(near * 0.71), round(far * 0.71)
    lines = [(0, -near, 0, -far), (0, near, 0, far), (-near, 0, -far, 0), (near, 0, far, 0)]
    lines += [(a * slant_near, b * slant_near, a * slant_far, b * slant_far) for a in (-1, 1) for b in (-1, 1)]
    rays = "".join(f'<path d="M{x + a} {y + b}L{x + c} {y + d}"/>' for a, b, c, d in lines)
    return _SUN.format(x=x, y=y, r=r, rays=rays)


_WHITE, _GREY = _CLOUD.format(fill="#e8eef5"), _CLOUD.format(fill="#b9c6d4")
_DRAWINGS = {
    "sol": _sun(50, 50, 22),
    "lua": _MOON.format(move="translate(-6 4)"),
    "sol_nuvem": _sun(66, 34, 15) + _WHITE,
    "lua_nuvem": _MOON.format(move="translate(34 -4) scale(.6)") + _WHITE,
    "sol_chuva": _sun(66, 32, 14) + _WHITE + _DROPS,
    "nuvem": '<g transform="translate(14 -10) scale(.85)">' + _GREY + "</g>" + _WHITE,
    "chuva": _GREY + _DROPS,
    "trovoada": _GREY + _BOLT,
    "neblina": _GREY + '<g stroke="#dfe7ef" stroke-width="5" stroke-linecap="round"><path d="M22 88h56"/><path d="M32 98h44"/></g>',
}
# De uma cor só (branco). Para pintar de outra, a tela usa o desenho como máscara: ver app/screens/guide.py
_LINE = '<g fill="none" stroke="#fff" stroke-width="{width}" stroke-linecap="round">{paths}</g>'
MARKS = {
    "whatsapp": '<path fill-rule="evenodd" d="M50 6a43 43 0 0 0-37 65L6 94l24-6A43 43 0 1 0 50 6zm0 9a34 34 0 1 1-17 63l-2-1-13 3 '
                '3-12-1-2A34 34 0 0 1 50 15z"/><path d="M37 30c-2 0-4 1-5 3-3 5-2 12 3 20 7 10 16 17 27 18 5 0 10-4 11-9 0-2 0-3-2-4l-9-4'
                'c-1-1-3 0-4 1l-3 4c-1 1-2 1-3 1-6-3-11-7-14-13v-3l3-3c1-1 1-2 1-3l-4-9-1-1z"/>',
    "instagram": _LINE.format(width=9, paths='<rect x="12" y="12" width="76" height="76" rx="22"/><circle cx="50" cy="50" r="18"/>') +
                 '<circle cx="72" cy="28" r="6"/>',
    "youtube": '<path fill-rule="evenodd" d="M20 20h60a14 14 0 0 1 14 14v32a14 14 0 0 1-14 14H20A14 14 0 0 1 6 66V34a14 14 0 0 1 14-14z'
               'm21 15v30l26-15z"/>',
    "facebook": '<path fill-rule="evenodd" d="M50 6a44 44 0 1 0 0 88 44 44 0 0 0 0-88zm-7 84V58H32V45h11v-9c0-11 7-17 17-17 4 0 8 .5 9 1v11h-6'
                'c-6 0-7 3-7 7v7h13l-2 13H56v32z"/>',
    "tiktok": '<path d="M54 8h14c1 11 8 19 19 20v14c-7 0-13-2-19-6v29c0 17-12 27-26 27S17 81 17 67s12-26 28-25v15c-8-1-14 4-14 10s5 11 11 11 '
              '12-4 12-12z"/>',
    "site": _LINE.format(width=6, paths='<circle cx="50" cy="50" r="40"/><ellipse cx="50" cy="50" rx="18" ry="40"/>'
                                        '<path d="M10 50h80M16 30h68M16 70h68"/>'),
    "microfone": '<path d="M50 5a17 17 0 0 0-17 17h11v5H33v6h11v5H33v4a17 17 0 0 0 34 0v-4H56v-5h11v-6H56v-5h11A17 17 0 0 0 50 5z"/>' +
                 _LINE.format(width=6, paths='<path d="M22 40v3a28 28 0 0 0 56 0v-3M50 71v20M32 93h36"/>'),
    "nota": '<path d="M36 18l50-12v58a15 12 0 1 1-9-11V27L45 35v41a15 12 0 1 1-9-11z"/>',
}


def icon(name: str) -> str | None:
    if drawing := _DRAWINGS.get(name):
        return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 104">{drawing}</svg>'
    drawing = MARKS.get(name)
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" fill="#fff">{drawing}</svg>' if drawing else None
