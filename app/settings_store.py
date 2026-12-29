"""Configurações de negócio guardadas no banco (tabela `settings`) e editáveis no painel."""

from __future__ import annotations

import copy
import logging
import re
import threading
from collections.abc import Collection
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.db.models import Setting
from app.db.session import db_session

log = logging.getLogger(__name__)

TransitionType = Literal["vinheta", "fade", "cut"]
TRANSITION_LABELS: dict[str, str] = {"vinheta": "Vinheta animada", "fade": "Esmaecer", "cut": "Corte seco"}
WIPE_COVERS_S = 0.7  # da ordem à página do GC até a vinheta cobrir a tela toda (ver layouts/gc.html)

DEFAULT_FEEDS = [
    "https://radio93fm.com.br/category/destaques/feed",
]
FALLBACK_FEED = "https://radio93fm.com.br/feed"


class TransitionConfig(BaseModel):
    tipo: TransitionType = "fade"
    duracao_ms: int = Field(default=500, ge=50, le=5000)

    @property
    def duration_s(self) -> float:
        """Quanto antes do corte (vinheta) ou depois dele (esmaecer) a imagem que sai deixa de aparecer inteira."""
        return {"fade": self.duracao_ms / 1000, "vinheta": WIPE_COVERS_S, "cut": 0.0}[self.tipo]


class AutomationConfig(BaseModel):
    # Blocos
    bloco_minutos: int = Field(default=10, ge=5, le=120)
    noticia_ativa: bool = True
    noticia_offset_min: float = Field(default=2, ge=0, le=119)
    patrocinador_ativo: bool = True
    patrocinador_offset_min: float = Field(default=7, ge=0, le=119)
    limite_tentativa_min: float = Field(default=9, ge=0, le=120)
    intervalo_tentativa_s: int = Field(default=15, ge=5, le=600)
    preparacao_s: int = Field(default=30, ge=0, le=300)
    intervalo_minimo_entre_insercoes_s: int = Field(default=60, ge=0, le=1800)

    # Durações
    noticia_duracao_s: float = Field(default=20, ge=3, le=600)
    patrocinador_imagem_duracao_s: float = Field(default=10, ge=2, le=600)
    patrocinador_video_max_s: float = Field(default=120, ge=5, le=1800)
    patrocinador_sem_som: bool = True  # o áudio da rádio continua; o do vídeo não entra por cima

    # No ar
    transicao_entrada: TransitionConfig = TransitionConfig(tipo="vinheta")
    transicao_saida: TransitionConfig = TransitionConfig(tipo="vinheta")
    esconder_cartao: bool = True  # o cartão do programa some do GC durante a inserção; faixa e relógio ficam

    # Notícias
    noticia_chamada: str = Field(default="Fique por dentro", max_length=80)
    noticia_imagem_padrao: str = ""
    feeds: list[str] = Field(default_factory=lambda: list(DEFAULT_FEEDS))
    feed_reserva: str = FALLBACK_FEED
    feed_reserva_categoria: str = "Destaques"
    coleta_intervalo_min: int = Field(default=5, ge=1, le=120)
    buscar_imagem_na_pagina: bool = True
    titulo_max_caracteres: int = Field(default=90, ge=20, le=300)
    noticia_janela_horas: int = Field(default=24, ge=1, le=168)
    limpeza_midia_dias: int = Field(default=7, ge=1, le=365)

    # Comportamento
    montar_sozinho: bool = True  # cenas do sistema, GC nas câmeras e senha do OBS: ver app/automation/keeper.py
    retomar_apos_reinicio: bool = False
    # Depois de uma pausa por mexida manual, religa sozinho quando ninguém troca a cena do ar por este tempo
    # (cada nova mexida recomeça a contagem). 0 = só volta quando alguém religar.
    retomar_pausa_manual_min: int = Field(default=5, ge=0, le=120)


class ObsRef(BaseModel):
    """Cena ou fonte do OBS: vale o uuid; o nome serve para reencontrar quando o uuid não existe mais."""

    uuid: str = ""
    nome: str = ""


class CameraRole(ObsRef):
    # Fonte de vídeo que aparece na janelinha da notícia. Vazio = o sistema descobre sozinho.
    janela: ObsRef = ObsRef()


class RolesConfig(BaseModel):
    cameras: list[CameraRole] = Field(default_factory=list)
    camera_padrao: ObsRef = ObsRef()
    noticia: ObsRef = ObsRef(nome="NOTICIA AUTO")
    patrocinio: ObsRef = ObsRef(nome="PATROCINIO AUTO")
    card: ObsRef = ObsRef(nome="PATROCINIO CARD")
    gc: ObsRef = ObsRef(nome="GC")


ROLE_LABELS: dict[str, str] = {
    "cameras": "Câmeras",
    "camera_padrao": "Câmera padrão",
    "noticia": "Cena da notícia",
    "patrocinio": "Cena do patrocinador (vídeo e imagem)",
    "card": "Cena do card de patrocinador",
    "gc": "Cena do GC",
}


class GcConfig(BaseModel):
    visivel: bool = True
    relogio: bool = True
    letreiro: bool = True
    cartao: bool = True  # só aparece quando há programa, apresentador ou frase
    programa: str = Field(default="", max_length=80)
    apresentador: str = Field(default="", max_length=80)
    frase: str = Field(default="", max_length=120)
    acompanhar_grade: bool = False  # o cartão mostra o programa que está valendo, em vez do que foi escrito aqui


class RadioConfig(BaseModel):
    """O que as telas dizem da rádio. Nada vem preenchido: quem informa é a própria rádio."""

    nome: str = Field(default="", max_length=80)
    frequencia: str = Field(default="", max_length=40)
    slogan: str = Field(default="", max_length=120)
    cidade: str = Field(default="", max_length=80)
    estudio: str = Field(default="", max_length=60)
    whatsapp: str = Field(default="", max_length=40)
    whatsapp_frase: str = Field(default="", max_length=80)
    site: str = Field(default="", max_length=120)
    instagram: str = Field(default="", max_length=80)
    facebook: str = Field(default="", max_length=80)
    youtube: str = Field(default="", max_length=80)
    tiktok: str = Field(default="", max_length=80)
    logo: int | None = Field(default=None, ge=1)  # número da arte na biblioteca
    avisos: list[str] = Field(default_factory=list, max_length=20)  # frases fixas do letreiro das telas


_SITE = re.compile(r"(?:https://)?((?:[a-z0-9-]{1,63}\.)+[a-z]{2,24})(?:/.*)?")
_NOT_OUTSIDE = (".localhost", ".local", ".lan", ".internal", ".home", ".test")


def clean_site(text: str) -> str:
    """`https://nome.do.site`, sem caminho: é assim que ele entra na regra de segurança das telas."""
    match = _SITE.fullmatch(text.strip().lower())
    if match is None or match[1].endswith(_NOT_OUTSIDE):
        raise ValueError("escreva o endereço de um site da internet, como https://exemplo.com.br")
    return f"https://{match[1]}"


class ScreensConfig(BaseModel):
    """Telas em HTML (app/screens)."""

    sites: list[str] = Field(default_factory=list, max_length=20)  # sites de fora que as páginas podem usar
    patrocinador_troca_s: int = Field(default=8, ge=3, le=120)  # tempo de cada patrocinador nos cards

    @field_validator("sites")
    @classmethod
    def _only_sites(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(map(clean_site, value)))


class ProgramsConfig(BaseModel):
    troca_automatica: bool = False  # põe no ar a cena do programa quando ele começa
    transicao: TransitionConfig = TransitionConfig(tipo="fade", duracao_ms=700)


class SongConfig(BaseModel):
    """De onde vem o nome da música que está tocando."""

    origem: Literal["desligada", "manual", "arquivo", "endereco", "envio"] = "desligada"
    arquivo: str = Field(default="", max_length=500)  # texto que o programa de músicas da rádio grava
    endereco: str = Field(default="", max_length=500)  # página de estado do Icecast ou Shoutcast, ou o próprio áudio
    rede_local: bool = False  # o endereço é de outro computador da rádio (só o superadmin pode)
    ignorar: list[str] = Field(default_factory=list, max_length=40)  # palavras de vinheta e comercial: não mostra
    codigo: str = Field(default="", max_length=64)  # hash do código do link por onde outro sistema avisa
    validade_min: int = Field(default=10, ge=1, le=240)  # sem novidade por este tempo, a tela esconde a música


class WeatherConfig(BaseModel):
    """Tempo na cidade, pelo MET Norway. O serviço é gratuito, mas exige o contato de quem consulta."""

    ligado: bool = False
    cidade: str = Field(default="", max_length=60)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    contato: str = Field(default="", max_length=120)  # site ou e-mail da rádio


class SoundMeasure(BaseModel):
    """Última medição do som que estava no ar."""

    ok: bool = False
    texto: str = "Com uma câmera no ar e a rádio tocando, meça o som."
    faltam: dict[str, list[str]] = Field(default_factory=dict)  # câmera → fontes no ar que não estão nela


class SystemConfig(BaseModel):
    """Sobrescritas feitas na tela Sistema (vazio = usa o valor do .env)."""

    obs_host: str = ""
    obs_port: int | None = Field(default=None, ge=1, le=65535)
    obs_password: str = ""
    public_url: str = ""
    copia_segunda_pasta: str = ""  # cópia de segurança em outro disco (ver app/backup.py)

    @field_validator("obs_host")
    @classmethod
    def _valid_host(cls, value: str) -> str:
        host = value.strip()
        if host and not re.fullmatch(r"[\w.-]+|\[[0-9A-Fa-f:.]+\]", host):
            raise ValueError("escreva só o nome ou o IP do computador, sem http:// e sem a porta (exemplo: 127.0.0.1)")
        return host

    @field_validator("public_url")
    @classmethod
    def _clean_url(cls, value: str) -> str:
        return value.strip().rstrip("/")


M = TypeVar("M", bound=BaseModel)

_MISSING = object()
_cache: dict[str, Any] = {}
_reported: dict[str, list[str]] = {}  # campos inválidos já avisados no log
_lock = threading.Lock()

KEY_AUTOMATION = "automacao"
KEY_ROLES = "papeis"
KEY_GC = "gc"
KEY_SYSTEM = "sistema"
KEY_ENGINE_STATE = "estado_motor"
KEY_INSERTION = "insercoes_por_desfazer"
KEY_SOUND_CHECK = "som_medido"
KEY_GC_PLACED = "gc_ja_colocado"  # câmeras (uuid) em que o zelador já pôs o GC
KEY_RADIO = "radio"
KEY_SCREENS = "telas"
KEY_PROGRAMS = "programas"
KEY_SONG = "musica"
KEY_WEATHER = "tempo"
KEY_ON_AIR = "programa_no_ar"  # programa começado à mão e o último que o sistema pôs no ar
KEY_MADE_SCENES = "cenas_feitas"  # cenas (uuid) criadas a pedido de um agente: nelas ele pode mexer sem perguntar
KEY_OVERLAY = "animacao_por_cima"  # a última animação posta por cima da cena no ar: sai se o serviço ou o OBS cair

SECTIONS: dict[str, tuple[str, type[BaseModel]]] = {
    KEY_AUTOMATION: ("Automação", AutomationConfig),
    KEY_ROLES: ("Câmeras e cenas", RolesConfig),
    KEY_GC: ("GC", GcConfig),
    KEY_SYSTEM: ("Sistema", SystemConfig),
    KEY_RADIO: ("Dados da rádio", RadioConfig),
    KEY_SCREENS: ("Telas", ScreensConfig),
    KEY_PROGRAMS: ("Programas", ProgramsConfig),
    KEY_SONG: ("Música", SongConfig),
    KEY_WEATHER: ("Tempo", WeatherConfig),
}


def get_raw(key: str, default: Any = None) -> Any:
    with _lock:
        value = _cache.get(key)
    if value is None:
        with db_session() as session:
            row = session.get(Setting, key)
            value = _MISSING if row is None or row.value is None else row.value
        with _lock:
            value = _cache.setdefault(key, value)  # se alguém gravou enquanto lia, vale o gravado
    return default if value is _MISSING else copy.deepcopy(value)


def set_raw(key: str, value: Any) -> None:
    with db_session() as session:
        row = session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value))
        else:
            row.value = value
    with _lock:
        _cache[key] = _MISSING if value is None else copy.deepcopy(value)


def load(key: str, model: type[M]) -> M:
    """Configuração guardada. Um campo inválido volta ao padrão e os outros continuam valendo."""
    value, ignored = _valid_part(model, get_raw(key, {}))
    if _reported.get(key, []) != ignored:
        _reported[key] = ignored
        if ignored:  # sem o valor: pode ser a senha do OBS
            log.warning("Configuração '%s' com valor inválido no banco, vale o padrão em: %s", key, ", ".join(ignored))
    return value


def _valid_part(model: type[M], raw: Any) -> tuple[M, list[str]]:
    """Tira só o que não valida (um item de lista, um campo de dentro) até o resto ser aceito."""
    data = copy.deepcopy(raw)
    ignored: list[str] = []
    while True:
        try:
            return model.model_validate(data), ignored
        except ValidationError as exc:
            # de trás para frente: tirar o item 0 de uma lista mudaria a posição dos seguintes
            paths = sorted({error["loc"] for error in exc.errors()}, reverse=True,
                           key=lambda path: [(part, "") if isinstance(part, int) else (-1, part) for part in path])
            dropped = [path for path in paths if _drop(data, path)]
            if not dropped:
                return model(), ["todos os campos"]
            ignored += [".".join(str(part) for part in path) for path in dropped]


def _drop(data: Any, path: tuple[int | str, ...]) -> bool:
    for part in path[:-1]:
        try:
            data = data[part]
        except (KeyError, IndexError, TypeError):
            return False
    try:
        del data[path[-1]]
    except (KeyError, IndexError, TypeError):
        return False
    return True


def problems() -> list[str]:
    """Campos guardados com valor inválido, que estão valendo o padrão (para avisar no painel)."""
    return [f"{label}: {field}" for key, (label, model) in SECTIONS.items()
            for field in _valid_part(model, get_raw(key, {}))[1]]


def save(key: str, value: BaseModel, *, changed: Collection[str] | None = None) -> None:
    """Grava a configuração. `changed`: só estes campos mudaram; outro que esteja inválido no banco continua guardado
    (e avisado no painel), em vez de virar o padrão sem ninguém pedir."""
    data = value.model_dump(mode="json")
    raw = get_raw(key, {})
    if changed is not None and isinstance(raw, dict):
        invalid = {field.split(".")[0] for field in _valid_part(type(value), raw)[1]}
        data.update({name: raw[name] for name in invalid.difference(changed) if name in raw})
    set_raw(key, data)


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _reported.clear()


def automation() -> AutomationConfig:
    return load(KEY_AUTOMATION, AutomationConfig)


def roles() -> RolesConfig:
    return load(KEY_ROLES, RolesConfig)


def gc() -> GcConfig:
    return load(KEY_GC, GcConfig)


def sound() -> SoundMeasure:
    return load(KEY_SOUND_CHECK, SoundMeasure)


def system() -> SystemConfig:
    return load(KEY_SYSTEM, SystemConfig)


def radio() -> RadioConfig:
    return load(KEY_RADIO, RadioConfig)


def screens() -> ScreensConfig:
    return load(KEY_SCREENS, ScreensConfig)


def programs() -> ProgramsConfig:
    return load(KEY_PROGRAMS, ProgramsConfig)


def song() -> SongConfig:
    return load(KEY_SONG, SongConfig)


def weather() -> WeatherConfig:
    return load(KEY_WEATHER, WeatherConfig)
