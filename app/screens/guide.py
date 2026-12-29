"""O que um agente lê antes de escrever uma tela (tool `guia_das_telas`).

Tudo daqui tem de bater com o app/screens/static/vivo.js (atributos) e com o app/screens/live.py (dados).
"""

from __future__ import annotations

GUIDE = """\
COMO ESCREVER UMA TELA PARA O OBS

O CAMINHO
1. Leia este guia. Se um modelo pronto serve, use criar_tela_do_modelo e depois editar_tela: sai melhor do que começar do zero.
2. Do zero: obs_live_criar_cena, obs_live_criar_fonte_navegador e, se a tela tem moldura de câmera, obs_live_adicionar_fonte_existente.
3. Olhe a foto que volta. Corrija com editar_tela (trocas de trecho) até ficar certo e só então mostre ao usuário.
4. A cena nova fica fora do ar. Para usar: salvar_programa com cena, e iniciar_programa ou cortar_para, com o sim do usuário.
Nunca invente preço, telefone, patrocinador, horário ou notícia: esses dados vêm do sistema. O que faltar, pergunte ou deixe sem.

PROGRAMA OU QUADRO NOVO, DO COMEÇO AO FIM
Nada disto precisa de mudança no sistema: a lista nasce com o nome que você der, e cada item leva os campos que a tela precisar.
1. Fotos: receber_arquivos (só no ChatGPT) ou pedir_imagem. listar_artes diz o número de cada uma.
2. obs_live_criar_cena e salvar_programa (nome, apresentador, horarios, cena).
3. salvar_itens, com lista="animais", programa="Nome do programa" e itens=[{"titulo":"Rex","imagem":12,"campos":{"idade":"2 anos",
   "porte":"médio"}}]. Uma lista para cada assunto: convidados, perguntas, placar...
4. A tela, com obs_live_criar_fonte_navegador e programa="Nome do programa". Nela:
   <div data-lista="listas.animais" data-mostra="1" data-troca="8"><template><div><img data-vivo-src=".imagem">
   <h2 data-vivo=".titulo"></h2><p data-vivo=".idade"></p></div></template></div>
5. A câmera na moldura, com obs_live_adicionar_fonte_existente. Mostre a foto ao usuário e pergunte se pode ir ao ar.
Depois, no dia a dia, só mude os itens: a tela se atualiza sozinha.

A PÁGINA
- Um HTML completo, com CSS e JavaScript dentro, feito para 1920x1080. Use body{width:1920px;height:1080px} e posições em px.
- O fundo é transparente se você não pintar. Para uma tela opaca, pinte um elemento, não o html.
- É para TV e celular: letra de 22 px ou mais, pouco texto, bom contraste e 30 px de margem nas bordas.
- Anime só transform e opacity. Evite filter e backdrop-filter em coisa que se mexe: o PC do OBS também transmite.
- Imagem, logo e vídeo: mande para a biblioteca e use o número: <img src="arte:12">, url(arte:12), <video src="arte:12" autoplay loop>.
- Letras do Google Fonts funcionam. Outro site não carrega, a não ser que um administrador libere (liberar_site_nas_telas).
- Sem som, a não ser que a tela seja criada com som=true.
- Letras do PC: Segoe UI, Bahnschrift, Arial, Impact, Georgia, Consolas.

A CÂMERA
A câmera do OBS fica ATRÁS da tela, e a tela deixa um buraco. Declare o lugar: <meta name="janela" content="x,y,largura,altura">.
O fundo pintado precisa do mesmo buraco:
.fundo{position:absolute;inset:0;background:#0b1a3a;clip-path:polygon(evenodd,0 0,1920px 0,1920px 1080px,0 1080px,0 0,
  X Y,X2 Y,X2 Y2,X Y2,X Y)}
A moldura vai num elemento à parte, por cima, só com border.

DADOS AO VIVO (preenchem e se atualizam sozinhos)
data-vivo="radio.nome"            texto. Com "|", vale o primeiro que existir: "programa.nome | radio.nome"
data-ajusta="24"                  diminui a letra até o texto caber no elemento, que precisa ter largura (mínimo de 24 px)
data-vivo-src="radio.logo"        endereço de <img> ou <video>; some se não houver
data-vivo-fundo="..."             imagem de fundo
data-vivo-qr="radio.whatsapp_qr"  use em data-vivo-src: os campos qr já são endereços. data-vivo-qr faz o código de um texto qualquer
data-vivo-barra="programa.progresso"  largura de 0 a 100%
data-vivo-classe=".atual:agora"   põe a classe "agora" quando o valor existe
data-se="musica" / data-se-nao="musica"  aparece só se houver / só se não houver
data-relogio="HH:mm:ss"           relógio e data: YYYY YY MMMM(mês) MMM MM M DD D dddd(dia da semana) ddd HH H mm ss. Texto
                                  comum pode ir entre colchetes: "dddd, D [de] MMMM"
data-letreiro="letreiro"          texto correndo sem emenda; data-velocidade="110" (px por segundo), data-separador="•"
data-lista="..."                  repete o <template> de dentro para cada item. Ali, ".titulo" (com ponto) é do item:
  <div data-lista="patrocinadores" data-mostra="4" data-troca="8">
    <template><div class="card"><img data-vivo-src=".logo"><b data-se-nao=".logo" data-vivo=".nome"></b></div></template>
  </div>
  data-mostra: quantos por vez; o resto entra em rodízio a cada data-troca segundos (0 = parado). data-pular="1" salta os
  primeiros. data-segue="id": mostra os que vêm depois dos que a lista com esse id mostra (o destaque num quadro, os próximos em outro).
  data-animacao: subir, lado, aparecer ou nenhuma. data-centro=".atual": em vez de rodízio, mantém à vista o item marcado.
O template tem UM elemento só por item. Valor vazio deixa o elemento vazio: esconda o que não fizer sentido vazio com data-se.

OS DADOS
radio: nome frequencia slogan cidade estudio whatsapp whatsapp_frase whatsapp_qr site instagram facebook youtube tiktok
  logo logo_claro
programa: nome apresentador descricao imagem edicao inicio fim progresso    (o que está valendo; pode não haver)
proximo: nome apresentador inicio
grade (lista de hoje): inicio fim nome apresentador descricao passou atual
patrocinadores, masters, apoios (listas): nome frase telefone instagram nivel logo logo_claro arte video
  logo_claro existe quando o logo é claro e sem fundo: precisa de um cartão escuro. Os outros ficam melhor num cartão branco.
noticias (lista): titulo hora          letreiro: avisos da rádio e notícias, prontos para data-letreiro
musica: titulo artista desde           tempo: cidade temperatura descricao icone credito (mostre o crédito: é exigência da fonte)
listas.NOME (o que vale hoje) e proximos.NOME (o que ainda vem): titulo subtitulo texto preco periodo destaque imagem video
  contato zap(é WhatsApp) qr grupo grupo_subtitulo grupo_imagem, mais os campos que você mesmo criou em salvar_itens (campos):
  .idade, .porte... Um campo com "arte:12" vira o endereço da imagem: <img data-vivo-src=".foto2">. Exemplos: listas.produtos,
  proximos.entidades
textos.QUALQUER_NOME: frases desta tela, trocadas com editar_tela (textos) sem mexer no HTML. O que você escrever dentro do
  elemento vale enquanto a frase estiver vazia: <h1 data-vivo="textos.titulo">Título de sempre</h1>

EM JAVASCRIPT
radio.dados é tudo isso de uma vez; radio.aoMudar(dados => {...}) chama no começo e a cada mudança; radio.formato("HH:mm") dá a
hora de Sinop; radio.qr("texto") dá o endereço de um QR Code.

DESENHOS PRONTOS (brancos; em /icone/NOME.svg): whatsapp instagram youtube facebook tiktok site microfone nota
Em <img>, ou de outra cor: <i style="display:inline-block;width:30px;height:30px;background:gold;mask:url(/icone/whatsapp.svg) center/contain no-repeat"></i>

OUTROS USOS
- Animação por alguns segundos por cima do que está no ar: mostrar_animacao. Comece e termine com a tela vazia. Para conferir antes
  de ir ao ar, crie-a como tela numa cena de rascunho, olhe a foto e depois use mostrar_animacao com tela="nome dela".
- Patrocinador em tela cheia animado: uma cena própria, com a tela criada com recomeca=true, e o patrocinador com
  tipo_material=cena. Com a_cada_min e programas dá para dizer de quanto em quanto tempo e em que programas ele entra.
- Cada mudança numa tela vira uma versão: restaurar_tela volta.
"""
