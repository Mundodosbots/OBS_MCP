# OBS Agente

Programa que cuida do OBS Studio de uma rádio que transmite em vídeo. Roda no mesmo PC do OBS, 24 horas por dia, e tem quatro
partes:

- **Modo automático.** De tempos em tempos põe no ar uma notícia do site da rádio (foto, título e a câmera numa janelinha) e
  um patrocinador, e volta para a câmera. O som da rádio não para, e nenhuma IA decide o que entra: os horários são os que
  você escolher.
- **Telas e programas.** A tela da transmissão, com a câmera, o relógio, a programação do dia, os patrocinadores se revezando e
  o letreiro. Cada programa pode ter a sua, com os patrocinadores dele, e entrar no horário.
- **Claude e ChatGPT.** Ligados ao sistema, eles operam o OBS pela conversa e montam as telas, as artes e a programação. Dá
  para trabalhar sem abrir o OBS nem o painel.
- **Painel.** Uma página no navegador, no PC ou no celular, para ligar e desligar o automático, trocar de câmera, cadastrar
  patrocinadores e ver tudo o que foi ao ar e quem fez o quê.

Feito para a Rádio 93 FM / Hits Prime, de Sinop (MT). Quem quer só conversar com o OBS pelo Claude, sem painel e sem
automático, pode começar pela [extensão](extensao/README.md): um arquivo só, que o próprio Claude instala.

**Nesta página:** [Instalar](#instalar-no-pc-do-obs) · [Primeiros passos](#primeiros-passos) · [Dia a dia](#no-dia-a-dia) ·
[Modo automático](#como-o-modo-automático-funciona) · [Telas e programas](#telas-e-programas) ·
[Patrocinadores](#patrocinadores-e-artes) · [Ligar o Claude ou o ChatGPT](#ligar-o-claude-ou-o-chatgpt) ·
[Celular e acesso de fora](#abrir-no-celular-e-fora-da-rádio) · [Atualizar](#atualizar) ·
[Cópia de segurança](#cópia-de-segurança) · [Se der errado](#se-der-errado) · [Segurança](#segurança) ·
[O que foi testado](#o-que-foi-testado-e-o-que-falta) · [Para programadores](#para-quem-mexe-no-código)

## Instalar no PC do OBS

Você precisa de Windows 10 ou 11 (64 bits), OBS 32 ou mais novo e internet. Leva uns 10 minutos.

1. **No OBS**, abra **Ferramentas → Configurações do servidor WebSocket**, marque **Ativar servidor WebSocket**, deixe
   **Habilitar autenticação** marcado e clique em **OK**. É por essa porta que o sistema conversa com o OBS.
2. **Baixe o sistema.** No alto desta página, clique no botão verde **Code** e em **Download ZIP**. Na pasta Downloads, clique
   com o botão direito no arquivo e escolha **Extrair Tudo**.
3. Na pasta extraída, dê dois cliques em **INSTALAR** e aceite o pedido de administrador. Se antes aparecer o aviso "O Windows
   protegeu o computador", clique em **Mais informações** e em **Executar assim mesmo**: ele avisa de todo arquivo baixado que
   não conhece. Se quem bloqueou foi o **Controle de Aplicativo Inteligente**, veja [Se der errado](#se-der-errado).
4. Espere alguns minutos, enquanto ele baixa as partes do sistema, e responda ao que ele perguntar:
   - um usuário e uma senha para o painel (nada aparece na tela enquanto você digita a senha: é assim mesmo);
   - se pode usar a porta e a senha que o OBS deste PC já tem: Enter = sim;
   - se o painel deve abrir em outros aparelhos da rede: Enter = não. Dá para mudar depois.
5. Abra o atalho **Painel do OBS**, que apareceu na área de trabalho, e entre com o usuário que você criou.

O sistema fica em `D:\OBS-AGENTE` (em `C:\OBS-AGENTE`, se o PC não tiver disco D:), liga junto com o Windows e religa sozinho
se cair. A pasta baixada pode ser apagada.

## Primeiros passos

**Quase tudo se monta sozinho.** Alguns segundos depois de conectar no OBS, o sistema cria as cenas dele, põe o GC por cima
das câmeras e mede o som. Para você ficam as câmeras (a imagem e o som delas), os patrocinadores e o botão **LIGAR**.

- Num OBS novo, com uma cena só, ela vira a câmera. Coloque a sua câmera dentro dela. Se houver mais de uma cena, marque no
  painel quais são câmeras.
- Apagou sem querer uma cena do sistema? Ela volta. Pôs uma câmera que escondeu o GC? Ele volta para cima.
- Tirou o GC de uma câmera de propósito? Ele não é colocado de novo.
- Com a transmissão ou a gravação no ar, o sistema não monta nem conserta nada: espera ela parar.

Para fazer tudo à mão, desmarque a opção em **Automação → Sozinho**.

O **Início** do painel mostra uma lista do que falta, com o botão que resolve cada item. O quadro some quando está tudo pronto.

| Item | O que é |
|---|---|
| OBS conectado | **Ler do OBS deste PC** acha a porta e a senha sozinho. |
| Câmeras escolhidas | Marque quais cenas do OBS são câmeras e qual é a padrão, para onde o botão PÂNICO volta. |
| Cenas do sistema criadas no OBS | O sistema cria as dele: `NOTICIA AUTO`, `PATROCINIO AUTO`, `PATROCINIO CARD` e `GC`. As suas não mudam. |
| GC em cima das câmeras | GC é o que aparece por cima da imagem: o letreiro de notícias, o relógio e o cartão do programa. |
| Som da rádio | Com uma câmera no ar e a rádio tocando, clique em **Medir agora**. Se faltar som em outra câmera, o botão **Levar o som** resolve. |
| Patrocinador cadastrado | Vídeo, imagem ou um card com nome, frase, contatos e logo. |
| Modo automático ligado | O botão **LIGAR**. |

### O primeiro teste, com a transmissão parada

| Faça | Tem que acontecer |
|---|---|
| Controle → clique em cada câmera | O OBS troca de cena e o letreiro continua andando. |
| Notícias → **Exibir a próxima agora** | Passa a vinheta e entram a foto, o título e a janelinha da câmera (sem ela, se a câmera ainda não tem imagem). Depois de 20 segundos volta para a câmera. O som não falha. |
| Patrocinadores → abra um → **Exibir agora** | O vídeo entra **sem som** (a rádio continua) e, no fim, volta para a câmera. |
| Exiba de novo e clique em **PÂNICO** no meio | Volta na hora para a câmera padrão. |
| Clique em **LIGAR** e troque de cena direto no OBS | O painel mostra "Pausado: alguém trocou a cena no OBS". |
| Exibições | Tudo o que entrou está anotado, com hora e duração. |

## No dia a dia

- **LIGAR** e **DESLIGAR** valem só para o modo automático. O painel nunca começa nem para a transmissão sozinho.
- **PÂNICO** tira do ar o que o sistema colocou, volta para a câmera padrão e desliga o automático. A transmissão não para.
- **Trocar de cena direto no OBS pausa o automático**, porque quem está na mesa manda. Ele volta sozinho depois de 5 minutos
  sem ninguém mexer, ou na hora, pelo LIGAR. Trocar de câmera pelo painel ou pelo chat não pausa.
- **Mudou o programa?** Em **GC**, troque o nome, o apresentador e a frase do cartão. Com a programação cadastrada, dá para
  marcar ali que ele use o programa que está valendo, e aí troca sozinho.
- **Notícia que não deve entrar:** em **Notícias**, use **Bloquear**.
- **Prestar contas ao patrocinador:** em **Exibições**, escolha o período e baixe a planilha.
- **Uma pessoa, um usuário.** Em **Usuários**, crie um para cada um. Admin pode quase tudo; para Operador, marque só o que ele
  pode fazer. **Auditoria** mostra quem fez o quê, pelo painel e pelo chat. Em **Mostrar**, dá para tirar da lista quem só
  consultou.

## Como o modo automático funciona

Tudo isto se muda na tela **Automação**.

- O dia é dividido em blocos de 10 minutos, contados da hora cheia. Em cada bloco entra uma notícia no minuto 2 e um
  patrocinador no minuto 7 (12:02, 12:07, 12:12, 12:17...). Se não der na hora, ele tenta de novo até o minuto 9.
- A notícia fica 20 segundos no ar. Imagem e card de patrocinador, 10. Vídeo, o tempo dele, até 2 minutos.
- Entra a notícia mais recente das últimas 24 horas que ainda não apareceu no dia. Quando todas já apareceram, repete a mais
  recente.
- Os patrocinadores se revezam: vai primeiro quem está há mais tempo sem aparecer. Um material com defeito não trava os
  outros: fica uma hora de lado e o painel avisa o motivo.
- Na entrada e na volta passa uma **vinheta animada**, que cobre a tela na hora da troca. Se preferir, escolha **Esmaecer** ou
  **Corte seco**. Quem desenha a vinheta é o GC: numa cena sem ele, a troca esmaece.
- **O som da rádio não para.** No OBS, um microfone que está dentro de uma cena se cala quando outra cena entra. Por isso o
  sistema leva para a cena da notícia ou do patrocinador, escondidas, as mesmas fontes de som da câmera que está no ar.
- O sistema devolve ao operador o que encontrou: a câmera, o preview do modo estúdio e a transição escolhida.
- Se o serviço ou o PC reiniciar com algo no ar, ele volta para a câmera assim que abre. O automático fica desligado, a não
  ser que esteja marcada a opção **O sistema ou o PC reiniciou: voltar a ligar sozinho**.

## Telas e programas

Uma **tela** é a arte inteira da transmissão: a câmera numa moldura e, em volta, relógio, programação do dia, patrocinadores,
música, contatos e letreiro. Um **programa** tem nome, apresentador, dias e horários e, se você quiser, uma tela só dele e a
lista de patrocinadores que entram nele.

Tudo se monta conversando com o [Claude ou o ChatGPT](#ligar-o-claude-ou-o-chatgpt). No painel, **Telas e programas** mostra como
está, começa e encerra um programa e desfaz uma mudança.

| Peça assim | O que acontece |
|---|---|
| *"Cria a tela da transmissão ao vivo a partir do modelo, com a CAM 1"* | Nasce uma cena nova, fora do ar, e ele mostra a foto. |
| *"Troca a cor do título para branco e me mostra"* | Muda só aquilo. Não gostou? *"Volta como estava."* |
| *"Cria o programa Feira, terça e quinta das 10h às 11h, com a Ana e a tela da vitrine"* | Ele entra na programação, que aparece nas telas. |
| *"Cadastra estes três produtos na Feira, com foto e preço"* | Eles se revezam na tela do programa. |
| *"Programa novo, de adoção: foto, nome, idade e porte de cada animal, e o WhatsApp do abrigo. Monta tudo e me mostra"* | Nascem o programa, a cena, a tela e os cadastros, com os dados que ele precisar. |
| *"Que câmeras o OBS enxerga? Põe a da entrada na cena Recepção"* | Ele lista o que está ligado no PC, cria a fonte e mostra a foto. |
| *"Começa a Feira"*, *"Estende até 11h30"*, *"Encerra"* | Ele pergunta, e com o seu "sim" a cena no ar troca. |
| *"Mostra uma animação de parabéns por 10 segundos"* | Passa por cima do que está no ar e some sozinha. |

- **Dois modelos prontos.** O do dia a dia, com programação, patrocinadores, música, tempo e WhatsApp, e o da vitrine, com
  produtos, preço, QR Code, apoio e a agenda das próximas semanas. Dá para pedir outra tela do zero: ela é uma página em HTML,
  CSS e JavaScript, com animação, vídeo e fundo transparente.
- **Quadro novo não depende de programador.** Cada lista de itens tem os campos que você quiser (idade, porte, cidade, placar), a
  tela mostra o que estiver neles, e se algo na página não funcionar o chat fica sabendo na hora e corrige.
- **Câmera e som também pelo chat.** Webcam ou placa de captura, câmera IP, câmera por rede (NDI), microfone, o som do PC ou de um
  programa, a tela do PC e uma janela. Câmera nova entra com o som desligado, para não dobrar o da rádio. Se de uma webcam ou
  câmera IP não chegar imagem, nada fica no OBS, e ele diz o que conferir.
- **A tela se atualiza sozinha.** Relógio, programação, patrocinadores, produtos, música, tempo e letreiro vêm do cadastro:
  mudou o preço lá, mudou na tela. Produtos e convidados podem ter data para entrar e para sair.
- **Nada se perde.** Cada mudança numa tela vira uma versão, e as últimas 30 ficam guardadas.
- **A troca no horário nasce desligada.** Ligada, a tela de cada programa entra sozinha quando ele começa, desde que o modo
  automático também esteja ligado. Ela espera a notícia ou o patrocinador que estiver no ar e respeita quem mexeu no OBS.
- **Nome da música.** Precisa vir de algum lugar: o arquivo de texto que o programa de músicas grava, o endereço do servidor de
  áudio, um link por onde outro sistema avisa, ou o próprio chat. Sem novidade por 10 minutos, a tela esconde o nome.
- **Tempo.** Vem do [instituto de meteorologia da Noruega](https://api.met.no/), de graça. Ele exige um contato da rádio (site ou
  e-mail) e o crédito na tela, e por isso fica desligado até alguém informar o contato.

## Patrocinadores e artes

Cada patrocinador aparece de um jeito ou dos dois: nos **cards das telas**, que se revezam o tempo todo, e em **tela cheia**, no
rodízio do modo automático ou de tantos em tantos minutos. Também dá para escolher em que programas ele entra. Fica tudo no
cadastro dele, em **Onde aparece**, ou no chat: *"Põe a Padaria Exemplo em tela cheia a cada 15 minutos, mas só na Feira."*

Em tela cheia pode entrar:

| O que aparece | Quando usar |
|---|---|
| **Arquivo enviado** | Vídeo ou imagem em tela cheia, de preferência em 1920x1080. |
| **Card animado** | O cliente só tem o logo, o telefone e o Instagram. |
| **Cena que já existe no OBS** | O operador montou a arte no próprio OBS. Se faltar o som da rádio nela, o painel avisa e oferece o conserto. |

**Arte feita no chat.** Com o [Claude ou o ChatGPT](#ligar-o-claude-ou-o-chatgpt) ligado, peça assim: *"Faça uma arte para o
Mercado Exemplo, 30% de desconto até sábado. Vou mandar a foto e o logo."* Ele responde com um link para enviar os arquivos pelo
celular (vale 60 minutos e 10 arquivos, e não pede senha), mostra como ficou e só entrega ao patrocinador depois do seu "sim".

- **No Claude**, a foto anexada na conversa não chega até aqui: use o link.
- **No ChatGPT**, a foto anexada entra direto, sem link. A imagem que ele mesmo criou ele tenta mandar, mas a OpenAI não garante que
  ela saia de lá: se não vier, copie a imagem, cole na conversa e envie, ou use o link.

Limites: 95 MB por arquivo, 30 MB por imagem. Foto HEIC do iPhone não é aceita: envie em JPG.

## Ligar o Claude ou o ChatGPT

O chat pode o mesmo que o seu usuário. Cadastro, e o que é novo e ainda está fora do ar, ele faz direto. Antes de começar ou parar
a transmissão ou a gravação, começar um programa, ligar o automático, mudar uma tela que está no ar e apagar qualquer coisa, ele
pergunta e espera o seu "sim". Com a transmissão ou a gravação ligada, pergunta também antes de trocar de câmera e de mexer no que
está aparecendo. **PÂNICO** e desligar o automático nunca perguntam, para não atrasar uma emergência. Tudo fica na **Auditoria**.

O painel precisa de um [endereço público](#abrir-no-celular-e-fora-da-rádio) com https. Em **Tokens**, copie o endereço do quadro
**Claude e ChatGPT** (termina em `/mcp`).

**No Claude**, no site ou no aplicativo:

1. Abra **Configurações → Conectores → Adicionar conector personalizado** e cole o endereço. Se ele pedir ID e segredo do
   cliente, deixe em branco.
2. Abre a tela de entrada do painel. Entre com o seu usuário e clique em **Permitir**.

**No ChatGPT**, só pelo site, e não pelo aplicativo do celular. A OpenAI só garante que ele possa mexer num sistema como este nos
planos [Business, Enterprise e Edu](https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt).

1. Abra [chatgpt.com/plugins](https://chatgpt.com/plugins), clique no **+** e em **Add custom MCP server**. Dê um nome, cole o
   endereço em **Connection** e crie.
2. Entre com o seu usuário na tela do painel e clique em **Permitir**.
3. Para saber se ele pode mexer, peça um link para enviar uma imagem: não muda nada, e só funciona se ele puder.

**Depois de atualizar o sistema**, o chat precisa conhecer os comandos novos. No ChatGPT, abra a conexão em
[chatgpt.com/plugins](https://chatgpt.com/plugins), clique em **Refresh** e comece uma conversa nova (numa conta de empresa, quem
faz isso é o administrador dela). No Claude, comece uma conversa nova; se os comandos não aparecerem, desligue e ligue o conector.

Para tirar o acesso: **Tokens → Ligados agora → Desligar**.

**No Claude Code ou em outro programa deste PC.** Não precisa de endereço público. Em **Tokens**, crie um token (ele aparece uma
vez só) e use o endereço `http://localhost:8770/mcp`:

```powershell
claude mcp add --transport http obs http://localhost:8770/mcp --header "Authorization: Bearer COLE_O_TOKEN"
```

O que dá para pedir: *"O que está no ar?"*, *"Corta para a câmera do lado"*, *"Me mostra a imagem"*, *"A transmissão está
perdendo quadros?"*, *"Cadastra a Padaria Exemplo com o telefone tal"*, *"Bloqueia essa notícia"*, *"O que entrou no ar ontem?"*,
*"Quem mexeu na tela hoje?"*. São quase 90 comandos, e o que não tiver um próprio vai pelo **pedido avançado**, que fala direto
com o OBS.

**Fica só no painel, de propósito:** criar usuários e trocar senhas, a senha do OBS, o endereço público e a pasta das cópias.

## Abrir no celular e fora da rádio

**Na mesma rede da rádio.** Dê dois cliques em **INSTALAR**, na pasta `D:\OBS-AGENTE\app`, e responda **s** quando ele
perguntar sobre outros aparelhos da rede. No fim ele mostra o endereço para digitar no celular. Aqui a conexão não é
criptografada: use só numa rede de confiança, nunca na do público.

**De qualquer lugar.** Use um túnel, que dá ao painel um endereço https sem abrir porta no roteador. O
[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) é gratuito e precisa de um
domínio:

1. Crie um túnel na conta da Cloudflare e instale no PC do OBS com o comando que ela mostra. Esse comando leva um segredo:
   não mande para ninguém.
2. Aponte um endereço, como `https://obs.seudominio.com.br`, para `http://127.0.0.1:8770`.
3. No painel, em **Sistema → Endereço público**, cole esse endereço e salve.

Nunca abra no roteador a porta do painel nem a do OBS.

## Atualizar

Dê dois cliques em **ATUALIZAR**, na pasta `D:\OBS-AGENTE\app`. Ele baixa a versão nova, guarda a que está instalada e troca o
programa. Se algo falhar no meio, a versão de antes volta sozinha, com os mesmos dados, e a mensagem em vermelho diz o motivo:
resolva e abra de novo. A transmissão não para, porque quem transmite é o OBS, mas o automático fica cerca de um minuto fora.
Se ele estiver em uso, o script pergunta antes.

Usa o Claude ou o ChatGPT? Veja como eles [conhecem os comandos novos](#ligar-o-claude-ou-o-chatgpt).

## Cópia de segurança

Sai sozinha todo dia de madrugada: usuários, patrocinadores, telas, programas, configurações, histórico, artes e vídeos. Ficam
os últimos 14 dias.

**Faça isto hoje:** em **Sistema → Cópia de segurança**, escolha uma segunda pasta **em outro disco** (um HD externo sempre
ligado ou uma pasta sincronizada com a nuvem). Sem ela, se o disco do PC queimar, as cópias vão junto.

**Para trazer de volta:** instale o sistema no PC novo, ligue nele o disco da cópia e dê dois cliques em **RESTAURAR**, na pasta
`D:\OBS-AGENTE\app`. Ele acha as cópias e pergunta qual usar. Se a sua não aparecer na lista, escolha **Está em outra pasta** e
cole o endereço dela.

As cenas do OBS não entram nessa cópia. No OBS, use **Coleção de cenas → Exportar coleção de cenas** e guarde o
arquivo junto.

## Se der errado

| O que você vê | O que fazer |
|---|---|
| "O Controle de Aplicativo Inteligente bloqueou um arquivo" | Essa proteção do Windows 11 só aceita programa com assinatura digital ou que a Microsoft já conhece, e [não deixa liberar um só](https://support.microsoft.com/pt-br/windows/smart-app-control-faq-285ea03d-fa88-4d56-882e-6698afdb7003). Este sistema não tem assinatura: para usar, é preciso desligar a proteção em **Segurança do Windows → Controle de aplicativos e do navegador**. O antivírus continua ligado, mas o Windows passa a só avisar sobre programas desconhecidos. Se ela for ligada de novo, o sistema pode parar. |
| O arquivo abre no Bloco de Notas, ou a janela abre e fecha sem fazer nada | Você está na pasta `scripts`. Volte uma pasta e use os arquivos de dois cliques: **INSTALAR**, **ATUALIZAR**, **RESTAURAR** e **DESINSTALAR**. |
| No acesso remoto, a tela fica preta na hora de instalar | É o Windows pedindo a permissão de administrador. Alguém precisa clicar em **Sim** no próprio PC. |
| "A senha do OBS não confere" | O sistema relê a senha sozinho em alguns segundos. Se o aviso continuar, em **Sistema**, clique em **Ler a porta e a senha do OBS deste PC**. |
| "Sem conexão com o OBS" | Abra o OBS. Se ele já está aberto, confira se **Ativar servidor WebSocket** está marcado. |
| O OBS abriu em modo de segurança | Nesse modo o servidor WebSocket não liga. Feche o OBS e abra normalmente. |
| "O OBS travou ao trocar de coleção de cenas" | É um defeito do próprio OBS: nos testes ele parou de responder em 4 de 146 trocas, e só fechar e abrir de novo resolve. Como isso derruba a live, **não troque de coleção de cenas com a live no ar**. |
| A rádio fica muda em uma câmera | Com a câmera que tem som no ar, Início → **Medir agora** e depois **Levar o som**. |
| O som ficou dobrado | A mesma fonte está em dois lugares: no OBS, tire a que está em **Configurações → Áudio** ou a que está dentro da cena. |
| "A imagem no ar não acompanhou a troca de cena" | No OBS, em modo estúdio, clique na engrenagem ao lado das transições e desmarque **Duplicar fontes**. |
| Depois de um corte rápido ficaram duas imagens misturadas, ou a imagem parou | É um defeito do próprio OBS em cena com transição só dela. Corte de novo para a câmera e, no OBS, com o botão direito na cena, deixe **Sobrepor transição** sem nenhuma escolhida. |
| A câmera IP não aparece | Fonte **Navegador** não abre câmera IP. Peça no chat: *"Põe a câmera IP na cena tal"*, e passe o endereço dela, que costuma começar com `rtsp://`. |
| O letreiro não aparece numa câmera nova | Confira se ela está marcada como câmera. O sistema põe o GC nela quando a transmissão parar. Para pôr na hora: GC → **Colocar o GC nas câmeras**. |
| Um patrocinador nunca entra | Abra o cadastro dele: a situação e o motivo aparecem ali. |
| A tela do programa não entrou no horário | Em **Telas e programas**, o quadro **Agora** diz o que ela está esperando. |
| Falta alguma coisa numa tela | Em **Telas e programas**, o quadro dela mostra o defeito que o OBS viu. Para voltar ao que era: **Versões guardadas → Voltar para esta**. |
| Esqueceu a senha do painel | Outro administrador troca em **Usuários**. Se não houver outro, use o comando abaixo. |
| Outra coisa | O motivo costuma estar em **Início → Eventos recentes** ou no arquivo `D:\OBS-AGENTE\data\logs\app.log` (o Windows pede para confirmar antes de abrir a pasta). |

Trocar a senha pelo PC do OBS (abra o PowerShell como administrador):

```powershell
cd D:\OBS-AGENTE\app
$env:OBS_AGENTE_ENV_FILE = "D:\OBS-AGENTE\.env"
.\.venv\Scripts\python.exe -m app resetar-senha
```

Para parar o sistema até o PC reiniciar, sem mexer no OBS, use `Stop-Service obs-agente` nessa mesma janela. Para tirar do PC,
dê dois cliques em **DESINSTALAR**, na pasta `D:\OBS-AGENTE\app`; os dados ficam.

## Segurança

- Não existe senha padrão. A chave secreta é criada em cada instalação, e a pasta dos dados só abre para administradores.
- O painel nasce fechado: abre só no próprio PC até alguém escolher o contrário.
- A **chave da transmissão** não passa pelo sistema: nenhuma tela ou ferramenta lê ou troca a chave.
- O **endereço de uma câmera IP** costuma levar a senha dela. O sistema não o repete em resposta nem na Auditoria, mas ele fica
  na conversa em que foi escrito e, se a câmera não responder, o próprio OBS o anota no registro dele. Use na câmera um usuário
  que só assista.
- A senha do OBS não aparece no painel, nos registros nem nas cópias de segurança.
- Cinco senhas erradas travam a entrada por 15 minutos.
- Quem sai da equipe perde o acesso na hora, no painel e no chat, quando o usuário é desativado.
- **As telas rodam isoladas.** Quem escreve o código delas é uma IA, então a página abre num endereço à parte, que só existe
  dentro do PC do OBS: não alcança o painel, as senhas, os arquivos nem o controle do OBS, não faz som e não carrega outro site
  sem um administrador liberar.

## O que foi testado e o que falta

**Testado** com OBS 32.2.2 no Windows 11, com vídeos no lugar das câmeras e gravando a saída para medir: som contínuo durante as
entradas, vídeo de patrocinador mudo, nenhum quadro preto nas trocas, letreiro contínuo, modo estúdio ligado e desligado,
operador cortando no meio, PÂNICO, a cena da notícia apagada no OBS com ela no ar, OBS fechado, derrubado e aberto de novo,
sistema parado e derrubado no meio de uma entrada, um OBS recém-aberto se montando sem nenhum clique e a vinheta conferida quadro
a quadro. Também só pelo chat, do começo ao fim: criar e mudar telas, um programa novo inteiro com dados que o sistema não
conhecia, programas começando na mão e no horário, patrocinador de tantos em tantos minutos, animação por cima e filtro de cor,
com uma tela animada em Full HD a 30 quadros por segundo e o código dela tentando, sem conseguir, alcançar o painel e o OBS. A câmera IP foi testada com uma de mentira, com senha: imagem e som, senha
errada e troca de endereço com ela no ar. Além disso, mais de 800 testes automáticos rodam contra um OBS simulado, e a
instalação, a atualização (também falhando no meio) e a volta de uma cópia foram ensaiadas do começo ao fim com o serviço do
Windows, o firewall e as permissões de mentira.

**Já em uso de verdade**, num Windows 11 com o OBS 33.0.3: a instalação, a atualização, notícias e patrocinadores entrando
sozinhos, e o Claude e o ChatGPT ligados por um túnel.

**Ainda não testado:**

- as telas e os programas no OBS 33: os ensaios foram no 32.2.2;
- câmera por rede (NDI) dentro da moldura de uma tela;
- os comandos novos no ChatGPT de verdade, e ele mandar uma imagem que criou: foram usados por um programa que fala do mesmo jeito;
- o nome da música vindo do programa que toca as músicas, e o tempo vindo do serviço de verdade;
- webcam, câmera IP e mesa de som de verdade;
- uma transmissão real para YouTube, Facebook ou outro serviço;
- restaurar e desinstalar com o serviço do Windows de verdade.

Por isso, faça o [primeiro teste](#o-primeiro-teste-com-a-transmissão-parada) com a transmissão parada.

**Decisões em aberto.** O OBS sozinho transmite para um destino só. Para mais de um ao mesmo tempo é preciso um plugin ou um
serviço que redistribua o sinal, e isso ainda não foi escolhido.

## Para quem mexe no código

Python 3.12, FastAPI, SQLite e um cliente próprio do obs-websocket 5. O [uv](https://docs.astral.sh/uv/) instala tudo.

```powershell
uv sync
uv run python -m app simulador
```

O segundo comando abre um OBS de mentira na porta 4460. Em outra janela, crie um usuário e suba o sistema:

```powershell
uv run python -m app criar-superadmin
uv run python -m app serve
```

Em `http://localhost:8770`, na tela **Sistema**, use a porta 4460, sem senha. Os testes rodam com `uv run pytest`.

| Pasta | O que tem |
|---|---|
| `app/obs/` | conversa com o OBS: conexão, estado, cortes, som, GC e o simulador |
| `app/automation/` | horários, preparação das cenas, o motor do modo automático e o zelador, que monta o OBS sozinho |
| `app/news/`, `app/sponsors/`, `app/arts/` | notícias, rodízio e biblioteca de artes |
| `app/screens/` | as telas em HTML: versões, o endereço à parte que as serve, os dados ao vivo, música, tempo e animações |
| `app/programs/` | programas, horários, listas de produtos e convidados, e a troca de tela |
| `app/web/`, `app/mcp/`, `app/auth/` | painel, ferramentas do Claude e do ChatGPT, usuários, tokens e OAuth |
| `layouts/` | as páginas que o OBS mostra: notícia, card e GC; em `layouts/telas/`, os modelos de tela |
| `scripts/` | instalar, atualizar, restaurar e desinstalar no Windows |
| `extensao/` | a extensão do Claude para Windows, com ambiente próprio |

O que o OBS faz de um jeito inesperado (quando a troca de cena termina, o que acontece com um corte no meio de outro, por que
não usamos transição por cena) está comentado no código, perto de onde importa, e imitado pelo simulador.
