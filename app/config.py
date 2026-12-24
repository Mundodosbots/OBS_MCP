"""Configuração de infraestrutura (lida do `.env` e de variáveis de ambiente).

Regras de negócio (tempos, papéis, transições...) NÃO ficam aqui: ficam no banco e são
editadas pelo painel (ver `app/settings_store.py`).
"""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_DIR = Path(__file__).resolve().parent.parent


def _env_files() -> tuple[str, ...]:
    """Arquivos `.env` considerados, do menos para o mais prioritário.

    - `<repo>/.env` (desenvolvimento);
    - `<pasta-mãe>/.env` quando o repositório está em `...\\OBS-AGENTE\\app` (produção);
    - `OBS_AGENTE_ENV_FILE`, se definido (o serviço do Windows define).
    """
    candidates: list[Path] = [REPO_DIR / ".env"]
    if REPO_DIR.name.lower() == "app":
        candidates.append(REPO_DIR.parent / ".env")
    explicit = os.environ.get("OBS_AGENTE_ENV_FILE")
    if explicit:
        candidates.append(Path(explicit))
    return tuple(str(p) for p in candidates if p.is_file())


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_files(),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Segurança
    secret_key: str = Field(default="", description="Chave secreta (sessões/CSRF). Gerada se vazia.")
    public_url: str = Field(default="", description="Endereço https público do painel, ex.: https://obs.seudominio.com.br")

    # Servidor web
    host: str = "0.0.0.0"
    port: int = 8770
    forwarded_allow_ips: str = "127.0.0.1"

    # Pastas
    data_dir: Path = REPO_DIR / "data"
    media_dir: Path = REPO_DIR / "media"
    database_url: str = ""

    # Servidor WebSocket do OBS (valores padrão; a tela Sistema pode trocar)
    obs_host: str = "127.0.0.1"
    obs_port: int = 4455
    obs_password: str = ""
    obs_poll_interval_s: float = 1.0
    obs_timeout_s: float = 5.0

    # Geral
    timezone: str = "America/Cuiaba"
    log_level: str = "INFO"
    log_to_file: bool = True
    log_to_console: bool = True
    start_background_tasks: bool = True
    auto_migrate: bool = True

    # MCP / limites
    mcp_json_response: bool = True
    mcp_rate_per_minute: int = 240
    login_rate_per_minute: int = 30

    @property
    def effective_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_dir / 'obs_agente.db').as_posix()}"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def backups_dir(self) -> Path:
        return self.data_dir / "backups"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.logs_dir,
            self.media_dir,
            self.media_dir / "noticias",
            self.media_dir / "patrocinadores",
        ):
            path.mkdir(parents=True, exist_ok=True)

    def resolved_secret_key(self) -> str:
        """Usa SECRET_KEY do .env; se vazio, gera uma e guarda em data/secret_key."""
        if self.secret_key:
            return self.secret_key
        self.data_dir.mkdir(parents=True, exist_ok=True)
        key_file = self.data_dir / "secret_key"
        if key_file.is_file():
            value = key_file.read_text(encoding="utf-8").strip()
            if value:
                return value
        value = secrets.token_urlsafe(48)
        key_file.write_text(value, encoding="utf-8")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
