"""Tools dos programas da rádio e do que as telas mostram: listas, dados da rádio, música e tempo."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app import ops, settings_store
from app.arts import service as arts
from app.db.models import Item, Program
from app.mcp.registry import ToolCtx, tool
from app.mcp.tools.obs import ASK_FIRST, CONFIRM_FIELD, Vazio, ask
from app.obs import resolver
from app.programs import items
from app.programs import service as programs
from app.programs.service import ProgramError
from app.screens import studio
from app.screens.song import Song
from app.timeutil import fmt_local, now_local

PROGRAMA = Field(description="Nome ou número do programa (veja listar_programas).")


# --------------------------------------------------------------------- programas
@tool("listar_programas", title="Listar programas", permission="programas", model=Vazio, read_only=True,
      description="Lista os programas da rádio com horário, apresentador, cena e o que pode aparecer em cada um; diz qual vale "
                  "agora, o próximo, e se a tela de cada programa entra sozinha.")
async def listar_programas(ctx: ToolCtx, _args: Vazio) -> dict:
    return {"agora": ops.program_now(ctx.services), "configuracao": settings_store.programs().model_dump(),
            "programas": [ops.program_dict(program) for program in programs.list_programs()]}


class Horario(BaseModel):
    dias: list[Literal["segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo", "segunda_a_sexta",
                       "fim_de_semana", "todos"]] = Field(min_length=1)
    inicio: str = Field(description="HH:MM")
    fim: str = Field(description="HH:MM. Menor que o início = termina no dia seguinte.")


class SalvarPrograma(BaseModel):
    id: int | None = Field(default=None, description="Número do programa a mudar. Vazio = criar um novo.")
    nome: str | None = Field(default=None, max_length=120)
    apresentador: str | None = Field(default=None, max_length=200)
    descricao: str | None = Field(default=None, max_length=300)
    horarios: list[Horario] | None = Field(default=None, max_length=20, description="Substitui todos os horários dele. [] = sem "
                                                                                    "horário: só entra com iniciar_programa.")
    cena: str | None = Field(default=None, description="Cena que vai ao ar nele. \"\" = nenhuma (fica a que estiver).")
    padrao: bool | None = Field(default=None, description="É o que vale quando nenhum outro está no horário. Só um pode ser.")
    na_programacao: bool | None = Field(default=None, description="Aparece na programação do dia (padrão: sim).")
    noticias: bool | None = Field(default=None, description="A notícia automática entra nele (padrão: sim).")
    patrocinadores: bool | None = Field(default=None, description="O patrocinador em tela cheia entra nele (padrão: sim).")
    edicao: int | None = Field(default=None, ge=0, description="Número da próxima edição (LIVE #); depois sobe sozinho, um por "
                                                               "dia. 0 = sem número.")
    imagem: int | None = Field(default=None, ge=0, description="ID de uma arte. 0 = nenhuma.")
    ativo: bool | None = None


_PROGRAM = {"nome": "name", "apresentador": "presenter", "descricao": "description", "padrao": "is_default",
            "na_programacao": "in_schedule", "noticias": "news", "patrocinadores": "sponsors", "ativo": "active"}


def _program_scene(ctx: ToolCtx, ref: str) -> dict[str, str]:
    if not ref.strip():
        return {"scene_uuid": "", "scene_name": ""}
    state, roles = ctx.services.obs.state, settings_store.roles()
    scene = resolver.find_scene(state, ref)
    if scene in [resolver.system_scene(state, roles, role) for role in resolver.SYSTEM_ROLES]:
        raise ProgramError(f"'{scene.name}' é uma cena do sistema: ela não pode ser a tela de um programa.")
    return {"scene_uuid": scene.uuid, "scene_name": scene.name}


@tool("salvar_programa", title="Criar ou mudar programa", permission="programas", model=SalvarPrograma,
      description="Cria um programa da rádio ou muda um que existe (só o que for informado muda): nome, apresentador, dias e "
                  "horários, a cena dele e se notícias e patrocinadores entram nele. Não troca o que está no ar. Quais "
                  "patrocinadores aparecem em cada programa se escolhe em cadastrar_patrocinador e editar_patrocinador.")
async def salvar_programa(ctx: ToolCtx, args: SalvarPrograma) -> dict:
    services, before = ctx.services, programs.get(args.id) if args.id is not None else None
    if args.id is not None and before is None:
        raise ProgramError(f"O programa {args.id} não existe. Veja os números em listar_programas.")
    given = args.model_dump(exclude_none=True)
    fields: dict[str, Any] = {_PROGRAM[key]: value for key, value in given.items() if key in _PROGRAM}
    if args.horarios is not None:
        fields["slots"] = [programs.slot(slot.dias, slot.inicio, slot.fim) for slot in args.horarios]
    if args.cena is not None:
        await services.obs.fresh()
        fields |= _program_scene(ctx, args.cena)
    if args.edicao is not None:
        fields["edition"] = args.edicao or None
    if args.imagem is not None:
        fields["image_id"] = arts.get_art(args.imagem).id if args.imagem else None
    if not fields:
        raise ProgramError("Diga o que mudar no programa.")
    program, other_now = await services.director.edit(lambda: programs.save(args.id, fields, by=ctx.principal.username))
    return {"mensagem": f"Programa '{program.name}' {'atualizado' if before else 'criado'}.",
            "programa": ops.program_dict(program),
            "avisos": await _after_change(ctx, program, before, set(given), other_now=other_now)}


async def _after_change(ctx: ToolCtx, program: Program, before: Program | None, given: set[str], *,
                        other_now: bool) -> list[str]:
    """Acerta o que depende do cadastro e diz o que a pessoa precisa saber."""
    services, notes = ctx.services, []
    if services.obs.state.connected and given & {"cena", "padrao", "ativo"}:
        touched = {uuid for uuid in (program.scene_uuid, before.scene_uuid if before else "") if uuid}
        notes += await studio.follow_programs(services, touched)
    if program.active and (others := programs.overlaps(program)):
        notes.append(f"No mesmo horário de {', '.join(others)}: vale sempre o que começou por último.")
    if other_now:
        now = programs.current().program
        notes.append(f"Com isso, o programa de agora passou a ser '{now.name}'. A cena no ar não mudou: para pôr a dele, use "
                     "iniciar_programa." if now else "Com isso, nenhum programa vale agora.")
    else:
        await services.gc.publish()
    if program.scene_name and program.slots and not settings_store.programs().troca_automatica:
        notes.append("A tela dele não entra sozinha: a troca automática está desligada (configurar_programas).")
    return notes


class UmPrograma(BaseModel):
    programa: str = PROGRAMA
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove(ctx: ToolCtx, args: UmPrograma) -> tuple[str, str]:
    program = programs.find(args.programa)
    if names := programs.exclusive_sponsors(program.id):
        raise ProgramError(f"Só neste programa aparece: {', '.join(names)}. Antes de apagar, escolha outro programa para eles em "
                           "editar_patrocinador.")
    ctx.target = str(program.id)
    count = programs.item_count(program.id)
    return ask(f"APAGAR o programa '{program.name}'" + (f" e os {count} itens dele" if count else "") +
               " (não dá para desfazer; a cena e a tela ficam)")


@tool("remover_programa", title="Apagar programa", permission="programas", model=UmPrograma, high_impact=True,
      confirm=_confirm_remove,
      description="Apaga um programa e as listas dele. Para só parar de usar, prefira salvar_programa com ativo=false." + ASK_FIRST)
async def remover_programa(ctx: ToolCtx, _args: UmPrograma) -> str:
    program = programs.get(int(ctx.target))
    if program is None:
        raise ProgramError("Esse programa já foi apagado.")
    await ctx.services.director.edit(lambda: programs.remove(program.id))
    return f"Programa '{program.name}' apagado. A cena no ar não mudou."


# ------------------------------------------------------------ começar e encerrar
class IniciarPrograma(BaseModel):
    programa: str = PROGRAMA
    ate: str = Field(default="", description="HH:MM em que termina. Vazio = até o próximo programa da grade começar.")
    trocar_cena: bool = Field(default=True, description="Põe a cena dele no ar.")
    confirmado: bool = CONFIRM_FIELD


def _until(text: str) -> datetime | None:
    if not text.strip():
        return None
    now, clock = now_local(), programs.hour(text)
    end = now.replace(hour=int(clock[:2]), minute=int(clock[3:]), second=0, microsecond=0)
    if end > now:
        return end
    end += timedelta(days=1)  # passa da meia-noite
    if end - now > timedelta(hours=12):
        raise ProgramError(f"{clock} já passou. Diga uma hora que ainda vem.")
    return end


def _airs(ctx: ToolCtx, program: Program | None, switch: bool) -> str:
    """A troca de cena que isso causa, para pôr na pergunta ('' = nenhuma)."""
    state = ctx.services.obs.state
    if not switch or not state.connected:
        return ""
    if program and program.scene_name and programs.scene_of(state, program) is None:
        raise ProgramError(f"A cena '{program.scene_name}', do programa '{program.name}', não está no OBS. Escolha outra em "
                           "salvar_programa.")
    scene = ctx.services.director.target(state, program)
    if scene is None or scene == state.program:
        return ""
    return f", pondo no ar a cena '{scene.name}'"


async def _ask_start(ctx: ToolCtx, args: IniciarPrograma) -> tuple[str, str] | None:
    await ctx.services.obs.refresh()
    program, until = programs.find(args.programa), _until(args.ate)
    if not program.active:
        raise ProgramError(f"O programa '{program.name}' está desativado. Ative em salvar_programa.")
    now, airs = programs.current().program, _airs(ctx, program, args.trocar_cena)
    if now and now.id == program.id and not airs:
        return None  # só muda a hora de acabar
    return ask(f"começar o programa '{program.name}'{f' até {until:%H:%M}' if until else ''}{airs}")


@tool("iniciar_programa", title="Começar programa", permission="programas", model=IniciarPrograma, ask_when=_ask_start,
      description="Começa um programa agora, fora do horário dele, e põe a cena dele no ar (sem cortar uma notícia ou um "
                  "patrocinador: espera acabar). Serve também para esticar o que já está valendo: mande a hora em 'ate'." + ASK_FIRST)
async def iniciar_programa(ctx: ToolCtx, args: IniciarPrograma) -> str:
    return await ops.start_program(ctx.services, programs.find(args.programa), until=_until(args.ate), switch=args.trocar_cena)


class EncerrarPrograma(BaseModel):
    trocar_cena: bool = Field(default=True, description="Põe no ar a cena do que vem depois.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_finish(ctx: ToolCtx, args: EncerrarPrograma) -> tuple[str, str]:
    await ctx.services.obs.refresh()
    now, following = programs.current().program, programs.if_finished()
    if now is None:
        raise ProgramError("Nenhum programa está valendo agora.")
    if following and following.id == now.id and not _airs(ctx, following, args.trocar_cena):
        raise ProgramError(f"'{now.name}' é o que vale quando não há outro: para mudar, use iniciar_programa.")
    back = f" e voltar para '{following.name}'" if following else ""
    return ask(f"encerrar o programa '{now.name}'{back}{_airs(ctx, following, args.trocar_cena)}")


@tool("encerrar_programa", title="Encerrar programa", permission="programas", model=EncerrarPrograma, ask_when=_ask_finish,
      description="Encerra o programa de agora e volta para o que a grade manda ou para o programa padrão (a transmissão "
                  "normal), com a cena dele." + ASK_FIRST)
async def encerrar_programa(ctx: ToolCtx, args: EncerrarPrograma) -> str:
    return await ops.finish_program(ctx.services, switch=args.trocar_cena)


class ConfigurarProgramas(BaseModel):
    troca_automatica: bool | None = Field(default=None, description="A cena de cada programa entra sozinha no horário dele. Só "
                                                                    "com o modo automático ligado.")
    transicao: Literal["fade", "cut", "vinheta"] | None = None
    duracao_ms: int | None = Field(default=None, ge=50, le=5000, description="Duração do fade.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_automatic(_ctx: ToolCtx, args: ConfigurarProgramas) -> tuple[str, str] | None:
    if not args.troca_automatica or settings_store.programs().troca_automatica:
        return None
    return ask("ligar a troca automática: no horário de cada programa, a cena dele entra no ar sozinha, mas nunca por cima de uma "
               "notícia, de um patrocinador ou de uma cena que alguém escolheu")


@tool("configurar_programas", title="Configurar troca de programas", permission="programas", model=ConfigurarProgramas,
      ask_when=_ask_automatic, idempotent=True,
      description="Liga ou desliga a entrada automática da tela de cada programa no horário e escolhe a transição. Sem nada, só "
                  "mostra como está. Ligar pede o SIM do usuário.")
async def configurar_programas(ctx: ToolCtx, args: ConfigurarProgramas) -> dict:
    cfg = settings_store.programs()
    changes: dict[str, Any] = {} if args.troca_automatica is None else {"troca_automatica": args.troca_automatica}
    given = {"tipo": args.transicao, "duracao_ms": args.duracao_ms}
    if any(given.values()):
        changes["transicao"] = cfg.transicao.model_dump() | {key: value for key, value in given.items() if value}
    if changes:
        cfg = ops.configure_programs(changes)
    return {"mensagem": "Configuração salva." if changes else "Nada mudou.", "configuracao": cfg.model_dump(),
            "agora": ops.program_now(ctx.services)}


# ------------------------------------------------------------- listas das telas
class ListarItens(BaseModel):
    programa: str = Field(default="", description="Só os deste programa e os que valem para todos.")
    lista: str = Field(default="", description="Só desta lista, ex.: produtos.")


@tool("listar_itens", title="Listar itens das telas", permission="programas", model=ListarItens, read_only=True,
      description="Lista o que as telas mostram em listas (produtos, entidades, agenda, avisos...), com datas, preço, contato e "
                  "se vale hoje.")
async def listar_itens(_ctx: ToolCtx, args: ListarItens) -> dict:
    program = programs.find(args.programa) if args.programa.strip() else None
    return {"itens": ops.items_list(items.list_items(program_id=program.id if program else None, list_name=args.lista))}


class ItemDaTela(BaseModel):
    model_config = ConfigDict(extra="allow")  # um campo que não está aqui também vale: entra em `campos`

    id: int | None = Field(default=None, description="Número do item a mudar. Vazio = novo.")
    titulo: str | None = Field(default=None, max_length=200)
    subtitulo: str | None = Field(default=None, max_length=200)
    texto: str | None = Field(default=None, max_length=2000)
    preco: str | None = Field(default=None, max_length=40, description="Como aparece, ex.: R$ 45,00.")
    grupo: str | None = Field(default=None, max_length=200, description="Título do item dono dele, ex.: a entidade do produto. "
                                                                       "Sem datas próprias, ele segue as datas e o contato do dono.")
    contato: str | None = Field(default=None, max_length=200, description="WhatsApp ou site: vira o QR Code.")
    campos: dict[str, Any] | None = Field(
        default=None, description="Tudo o mais que esta lista precisar, com os nomes que você escolher, ex.: {\"idade\": \"2 anos\", "
                                  "\"porte\": \"médio\", \"foto2\": \"arte:12\"}. Na tela: \".idade\". Só os informados mudam; \"\" apaga.")
    imagem: int | None = Field(default=None, ge=0, description="ID de uma arte. 0 = nenhuma.")
    inicio: date | Literal[""] | None = Field(default=None, description="AAAA-MM-DD em que começa a aparecer. \"\" = tira a data.")
    fim: date | Literal[""] | None = Field(default=None, description="AAAA-MM-DD, último dia.")
    destaque: bool | None = Field(default=None, description="Vem primeiro na lista.")
    ordem: int | None = None
    ativo: bool | None = None


class SalvarItens(BaseModel):
    lista: str = Field(default="", description="Lista dos itens novos: produtos, entidades, avisos ou outro nome que a tela use.")
    programa: str | None = Field(default=None, description="De que programa são os itens novos. Vazio = valem em todos.")
    itens: list[ItemDaTela] = Field(min_length=1, max_length=60)


_ITEM = {"titulo": "title", "subtitulo": "subtitle", "texto": "text", "preco": "price", "grupo": "group", "contato": "contact",
         "imagem": "image_id", "inicio": "starts_on", "fim": "ends_on", "destaque": "highlight", "ordem": "position",
         "ativo": "active"}


def _item_fields(item: ItemDaTela) -> dict[str, Any]:
    own, extra = item.model_dump(exclude_none=True, include=set(_ITEM)), (item.model_extra or {}) | (item.campos or {})
    given = {_ITEM[key]: value for key, value in own.items()} | ({"extra": extra} if extra else {})
    return given | {key: given[key] or None for key in ("image_id", "starts_on", "ends_on") if key in given}


@tool("salvar_itens", title="Criar ou mudar itens das telas", permission="programas", model=SalvarItens,
      description="Cria ou muda vários itens de uma vez: produtos, convidados, animais, agenda, o que o programa precisar. A lista "
                  "nasce com o nome que você der, e cada uma pode ter os próprios campos. As telas se atualizam em segundos. "
                  "Com as datas do mês cadastradas, a tela troca sozinha no dia certo. Se um item estiver errado, nenhum é salvo.")
async def salvar_itens(ctx: ToolCtx, args: SalvarItens) -> dict:
    new = {"program_id": programs.find(args.programa).id if args.programa and args.programa.strip() else None}
    if args.lista.strip():
        new["list_name"] = args.lista
    changes = [(item.id, _item_fields(item) if item.id is not None else new | _item_fields(item)) for item in args.itens]
    for image in set().union(*(items.arts_in(Item(**fields)) for _id, fields in changes)):
        arts.get_art(image)
    saved = items.save(changes, by=ctx.principal.username)
    return {"mensagem": f"{len(saved)} item(ns) salvo(s).", "itens": ops.items_list(saved)}


class RemoverItens(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=60, description="Números dos itens (veja listar_itens).")
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove_items(_ctx: ToolCtx, args: RemoverItens) -> tuple[str, str]:
    names = ", ".join(f"'{items.get(item_id).title}'" for item_id in args.ids)
    return ask(f"APAGAR das telas: {names} (não dá para desfazer)")


@tool("remover_itens", title="Apagar itens das telas", permission="programas", model=RemoverItens, high_impact=True,
      confirm=_confirm_remove_items,
      description="Apaga itens das listas das telas. Para só esconder, prefira salvar_itens com ativo=false." + ASK_FIRST)
async def remover_itens(_ctx: ToolCtx, args: RemoverItens) -> str:
    return f"Apagado: {', '.join(items.remove(args.ids))}."


# --------------------------------------------------------------- dados da rádio
class ConfigurarRadio(BaseModel):
    nome: str | None = None
    frequencia: str | None = None
    slogan: str | None = None
    cidade: str | None = None
    estudio: str | None = Field(default=None, description="Nome do estúdio.")
    whatsapp: str | None = None
    whatsapp_frase: str | None = Field(default=None, description="Convite ao lado do WhatsApp.")
    site: str | None = None
    instagram: str | None = None
    facebook: str | None = None
    youtube: str | None = None
    tiktok: str | None = None
    logo: int | None = Field(default=None, ge=0, description="ID da arte com o logo da rádio. 0 = nenhum.")
    avisos: list[str] | None = Field(default=None, description="Frases fixas do letreiro das telas (substitui todas). As notícias "
                                                               "entram sozinhas depois delas.")
    patrocinador_troca_s: int | None = Field(default=None, description="Segundos de cada patrocinador nos cards das telas (3 a 120).")


@tool("configurar_radio", title="Dados da rádio nas telas", permission="programas", model=ConfigurarRadio, idempotent=True,
      description="Mostra ou muda o que as telas dizem da rádio: nome, frequência, WhatsApp, redes, logo, avisos do letreiro e o "
                  "tempo de cada patrocinador nos cards. Só o que for informado muda, em todas as telas, em segundos. Use só dados "
                  "que o usuário informou.")
async def configurar_radio(_ctx: ToolCtx, args: ConfigurarRadio) -> dict:
    changes = args.model_dump(exclude_none=True)
    seconds = changes.pop("patrocinador_troca_s", None)
    if seconds is not None:
        ops.configure_screens({"patrocinador_troca_s": seconds})
    radio = ops.configure_radio(changes) if changes else settings_store.radio()
    return {"mensagem": "Salvo." if changes or seconds else "Nada mudou.", "radio": radio.model_dump(),
            "patrocinador_troca_s": settings_store.screens().patrocinador_troca_s}


# --------------------------------------------------------------- música e tempo
class ConfigurarMusica(BaseModel):
    origem: Literal["desligada", "manual", "arquivo", "endereco", "envio"] | None = Field(
        default=None, description="manual = pelo chat, com informar_musica; arquivo = um texto que o programa de músicas grava no "
        "PC do OBS (só o superadmin); endereco = a página de estado do Icecast ou Shoutcast; envio = o programa de músicas chama um "
        "link nosso.")
    arquivo: str | None = Field(default=None, max_length=500, description="Caminho do arquivo .txt, .xml ou .json.")
    endereco: str | None = Field(default=None, max_length=500)
    rede_local: bool | None = Field(default=None, description="O endereço é de outro computador da rádio (só o superadmin).")
    ignorar: list[str] | None = Field(default=None, description="Palavras de vinheta e comercial: com elas a tela não mostra.")
    validade_min: int | None = Field(default=None, description="Sem novidade por tantos minutos, a música some da tela.")
    novo_link: bool = Field(default=False, description="Cria outro link de envio e cancela o anterior.")


def _playing(ctx: ToolCtx) -> dict[str, Any] | None:
    song = ctx.services.song.current()
    return {"titulo": song.title, "artista": song.artist, "desde": fmt_local(song.since, "%H:%M")} if song else None


@tool("configurar_musica", title="Configurar a música das telas", permission="programas", model=ConfigurarMusica,
      description="Mostra ou muda de onde vem o nome da música que está tocando e testa na hora. Sem nada, só mostra como está.")
async def configurar_musica(ctx: ToolCtx, args: ConfigurarMusica) -> dict:
    changes, link = args.model_dump(exclude_none=True, exclude={"novo_link"}), ""
    if changes or args.novo_link:
        _cfg, link = await ops.configure_song(ctx.services, changes, new_link=args.novo_link,
                                              superadmin=ctx.principal.is_superadmin)
    reply = {"mensagem": "Salvo." if changes or args.novo_link else "Nada mudou.",
             "configuracao": settings_store.song().model_dump(exclude={"codigo"}),
             "tocando_agora": _playing(ctx), "erro": ctx.services.song.error or None}
    if link:
        reply["link_de_envio"] = f"{link}?titulo=TITULO&artista=ARTISTA"
        reply["como_usar"] = ("O programa de músicas deve abrir esse link a cada música, com o nome no lugar de TITULO e ARTISTA. "
                              "Guarde: ele não aparece de novo.")
    return reply


class InformarMusica(BaseModel):
    titulo: str = Field(default="", max_length=200, description="Vazio = não está tocando música.")
    artista: str = Field(default="", max_length=200)


@tool("informar_musica", title="Informar a música", permission="programas", model=InformarMusica, idempotent=True,
      description="Diz às telas qual música está tocando agora, quando o nome não vem sozinho de outro programa.")
async def informar_musica(ctx: ToolCtx, args: InformarMusica) -> str:
    cfg = settings_store.song()
    if cfg.origem not in ("desligada", "manual"):
        raise ops.OpError(f"O nome da música já vem sozinho (origem: {cfg.origem}). Para informar à mão, use configurar_musica com "
                          "origem=manual.")
    if cfg.origem == "desligada":
        await ops.configure_song(ctx.services, {"origem": "manual"})
    title, artist = " ".join(args.titulo.split()), " ".join(args.artista.split())
    ctx.services.song.tell(Song(title, artist) if title else None)
    if not title:
        return "As telas não mostram mais nenhuma música."
    return f"Tocando agora: {f'{artist} - ' if artist else ''}{title}. Some das telas em {cfg.validade_min} minutos se ninguém avisar outra."


class ConfigurarTempo(BaseModel):
    ligado: bool | None = None
    cidade: str | None = Field(default=None, description="Nome que aparece na tela.")
    latitude: float | None = None
    longitude: float | None = None
    contato: str | None = Field(default=None, description="Site ou e-mail da rádio. Vai junto na consulta: o serviço exige.")


@tool("configurar_tempo", title="Configurar o tempo das telas", permission="programas", model=ConfigurarTempo, idempotent=True,
      description="Mostra ou muda a previsão do tempo das telas (MET Norway, gratuito). Só funciona com a posição da cidade e um "
                  "contato da rádio informado pelo usuário, que vai junto em cada consulta.")
async def configurar_tempo(ctx: ToolCtx, args: ConfigurarTempo) -> dict:
    changes, weather = args.model_dump(exclude_none=True), ctx.services.weather
    if changes:
        await ops.configure_weather(ctx.services, changes)
    return {"mensagem": "Salvo." if changes else "Nada mudou.", "configuracao": settings_store.weather().model_dump(),
            "agora": weather.current(), "falta": weather.error or None}
