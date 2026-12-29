"""Papéis de usuário e catálogo de permissões."""

from __future__ import annotations

from dataclasses import dataclass, field

PERMISSIONS: dict[str, str] = {
    "ver_estado": "Ver estado do OBS e da automação",
    "cortar_cameras": "Trocar a cena no ar e no preview",
    "gc": "GC: letreiro, relógio e cartão do programa",
    "textos_imagens": "Textos, imagens e layouts",
    "audio": "Som das fontes",
    "transmissao": "Iniciar/parar transmissão",
    "gravacao": "Iniciar/parar gravação",
    "cenas_fontes": "Cenas e fontes (mostrar, criar, mover e remover)",
    "telas": "Telas em HTML e animações",
    "programas": "Programas, listas das telas, dados da rádio, música e tempo",
    "modo_automatico": "Ligar/desligar modo automático e botão de pânico",
    "automacao_config": "Configurar automação, câmeras e cenas do sistema",
    "noticias": "Notícias",
    "patrocinadores": "Patrocinadores",
    "usuarios": "Gerenciar usuários",
    "tokens_proprios": "Criar e revogar os próprios tokens",
    "auditoria": "Ver auditoria e log de exibições",
    "obs_avancado": "Comandos avançados do OBS e sites liberados nas telas",
    "sistema": "Sistema (somente superadmin)",
}

ALL_PERMISSIONS = frozenset(PERMISSIONS)

ROLE_SUPERADMIN = "superadmin"
ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operador"

ROLE_LABELS = {
    ROLE_SUPERADMIN: "Superadmin",
    ROLE_ADMIN: "Admin",
    ROLE_OPERATOR: "Operador",
}


def permissions_for(role: str, granted: list[str] | None) -> frozenset[str]:
    if role == ROLE_SUPERADMIN:
        return ALL_PERMISSIONS
    if role == ROLE_ADMIN:
        return ALL_PERMISSIONS - {"sistema"}
    return frozenset(p for p in (granted or []) if p in ALL_PERMISSIONS and p != "sistema")


@dataclass(frozen=True)
class Principal:
    """Quem está agindo (usuário + credencial usada)."""

    user_id: int
    username: str
    role: str
    permissions: frozenset[str]
    credential_kind: str  # sessao | token | oauth | sistema
    credential_id: str = ""
    credential_label: str = ""
    ip: str = ""
    extra: dict = field(default_factory=dict, compare=False, hash=False)

    def has(self, permission: str) -> bool:
        return permission in self.permissions

    @property
    def is_superadmin(self) -> bool:
        return self.role == ROLE_SUPERADMIN

    @property
    def credential_text(self) -> str:
        if self.credential_kind == "sessao":
            return "painel"
        if self.credential_label:
            return f"{self.credential_kind}:{self.credential_label}"
        return self.credential_kind


SYSTEM_PRINCIPAL = Principal(
    user_id=0,
    username="sistema",
    role=ROLE_SUPERADMIN,
    permissions=ALL_PERMISSIONS,
    credential_kind="sistema",
)


def can_manage(actor: Principal, target_role: str) -> bool:
    """Quem pode criar/editar usuários de qual papel."""
    if not actor.has("usuarios"):
        return False
    if actor.role == ROLE_SUPERADMIN:
        return True
    # Admin (e operador com 'usuarios') só gerenciam operadores.
    return target_role == ROLE_OPERATOR


def grantable(actor: Principal) -> frozenset[str]:
    """Permissões que o ator pode dar a um operador (só as que ele mesmo tem)."""
    return frozenset(p for p in actor.permissions if p != "sistema")
