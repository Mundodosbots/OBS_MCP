"""Sistema: conexão com o OBS, endereço público, cópia de segurança e conectores do Claude."""

from __future__ import annotations

import asyncio
import ipaddress

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response
from pydantic import ValidationError
from sqlalchemy import select

from app import ops, settings_store
from app.auth.oauth import service as oauth
from app.auth.permissions import Principal
from app.db.models import OAuthClient
from app.db.session import db_session
from app.obs import local
from app.services import get_services
from app.timeutil import local_tz
from app.urls import configured_public_url, mcp_resource
from app.web.actions import run_action
from app.web.deps import back_to, fragment, render, require

router = APIRouter()

ALLOWED = require("sistema")


def _is_this_pc(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _backup_context() -> dict[str, object]:
    backup = get_services().backup
    return {"copia": backup.status(), "pastas": backup.folders(), "segunda": settings_store.system().copia_segunda_pasta}


@router.get("/sistema")
async def system_page(request: Request, _p: Principal = Depends(ALLOWED)) -> Response:
    services = get_services()
    with db_session() as session:
        clients = list(session.scalars(select(OAuthClient).order_by(OAuthClient.created_at.desc())))
    return render(
        request, "sistema.html", sys=settings_store.system(), env=services.settings, obs=services.obs.state,
        obs_versao=services.obs.version, conn=services.obs.connection, neste_pc=_is_this_pc(services.obs.connection.host),
        clientes=clients, public_url=configured_public_url(), mcp_url=mcp_resource(request), iniciado=services.started_at,
        coleta=services.collector.status, tz=str(local_tz()), ignorados=settings_store.problems(), **_backup_context())


@router.post("/sistema/obs")
async def system_obs(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    async def work(d: dict[str, str]) -> str:
        cfg, port = settings_store.system(), d.get("obs_port", "").strip()
        if port and not (port.isdecimal() and 0 < int(port) < 65536):
            raise ops.OpError("A porta é um número de 1 a 65535. A do OBS costuma ser 4455.")
        try:
            cfg.obs_host = settings_store.SystemConfig(obs_host=d.get("obs_host", "")).obs_host
        except ValidationError as exc:
            raise ops.OpError(f"Endereço: {exc.errors()[0]['ctx']['error']}.") from exc
        cfg.obs_port = int(port) if port else None
        if d.get("obs_password") or d.get("limpar_senha") == "1":
            cfg.obs_password = "" if d.get("limpar_senha") == "1" else d["obs_password"]
        settings_store.save(settings_store.KEY_SYSTEM, cfg, changed=("obs_host", "obs_port", "obs_password"))
        obs = get_services().obs
        await obs.reconfigure()
        if not obs.state.connected:
            raise ops.OpError(f"Salvo, mas ainda sem conexão: {obs.state.error}")
        return f"Salvo. Conectado ao OBS {obs.version}."

    return await run_action(request, principal, "configurar_obs", work, back="/sistema",
                            audit_args={"campos": "endereço, porta e senha do OBS"})


@router.post("/sistema/obs/deste-pc")
async def system_local_obs(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    async def work(_d: dict[str, str]) -> str:
        problem, obs = await local.adopt(), get_services().obs
        await obs.reconfigure()
        done = "Porta e senha lidas do OBS deste PC."
        return f"{done} Conectado ao OBS {obs.version}." if obs.state.connected else f"{done} Falta ele responder: {problem}"

    return await run_action(request, principal, "usar_obs_deste_pc", work, back=back_to(request, "/sistema"))


@router.post("/sistema/endereco")
async def system_url(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    def work(d: dict[str, str]) -> str:
        cfg = settings_store.system()
        cfg.public_url = d.get("public_url", "").strip().rstrip("/")
        if cfg.public_url and not cfg.public_url.startswith("https://"):
            raise ops.OpError("O endereço público precisa começar com https://")
        settings_store.save(settings_store.KEY_SYSTEM, cfg, changed=("public_url",))
        return "Endereço público salvo." if cfg.public_url else "Endereço público retirado."

    return await run_action(request, principal, "configurar_endereco_publico", work, back="/sistema")


# ------------------------------------------------------- cópia de segurança
@router.get("/sistema/copia")
async def backup_fragment(request: Request, _p: Principal = Depends(ALLOWED)) -> Response:
    return fragment(request, "_copia.html", **_backup_context())


@router.post("/sistema/copia")
async def backup_now(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    return await run_action(request, principal, "copia_seguranca", lambda _d: get_services().backup.run_now(),
                            back="/sistema")


@router.post("/sistema/copia/pasta")
async def backup_folder(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    async def work(d: dict[str, str]) -> str:
        cfg, backup = settings_store.system(), get_services().backup
        text = d.get("copia_segunda_pasta", "").strip().strip('"')  # o Windows copia o caminho entre aspas
        cfg.copia_segunda_pasta = await asyncio.to_thread(backup.check_second, text) if text else ""
        settings_store.save(settings_store.KEY_SYSTEM, cfg, changed=("copia_segunda_pasta",))
        if not text:
            return "Segunda pasta retirada. A cópia fica só neste disco."
        return f"Segunda pasta salva. {await backup.run_now()}"

    return await run_action(request, principal, "configurar_copia_seguranca", work, back="/sistema")


# ------------------------------------------------------- conectores (OAuth)
@router.post("/sistema/oauth/{client_id}/remover")
async def system_remove_client(client_id: str, request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    def work(_d: dict[str, str]) -> str:
        with db_session() as session:
            oauth.revoke_client(session, client_id)
        return "Conector removido, com todos os acessos dele."

    return await run_action(request, principal, "remover_cliente_oauth", work, back="/sistema",
                            audit_args={"client_id": client_id})
