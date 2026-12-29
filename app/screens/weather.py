"""Tempo na cidade da rádio, pelo instituto norueguês (MET Norway): gratuito, inclusive para uso comercial.

Regras deles (docs.api.met.no/doc/TermsOfService): dizer quem consulta e um contato, não repetir a consulta antes da hora
marcada na resposta, usar no máximo 4 casas nas coordenadas e dar o crédito. Fora dos países nórdicos a previsão muda
devagar: uma consulta a cada três horas, e cada uma já traz as próximas horas.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime

import httpx

from app import settings_store
from app.net import USER_AGENT
from app.settings_store import WeatherConfig
from app.timeutil import now_utc

log = logging.getLogger(__name__)

URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
CREDIT = "Dados: MET Norway"
EVERY = timedelta(hours=3)
RETRY = timedelta(minutes=20)
NEAR = timedelta(minutes=90)  # distância máxima entre agora e a hora da previsão

# Pedaço do código do símbolo → texto e desenho (app/screens/icons.py). O primeiro que servir vale.
_SKY = (
    ("thunder", "chuva com trovoadas", "trovoada"), ("snow", "neve", "chuva"), ("sleet", "chuva com neve", "chuva"),
    ("lightrainshowers", "pancadas fracas de chuva", "sol_chuva"), ("rainshowers", "pancadas de chuva", "sol_chuva"),
    ("lightrain", "chuva fraca", "chuva"), ("heavyrain", "chuva forte", "chuva"), ("rain", "chuva", "chuva"),
    ("fog", "neblina", "neblina"), ("clearsky", "céu limpo", "sol"), ("fair", "poucas nuvens", "sol_nuvem"),
    ("partlycloudy", "sol com nuvens", "sol_nuvem"), ("cloudy", "nublado", "nuvem"),
)
_AT_NIGHT = {"sol": "lua", "sol_nuvem": "lua_nuvem", "sol_chuva": "chuva"}


@dataclass(frozen=True)
class Hour:
    at: datetime
    celsius: float
    symbol: str


def sky(symbol: str) -> tuple[str, str]:
    """Texto e desenho para o código do símbolo, como `partlycloudy_day`."""
    text, icon = next(((text, icon) for part, text, icon in _SKY if part in symbol), ("", ""))
    if symbol.endswith("_night"):
        return text.replace("sol com nuvens", "parcialmente nublado"), _AT_NIGHT.get(icon, icon)
    return text, icon


def ready(cfg: WeatherConfig) -> str:
    """O que falta para poder consultar ('' = nada)."""
    if cfg.latitude is None or cfg.longitude is None:
        return "a posição da cidade (latitude e longitude)"
    if len(cfg.contato.strip()) < 5 or not any(mark in cfg.contato for mark in ("@", ".")):
        return "o contato da rádio (site ou e-mail): o serviço de meteorologia exige"
    return ""


class WeatherWatcher:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.error = ""
        self._hours: list[Hour] = []
        self._place: tuple[float | None, float | None] = (None, None)
        self._modified = ""
        self._next = datetime.min.replace(tzinfo=UTC)
        self._transport = transport

    def current(self) -> dict[str, str | int] | None:
        cfg, now = settings_store.weather(), now_utc()
        if not cfg.ligado or self._place != (cfg.latitude, cfg.longitude):
            return None
        near = min(self._hours, key=lambda hour: abs(hour.at - now), default=None)
        if near is None or abs(near.at - now) > NEAR:
            return None
        text, icon = sky(near.symbol)
        return {"cidade": cfg.cidade, "temperatura": round(near.celsius), "descricao": text,
                "icone": f"/icone/{icon}.svg" if icon else "", "credito": CREDIT}

    async def look(self) -> None:
        """Consulta, se já estiver na hora."""
        cfg = settings_store.weather()
        if not cfg.ligado:
            self.error = ""
            return
        if missing := ready(cfg):
            self.error = f"falta informar {missing}"
            return
        if self._place != (cfg.latitude, cfg.longitude):
            self._place, self._hours, self._modified, self._next = (cfg.latitude, cfg.longitude), [], "", now_utc()
        if now_utc() < self._next:
            return
        self._next = now_utc() + RETRY
        headers = {"User-Agent": f"{USER_AGENT} ({cfg.contato.strip()})"}
        if self._modified:
            headers["If-Modified-Since"] = self._modified
        where = {"lat": f"{cfg.latitude:.4f}", "lon": f"{cfg.longitude:.4f}"}
        try:
            async with httpx.AsyncClient(timeout=15, transport=self._transport, headers=headers) as client:
                response = await client.get(URL, params=where)
            if response.status_code not in (200, 304):
                raise ValueError(f"resposta {response.status_code}")
            if response.status_code == 200:
                self._hours = [Hour(datetime.fromisoformat(row["time"]), row["data"]["instant"]["details"]["air_temperature"],
                                    row["data"].get("next_1_hours", row["data"].get("next_6_hours", {}))
                                    .get("summary", {}).get("symbol_code", ""))
                               for row in response.json()["properties"]["timeseries"]]
                self._modified = response.headers.get("last-modified", "")
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.warning("Tempo: a consulta falhou: %s", exc)
            self.error = "o serviço de meteorologia não respondeu"
            return
        self.error = ""
        self._next = max(now_utc() + EVERY, _date(response.headers.get("expires"))) + timedelta(minutes=random.uniform(1, 15))

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.look()
            except Exception:  # noqa: BLE001
                log.exception("Erro inesperado ao ver o tempo")
            try:
                await asyncio.wait_for(stop.wait(), 30)
            except TimeoutError:
                pass


def _date(header: str | None) -> datetime:
    try:
        return parsedate_to_datetime(header) if header else now_utc()
    except ValueError:
        return now_utc()
