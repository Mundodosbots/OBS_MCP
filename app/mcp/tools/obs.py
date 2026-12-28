"""Tools de controle do OBS."""

from __future__ import annotations

import asyncio
import base64
import io
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from app import control, ops
from app.arts.render import preview_jpeg
from app.mcp.registry import ToolCtx, ToolReply, tool
from app.obs import layouts, policy
from app.redact import mask_data

CONFIRM_FIELD = Field(
    default=False,
    description="Deixe false na primeira chamada. Só use true depois que o usuário responder SIM à pergunta devolvida.",
)
ASK_FIRST = (
    " ALTO IMPACTO: antes de executar, pergunte ao usuário e espere um SIM explícito. "
    "Chame primeiro com confirmado=false; a resposta traz a pergunta exata a fazer."
)
CENA = Field(description="Nome da cena, ou uma parte dele que só exista nela (veja listar_cenas).")
FONTE = Field(description="Nome da fonte, ou uma parte dele que só exista nela (veja listar_fontes).")


class Vazio(BaseModel):
    pass


class Confirmacao(BaseModel):
    confirmado: bool = CONFIRM_FIELD


def ask(action: str) -> tuple[str, str]:
    """Resumo do que vai ser feito e a pergunta para o usuário."""
    return action, f"Vou {action}. Posso?"


# ------------------------------------------------------------------ leitura
@tool("estado_geral", title="Estado geral", permission="ver_estado", model=Vazio, read_only=True,
      description="Mostra o que está no ar agora: cena (program), preview, transmissão e a saúde dela, gravação, GC, "
                  "conexão com o OBS e o modo automático (próximos eventos, alertas).")
async def estado_geral(ctx: ToolCtx, _args: Vazio) -> dict:
    await ctx.services.obs.refresh()
    return control.general_state(ctx.services)


@tool("listar_cenas", title="Listar cenas", permission="ver_estado", model=Vazio, read_only=True,
      description="Lista as cenas do OBS na ordem dele, com o papel de cada uma (camera, noticia, patrocinio, card, gc) "
                  "e as fontes que estão dentro, de cima para baixo. so_o_som=true: a fonte está fora da tela, só para "
                  "o som não parar quando a cena entra.")
async def listar_cenas(ctx: ToolCtx, _args: Vazio) -> dict:
    return {"cenas": await control.list_scenes(ctx.services)}


@tool("listar_fontes", title="Listar fontes", permission="ver_estado", model=Vazio, read_only=True,
      description="Lista todas as fontes do OBS com tipo, volume e mudo das que têm som, e o texto das de texto. "
                  "som_global=true: aparelho de Configurações > Áudio, que toca em qualquer cena.")
async def listar_fontes(ctx: ToolCtx, _args: Vazio) -> dict:
    return {"fontes": await control.list_sources(ctx.services)}


class CapturarImagem(BaseModel):
    cena_ou_fonte: str = Field(default="", description="Nome da cena ou fonte. Vazio = a cena que está no ar.")


@tool("capturar_imagem", title="Capturar imagem", permission="ver_estado", model=CapturarImagem, read_only=True,
      description="Tira uma foto da cena no ar, ou de uma cena ou fonte, e devolve para você ver. Páginas (GC, notícia, "
                  "card) só são desenhadas enquanto aparecem no ar.")
async def capturar_imagem(ctx: ToolCtx, args: CapturarImagem) -> ToolReply:
    data, label = await control.capture_image(ctx.services, args.cena_ou_fonte)
    small = await asyncio.to_thread(preview_jpeg, io.BytesIO(data))
    return ToolReply(text=label, images=[(base64.b64encode(small).decode("ascii"), "image/jpeg")])


class MedirSom(BaseModel):
    segundos: float = Field(default=2, ge=0.5, le=10, description="Por quanto tempo medir.")


@tool("medir_som", title="Medir o som", permission="ver_estado", model=MedirSom, read_only=True,
      description="Mede o som que está saindo do OBS agora, fonte por fonte, e avisa em que câmeras falta o som que está no "
                  "ar: ao cortar para elas, esse som para.")
async def medir_som(ctx: ToolCtx, args: MedirSom) -> dict:
    measured = await control.measure_sound(ctx.services, args.segundos)
    return {"medicao": measured.texto, "cameras_sem_o_som_da_radio": measured.faltam}


# --------------------------------------------------------------- cena no ar
class CortarPara(BaseModel):
    cena: str = CENA
    transicao: Literal["cut", "fade", "atual"] = Field(
        default="cut", description="cut = corte seco; fade = esmaecer; atual = a transição escolhida no OBS.")
    duracao_ms: int | None = Field(default=None, ge=50, le=5000, description="Duração do esmaecer em ms (padrão 500).")


@tool("cortar_para", title="Cortar para", permission="cortar_cameras", model=CortarPara,
      description="Coloca uma cena no ar. Se o modo automático estiver exibindo algo, a exibição é interrompida e ele "
                  "continua ligado.")
async def cortar_para(ctx: ToolCtx, args: CortarPara) -> str:
    return await control.cut_to(ctx.services, args.cena, transition=args.transicao, duration_ms=args.duracao_ms)


class Cena(BaseModel):
    cena: str = CENA


@tool("colocar_preview", title="Colocar no preview", permission="cortar_cameras", model=Cena, idempotent=True,
      description="Coloca uma cena no preview (não muda o que está no ar). Só existe com o modo estúdio do OBS ligado.")
async def colocar_preview(ctx: ToolCtx, args: Cena) -> str:
    return await control.set_preview(ctx.services, args.cena)


# -------------------------------------------------------------------- fontes
class MostrarFonte(BaseModel):
    cena: str = CENA
    fonte: str = Field(description="Nome da fonte dentro dessa cena (veja listar_cenas).")
    visivel: bool = Field(description="true mostra, false esconde.")


@tool("mostrar_fonte", title="Mostrar ou esconder fonte", permission="cenas_fontes", model=MostrarFonte, idempotent=True,
      description="Mostra ou esconde uma fonte numa cena. Se a cena estiver no ar, aparece na hora. Esconder uma fonte "
                  "com som também a cala naquela cena.")
async def mostrar_fonte(ctx: ToolCtx, args: MostrarFonte) -> str:
    return await control.show_source(ctx.services, args.cena, args.fonte, args.visivel)


class DefinirTexto(BaseModel):
    fonte: str = Field(description="Nome da fonte de texto (veja listar_fontes).")
    texto: str = Field(max_length=5000, description="Texto a colocar.")


@tool("definir_texto", title="Definir texto", permission="textos_imagens", model=DefinirTexto, idempotent=True,
      description="Muda o texto de uma fonte de texto do OBS. O letreiro, o relógio e o cartão do programa são do GC: "
                  "para eles use configurar_gc.")
async def definir_texto(ctx: ToolCtx, args: DefinirTexto) -> str:
    return await control.set_text(ctx.services, args.fonte, args.texto)


class DefinirImagem(BaseModel):
    fonte: str = Field(description="Nome da fonte de imagem (veja listar_fontes).")
    imagem: str = Field(description="arte:ID da biblioteca (ex.: arte:12), link público ou caminho de um arquivo do PC "
                                    "do OBS. Vazio tira a imagem.")


@tool("definir_imagem", title="Definir imagem", permission="textos_imagens", model=DefinirImagem,
      description="Muda a imagem de uma fonte de imagem do OBS.")
async def definir_imagem(ctx: ToolCtx, args: DefinirImagem) -> str:
    return await control.set_image(ctx.services, args.fonte, args.imagem)


def _describe_layouts() -> str:
    texts = []
    for layout in layouts.available().values():
        window = ", com janelinha da câmera" if layout.window else ""
        texts.append(f"{layout.name} (campos: {', '.join(layout.fields)}{window})")
    return "; ".join(texts)


class UsarLayout(BaseModel):
    layout: str = Field(description=f"Layouts: {_describe_layouts()}.")
    campos: dict[str, str] = Field(description="Texto de cada campo. Em imagem e logo: arte:ID, link público ou arquivo "
                                               "do PC do OBS.")
    cena: str = Field(max_length=120, description="Nome da cena a criar, ou de uma já feita com um layout, para atualizar.")
    camera: str = Field(default="", description="Cena da câmera que aparece na janelinha. Vazio = a que está no ar.")


@tool("usar_layout", title="Usar layout pronto", permission="textos_imagens", model=UsarLayout,
      description="Monta uma cena com um layout animado da rádio, já com o som da rádio, sem pôr no ar: para isso use "
                  "cortar_para (com transicao=fade fica mais bonito). É para uso avulso: as notícias e os patrocinadores "
                  "do modo automático têm cenas próprias, que ele mesmo preenche.")
async def usar_layout(ctx: ToolCtx, args: UsarLayout) -> str:
    return await control.use_layout(ctx.services, args.layout, args.campos, scene_name=args.cena, camera=args.camera)


class ControlarMidia(BaseModel):
    fonte: str = Field(description="Nome da fonte de vídeo ou áudio (veja listar_fontes).")
    acao: Literal["tocar", "pausar", "reiniciar", "parar"]


@tool("controlar_midia", title="Controlar vídeo", permission="cenas_fontes", model=ControlarMidia,
      description="Toca, pausa, reinicia ou para uma fonte de vídeo ou áudio do OBS.")
async def controlar_midia(ctx: ToolCtx, args: ControlarMidia) -> str:
    return await control.control_media(ctx.services, args.fonte, args.acao)


# ----------------------------------------------------------------------- som
class AjustarAudio(BaseModel):
    fonte: str = FONTE
    volume_db: float | None = Field(default=None, ge=-100, le=0, description="Volume em dB, como no OBS: 0 = cheio, "
                                                                             "-10 = mais baixo, -100 = nada.")
    ligado: bool | None = Field(default=None, description="true liga o som da fonte, false deixa muda.")


@tool("ajustar_audio", title="Ajustar áudio", permission="audio", model=AjustarAudio, idempotent=True,
      description="Ajusta o volume de uma fonte ou liga e desliga o som dela. Vale em todas as cenas em que ela está.")
async def ajustar_audio(ctx: ToolCtx, args: AjustarAudio) -> str:
    return await control.adjust_audio(ctx.services, args.fonte, volume_db=args.volume_db, on=args.ligado)


@tool("levar_som_para_cena", title="Levar o som da rádio para a cena", permission="audio", model=Cena, idempotent=True,
      description="Põe numa cena o som da rádio que falta nela, sem mudar a imagem. Use quando medir_som acusar uma "
                  "câmera sem som, ou quando um patrocinador do tipo cena não for ao ar por isso.")
async def levar_som_para_cena(ctx: ToolCtx, args: Cena) -> str:
    return await control.carry_sound(ctx.services, args.cena)


# ------------------------------------------------------------ cenas do sistema
@tool("preparar_cenas", title="Preparar cenas do sistema", permission="automacao_config", model=Vazio, idempotent=True,
      description="Cria no OBS as cenas do sistema que faltarem (notícia, patrocinador, card e GC). Não mexe nas cenas "
                  "do operador nem no que está no ar. Pode repetir.")
async def preparar_cenas(ctx: ToolCtx, _args: Vazio) -> str:
    return await control.prepare_scenes(ctx.services)


class PorGc(BaseModel):
    cena: str = Field(default="", description="Nome da cena. Vazio = todas as câmeras escolhidas em Automação.")


@tool("por_gc_na_cena", title="Pôr o GC na cena", permission="gc", model=PorGc, idempotent=True,
      description="Põe a cena GC (letreiro, relógio e cartão do programa) por cima de uma cena ou de todas as câmeras. "
                  "Só precisa ser feito uma vez. Para tirar de uma cena, use mostrar_fonte com a fonte GC.")
async def por_gc_na_cena(ctx: ToolCtx, args: PorGc) -> str:
    return await control.put_gc(ctx.services, args.cena)


class ConfigurarGc(BaseModel):
    visivel: bool | None = Field(default=None, description="Mostra ou esconde o GC inteiro.")
    letreiro: bool | None = Field(default=None, description="Letreiro de notícias.")
    relogio: bool | None = Field(default=None, description="Relógio.")
    cartao: bool | None = Field(default=None, description="Cartão do programa.")
    programa: str | None = Field(default=None, max_length=80, description="Nome do programa no cartão.")
    apresentador: str | None = Field(default=None, max_length=80, description="Quem apresenta.")
    frase: str | None = Field(default=None, max_length=120, description="Linha de baixo do cartão, ex.: o WhatsApp.")


@tool("configurar_gc", title="Configurar GC", permission="gc", model=ConfigurarGc, idempotent=True,
      description="Liga, desliga e preenche o GC. Só os campos informados mudam, e a mudança aparece na hora. O cartão "
                  "só aparece quando tem programa, apresentador ou frase.")
async def configurar_gc(ctx: ToolCtx, args: ConfigurarGc) -> str:
    changes = args.model_dump(exclude_none=True)
    if not changes:
        raise ops.OpError("Diga o que mudar no GC.")
    return await ops.configure_gc(ctx.services, changes)


# --------------------------------------------------------------- transmissão
@tool("saude_transmissao", title="Saúde da transmissão", permission="ver_estado", model=Vazio, read_only=True,
      description="Diz se a transmissão está firme: quadros perdidos, congestionamento, reconexões e as últimas quedas "
                  "e voltas.")
async def saude_transmissao(ctx: ToolCtx, _args: Vazio) -> dict:
    await ctx.services.obs.fresh()
    return control.stream_report(ctx.services)


async def _confirm_start(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    return ask(policy.HIGH_IMPACT["StartStream"])


async def _confirm_stop(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    return ask(policy.HIGH_IMPACT["StopStream"])


@tool("iniciar_transmissao", title="Iniciar transmissão", permission="transmissao", model=Confirmacao, high_impact=True,
      confirm=_confirm_start,
      description="Começa a transmissão ao vivo, no destino configurado no OBS (um só)." + ASK_FIRST)
async def iniciar_transmissao(ctx: ToolCtx, _args: Confirmacao) -> str:
    return await control.streaming(ctx.services, start=True)


@tool("parar_transmissao", title="Parar transmissão", permission="transmissao", model=Confirmacao, high_impact=True,
      confirm=_confirm_stop, description="Para a transmissão ao vivo." + ASK_FIRST)
async def parar_transmissao(ctx: ToolCtx, _args: Confirmacao) -> str:
    return await control.streaming(ctx.services, start=False)


async def _confirm_rec_start(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    return ask(policy.HIGH_IMPACT["StartRecord"])


async def _confirm_rec_stop(_ctx: ToolCtx, _args: Confirmacao) -> tuple[str, str]:
    return ask(policy.HIGH_IMPACT["StopRecord"])


@tool("iniciar_gravacao", title="Iniciar gravação", permission="gravacao", model=Confirmacao, high_impact=True,
      confirm=_confirm_rec_start, description="Começa a gravar no PC do OBS." + ASK_FIRST)
async def iniciar_gravacao(ctx: ToolCtx, _args: Confirmacao) -> str:
    return await control.recording(ctx.services, start=True)


@tool("parar_gravacao", title="Parar gravação", permission="gravacao", model=Confirmacao, high_impact=True,
      confirm=_confirm_rec_stop, description="Para a gravação." + ASK_FIRST)
async def parar_gravacao(ctx: ToolCtx, _args: Confirmacao) -> str:
    return await control.recording(ctx.services, start=False)


# ------------------------------------------------------------------- remoção
class RemoverCena(Cena):
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove_scene(ctx: ToolCtx, args: RemoverCena) -> tuple[str, str]:
    scene = await control.removable_scene(ctx.services, args.cena)
    ctx.target = scene.uuid
    return ask(f"APAGAR a cena '{scene.name}' do OBS (não dá para desfazer)")


@tool("remover_cena", title="Remover cena", permission="cenas_fontes", model=RemoverCena, high_impact=True,
      confirm=_confirm_remove_scene,
      description="Apaga uma cena do OBS. Recusa a que está no ar, as câmeras e as cenas do sistema." + ASK_FIRST)
async def remover_cena(ctx: ToolCtx, _args: RemoverCena) -> str:
    return await control.remove_scene(ctx.services, ctx.target)


class RemoverFonte(BaseModel):
    fonte: str = FONTE
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove_source(ctx: ToolCtx, args: RemoverFonte) -> tuple[str, str]:
    source = await control.removable_source(ctx.services, args.fonte)
    ctx.target = source.uuid
    return ask(f"APAGAR a fonte '{source.name}' de todas as cenas do OBS (não dá para desfazer)")


@tool("remover_fonte", title="Remover fonte", permission="cenas_fontes", model=RemoverFonte, high_impact=True,
      confirm=_confirm_remove_source,
      description="Apaga uma fonte de todas as cenas do OBS. Recusa a que está no ar, o som global e as do sistema. Para "
                  "só esconder, use mostrar_fonte." + ASK_FIRST)
async def remover_fonte(ctx: ToolCtx, _args: RemoverFonte) -> str:
    return await control.remove_source(ctx.services, ctx.target)


# ----------------------------------------------------------- pedido avançado
class FuncaoObs(BaseModel):
    pedido: str = Field(max_length=100, description="Nome exato do pedido do obs-websocket 5, ex.: GetHotkeyList.")
    dados: dict[str, Any] = Field(default_factory=dict, description="Campos do pedido, ex.: {\"sceneName\": \"CAM 1\"}.")
    confirmado: bool = CONFIRM_FIELD


async def _confirm_raw(ctx: ToolCtx, args: FuncaoObs) -> tuple[str, str]:
    policy.check_allowed(args.pedido)
    data = json.dumps(mask_data(await control.with_names(ctx.services, args.dados)), ensure_ascii=False)
    return ask(f"{policy.HIGH_IMPACT.get(args.pedido, 'executar um comando avançado no OBS')} ({args.pedido} {data[:300]})")


@tool("funcao_obs", title="Pedido avançado ao OBS", permission="sistema", model=FuncaoObs,
      is_high_impact=lambda args: not policy.is_read_only(args.pedido), confirm=_confirm_raw,
      description="Escape para o que não tem ferramenta própria: qualquer pedido do obs-websocket 5. Somente superadmin. "
                  "Os que só leem (Get...) rodam direto; os outros pedem confirmação do usuário. Proibidos: chave da "
                  "transmissão, configurações de saída e de perfil, e gravar arquivos no PC. Senhas aparecem como "
                  "(oculto). Trocar a cena no ar por aqui conta como mexida do operador e pausa o modo automático: use "
                  "cortar_para." + ASK_FIRST)
async def funcao_obs(ctx: ToolCtx, args: FuncaoObs) -> dict:
    return {"resposta": await control.raw_request(ctx.services, args.pedido, args.dados)}
