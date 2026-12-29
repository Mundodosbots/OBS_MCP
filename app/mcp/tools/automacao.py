"""Tools do modo automático, notícias, patrocinadores, histórico e configuração."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from app import control, ops, settings_store
from app.automation import scheduler
from app.db.models import Sponsor
from app.mcp.registry import ToolCtx, only_look, tool
from app.mcp.tools.obs import ASK_FIRST, CONFIRM_FIELD, WHEN_LIVE, Confirmacao, Vazio, ask, ask_live
from app.obs import resolver
from app.programs import service as programs
from app.screens import service as screens
from app.settings_store import CameraRole, ObsRef
from app.sponsors import service as sponsors
from app.timeutil import fmt_local, now_local


# --------------------------------------------------------------- modo automático
@tool("modo_automatico_status", title="Status do modo automático", permission="ver_estado", model=Vazio, read_only=True,
      description="Estado do modo automático (DESLIGADO, LIGADO, EXECUTANDO_INSERCAO, PAUSADO_MANUAL, ERRO), próximos "
                  "eventos, exibição em andamento, último erro, o que falta configurar, patrocinadores com defeito e "
                  "eventos recentes.")
async def modo_automatico_status(ctx: ToolCtx, _args: Vazio) -> dict:
    return ctx.services.engine.status()


async def _confirm_on(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    return ask(f"ligar o modo automático ({scheduler.describe(settings_store.automation())})")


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
    confirmado: bool = CONFIRM_FIELD


async def _ask_news(ctx: ToolCtx, args: InserirNoticia) -> tuple[str, str] | None:
    await ctx.services.obs.fresh()
    return ask_live(ctx, f"mostrar agora, em tela cheia, a notícia «{ctx.services.engine.ready_news(args.id)}»")


@tool("inserir_noticia_agora", title="Inserir notícia agora", permission="noticias", model=InserirNoticia, ask_when=_ask_news,
      description="Põe uma notícia no ar agora, fora do horário do bloco, e volta sozinho para a cena de antes. Roda em "
                  "segundo plano; só funciona com uma câmera ou a tela de um programa no ar." + WHEN_LIVE)
async def inserir_noticia_agora(ctx: ToolCtx, args: InserirNoticia) -> str:
    return ctx.services.engine.insert_news_now(args.id)


@tool("buscar_noticias", title="Buscar notícias agora", permission="noticias", model=Vazio,
      description="Busca as notícias no site agora. O sistema já faz isso sozinho de tempos em tempos.")
async def buscar_noticias(ctx: ToolCtx, _args: Vazio) -> str:
    return await ops.collect_news(ctx.services)


# ------------------------------------------------------------ patrocinadores
@tool("listar_patrocinadores", title="Listar patrocinadores", permission="patrocinadores", model=Vazio, read_only=True,
      description="Lista os patrocinadores (ativos primeiro) com situação, defeito no material, validade, exibições e onde "
                  "aparecem: nível, card, tela cheia, programas e intervalo.")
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
                    "desativado até lá, a não ser com tela_cheia=false); card = card animado pronto, que o sistema preenche "
                    "com nome, frase, telefone, Instagram e logo; cena = uma cena que já existe no OBS (informe 'cena').")
    cena: str | None = Field(default=None, description="Nome da cena do OBS (para tipo 'cena').")
    duracao_s: float | None = Field(default=None, ge=2, le=600,
                                    description="Tempo no ar de imagem, card ou cena (vídeo usa a duração dele).")
    validade_inicio: date | None = Field(default=None, description="AAAA-MM-DD (opcional).")
    validade_fim: date | None = Field(default=None, description="AAAA-MM-DD (opcional).")
    ativo: bool | None = Field(default=None, description="Se aparece: nos cards das telas e em tela cheia.")
    nivel: Literal["master", "apoio"] | None = Field(default=None, description="master = card grande nas telas; apoio = pequeno.")
    no_card: bool | None = Field(default=None, description="Aparece nos cards fixos das telas (padrão: sim).")
    tela_cheia: bool | None = Field(default=None, description="Entra em tela cheia (padrão: sim).")
    programas: list[str] | None = Field(default=None, description="Só aparece nestes programas (veja listar_programas). [] = em "
                                                                  "todos.")
    a_cada_min: int | None = Field(default=None, ge=0, le=1440,
                                   description="Tela cheia de tantos em tantos minutos, fora do rodízio. 0 = volta ao rodízio.")


_FIELDS = {"nome": "name", "frase": "phrase", "telefone": "phone", "instagram": "instagram",
           "tipo_material": "material_type", "cena": "scene_name", "duracao_s": "duration_s",
           "validade_inicio": "valid_from", "validade_fim": "valid_until", "ativo": "active",
           "nivel": "level", "no_card": "on_card", "tela_cheia": "on_full"}


def _to_fields(args: DadosPatrocinador) -> dict[str, Any]:
    fields = {_FIELDS[k]: v for k, v in args.model_dump(exclude_unset=True).items() if k in _FIELDS}
    if args.programas is not None:
        fields["program_ids"] = [programs.find(name).id for name in args.programas]
    if args.a_cada_min is not None:
        fields["gap_min"] = args.a_cada_min or None
    return fields


async def _what_is_missing(ctx: ToolCtx, sponsor: Sponsor) -> str:
    """O próximo passo para o patrocinador poder ir ao ar."""
    if sponsor.material_type == "cena":
        problem = await control.sponsor_scene_problem(ctx.services, sponsor)
        return f" ATENÇÃO: assim ele não vai ao ar: {problem}." if problem else ""
    if sponsor.on_full and sponsor.material_type == "arquivo" and not sponsor.file_path:
        return " Falta a arte de tela cheia: use usar_arte_no_patrocinador, que também o ativa. Se ele é só dos cards das " \
               "telas, use tela_cheia=false."
    if not sponsor.logo_path and (sponsor.material_type == "card" or sponsor.on_card and screens.list_screens()):
        return " Está sem logo, e no card sai só o nome: use usar_arte_no_patrocinador com como='logo'."
    return ""


class CadastrarPatrocinador(DadosPatrocinador):
    nome: str = Field(description="Nome do patrocinador.")


@tool("cadastrar_patrocinador", title="Cadastrar patrocinador", permission="patrocinadores", model=CadastrarPatrocinador,
      description="Cadastra um patrocinador novo: contatos, o material de tela cheia, em que programas aparece, se fica nos cards "
                  "das telas, se entra em tela cheia e de quanto em quanto tempo.")
async def cadastrar_patrocinador(ctx: ToolCtx, args: CadastrarPatrocinador) -> dict:
    fields = _to_fields(args)
    if fields.get("material_type", "arquivo") == "arquivo" and fields.get("on_full", True):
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
    ativo: bool = Field(description="true ativa; false tira do ar, dos cards e da tela cheia, sem apagar o cadastro.")


@tool("ativar_desativar_patrocinador", title="Ativar/desativar patrocinador", permission="patrocinadores",
      model=AtivarPatrocinador, idempotent=True,
      description="Ativa ou desativa um patrocinador, nos cards das telas e na tela cheia.")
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
    confirmado: bool = CONFIRM_FIELD


async def _ask_sponsor(ctx: ToolCtx, args: InserirPatrocinador) -> tuple[str, str] | None:
    await ctx.services.obs.fresh()
    return ask_live(ctx, f"mostrar agora, em tela cheia, o patrocinador '{ctx.services.engine.ready_sponsor(args.id).name}'")


@tool("inserir_patrocinador_agora", title="Inserir patrocinador agora", permission="patrocinadores",
      model=InserirPatrocinador, ask_when=_ask_sponsor,
      description="Põe um patrocinador no ar agora, em tela cheia, e volta sozinho para a cena de antes. Roda em segundo "
                  "plano; só funciona com uma câmera ou a tela de um programa no ar." + WHEN_LIVE)
async def inserir_patrocinador_agora(ctx: ToolCtx, args: InserirPatrocinador) -> str:
    return ctx.services.engine.insert_sponsor_now(args.id)


class RemoverPatrocinador(BaseModel):
    id: int = Field(description="ID do patrocinador (veja listar_patrocinadores).")
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove_sponsor(_ctx: ToolCtx, args: RemoverPatrocinador) -> tuple[str, str]:
    sponsor = sponsors.get_sponsor(args.id)
    if sponsor is None:
        raise ops.OpError("Patrocinador não encontrado. Veja os números em listar_patrocinadores.")
    return ask(f"APAGAR o patrocinador '{sponsor.name}', com o material e o logo dele (não dá para desfazer)")


@tool("remover_patrocinador", title="Apagar patrocinador", permission="patrocinadores", model=RemoverPatrocinador,
      high_impact=True, confirm=_confirm_remove_sponsor,
      description="Apaga um patrocinador de vez. O histórico de exibições continua guardado. Para só tirar do ar, prefira "
                  "ativar_desativar_patrocinador." + ASK_FIRST)
async def remover_patrocinador(_ctx: ToolCtx, args: RemoverPatrocinador) -> str:
    return ops.delete_sponsor(args.id)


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
    rows, totals = ops.display_history(start, end, sponsor_id=args.patrocinador_id, kind=args.tipo, limit=args.limite)
    total = sum(totals.values())
    reply = {"periodo": f"{start.isoformat()} a {end.isoformat()}", "total": total, "resumo": totals}
    if total > len(rows):
        reply["aviso"] = f"A lista traz só as {len(rows)} mais recentes. O total e o resumo contam todas."
    return {**reply, "exibicoes": rows}


class VerAuditoria(BaseModel):
    usuario: str = Field(default="", description="Só o que esta pessoa fez.")
    acao: str = Field(default="", description="Só as ações com este texto, ex.: tela, patrocinador, transmissao.")
    resultado: Literal["", "ok", "erro", "negado", "pendente"] = ""
    com_consultas: bool = Field(default=False, description="true traz também quem só consultou, sem mudar nada.")
    limite: int = Field(default=30, ge=1, le=200)


@tool("ver_auditoria", title="Ver auditoria", permission="auditoria", model=VerAuditoria, read_only=True,
      description="Mostra o que foi feito no sistema, por quem e se deu certo, do mais novo para o mais antigo: pelo chat, pelo "
                  "painel e pelo próprio sistema.")
async def ver_auditoria(_ctx: ToolCtx, args: VerAuditoria) -> dict:
    rows = ops.audit_history(args.limite, user=args.usuario.strip(), action=args.acao.strip(), result=args.resultado,
                             skip=() if args.com_consultas else only_look())
    return {"registros": [{"quando": fmt_local(row.created_at, "%d/%m %H:%M:%S"), "quem": row.username or "sistema",
                           "origem": row.source, "acao": row.action, "resultado": row.result,
                           "detalhe": row.detail[:200]} for row in rows]}


# -------------------------------------------------------------- configuração
class CameraEscolhida(BaseModel):
    cena: str = Field(description="Cena do OBS que mostra uma câmera (veja listar_cenas).")
    imagem: str = Field(default="", description="Fonte que aparece na janelinha da notícia. Vazio = o sistema descobre sozinho.")


class EscolherCameras(BaseModel):
    cameras: list[CameraEscolhida] = Field(default_factory=list, max_length=30, description="TODAS as câmeras da rádio: a lista "
                                           "substitui a anterior. Vazio = só mostra as de agora.")
    padrao: str = Field(default="", description="Cena que entra na emergência e quando nenhuma outra serve. Vazio = a primeira.")
    confirmado: bool = CONFIRM_FIELD


def _cameras(ctx: ToolCtx, args: EscolherCameras) -> tuple[list[CameraRole], ObsRef]:
    state, roles, chosen = ctx.services.obs.state, settings_store.roles(), []
    for wanted in args.cameras:
        scene = resolver.find_scene(state, wanted.cena)
        if resolver.role_of(state, roles, scene) in resolver.SYSTEM_ROLES:
            raise ops.OpError(f"'{scene.name}' é uma cena do sistema: ela não pode ser uma câmera.")
        before = resolver.camera_role(state, roles, scene)
        source = resolver.find_source(state, wanted.imagem) if wanted.imagem.strip() else None
        window = ObsRef(uuid=source.uuid, nome=source.name) if source else before.janela if before else ObsRef()
        chosen.append(CameraRole(uuid=scene.uuid, nome=scene.name, janela=window))
    if not args.padrao.strip():
        return chosen, ObsRef()
    default = resolver.find_scene(state, args.padrao)
    if default.uuid not in {camera.uuid for camera in chosen}:
        raise ops.OpError(f"A câmera padrão precisa estar na lista: inclua '{default.name}'.")
    return chosen, ObsRef(uuid=default.uuid, nome=default.name)


async def _ask_cameras(ctx: ToolCtx, args: EscolherCameras) -> tuple[str, str] | None:
    await ctx.services.obs.fresh()
    chosen, default = _cameras(ctx, args)
    if not chosen:
        return None
    return ask(f"usar como câmeras da rádio: {', '.join(repr(camera.nome) for camera in chosen)} (na emergência entra "
               f"'{default.nome or chosen[0].nome}')")


@tool("escolher_cameras", title="Escolher as câmeras", permission="automacao_config", model=EscolherCameras,
      ask_when=_ask_cameras, idempotent=True,
      description="Diz ao sistema quais cenas do OBS são as câmeras da rádio: é delas que a notícia e o patrocinador saem e para "
                  "elas que voltam. A tela de um programa já conta como câmera, sem precisar estar aqui." + ASK_FIRST)
async def escolher_cameras(ctx: ToolCtx, args: EscolherCameras) -> dict:
    chosen, default = _cameras(ctx, args)
    message = ops.save_cameras(chosen, default) if chosen else "Nada mudou."
    state, roles = ctx.services.obs.state, settings_store.roles()
    main = resolver.default_camera(state, roles)
    return {"mensagem": message, "cameras": [{"cena": camera.nome, "imagem": camera.janela.nome or None} for camera in roles.cameras],
            "padrao": main.name if main else None, "falta": list(resolver.role_problems(state, roles).values()) or None}


class ConfigurarAutomacao(BaseModel):
    alteracoes: dict[str, Any] = Field(
        description="Campos a mudar ({} só mostra a configuração atual). Principais: bloco_minutos, noticia_ativa, "
                    "patrocinador_ativo, noticia_offset_min, patrocinador_offset_min, limite_tentativa_min, "
                    "noticia_duracao_s, patrocinador_imagem_duracao_s, patrocinador_video_max_s, patrocinador_sem_som, "
                    "transicao_entrada e transicao_saida ({tipo: vinheta, fade ou cut, duracao_ms}), esconder_cartao (o cartão "
                    "do programa some do GC durante a exibição), noticia_chamada, intervalo_minimo_entre_insercoes_s, "
                    "montar_sozinho (criar e consertar as cenas do sistema e pôr o GC nas câmeras sem ninguém pedir), "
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
