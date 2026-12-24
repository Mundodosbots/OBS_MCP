"""Percebe quando alguém troca a cena do ar no OBS sem ter sido o sistema."""

from __future__ import annotations

import time
from dataclasses import dataclass

from app.obs.state import Scene

EXPECT_S = 10.0  # quanto tempo uma troca nossa pode levar para aparecer


@dataclass(frozen=True)
class ManualChange:
    before: Scene
    after: Scene | None
    collection: str = ""  # a coleção de cenas que alguém abriu, se foi por isso que a cena mudou

    @property
    def description(self) -> str:
        if self.collection:
            return f"outra coleção de cenas aberta: {self.collection}"
        return f"cena no ar: {self.before.name} → {self.after.name if self.after else '—'}"


class ManualDetector:
    """Toda troca é manual, menos a que leva à cena que o próprio sistema acabou de pedir."""

    def __init__(self) -> None:
        self._last: Scene | None = None
        self._collection = ""
        self._expected: dict[str, float] = {}

    def expect(self, *scene_uuids: str) -> None:
        until = time.monotonic() + EXPECT_S
        self._expected.update(dict.fromkeys(scene_uuids, until))

    def reset(self) -> None:
        self._last = None
        self._expected.clear()

    def observe(self, program: Scene | None, collection: str) -> ManualChange | None:
        before, self._last = self._last, program
        other, self._collection = collection != self._collection, collection
        if before is None or (program is not None and program.uuid == before.uuid):
            return None
        if other:
            return ManualChange(before, program, collection)
        if program is not None and self._expected.pop(program.uuid, 0.0) >= time.monotonic():
            return None
        return ManualChange(before, program)
