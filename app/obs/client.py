"""Conexão com o OBS pelo obs-websocket (protocolo v5), que já vem dentro do OBS."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidMessage, InvalidURI

log = logging.getLogger(__name__)

RPC_VERSION = 1
EVENTS = 2047  # todos os avisos normais
EVENTS_METERS = 1 << 16  # nível de som das fontes, 20 vezes por segundo: só durante uma medição
AUTH_FAILED = 4009
NOT_FOUND, NOT_READY = 600, 207

WHERE = "OBS > Ferramentas > Configurações do servidor WebSocket"
_FRIENDLY = {
    204: "esta versão do OBS não conhece este comando",
    NOT_READY: "o OBS ainda está abrindo ou trocando a coleção de cenas; tente de novo em alguns segundos",
    500: "já está ligado",
    501: "já está desligado",
    505: "o modo estúdio está ligado",
    506: "o modo estúdio está desligado no OBS",
    NOT_FOUND: "não existe mais no OBS",
    601: "já existe no OBS algo com esse nome",
    604: "essa fonte não aceita esse comando",
}


class ObsError(Exception):
    """Erro com texto pronto para mostrar ao usuário."""


class ObsOffline(ObsError):
    """Não há conexão com o OBS."""


class ObsAuthError(ObsOffline):
    """O OBS recusou a senha."""


class ObsRequestError(ObsError):
    """O OBS respondeu que não fez."""

    def __init__(self, request: str, code: int, comment: str = "") -> None:
        self.request, self.code, self.comment = request, code, comment
        text = _FRIENDLY.get(code, "o OBS recusou o comando")
        super().__init__(f"{text[0].upper()}{text[1:]} ({request}, código {code}{': ' + comment if comment else ''}).")


@dataclass(frozen=True)
class Reply:
    """Resposta de um pedido dentro de um lote."""

    request: str
    code: int
    data: dict[str, Any]
    comment: str = ""

    @property
    def ok(self) -> bool:
        return self.code == 100

    def get(self) -> dict[str, Any]:
        if not self.ok:
            raise ObsRequestError(self.request, self.code, self.comment)
        return self.data


def _reply(message: dict[str, Any]) -> Reply:
    status = message["requestStatus"]
    code = 100 if status["result"] else status["code"]
    return Reply(message["requestType"], code, message.get("responseData") or {}, status.get("comment", ""))


def _digest(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


class ObsClient:
    def __init__(self, socket: ClientConnection, on_event: Callable[[str, dict[str, Any]], None], timeout_s: float) -> None:
        self._socket = socket
        self._on_event = on_event
        self._timeout_s = timeout_s
        self._ids = itertools.count(1)
        self._waiting: dict[str, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    @classmethod
    async def open(cls, host: str, port: int, password: str, *, timeout_s: float,
                   on_event: Callable[[str, dict[str, Any]], None]) -> ObsClient:
        where = f"{host}:{port}"
        try:
            # proxy=None: o proxy do Windows não vale para a rede da rádio. max_size=None: as imagens vêm em texto.
            connection = await connect(f"ws://{where}", open_timeout=timeout_s, max_size=None, proxy=None,
                                       subprotocols=["obswebsocket.json"])
        except TimeoutError as exc:
            raise ObsOffline(f"O OBS não respondeu em {where}.") from exc
        except (InvalidHandshake, InvalidMessage) as exc:
            raise ObsOffline(f"O programa que responde em {where} não é o OBS. Confira a porta em {WHERE}.") from exc
        except (InvalidURI, ValueError) as exc:
            raise ObsOffline(f"O endereço do OBS está escrito errado: '{where}'. Vale só o nome ou o IP do computador e "
                             "a porta.") from exc
        except socket.gaierror as exc:
            raise ObsOffline(f"Não achei o computador '{host}' na rede.") from exc
        except OSError as exc:
            raise ObsOffline(f"Sem conexão com o OBS em {where}: ele está fechado ou o servidor WebSocket está "
                             f"desligado ({WHERE}).") from exc
        client = cls(connection, on_event, timeout_s)
        try:
            async with asyncio.timeout(timeout_s):
                await client._identify(password)
        except ConnectionClosed as exc:
            await connection.close()
            if exc.rcvd is not None and exc.rcvd.code == AUTH_FAILED:
                raise ObsAuthError(f"A senha do OBS não confere. Copie de novo em {WHERE} > Mostrar informações de "
                                   "conexão.") from exc
            raise ObsOffline(f"O OBS encerrou a conexão em {where}.") from exc
        except (TimeoutError, KeyError, TypeError, ValueError) as exc:
            await connection.close()
            raise ObsOffline(f"O programa que responde em {where} não falou como o OBS.") from exc
        except BaseException:
            await connection.close()
            raise
        client._reader = asyncio.create_task(client._read(), name="obs-leitura")
        return client

    async def _identify(self, password: str) -> None:
        hello = json.loads(await self._socket.recv())["d"]
        identify: dict[str, Any] = {"rpcVersion": RPC_VERSION, "eventSubscriptions": EVENTS}
        challenge = hello.get("authentication")
        if challenge:
            if not password:
                raise ObsAuthError(f"O OBS pede senha e ela não foi preenchida. Ela está em {WHERE} > Mostrar "
                                   "informações de conexão.")
            identify["authentication"] = _digest(_digest(password + challenge["salt"]) + challenge["challenge"])
        await self._send(1, identify)
        if json.loads(await self._socket.recv())["op"] != 2:
            raise ValueError("resposta inesperada")

    async def _send(self, op: int, data: dict[str, Any]) -> None:
        await self._socket.send(json.dumps({"op": op, "d": data}))

    async def _read(self) -> None:
        try:
            async for raw in self._socket:
                message = json.loads(raw)
                op, data = message["op"], message["d"]
                if op == 5:
                    try:
                        self._on_event(data["eventType"], data.get("eventData") or {})
                    except Exception:  # noqa: BLE001 - um aviso com defeito não derruba a conexão
                        log.exception("Erro ao tratar o aviso %s do OBS", data.get("eventType"))
                elif op in (7, 9):
                    waiting = self._waiting.pop(data["requestId"], None)
                    if waiting is not None and not waiting.done():
                        waiting.set_result(data)
        except ConnectionClosed:
            pass
        finally:
            for waiting in self._waiting.values():
                if not waiting.done():
                    waiting.set_exception(ObsOffline("O OBS foi fechado ou a conexão com ele caiu."))
            self._waiting.clear()

    async def _ask(self, op: int, data: dict[str, Any], timeout_s: float | None) -> dict[str, Any]:
        if self._reader is None or self._reader.done():
            raise ObsOffline("O OBS foi fechado ou a conexão com ele caiu.")
        request_id = str(next(self._ids))
        waiting = self._waiting[request_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout_s or self._timeout_s):
                await self._send(op, {"requestId": request_id, **data})
                return await waiting
        except TimeoutError as exc:
            raise ObsError("O OBS não respondeu a tempo.") from exc
        except ConnectionClosed as exc:
            raise ObsOffline("O OBS foi fechado ou a conexão com ele caiu.") from exc
        finally:
            self._waiting.pop(request_id, None)

    async def request(self, name: str, data: dict[str, Any], *, timeout_s: float | None = None) -> Reply:
        return _reply(await self._ask(6, {"requestType": name, "requestData": data}, timeout_s))

    async def batch(self, requests: list[tuple[str, dict[str, Any]]], *, timeout_s: float | None = None) -> list[Reply]:
        """Vários pedidos numa viagem só, na ordem. Um que falha não impede os seguintes."""
        items = [{"requestType": name, "requestData": data} for name, data in requests]
        reply = await self._ask(8, {"haltOnFailure": False, "requests": items}, timeout_s)
        return [_reply(item) for item in reply["results"]]

    async def subscribe(self, events: int) -> None:
        await self._send(3, {"eventSubscriptions": events})

    async def closed(self) -> None:
        """Espera a conexão cair."""
        if self._reader is not None:
            await asyncio.wait([self._reader])

    @property
    def is_open(self) -> bool:
        return self._reader is not None and not self._reader.done()

    async def close(self) -> None:
        await self._socket.close()
        if self._reader is not None:
            await asyncio.gather(self._reader, return_exceptions=True)
