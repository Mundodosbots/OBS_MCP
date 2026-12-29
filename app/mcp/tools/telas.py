"""Tools para montar o que aparece no OBS: cenas, telas em HTML, câmeras, imagens, vídeos, filtros e animações.

Um rascunho fora do ar, numa cena feita por aqui, muda direto. O que está no ar, o que já existia no OBS e o que um programa
usa só mudam depois do sim de uma pessoa.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app import settings_store
from app.arts import service as arts
from app.arts.render import preview_jpeg
from app.db.models import Screen
from app.mcp.registry import ToolCtx, ToolReply, tool
from app.mcp.tools.obs import ASK_FIRST, CENA, CONFIRM_FIELD, FONTE, Vazio, ask
from app.obs import devices, filters, photo, resolver
from app.obs.client import ObsError
from app.obs.items import scenes_inside
from app.obs.state import Scene, Source
from app.programs import service as programs
from app.screens import live, service, studio
from app.screens.guide import GUIDE
from app.screens.overlay import NAME as LOOSE_ANIMATIONS
from app.screens.service import Change, ScreenError
from app.screens.studio import Place, Result
from app.settings_store import clean_site
from app.timeutil import fmt_local

MAX_SHOWN = 60_000  # letras de HTML numa resposta: mais que isso não cabe na conversa
MIDDLE_S = 2.5  # espera máxima até a foto do meio de uma animação
MAY_ASK = (" Fora do ar, numa cena feita por aqui, faz direto. No ar, ou no que já existia, devolve uma pergunta: faça-a ao "
           "usuário e, com o SIM dele, chame de novo com confirmado=true.")
TELA = Field(description="Nome ou número da tela (veja listar_telas).")


async def _reply(ctx: ToolCtx, result: Result) -> ToolReply:
    """A resposta com a foto da cena mexida, para o agente ver o que fez, e o que falta preencher na tela."""
    taken, notice = await studio.picture(ctx.services, result.scene)
    screen = service.get(result.data["tela"]["id"]) if result.data.get("tela") else None
    text = "\n".join(filter(None, [result.text, _gaps_text(ctx, screen), _problems_text(ctx, screen, result.text), notice]))
    return ToolReply(text, {**result.data, "mensagem": result.text}, [await _image(taken)] if taken else [])


def _gaps_text(ctx: ToolCtx, screen: Screen | None) -> str:
    if screen is None or not screen.version:
        return ""
    empty, wrong = live.gaps(service.html_of(screen), live.data(ctx.services, screen))
    return "\n".join(filter(None, [
        f"ATENÇÃO: estes campos não existem: {', '.join(wrong)}. Os nomes certos estão em guia_das_telas." if wrong else "",
        f"Ainda sem dados nesta tela: {', '.join(empty)}. Quem preenche: configurar_radio (radio), salvar_programa (programa e "
        "grade), salvar_itens (listas e proximos), cadastrar_patrocinador, informar_musica e configurar_tempo." if empty else ""]))


def _problems_text(ctx: ToolCtx, screen: Screen | None, said: str = "") -> str:
    """O que a página avisou ao abrir para a foto: sem isto, quem a escreveu não saberia que o JavaScript dela parou."""
    known = set(re.findall(r"https?://([^/\s,]+)", said))  # destes endereços a resposta já falou
    found = [text for text in ctx.services.screens.problems(screen) if not any(site in text for site in known)] if screen else []
    return f"ATENÇÃO, defeitos nesta página: {'; '.join(found)}." if found else ""


async def _image(jpeg: bytes) -> tuple[str, str]:
    small = await asyncio.to_thread(preview_jpeg, io.BytesIO(jpeg))
    return base64.b64encode(small).decode("ascii"), "image/jpeg"


async def _ask_scene(ctx: ToolCtx, ref: str, what: str) -> tuple[str, str] | None:
    """Pergunta antes de mexer numa cena que está no ar, que já existia ou que um programa usa."""
    scene = resolver.find_scene(await ctx.services.obs.fresh(), ref)
    reason = await studio.why_ask(ctx.services, scene)
    return ask(f"{what} na cena '{scene.name}', {reason}") if reason else None


# ------------------------------------------------------------------------ cenas
class CriarCena(BaseModel):
    nome: str = Field(max_length=120, description="Nome da cena nova.")


@tool("obs_live_criar_cena", title="Criar cena", permission="cenas_fontes", model=CriarCena, idempotent=True,
      description="Cria no OBS uma cena vazia, fora do ar e já com o som da rádio. Se ela já existe, diz isso e não muda "
                  "nada. Não troca a cena do ar nem mexe na transmissão, na gravação ou no modo automático.")
async def obs_live_criar_cena(ctx: ToolCtx, args: CriarCena) -> ToolReply:
    return await _reply(ctx, await studio.create_scene(ctx.services, args.nome))


class DuplicarCena(BaseModel):
    cena: str = CENA
    nome: str = Field(max_length=120, description="Nome da cópia.")


@tool("duplicar_cena", title="Duplicar cena", permission="cenas_fontes", model=DuplicarCena,
      description="Faz uma cópia de uma cena, fora do ar, para mexer à vontade sem estragar a original. As fontes são as "
                  "mesmas: mudar a posição só vale na cópia; mudar o conteúdo de uma tela ou de um texto vale nas duas.")
async def duplicar_cena(ctx: ToolCtx, args: DuplicarCena) -> ToolReply:
    return await _reply(ctx, await studio.duplicate_scene(ctx.services, args.cena, args.nome))


class Renomear(BaseModel):
    de: str = Field(description="Nome atual da cena, da fonte ou da tela.")
    para: str = Field(max_length=120, description="Nome novo.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_rename(ctx: ToolCtx, args: Renomear) -> tuple[str, str] | None:
    _state, thing = await studio.renamable(ctx.services, args.de)
    if isinstance(thing, Scene):
        ours = studio.is_ours(thing)
    else:
        ours = any(screen.source_uuid == thing.uuid for screen in service.list_screens())
    return None if ours else ask(f"mudar o nome de '{thing.name}', que já existia no OBS, para '{args.para}'")


@tool("renomear", title="Renomear cena ou fonte", permission="cenas_fontes", model=Renomear, ask_when=_ask_rename,
      description="Muda o nome de uma cena, de uma fonte ou de uma tela. Programas e patrocinadores que usam a cena "
                  "acompanham o nome novo." + MAY_ASK)
async def renomear(ctx: ToolCtx, args: Renomear) -> str:
    return (await studio.rename(ctx.services, args.de, args.para)).text


# --------------------------------------------------------------------- posição
class Posicao(BaseModel):
    posicao_x: float | None = Field(default=None, ge=-9000, le=9000, description="Distância da esquerda, em px (tela "
                                                                               "1920x1080).")
    posicao_y: float | None = Field(default=None, ge=-9000, le=9000, description="Distância do topo, em px.")
    largura: float | None = Field(default=None, ge=1, le=9000, description="Vazio = proporcional à altura ou, sem as duas, "
                                                                          "até o fim da tela.")
    altura: float | None = Field(default=None, ge=1, le=9000)
    ajuste: Literal["conter", "preencher", "esticar"] | None = Field(
        default=None, description="conter = cabe inteira (padrão); preencher = ocupa tudo e corta a sobra; esticar = deforma.")
    ordem_camada: int | None = Field(default=None, ge=0, description="0 = atrás de tudo. Vazio = na frente de tudo.")
    corte_esquerda: int | None = Field(default=None, ge=0, description="Corte em px da própria fonte.")
    corte_direita: int | None = Field(default=None, ge=0)
    corte_topo: int | None = Field(default=None, ge=0)
    corte_base: int | None = Field(default=None, ge=0)

    def place(self, *, visible: bool | None, rotation: float | None = None) -> Place:
        crop = (self.corte_esquerda, self.corte_direita, self.corte_topo, self.corte_base)
        return Place(self.posicao_x, self.posicao_y, self.largura, self.altura, self.ajuste, crop, rotation,
                     self.ordem_camada, visible)


class AdicionarFonteExistente(Posicao):
    cena: str = CENA
    fonte: str = Field(description="Câmera, NDI, imagem, vídeo, som, tela ou cena que já existe (veja listar_fontes). Uma "
                                   "cena de câmera entra só com a imagem dela.")
    visivel: bool = Field(default=True, description="Já aparece.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_add(ctx: ToolCtx, args: AdicionarFonteExistente) -> tuple[str, str] | None:
    # um nome errado aparece antes da pergunta (uma tela pode estar guardada e fora do OBS)
    known = service.by_name(args.fonte) or studio.find_thing(await ctx.services.obs.fresh(), args.fonte)
    return await _ask_scene(ctx, args.cena, f"pôr '{known.name}'")


@tool("obs_live_adicionar_fonte_existente", title="Pôr uma fonte existente numa cena", permission="cenas_fontes",
      model=AdicionarFonteExistente, ask_when=_ask_add,
      description="Põe numa cena uma câmera, NDI, imagem, vídeo, som, tela ou cena que já existe no OBS, no lugar e no "
                  "tamanho pedidos. Não duplica: se ela já está na cena, só muda de lugar. Nas outras cenas nada muda." + MAY_ASK)
async def obs_live_adicionar_fonte_existente(ctx: ToolCtx, args: AdicionarFonteExistente) -> ToolReply:
    return await _reply(ctx, await studio.add_existing(ctx.services, args.cena, args.fonte, args.place(visible=args.visivel)))


class AjustarFonte(Posicao):
    cena: str = CENA
    fonte: str = Field(description="Nome da fonte dentro dessa cena (veja listar_cenas).")
    girar: float | None = Field(default=None, ge=-360, le=360, description="Graus.")
    visivel: bool | None = None
    confirmado: bool = CONFIRM_FIELD


async def _ask_adjust(ctx: ToolCtx, args: AjustarFonte) -> tuple[str, str] | None:
    _scene, item = await studio.item_in(ctx.services, args.cena, args.fonte)
    return await _ask_scene(ctx, args.cena, f"ajustar '{item.name}'")


@tool("ajustar_fonte_na_cena", title="Mover, redimensionar ou cortar fonte", permission="cenas_fontes", model=AjustarFonte,
      ask_when=_ask_adjust, idempotent=True,
      description="Move, redimensiona, corta, gira, muda de camada, mostra ou esconde uma fonte que já está numa cena. Só o que "
                  "for informado muda, e só nessa cena." + MAY_ASK)
async def ajustar_fonte_na_cena(ctx: ToolCtx, args: AjustarFonte) -> ToolReply:
    place = args.place(visible=args.visivel, rotation=args.girar)
    if place == Place():
        raise ObsError("Diga o que mudar na fonte.")
    return await _reply(ctx, await studio.adjust(ctx.services, args.cena, args.fonte, place))


class TirarFonte(BaseModel):
    cena: str = CENA
    fonte: str = Field(description="Nome da fonte dentro dessa cena.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_take_out(ctx: ToolCtx, args: TirarFonte) -> tuple[str, str] | None:
    _scene, item = await studio.item_in(ctx.services, args.cena, args.fonte)
    return await _ask_scene(ctx, args.cena, f"tirar '{item.name}'")


@tool("tirar_fonte_da_cena", title="Tirar fonte de uma cena", permission="cenas_fontes", model=TirarFonte,
      ask_when=_ask_take_out,
      description="Tira uma fonte de uma cena só. Nas outras ela continua. Uma tela tirada de todas as cenas continua "
                  "guardada e volta com obs_live_adicionar_fonte_existente." + MAY_ASK)
async def tirar_fonte_da_cena(ctx: ToolCtx, args: TirarFonte) -> ToolReply:
    return await _reply(ctx, await studio.take_out(ctx.services, args.cena, args.fonte))


class PorArte(Posicao):
    cena: str = CENA
    arte_id: int = Field(description="ID da arte (veja listar_artes).")
    nome: str = Field(default="", max_length=120, description="Nome da fonte no OBS. Vazio = o nome da arte.")
    repetir: bool = Field(default=True, description="Vídeo: recomeça quando acaba.")
    com_som: bool = Field(default=False, description="Vídeo: toca o som dele junto com o da rádio.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_art(ctx: ToolCtx, args: PorArte) -> tuple[str, str] | None:
    art = arts.get_art(args.arte_id)
    return await _ask_scene(ctx, args.cena, f"pôr a arte {art.id} ('{art.name}'){' com som' if args.com_som else ''}")


@tool("por_arte_na_cena", title="Pôr imagem ou vídeo numa cena", permission="cenas_fontes", model=PorArte, ask_when=_ask_art,
      description="Põe numa cena uma imagem ou um vídeo da biblioteca de artes, como fonte do OBS. Para trocar depois a "
                  "imagem, use definir_imagem." + MAY_ASK)
async def por_arte_na_cena(ctx: ToolCtx, args: PorArte) -> ToolReply:
    return await _reply(ctx, await studio.add_art(ctx.services, args.cena, args.arte_id, args.nome, args.place(visible=True),
                                                  loop=args.repetir, with_sound=args.com_som))


class ListarAparelhos(BaseModel):
    tipo: Literal["", "camera", "ndi", "microfone", "som_do_pc", "som_de_programa", "tela_do_pc", "janela"] = Field(
        default="", description="Vazio = câmeras, NDI, microfones, saídas de som e telas do PC. As janelas e os programas "
                                "abertos só vêm quando pedidos: os títulos deles podem ser particulares.")


@tool("listar_aparelhos", title="Ver câmeras, microfones e NDI", permission="cenas_fontes", model=ListarAparelhos, read_only=True,
      description="Lista o que o PC do OBS enxerga agora e pode virar fonte: webcams e placas de captura, vídeos NDI da rede, "
                  "microfones e mesas, saídas de som, telas e janelas. Diz qual já está no OBS. Uma câmera IP não aparece "
                  "aqui: para ela, basta o endereço.")
async def listar_aparelhos(ctx: ToolCtx, args: ListarAparelhos) -> dict:
    found: dict[str, list[dict[str, str]]] = {}
    notices: list[str] = []
    for name in [args.tipo] if args.tipo else [k for k in devices.KINDS if k not in devices.PRIVATE | {devices.ADDRESS}]:
        try:
            seen = await devices.listed(ctx.services, name)
        except devices.NoSuchKind as exc:
            notices.append(str(exc))
            continue
        names = [device.name for device in seen]
        found[name] = [{"nome": device.name, **({"id": device.uuid} if names.count(device.name) > 1 else {}),
                        **({"ja_e_a_fonte": device.source} if device.source else {})} for device in seen]
    return {"aparelhos": found, **({"avisos": notices} if notices else {})}


class PorAparelho(Posicao):
    cena: str = CENA
    nome: str = Field(max_length=120, description="Nome da fonte no OBS, ex.: Câmera 2. Se já existe uma do mesmo tipo com esse "
                                                  "nome, é ela que troca de aparelho, em todas as cenas.")
    tipo: Literal["camera", "ndi", "camera_ip", "microfone", "som_do_pc", "som_de_programa", "tela_do_pc", "janela"] = Field(
        description="camera = webcam ou placa de captura; ndi = vídeo de outro programa pela rede; camera_ip = câmera de rede, "
                    "com endereço; microfone = microfone ou mesa; som_do_pc = tudo o que toca numa saída de som; "
                    "som_de_programa = o som de um programa só.")
    aparelho: str = Field(default="", max_length=500, description="Nome ou id que está em listar_aparelhos. Só camera_ip não usa.")
    endereco_da_camera: str = Field(default="", max_length=500, description="Só em camera_ip: o endereço completo, que costuma "
                                    "ser rtsp://usuario:senha@ip/caminho. Ele não volta nas respostas nem na Auditoria.")
    com_som: bool | None = Field(default=None, description="Vazio = as de som tocam e as câmeras entram mudas.")
    resolucao: str = Field(default="", pattern=r"^(\d{3,4}x\d{3,4})?$", description="Só em camera, ex.: 1920x1080. Vazio = a "
                                                                                 "padrão do aparelho.")
    visivel: bool = Field(default=True, description="Já aparece.")
    mesmo_sem_imagem: bool = Field(default=False, description="Deixa a fonte pronta mesmo com a câmera desligada agora.")
    confirmado: bool = CONFIRM_FIELD

    @property
    def with_sound(self) -> bool:
        return not devices.KINDS[self.tipo].image if self.com_som is None else self.com_som


async def _ask_device(ctx: ToolCtx, args: PorAparelho) -> tuple[str, str] | None:
    label = devices.KINDS[args.tipo].label
    if args.tipo == devices.ADDRESS:
        ctx.target, what = devices.address(args.endereco_da_camera), label
    else:
        device = await devices.choose(ctx.services, args.tipo, args.aparelho)
        ctx.target, what = device.uuid, f"{label} '{device.name}'"
    existing, same = await studio.for_device(ctx.services, args.nome, args.tipo, ctx.target)
    if existing and not same:
        return ask(f"trocar o aparelho da fonte '{existing.name}', que já existe, por outra {what}. Vale em todas as cenas em que "
                   "ela está, e a imagem ou o som some por uns segundos")
    return await _ask_scene(ctx, args.cena, f"pôr '{args.nome}' ({what}){' com som' if args.with_sound else ''}")


@tool("por_aparelho_na_cena", title="Pôr câmera, microfone ou janela", permission="cenas_fontes", model=PorAparelho,
      ask_when=_ask_device,
      description="Cria numa cena uma fonte nova de um aparelho: webcam, placa de captura, NDI, câmera IP, microfone, som do PC "
                  "ou de um programa, tela ou janela. Veja antes os nomes em listar_aparelhos. Também troca o aparelho ou o "
                  "endereço de uma que já existe. Se não chegar imagem, desfaz e diz o que conferir. Na moldura de uma tela, "
                  "use ordem_camada=0 e ajuste=preencher. Se a cena for uma câmera da rádio, inclua-a depois em "
                  "escolher_cameras." + MAY_ASK)
async def por_aparelho_na_cena(ctx: ToolCtx, args: PorAparelho) -> ToolReply:
    options = {"res_type": 1, "resolution": args.resolucao} if args.resolucao and args.tipo == "camera" else None
    return await _reply(ctx, await studio.add_device(ctx.services, args.cena, args.nome, args.tipo, ctx.target,
                                                     args.place(visible=args.visivel), with_sound=args.with_sound,
                                                     even_dark=args.mesmo_sem_imagem, options=options))


class FiltroNaFonte(BaseModel):
    fonte: str = FONTE
    acao: Literal["ver", "por", "ligar", "desligar", "tirar"] = Field(description="por = põe ou ajusta o que já está lá.")
    tipo: Literal["cor", "chroma_key", "recorte", "nitidez", "ganho", "ruido", "porta_de_ruido", "compressor",
                  "limitador"] | None = None
    nome: str = Field(default="", max_length=100, description="Só se houver mais de um filtro do mesmo tipo.")
    ajustes: dict[str, float | bool | str] = Field(
        default_factory=dict, description="cor: brightness, contrast, gamma, saturation (-1 a 1), hue_shift, opacity (0 a 1). "
        "chroma_key: key_color_type (green, blue), similarity, smoothness, spill. recorte: left, right, top, bottom. nitidez: "
        "sharpness (0 a 1). ganho: db. ruido: suppress_level. compressor: ratio, threshold, output_gain. limitador: threshold.")
    confirmado: bool = CONFIRM_FIELD


async def _filtered(ctx: ToolCtx, args: FiltroNaFonte) -> Scene | Source:
    """A fonte do pedido, já conferido: o que estiver errado aparece antes da pergunta."""
    obs = ctx.services.obs
    thing = studio.find_thing(await obs.fresh(), args.fonte)
    if args.acao == "por":
        await filters.check(obs, thing, args.tipo or "", args.ajustes)
    elif args.acao != "ver":
        if not args.tipo and not args.nome:
            raise ObsError(f"Diga o tipo do filtro: {', '.join(filters.KINDS)}.")
        await filters.require(obs, thing, args.tipo or "", args.nome)
    return thing


async def _ask_filter(ctx: ToolCtx, args: FiltroNaFonte) -> tuple[str, str] | None:
    if args.acao == "ver":
        return None
    thing, wanted = await _filtered(ctx, args), args.nome or args.tipo
    with_what = f" ({json.dumps(args.ajustes, ensure_ascii=False)})" if args.acao == "por" and args.ajustes else ""
    verb = {"por": "pôr ou ajustar", "ligar": "ligar", "desligar": "desligar", "tirar": "tirar"}[args.acao]
    return ask(f"{verb} o filtro {wanted}{with_what} em '{thing.name}', o que vale em todas as cenas em que ela está")


@tool("filtro_na_fonte", title="Filtros de imagem e som", permission="cenas_fontes", model=FiltroNaFonte, ask_when=_ask_filter,
      description="Vê, põe, ajusta, liga, desliga ou tira um filtro do OBS: correção de cor, chroma key (tirar o fundo verde), "
                  "recorte, nitidez, ganho, redução de ruído, compressor e limitador. Vale em todas as cenas em que a fonte "
                  "está. Ver não pergunta nada; o resto pede o SIM do usuário.")
async def filtro_na_fonte(ctx: ToolCtx, args: FiltroNaFonte) -> str | dict:
    obs, thing = ctx.services.obs, await _filtered(ctx, args)
    if args.acao == "ver":
        return {"fonte": thing.name, "filtros": await filters.read(obs, thing)}
    if args.acao == "por":
        return await filters.put(obs, thing, args.tipo, args.ajustes, name=args.nome)
    if args.acao == "tirar":
        return await filters.remove(obs, thing, args.tipo or "", args.nome)
    return await filters.enable(obs, thing, args.tipo or "", args.nome, args.acao == "ligar")


# --------------------------------------------------------------- telas em HTML
@tool("guia_das_telas", title="Guia para escrever telas", permission="telas", model=Vazio, read_only=True,
      description="LEIA ANTES de criar ou editar uma tela em HTML: o que a página pode ter, como mostrar relógio, letreiro, "
                  "programação, patrocinadores, produtos, música e tempo sempre atualizados, como deixar o lugar da câmera, os "
                  "modelos prontos e os dados de agora.")
async def guia_das_telas(ctx: ToolCtx, _args: Vazio) -> ToolReply:
    now = live.data(ctx.services, Screen(id=0, name="", version=0, texts={}, program_id=None))
    data = {"modelos": service.templates(), "sites_liberados": service.allowed_sites(),
            "tela_do_obs": "{}x{}".format(*ctx.services.obs.state.canvas),
            "dados_de_agora": {key: value for key, value in now.items() if key not in ("tela", "textos", "letreiro")}}
    return ToolReply(f"{GUIDE}\nAGORA\n{json.dumps(data, ensure_ascii=False, indent=1)}")


async def _screen_state(ctx: ToolCtx, screen: Screen, scenes: list[Scene], on_air: set[str]) -> dict[str, Any]:
    return {**studio.screen_data(screen), "cenas": [scene.name for scene in scenes],
            "no_ar": any(scene.uuid in on_air for scene in scenes),
            "defeitos": ctx.services.screens.problems(screen) or None}


@tool("listar_telas", title="Listar telas", permission="telas", model=Vazio, read_only=True,
      description="Lista as telas em HTML: versão, em que cenas estão, se estão no ar, de que programa são os dados e os "
                  "defeitos que a página avisou. Traz também os modelos prontos.")
async def listar_telas(ctx: ToolCtx, _args: Vazio) -> dict:
    obs = ctx.services.obs
    on_air = await scenes_inside(obs, (await obs.fresh()).program)
    return {"telas": [await _screen_state(ctx, screen, [s for s, _i in await studio.scenes_with(obs, screen.source_uuid)], on_air)
                      for screen in service.list_screens()],
            "modelos": service.templates()}


class VerTela(BaseModel):
    tela: str = TELA
    versao: int | None = Field(default=None, description="Uma versão antiga. Vazio = a que está valendo.")
    com_html: bool = Field(default=True, description="false traz só a situação e a foto.")
    a_partir_de: int = Field(default=0, ge=0, description=f"HTML com mais de {MAX_SHOWN} letras vem em partes.")


@tool("ver_tela", title="Ver tela", permission="telas", model=VerTela, read_only=True,
      description="Mostra uma tela: foto, HTML, versões guardadas, em que cenas está e os defeitos que a página avisou.")
async def ver_tela(ctx: ToolCtx, args: VerTela) -> ToolReply:
    screen, obs = service.find(args.tela), ctx.services.obs
    state = await obs.fresh()
    scenes = [scene for scene, _item in await studio.scenes_with(obs, screen.source_uuid)]
    data = {**await _screen_state(ctx, screen, scenes, await scenes_inside(obs, state.program)),
            "versoes": [{"numero": v.number, "quando": fmt_local(v.created_at, "%d/%m %H:%M"), "quem": v.created_by,
                         "nota": v.note} for v in service.versions(screen.id)]}
    text = json.dumps(data, ensure_ascii=False, indent=1)
    if args.com_html and screen.version:
        html = service.html_of(screen, args.versao)
        part = html[args.a_partir_de:args.a_partir_de + MAX_SHOWN]
        rest = args.a_partir_de + len(part)
        text += f"\nHTML da versão {args.versao or screen.version}:\n{part}"
        if rest < len(html):
            text += f"\n[faltam {len(html) - rest} letras: chame de novo com a_partir_de={rest}]"
    # a foto só vale para a versão que está no OBS
    shown = next((s for s in scenes if s == state.program), next(iter(scenes), None)) if args.versao is None else None
    taken, notice = await studio.picture(ctx.services, shown)
    text = "\n".join(filter(None, [text, _gaps_text(ctx, screen), notice]))
    return ToolReply(text, images=[await _image(taken)] if taken else [])


class OpcoesDaTela(BaseModel):
    transparente: bool | None = Field(default=None, description="Fundo transparente onde a página não pinta (padrão: sim).")
    fps: int | None = Field(default=None, ge=1, le=60, description="Quadros por segundo (padrão 30).")
    som: bool | None = Field(default=None, description="Deixa a página tocar som no OBS (padrão: não).")
    recomeca: bool | None = Field(default=None, description="A página começa do zero cada vez que aparece: para vinheta e "
                                                            "patrocinador em tela cheia (padrão: não).")
    programa: str | None = Field(default=None, description="Mostra sempre os dados deste programa. Vazio = os do que estiver "
                                                           "no ar.")

    def options(self) -> dict[str, Any]:
        names = {"transparente": "transparent", "fps": "fps", "som": "sound", "recomeca": "restart"}
        found = {names[key]: value for key, value in self.model_dump(include=set(names)).items() if value is not None}
        if self.programa is not None:
            found["program_id"] = programs.find(self.programa).id if self.programa.strip() else None
        return found


class CriarFonteNavegador(OpcoesDaTela):
    cena: str = CENA
    nome: str = Field(max_length=120, description="Nome da tela, que é também o da fonte no OBS. Não pode ser igual ao da cena.")
    html: str = Field(default="", description="HTML completo, com o CSS e o JavaScript dentro.")
    url: str = Field(default="", max_length=1000, description="No lugar do HTML: endereço https:// de uma página pública.")
    largura: int = Field(default=1920, ge=1, le=4096)
    altura: int = Field(default=1080, ge=1, le=4096)
    posicao_x: float = Field(default=0, ge=-9000, le=9000)
    posicao_y: float = Field(default=0, ge=-9000, le=9000)
    visivel: bool = True
    confirmado: bool = CONFIRM_FIELD

    def options(self) -> dict[str, Any]:
        return {"width": self.largura, "height": self.altura, **super().options()}


def _same(screen: Screen, args: CriarFonteNavegador) -> bool:
    """O pedido é igual ao que já existe? Um agente repete a chamada quando a resposta demora."""
    options = all(getattr(screen, key) == value for key, value in args.options().items())
    content = screen.url == args.url.strip() if args.url else \
        bool(screen.version) and service.html_of(screen) == service.check(args.html).html
    return options and content


def _one_content(args: CriarFonteNavegador) -> None:
    if bool(args.html.strip()) == bool(args.url.strip()):
        raise ScreenError("Mande o HTML da tela ou o endereço da página, um dos dois.")


async def _ask_create(ctx: ToolCtx, args: CriarFonteNavegador) -> tuple[str, str] | None:
    _one_content(args)
    if args.html:
        service.check(args.html)  # o que estiver errado aparece antes da pergunta
    else:
        await studio.public_page(args.url)
    if existing := service.by_name(args.nome):
        if _same(existing, args):
            return None
        kept = f" (a versão {existing.version} fica guardada)" if existing.version else ""
        return ask(f"trocar o conteúdo da tela '{existing.name}', que já existe{kept}")
    return await _ask_scene(ctx, args.cena, f"pôr a tela nova '{args.nome}'")


@tool("obs_live_criar_fonte_navegador", title="Criar tela em HTML", permission="telas", model=CriarFonteNavegador,
      ask_when=_ask_create, kept=("html",),
      description="Cria numa cena uma tela feita em HTML, CSS e JavaScript (ou uma página da internet), com fundo transparente, "
                  "animações e dados ao vivo. Leia guia_das_telas antes. Volta com a foto: confira e corrija com editar_tela. "
                  "Se já existe uma tela com esse nome, ela ganha uma versão nova, sem duplicar, depois do SIM do usuário." +
                  MAY_ASK)
async def obs_live_criar_fonte_navegador(ctx: ToolCtx, args: CriarFonteNavegador) -> ToolReply:
    _one_content(args)
    checked, options = service.check(args.html) if args.html else None, args.options()
    place, by = Place(args.posicao_x, args.posicao_y, visible=args.visivel), ctx.principal.username
    if existing := service.by_name(args.nome):
        same = _same(existing, args)
        if args.url:
            options["url"] = args.url
        result = await studio.rewrite(ctx.services, existing, checked=None if same else checked, by=by, scene_ref=args.cena,
                                      place=place, **options)
    else:
        result = await studio.create_screen(ctx.services, args.cena, args.nome, place, checked=checked, url=args.url, by=by,
                                            **options)
    return await _reply(ctx, result)


class CriarDoModelo(BaseModel):
    modelo: str = Field(description="Nome de um modelo pronto (veja listar_telas) ou de uma tela sua, para copiar.")
    cena: str = Field(max_length=120, description="Nome da cena nova. Se já existir, a tela entra nela.")
    tela: str = Field(default="", max_length=120, description="Nome da tela. Vazio = o da cena mais '(tela)'.")
    camera: str = Field(default="", description="Câmera ou fonte da moldura. Vazio = a câmera padrão.")
    textos: dict[str, str] = Field(default_factory=dict, description="Frases da tela (data-vivo=\"textos.x\").")
    programa: str | None = Field(default=None, description="Mostra sempre os dados deste programa. Vazio = os do que estiver "
                                                           "no ar.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_model(ctx: ToolCtx, args: CriarDoModelo) -> tuple[str, str] | None:
    state = await ctx.services.obs.fresh()
    if not any(resolver.fold(scene.name) == resolver.fold(args.cena) for scene in state.scenes):
        return None
    return await _ask_scene(ctx, args.cena, f"pôr uma tela do modelo '{args.modelo}'")


@tool("criar_tela_do_modelo", title="Criar tela a partir de um modelo", permission="telas", model=CriarDoModelo,
      ask_when=_ask_model,
      description="Monta de uma vez uma cena completa, fora do ar: a tela (de um modelo pronto ou copiada de outra), a câmera na "
                  "moldura e o som da rádio. É o caminho mais rápido para uma tela bonita. Depois mude o que quiser com "
                  "editar_tela." + MAY_ASK)
async def criar_tela_do_modelo(ctx: ToolCtx, args: CriarDoModelo) -> ToolReply:
    options: dict[str, Any] = {"width": 1920, "height": 1080, "texts": args.textos}
    if (html := service.template(args.modelo)) is None:
        try:
            source = service.find(args.modelo)
        except ScreenError as exc:
            raise ScreenError(f"Não existe o modelo nem a tela '{args.modelo}'. Modelos: "
                              f"{', '.join(service.templates())}.") from exc
        html = service.html_of(source)
        options = {key: getattr(source, key) for key in ("width", "height", "fps", "transparent", "sound", "restart")}
        options["texts"] = source.texts | args.textos
    if args.programa and args.programa.strip():
        options["program_id"] = programs.find(args.programa).id
    result = await studio.from_model(ctx.services, args.cena, args.tela or f"{args.cena} (tela)", html, camera=args.camera,
                                     by=ctx.principal.username, **options)
    return await _reply(ctx, result)


class Troca(BaseModel):
    de: str = Field(description="Trecho exato do HTML atual, que só exista uma vez.")
    para: str
    todas: bool = Field(default=False, description="Troca em todos os lugares em que o trecho aparece.")


class EditarTela(OpcoesDaTela):
    tela: str = TELA
    trocas: list[Troca] = Field(default_factory=list, description="Trocas de trecho: o jeito rápido de mudar pouca coisa.")
    html: str = Field(default="", description="O HTML inteiro novo, quando muda muito. Não use junto com trocas.")
    textos: dict[str, str] | None = Field(default=None, description="Frases da tela (data-vivo=\"textos.x\"). Só as informadas "
                                                                   "mudam; vazio apaga.")
    nota: str = Field(default="", max_length=300, description="O que mudou, para achar a versão depois.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_edit(ctx: ToolCtx, args: EditarTela) -> tuple[str, str] | None:
    screen = service.find(args.tela)
    if not (reason := await studio.why_ask_screen(ctx.services, screen)):
        return None
    studio.new_content(screen, args.html, _changes(args))  # o que estiver errado aparece antes da pergunta
    return ask(f"mudar a tela '{screen.name}', {reason}{f': {args.nota}' if args.nota else ''}")


def _changes(args: EditarTela) -> list[Change]:
    return [Change(change.de, change.para, change.todas) for change in args.trocas]


@tool("editar_tela", title="Editar tela", permission="telas", model=EditarTela, ask_when=_ask_edit, kept=("html", "trocas"),
      description="Muda uma tela em HTML: troca trechos, o HTML inteiro, as frases ou as opções. A versão anterior fica guardada "
                  "(restaurar_tela volta). Se ela está no ar, a troca é suave. Volta com a foto. Patrocinadores, produtos, "
                  "programação e dados da rádio não se mudam aqui: eles vêm do cadastro." + MAY_ASK)
async def editar_tela(ctx: ToolCtx, args: EditarTela) -> ToolReply:
    screen, options = service.find(args.tela), args.options()
    if args.textos is not None:
        options["texts"] = {key: value for key, value in (screen.texts | args.textos).items() if value}
    result = await studio.edit(ctx.services, screen, html=args.html, changes=_changes(args), note=args.nota,
                               by=ctx.principal.username, **options)
    return await _reply(ctx, result)


class RestaurarTela(BaseModel):
    tela: str = TELA
    versao: int | None = Field(default=None, description="Número da versão (veja ver_tela). Vazio = a anterior.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_restore(ctx: ToolCtx, args: RestaurarTela) -> tuple[str, str] | None:
    screen = service.find(args.tela)
    reason, number = await studio.why_ask_screen(ctx.services, screen), studio.old_version(screen, args.versao)
    return ask(f"voltar a tela '{screen.name}', {reason}, à versão {number}") if reason else None


@tool("restaurar_tela", title="Voltar uma versão da tela", permission="telas", model=RestaurarTela, ask_when=_ask_restore,
      description="Desfaz mudanças de uma tela: volta à versão anterior ou à que você disser. Nada se perde: a de agora também "
                  "fica guardada." + MAY_ASK)
async def restaurar_tela(ctx: ToolCtx, args: RestaurarTela) -> ToolReply:
    return await _reply(ctx, await studio.restore(ctx.services, service.find(args.tela), args.versao, by=ctx.principal.username))


class RemoverTela(BaseModel):
    tela: str = TELA
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove(ctx: ToolCtx, args: RemoverTela) -> tuple[str, str]:
    screen = await _removable(ctx, args.tela)
    ctx.target = str(screen.id)
    return ask(f"APAGAR a tela '{screen.name}' de todas as cenas, com todas as versões (não dá para desfazer)")


async def _removable(ctx: ToolCtx, ref: str) -> Screen:
    screen = service.find(ref)
    if (reason := await studio.why_ask_screen(ctx.services, screen)) and "NO AR" in reason:
        raise ScreenError(f"A tela '{screen.name}' está no ar: troque de cena antes de apagar.")
    return screen


@tool("remover_tela", title="Apagar tela", permission="telas", model=RemoverTela, high_impact=True, confirm=_confirm_remove,
      description="Apaga uma tela em HTML do OBS e do sistema, com todas as versões. A cena continua. Recusa a que está no "
                  "ar." + ASK_FIRST)
async def remover_tela(ctx: ToolCtx, _args: RemoverTela) -> str:
    return await studio.remove_screen(ctx.services, await _removable(ctx, ctx.target))


# ----------------------------------------------------------------- animação
class MostrarAnimacao(BaseModel):
    html: str = Field(default="", description="HTML completo da animação, transparente. Comece e termine com a tela vazia.")
    tela: str = Field(default="", description="No lugar do HTML: uma tela que já existe.")
    segundos: float = Field(default=10, ge=1, le=300, description="Quanto tempo fica.")
    parar: bool = Field(default=False, description="true tira agora a que está no ar, sem perguntar.")
    confirmado: bool = CONFIRM_FIELD


async def _ask_overlay(ctx: ToolCtx, args: MostrarAnimacao) -> tuple[str, str] | None:
    if args.parar:
        return None
    if bool(args.html.strip()) == bool(args.tela.strip()):
        raise ScreenError("Mande o HTML da animação ou o nome de uma tela, um dos dois.")
    if args.html:
        service.check(args.html)
    what = "uma animação" if args.html else f"a tela '{service.find(args.tela).name}'"
    await ctx.services.obs.fresh()
    return ask(f"mostrar {what} por cima do que está NO AR, por {args.segundos:g} segundos")


@tool("mostrar_animacao", title="Mostrar animação no ar", permission="telas", model=MostrarAnimacao, ask_when=_ask_overlay,
      kept=("html",),
      description="Mostra uma animação em HTML por cima do que está no ar, sem trocar de cena, e a tira sozinha no fim: selo, "
                  "aviso, promoção, comemoração. Volta com a foto do meio dela. Recusa durante uma notícia ou um "
                  "patrocinador." + ASK_FIRST)
async def mostrar_animacao(ctx: ToolCtx, args: MostrarAnimacao) -> ToolReply | str:
    overlay = ctx.services.overlay
    if args.parar:
        return "Animação tirada do ar." if await overlay.stop() else "Não havia nenhuma animação no ar."
    screen = service.find(args.tela) if args.tela else None
    text = await overlay.show(args.segundos, html=args.html, screen=screen, by=ctx.principal.username)
    await asyncio.sleep(min(args.segundos * 0.4, MIDDLE_S))
    try:
        taken = await photo.shot(ctx.services, (await ctx.services.obs.fresh()).program, width=1280)
    except ObsError:  # ela já está no ar: a foto não pode estragar a resposta
        taken = None
    problems = _problems_text(ctx, screen or service.by_name(LOOSE_ANIMATIONS))
    return ToolReply("\n".join(filter(None, [text, problems])), {"situacao": "no_ar", "segundos": args.segundos, "mensagem": text},
                     [await _image(taken)] if taken else [])


# ------------------------------------------------------------------ segurança
class LiberarSite(BaseModel):
    site: str = Field(max_length=200, description="Endereço do site, ex.: https://exemplo.com.br.")
    liberar: bool = Field(default=True, description="false volta a bloquear.")
    confirmado: bool = CONFIRM_FIELD


def _site(args: LiberarSite) -> str:
    try:
        return clean_site(args.site)
    except ValueError as exc:
        raise ScreenError(f"Esse site não serve: {exc}.") from exc


async def _ask_site(_ctx: ToolCtx, args: LiberarSite) -> tuple[str, str] | None:
    if not args.liberar:
        return None
    return ask(f"liberar {_site(args)} nas telas: qualquer tela vai poder carregar arquivos e programas desse site e mandar para ele "
               "o que ela mostra. Só libere site de confiança")


@tool("liberar_site_nas_telas", title="Liberar site nas telas", permission="obs_avancado", model=LiberarSite, ask_when=_ask_site,
      idempotent=True,
      description="As telas em HTML só carregam a biblioteca de artes e as letras do Google. Isto libera (ou volta a bloquear) "
                  "um site. Imagem e vídeo não precisam: use importar_arte_url." + ASK_FIRST)
async def liberar_site_nas_telas(_ctx: ToolCtx, args: LiberarSite) -> str:
    cfg, site = settings_store.screens(), _site(args)
    cfg.sites = [s for s in cfg.sites if s != site] + ([site] if args.liberar else [])
    settings_store.save(settings_store.KEY_SCREENS, cfg, changed=("sites",))
    return f"{site} {'liberado' if args.liberar else 'bloqueado'}. Vale nas telas abertas ou recarregadas a partir de agora."

