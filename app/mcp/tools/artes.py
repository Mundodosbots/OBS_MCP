"""Tools de artes: receber imagens, criar e ajustar artes e entregar para o patrocinador."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app import ops
from app.arts import render
from app.arts import service as arts
from app.db.models import Art
from app.mcp.registry import ToolCtx, ToolReply, tool
from app.mcp.tools.obs import ASK_FIRST, CONFIRM_FIELD, ask
from app.sponsors import service as sponsors

ARTE_ID = Field(description="ID da arte (veja listar_artes).")


async def _reply(art: Art, intro: str) -> ToolReply:
    link = arts.view_link(art.id)
    data = {"arte": arts.art_dict(art), "link_para_ver": link}
    size = f", {art.width}x{art.height}" if art.width else ""
    text = f"{intro} Arte {art.id}: '{art.name}' ({art.kind}{size}).\nLink para o usuário ver (24 h): {link}"
    preview = await arts.preview(art)
    if preview is None:
        return ToolReply(text=text + "\nÉ um vídeo: peça para o usuário conferir pelo link.", data=data)
    return ToolReply(text=text, data=data, images=[(base64.b64encode(preview).decode("ascii"), "image/jpeg")])


# ------------------------------------------------------------------- receber
class PedirImagem(BaseModel):
    motivo: str = Field(default="", max_length=200,
                        description="O que enviar, ex.: 'logo e foto da fachada da Ótica Exemplo'. Aparece na página.")


@tool("pedir_imagem", title="Pedir imagem ao usuário", permission=arts.PERMISSION, model=PedirImagem,
      description="Cria um link de envio (sem login, 60 min, até 10 arquivos) para o usuário mandar foto, logo ou "
                  "vídeo pelo celular ou computador. No ChatGPT, tente antes receber_arquivos. Nos outros, USE ISTO sempre que "
                  "precisar de um arquivo do usuário: os anexos da conversa NÃO chegam a este servidor, e não adianta mandar a "
                  "imagem em base64. Se você tiver terminal com internet, também dá para enviar direto: curl -F arquivo=@foto.jpg <link>.")
async def pedir_imagem(ctx: ToolCtx, args: PedirImagem) -> str:
    link = arts.create_upload_link(ctx.principal, args.motivo)
    return (f"Link de envio: {link}\n"
            f"Passe o link ao usuário e peça para ele avisar quando terminar. Vale por {arts.LINK_MINUTES} minutos e "
            f"{arts.LINK_MAX_FILES} arquivos. Depois use listar_artes para achar o que chegou e ver_arte para olhar.")


class ImportarArte(BaseModel):
    url: str = Field(max_length=4000, description="Link público e direto do arquivo (ex.: exportação do Canva).")
    nome: str = Field(max_length=200, description="Nome para achar depois.")


@tool("importar_arte_url", title="Importar arte de um link", permission=arts.PERMISSION, model=ImportarArte,
      description="Baixa para a biblioteca uma imagem (PNG, JPG, WEBP) ou vídeo (MP4, MOV) de um link público, como a "
                  "exportação de um design do Canva. Máximo 95 MB.")
async def importar_arte_url(ctx: ToolCtx, args: ImportarArte) -> ToolReply:
    return await _reply(await arts.add_from_url(args.url, args.nome, principal=ctx.principal), "Importada.")


class Anexo(BaseModel):
    download_url: str = Field(max_length=4000)
    file_id: str = Field(max_length=300)
    mime_type: str = ""
    file_name: str = ""

    @model_validator(mode="before")
    @classmethod
    def _only_the_name(cls, value: Any) -> Any:
        """O ChatGPT troca o arquivo pelo endereço dele. Quando não troca, chega só o nome: a resposta diz o que fazer."""
        return {"download_url": value, "file_id": "", "file_name": value} if isinstance(value, str) else value


class ReceberArquivos(BaseModel):
    arquivos: list[Anexo] = Field(min_length=1, max_length=arts.LINK_MAX_FILES,
                                  description="Arquivos da conversa: anexados pelo usuário ou gerados por você.")
    nome: str = Field(default="", max_length=200, description="Nome para achar depois. Vazio = o do arquivo.")


@tool("receber_arquivos", title="Receber arquivos da conversa", permission=arts.PERMISSION, model=ReceberArquivos,
      file_params=("arquivos",),
      description="SÓ NO CHATGPT: guarda na biblioteca imagens e vídeos da conversa, os que o usuário anexou e os que você gerou. "
                  "Tente sempre por aqui primeiro, sem pedir link. Se uma imagem gerada por você não vier, peça ao usuário para "
                  "copiá-la, colar na conversa e mandar, e chame de novo. Em outros aplicativos use pedir_imagem ou "
                  "importar_arte_url.")
async def receber_arquivos(ctx: ToolCtx, args: ReceberArquivos) -> ToolReply:
    done, errors = [], []
    for number, file in enumerate(args.arquivos, 1):
        own = Path(file.file_name.replace("\\", "/")).stem or f"Arquivo {number}"
        name = own if not args.nome else args.nome if len(args.arquivos) == 1 else f"{args.nome} {number}"
        if not file.download_url.startswith(("https://", "http://")):
            errors.append(f"{name}: chegou só o nome, sem o arquivo.")
            continue
        try:
            done.append(await arts.add_from_url(file.download_url, name, principal=ctx.principal))
        except arts.ArtError as exc:
            errors.append(f"{name}: {exc}")
    if not done:
        raise arts.ArtError(" ".join(errors) + " Peça ao usuário para copiar a imagem, colar na conversa e mandar, e chame de novo. "
                            "Se não der, use o link de pedir_imagem.")
    text = "Guardado na biblioteca: " + "; ".join(f"arte {art.id}, '{art.name}' ({art.kind})" for art in done) + "."
    previews = [taken for art in done[:4] if (taken := await arts.preview(art))]
    return ToolReply(text + (f" Não deu: {' '.join(errors)}" if errors else ""), {"artes": [arts.art_dict(art) for art in done]},
                     [(base64.b64encode(taken).decode("ascii"), "image/jpeg") for taken in previews])


class ListarArtes(BaseModel):
    limite: int = Field(default=20, ge=1, le=100, description="Quantidade máxima, das mais novas para as mais antigas.")


@tool("listar_artes", title="Listar artes", permission=arts.PERMISSION, model=ListarArtes, read_only=True,
      description="Lista as artes da biblioteca (fotos, logos, vídeos e artes criadas), das mais novas para as mais "
                  "antigas.")
async def listar_artes(_ctx: ToolCtx, args: ListarArtes) -> dict:
    return {"artes": [arts.art_dict(a) for a in arts.list_arts(args.limite)]}


class RemoverArte(BaseModel):
    id: int = ARTE_ID
    confirmado: bool = CONFIRM_FIELD


async def _confirm_remove(_ctx: ToolCtx, args: RemoverArte) -> tuple[str, str]:
    return ask(f"APAGAR da biblioteca a arte {args.id}, '{ops.unused_art(args.id).name}' (não dá para desfazer)")


@tool("remover_arte", title="Apagar arte da biblioteca", permission=arts.PERMISSION, model=RemoverArte, high_impact=True,
      confirm=_confirm_remove,
      description="Apaga uma arte da biblioteca. Não deixa apagar a que uma tela, um programa ou um item usa. Quem já a "
                  "recebeu como patrocinador continua com a própria cópia." + ASK_FIRST)
async def remover_arte(_ctx: ToolCtx, args: RemoverArte) -> str:
    return ops.delete_art(args.id)


class VerArte(BaseModel):
    id: int = ARTE_ID
    com_svg: bool = Field(default=False, description="true devolve também o SVG da arte criada, para você editar.")


@tool("ver_arte", title="Ver arte", permission=arts.PERMISSION, model=VerArte, read_only=True,
      description="Mostra a imagem de uma arte para você olhar e traz um link para o usuário ver.")
async def ver_arte(_ctx: ToolCtx, args: VerArte) -> ToolReply:
    art = arts.get_art(args.id)
    reply = await _reply(art, "Aqui está.")
    if args.com_svg:
        reply.text += f"\nSVG:\n{art.svg}" if art.svg else "\nEsta arte não foi criada por SVG."
    return reply


# ------------------------------------------------------------ criar e ajustar
class CriarArte(BaseModel):
    nome: str = Field(max_length=200, description="Nome para achar depois, ex.: 'Ótica Exemplo - 30% de desconto'.")
    svg: str = Field(max_length=render.MAX_SVG_CHARS,
                     description='SVG completo, começando com <svg xmlns="http://www.w3.org/2000/svg" '
                                 'viewBox="0 0 1920 1080">.')


@tool("criar_arte", title="Criar arte", permission=arts.PERMISSION, model=CriarArte,
      description="Desenha uma arte 1920x1080 (tela cheia da live) a partir de um SVG que você escreve e devolve a "
                  "imagem pronta para você conferir. Regras: "
                  "(1) foto ou logo entram com <image href=\"arte:ID\" x y width height "
                  "preserveAspectRatio=\"xMidYMid slice\"/>, usando o ID de listar_artes; "
                  "(2) aceita formas, degradês, clipPath, mask e filtros (sombra, desfoque); não aceita <use>, "
                  "<style>, <script>, <foreignObject> nem links externos; "
                  "(3) o texto NÃO quebra linha sozinho: use um <text> ou <tspan> por linha e confira se coube; "
                  "(4) fontes: Arial, Segoe UI, Impact, Verdana, Tahoma, Trebuchet MS, Bahnschrift, Georgia; para letra bem "
                  "grossa use font-weight=\"900\" com Arial ou Segoe UI ('Arial Black' não existe aqui); "
                  "(5) é para TV: letras de 48 px ou mais, pouco texto, bom contraste e 80 px de margem nas bordas; "
                  "(6) o GC da rádio fica por cima da arte no ar: não ponha texto, preço, telefone ou logo na faixa de "
                  "baixo (y de 990 a 1080), no canto do relógio (x até 330 e y a partir de 920) nem no centro de baixo, "
                  "onde entra o cartão do programa (x de 630 a 1370 e y de 670 a 990). "
                  "Confira a imagem devolvida e refaça se algo ficou cortado ou sobreposto, antes de mostrar ao usuário. "
                  "Não invente preço, telefone ou promoção: use só o que o usuário informou.")
async def criar_arte(ctx: ToolCtx, args: CriarArte) -> ToolReply:
    art = await arts.create_from_svg(args.svg, args.nome, principal=ctx.principal)
    return await _reply(art, "Arte criada (ainda não está em uso).")


class AjustarImagem(BaseModel):
    id: int = ARTE_ID
    nome: str = Field(default="", max_length=200, description="Nome da nova versão (opcional).")
    enquadramento: Literal["preencher", "fundo_desfocado", "fundo_cor"] = Field(
        default="fundo_desfocado",
        description="preencher = ocupa a tela toda e corta o que sobra; fundo_desfocado = imagem inteira com a própria "
                    "imagem desfocada atrás (bom para arte de Instagram, quadrada ou em pé); fundo_cor = imagem "
                    "inteira sobre uma cor.")
    foco: Literal["centro", "topo", "base", "esquerda", "direita"] = Field(
        default="centro", description="Parte a manter quando enquadramento=preencher.")
    cor_fundo: str = Field(default="#000000", pattern=r"^#[0-9A-Fa-f]{6}$", description="Cor #RRGGBB para fundo_cor.")
    brilho: float = Field(default=1.0, ge=0.3, le=2.5, description="1 = original.")
    contraste: float = Field(default=1.0, ge=0.3, le=2.5, description="1 = original.")
    saturacao: float = Field(default=1.0, ge=0.0, le=2.5, description="1 = original; 0 = preto e branco.")
    nitidez: float = Field(default=1.0, ge=0.0, le=3.0, description="1 = original.")


@tool("ajustar_imagem", title="Ajustar imagem", permission=arts.PERMISSION, model=AjustarImagem,
      description="Encaixa uma imagem na tela 1920x1080 e corrige brilho, contraste, cor e nitidez. Cria uma versão nova "
                  "e mantém a original.")
async def ajustar_imagem(ctx: ToolCtx, args: AjustarImagem) -> ToolReply:
    art = await arts.adjust(args.id, args.nome, principal=ctx.principal, framing=args.enquadramento, focus=args.foco,
                            color=args.cor_fundo, brightness=args.brilho, contrast=args.contraste,
                            saturation=args.saturacao, sharpness=args.nitidez)
    return await _reply(art, "Versão ajustada criada (ainda não está em uso).")


# ------------------------------------------------------------------ entregar
class UsarArte(BaseModel):
    arte_id: int = ARTE_ID
    patrocinador_id: int = Field(description="ID do patrocinador (veja listar_patrocinadores).")
    como: Literal["tela_cheia", "logo"] = Field(
        default="tela_cheia", description="tela_cheia = vira o material que vai ao ar; logo = vira o logo do card.")
    ativar: bool = Field(default=True, description="Com tela_cheia: já deixa o patrocinador ativo no rodízio.")
    confirmado: bool = CONFIRM_FIELD


async def _confirm_use(_ctx: ToolCtx, args: UsarArte) -> tuple[str, str]:
    art = arts.get_art(args.arte_id)
    sponsor = sponsors.get_sponsor(args.patrocinador_id)
    if sponsor is None:
        raise ops.OpError("Patrocinador não encontrado. Cadastre antes com cadastrar_patrocinador (tipo_material=arquivo).")
    target = "logo" if args.como == "logo" else "material em tela cheia"
    detail = f"usar a arte {art.id} ('{art.name}') como {target} de '{sponsor.name}'"
    rotation = args.como == "tela_cheia" and (args.ativar or sponsor.active)
    return detail, (f"A arte '{art.name}' está aprovada para ser o {target} de '{sponsor.name}'"
                    + (" e entrar no rodízio da live" if rotation else "") + "?")


@tool("usar_arte_no_patrocinador", title="Usar arte no patrocinador", permission=arts.PERMISSION, model=UsarArte,
      high_impact=True, confirm=_confirm_use,
      description="Entrega uma arte aprovada para um patrocinador, que passa a exibi-la no rodízio. Mostre a arte (ou o "
                  "link) ao usuário ANTES de pedir a aprovação. Não coloca no ar na hora: para isso existe "
                  "inserir_patrocinador_agora." + ASK_FIRST)
async def usar_arte_no_patrocinador(_ctx: ToolCtx, args: UsarArte) -> str:
    return await arts.use_in_sponsor(args.arte_id, args.patrocinador_id, as_logo=args.como == "logo",
                                     activate=args.ativar)
