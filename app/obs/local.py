"""A porta e a senha do servidor WebSocket que o OBS deste PC guardou, para ninguém precisar copiar."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from app import settings_store
from app.obs.client import WHERE, ObsClient, ObsError
from app.settings_store import KEY_SYSTEM

USERS = Path(os.environ.get("PUBLIC", r"C:\Users\Public")).parent  # o serviço enxerga as contas de todos
CONFIG = "*/AppData/Roaming/obs-studio/plugin_config/obs-websocket/config.json"
HOST = "127.0.0.1"
ANSWER_S = 3.0


@dataclass(frozen=True)
class LocalObs:
    enabled: bool
    port: int
    password: str


def _last_used(config: Path) -> float:
    logs = config.parents[2] / "logs"  # ganha um arquivo cada vez que o OBS abre
    return (logs if logs.is_dir() else config).stat().st_mtime


def _find() -> list[LocalObs]:
    """O OBS de cada conta do Windows, do usado por último para o mais antigo."""
    found = []
    for config in sorted(USERS.glob(CONFIG), key=_last_used, reverse=True):
        try:
            data = json.loads(config.read_text(encoding="utf-8"))
            found.append(LocalObs(data["server_enabled"], int(data["server_port"]), str(data["server_password"])))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return found


async def adopt() -> str:
    """Passa a usar a porta e a senha do OBS deste PC. Devolve por que ele ainda não respondeu ('' = respondeu)."""
    found = _find()
    if not found:
        raise ObsError("Não achei o OBS nas contas do Windows deste PC. Se ele estiver instalado, abra o OBS uma vez e tente "
                       "de novo, ou preencha a porta e a senha à mão.")
    enabled = [obs for obs in found if obs.enabled]
    if not enabled:
        raise ObsError(f"O servidor WebSocket do OBS está desligado. Ligue em {WHERE} e tente de novo.")
    chosen, problem = enabled[0], ""
    for candidate in enabled:
        try:
            client = await ObsClient.open(HOST, candidate.port, candidate.password, timeout_s=ANSWER_S,
                                          on_event=lambda *_: None)
        except ObsError as exc:
            problem = problem or str(exc)
        else:
            await client.close()
            chosen, problem = candidate, ""
            break
    cfg = settings_store.system()
    cfg.obs_host, cfg.obs_port, cfg.obs_password = HOST, chosen.port, chosen.password
    settings_store.save(KEY_SYSTEM, cfg, changed=("obs_host", "obs_port", "obs_password"))
    return problem
