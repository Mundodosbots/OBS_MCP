"""Tools do modo automático, notícias, patrocinadores, histórico e configuração."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from app import control, ops, settings_store
from app.db.models import Sponsor
from app.mcp.registry import ToolCtx, tool
from app.mcp.tools.obs import ASK_FIRST, Confirmacao, Vazio, ask
from app.sponsors import service as sponsors
from app.timeutil import now_local


# --------------------------------------------------------------- modo automático
@tool("modo_automatico_status", title="Status do modo automático", permission="ver_estado", model=Vazio, read_only=True,
      description="Estado do modo automático (DESLIGADO, LIGADO, EXECUTANDO_INSERCAO, PAUSADO_MANUAL, ERRO), próximos "
                  "eventos, exibição em andamento, último erro, o que falta configurar, patrocinadores com defeito e "
                  "eventos recentes.")
async def modo_automatico_status(ctx: ToolCtx, _args: Vazio) -> dict:
    return ctx.services.engine.status()


async def _confirm_on(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    cfg = settings_store.automation()
    parts = []
    if cfg.noticia_ativa:
        parts.append(f"1 notícia aos {cfg.noticia_offset_min:g} min")
    if cfg.patrocinador_ativo:
        parts.append(f"1 patrocinador aos {cfg.patrocinador_offset_min:g} min")
    return ask(f"ligar o modo automático (a cada {cfg.bloco_minutos} min: {' e '.join(parts) or 'nada configurado'})")


@tool("ligar_modo_automatico", title="Ligar modo automático", permission="modo_automatico", model=Confirmacao,
      high_impact=True, confirm=_confirm_on,
      description="Liga o modo automático: em cada bloco de minutos entram 1 notícia e 1 patrocinador. Também serve para "
                  "religar na hora depois de uma pausa por mexida no OBS." + ASK_FIRST)
async def ligar_modo_automatico(ctx: ToolCtx, _args: Confirmacao) -> str:
    return ctx.services.engine.turn_on(ctx.principal)


@tool("desligar_modo_automatico", title="Desligar modo automático", permission="modo_automatico", model=Vazio,
      description="Desliga o modo automático na hora (sem confirmação). O que estiver no ar termina normalmente; para "
                  "interromper e voltar para a câmera use botao_panico.")
async def desligar_modo_automatico(ctx: ToolCtx, _args: Vazio) -> str:
    return ctx.services.engine.turn_off(ctx.principal, reason=f"pedido de {ctx.principal.username}")


@tool("botao_panico", title="Botão de pânico", permission="modo_automatico", model=Vazio,
      description="EMERGÊNCIA, sem confirmação: desliga o modo automático, interrompe o que ele estiver exibindo e corta "
                  "para a câmera padrão. NÃO para a transmissão.")
async def botao_panico(ctx: ToolCtx, _args: Vazio) -> str:
    return await ctx.services.engine.panic(ctx.principal)


# ------------------------------------------------------------------ notícias
class ListarNoticias(BaseModel):
    limite: int = Field(default=15, ge=1, le=100, description="Quantidade máxima.")


@tool("listar_noticias", title="Listar notícias", permission="noticias", model=ListarNoticias, read_only=True,
      description="Lista as notícias em destaque já coletadas do site, com 'exibida_hoje', 'bloqueada' e se estão "
                  "elegíveis para entrar.")
async def listar_noticias(ctx: ToolCtx, args: ListarNoticias) -> dict:
    status = ctx.services.collector.status
    return {
        "ultima_coleta": status.last_success_at.isoformat() if status.last_success_at else None,
        "erro_coleta": status.last_error or None,
        "noticias": ops.news_list(args.limite),
    }


class NoticiaId(BaseModel):
    id: int = Field(description="ID da notícia (veja listar_noticias).")


@tool("bloquear_noticia", title="Bloquear notícia", permission="noticias", model=NoticiaId, idempotent=True,
      description="Impede que uma notícia vá ao ar.")
async def bloquear_noticia(ctx: ToolCtx, args: NoticiaId) -> str:
    return ops.news_set_blocked(args.id, True, ctx.principal.username)


@tool("desbloquear_noticia", title="Desbloquear notícia", permission="noticias", model=NoticiaId, idempotent=True,
      description="Libera de novo uma notícia bloqueada.")
async def desbloquear_noticia(ctx: ToolCtx, args: NoticiaId) -> str:
    return ops.news_set_blocked(args.id, False, ctx.principal.username)


class InserirNoticia(BaseModel):
    id: int | None = Field(default=None, description="ID da notícia. Vazio = a mais recente ainda não exibida hoje.")


@tool("inserir_noticia_agora", title="Inserir notícia agora", permission="noticias", model=InserirNoticia,
      description="Põe uma notícia no ar agora, fora do horário do bloco, e volta sozinho para a câmera. Roda em segundo "
                  "plano; só funciona com uma câmera no ar.")
async def inserir_noticia_agora(ctx: ToolCtx, args: InserirNoticia) -> str:
    return ctx.services.engine.insert_news_now(args.id)


# ------------------------------------------------------------ patrocinadores
@tool("listar_patrocinadores", title="Listar patrocinadores", permission="patrocinadores", model=Vazio, read_only=True,
      description="Lista os patrocinadores (ativos primeiro) com situação, defeito no material, validade e exibições.")
async def listar_patrocinadores(_ctx: ToolCtx, _args: Vazio) -> dict:
    proximo = sponsors.next_in_rotation()
    return {
        "proximo_no_rodizio": proximo.name if proximo else None,
        "patrocinadores": [ops.sponsor_dict(s) for s in sponsors.list_sponsors()],
    }


class DadosPatrocinador(BaseModel):
    nome: str | None = Field(default=None, description="Nome do patrocinador.")
    frase: str | None = Field(default=None, description="Frase do card.")
    telefone: str | None = Field(default=None, description="Telefone do card.")
    instagram: str | None = Field(default=None, description="Instagram (com ou sem @).")
    tipo_material: Literal["arquivo", "card", "cena"] | None = Field(
        default=None,
        description="arquivo = imagem ou vídeo em tela cheia, entregue depois com usar_arte_no_patrocinador (fica "
                    "desativado até lá); card = card animado pronto, que o sistema preenche com nome, frase, telefone, "
                    "Instagram e logo; cena = uma cena que já existe no OBS (informe 'cena').")
    cena: str | None = Field(default=None, description="Nome da cena do OBS (para tipo 'cena').")
    duracao_s: float | None = Field(default=None, ge=2, le=600,
                                    description="Tempo no ar de imagem, card ou cena (vídeo usa a duração dele).")
    validade_inicio: date | None = Field(default=None, description="AAAA-MM-DD (opcional).")
    validade_fim: date | None = Field(default=None, description="AAAA-MM-DD (opcional).")
    ativo: bool | None = Field(default=None, description="Se entra no rodízio.")


_FIELDS = {"nome": "name", "frase": "phrase", "telefone": "phone", "instagram": "instagram",
           "tipo_material": "material_type", "cena": "scene_name", "duracao_s": "duration_s",
           "validade_inicio": "valid_from", "validade_fim": "valid_until", "ativo": "active"}


def _to_fields(args: DadosPatrocinador) -> dict[str, Any]:
    return {_FIELDS[k]: v for k, v in args.model_dump(exclude_unset=True).items() if k in _FIELDS}


async def _what_is_missing(ctx: ToolCtx, sponsor: Sponsor) -> str:
    """O próximo passo para o patrocinador poder ir ao ar."""
    if sponsor.material_type == "cena":
        problem = await control.sponsor_scene_problem(ctx.services, sponsor)
        return f" ATENÇÃO: assim ele não vai ao ar: {problem}." if problem else ""
    if sponsor.material_type == "arquivo" and not sponsor.file_path:
        return " Falta a arte: use usar_arte_no_patrocinador, que também o ativa."
    if sponsor.material_type == "card" and not sponsor.logo_path:
        return " Está sem logo: use usar_arte_no_patrocinador com como='logo'."
    return ""


class CadastrarPatrocinador(DadosPatrocinador):
    nome: str = Field(description="Nome do patrocinador.")


@tool("cadastrar_patrocinador", title="Cadastrar patrocinador", permission="patrocinadores", model=CadastrarPatrocinador,
      description="Cadastra um patrocinador novo.")
async def cadastrar_patrocinador(ctx: ToolCtx, args: CadastrarPatrocinador) -> dict:
    fields = _to_fields(args)
    if fields.get("material_type", "arquivo") == "arquivo":
        fields["active"] = False  # ainda sem arte: usar_arte_no_patrocinador ativa
    sponsor = sponsors.create_sponsor(fields)
    return {"mensagem": f"Patrocinador '{sponsor.name}' cadastrado (id {sponsor.id})." + await _what_is_missing(ctx, sponsor),
            "patrocinador": ops.sponsor_dict(sponsor)}


class EditarPatrocinador(DadosPatrocinador):
    id: int = Field(description="ID do patrocinador.")


@tool("editar_patrocinador", title="Editar patrocinador", permission="patrocinadores", model=EditarPatrocinador,
      description="Edita os dados de um patrocinador (só os campos informados mudam).")
async def editar_patrocinador(ctx: ToolCtx, args: EditarPatrocinador) -> dict:
    sponsor = sponsors.update_sponsor(args.id, _to_fields(args))
    return {"mensagem": f"Patrocinador '{sponsor.name}' atualizado." + await _what_is_missing(ctx, sponsor),
            "patrocinador": ops.sponsor_dict(sponsor)}


class AtivarPatrocinador(BaseModel):
    id: int = Field(description="ID do patrocinador.")
    ativo: bool = Field(description="true ativa (entra no rodízio), false desativa.")


@tool("ativar_desativar_patrocinador", title="Ativar/desativar patrocinador", permission="patrocinadores",
      model=AtivarPatrocinador, idempotent=True, description="Ativa ou desativa um patrocinador no rodízio.")
async def ativar_desativar_patrocinador(_ctx: ToolCtx, args: AtivarPatrocinador) -> str:
    sponsor = sponsors.set_active(args.id, args.ativo)
    return f"Patrocinador '{sponsor.name}' {'ativado' if args.ativo else 'desativado'}."


class PatrocinadorId(BaseModel):
    id: int = Field(description="ID do patrocinador.")


@tool("tentar_patrocinador_de_novo", title="Tentar patrocinador de novo", permission="patrocinadores",
      model=PatrocinadorId, idempotent=True,
      description="Um material com defeito tira o patrocinador do rodízio por 1 hora. Depois de consertar, use isto para "
                  "ele voltar já, sem esperar.")
async def tentar_patrocinador_de_novo(_ctx: ToolCtx, args: PatrocinadorId) -> str:
    return f"Patrocinador '{sponsors.try_again(args.id).name}' voltou para o rodízio."


class InserirPatrocinador(BaseModel):
    id: int | None = Field(default=None, description="ID do patrocinador. Vazio = próximo do rodízio.")


@tool("inserir_patrocinador_agora", title="Inserir patrocinador agora", permission="patrocinadores",
      model=InserirPatrocinador,
      description="Põe um patrocinador no ar agora, em tela cheia, e volta sozinho para a câmera. Roda em segundo plano; "
                  "só funciona com uma câmera no ar.")
async def inserir_patrocinador_agora(ctx: ToolCtx, args: InserirPatrocinador) -> str:
    return ctx.services.engine.insert_sponsor_now(args.id)


# ----------------------------------------------------------------- histórico
class Historico(BaseModel):
    data_inicio: date | None = Field(default=None, description="AAAA-MM-DD (padrão: hoje).")
    data_fim: date | None = Field(default=None, description="AAAA-MM-DD (padrão: igual ao início).")
    patrocinador_id: int | None = Field(default=None, description="Filtrar por patrocinador.")
    tipo: Literal["noticia", "patrocinador"] | None = Field(default=None, description="Filtrar por tipo.")
    limite: int = Field(default=100, ge=1, le=1000)


@tool("historico_exibicoes", title="Histórico de exibições", permission="auditoria", model=Historico, read_only=True,
      description="Registro de notícias e patrocinadores exibidos (comprovante para o patrocinador), com filtros. "
                  "Resultados: exibido, pulado, falhou, interrompido.")
async def historico_exibicoes(_ctx: ToolCtx, args: Historico) -> dict:
    start = args.data_inicio or now_local().date()
    end = args.data_fim or start
    rows = ops.display_history(start=start, end=end, sponsor_id=args.patrocinador_id, kind=args.tipo, limit=args.limite)
    resumo: dict[str, int] = {}
    for row in rows:
        resumo[row["resultado"]] = resumo.get(row["resultado"], 0) + 1
    return {"periodo": f"{start.isoformat()} a {end.isoformat()}", "resumo": resumo, "exibicoes": rows}


# -------------------------------------------------------------- configuração
class ConfigurarAutomacao(BaseModel):
    alteracoes: dict[str, Any] = Field(
        description="Campos a mudar ({} só mostra a configuração atual). Principais: bloco_minutos, noticia_ativa, "
                    "patrocinador_ativo, noticia_offset_min, patrocinador_offset_min, limite_tentativa_min, "
                    "noticia_duracao_s, patrocinador_imagem_duracao_s, patrocinador_video_max_s, patrocinador_sem_som, "
                    "transicao_entrada e transicao_saida ({tipo: fade ou cut, duracao_ms}), esconder_cartao (o cartão "
                    "do programa some do GC durante a exibição), noticia_chamada, intervalo_minimo_entre_insercoes_s, "
                    "retomar_apos_reinicio, retomar_pausa_manual_min (minutos sem mexida no OBS para religar sozinho "
                    "depois de uma pausa; 0 = não religa).")


@tool("configurar_automacao", title="Configurar automação", permission="automacao_config", model=ConfigurarAutomacao,
      description="Mostra ou muda os tempos, durações e transições do modo automático.")
async def configurar_automacao(_ctx: ToolCtx, args: ConfigurarAutomacao) -> dict:
    if not args.alteracoes:
        return {"configuracao_atual": settings_store.automation().model_dump(mode="json")}
    cfg = ops.configure_automation(args.alteracoes)
    return {"mensagem": f"Configuração salva: {', '.join(sorted(args.alteracoes))}.",
            "configuracao_atual": cfg.model_dump(mode="json")}
