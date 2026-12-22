# OBS controller

O Claude operando o OBS da rádio: cenas, câmeras, notícias e patrocínios animados, áudio, gravação e transmissão.

O OBS já vem com um controle remoto chamado **WebSocket**. Ele não é um MCP: é a "tomada" do OBS.
Este projeto é o MCP, a peça que liga essa tomada ao Claude. A base é o [obs-mcp](https://github.com/xDarkzx/OBS_MCP)
0.2.0 (licença Apache-2.0). Por cima dele entram as travas da rádio, a visão da tela e as artes animadas.

## Instalar no PC do OBS

Precisa de: OBS 28 ou mais novo, o aplicativo **Claude para Windows** atualizado (claude.ai/download) e internet na
primeira vez. O Claude baixa o Python e o resto sozinho.

1. Leve o arquivo `dist/obs-controller.mcpb` para o PC do OBS (no AnyDesk, copiar aqui e colar lá funciona).
2. **No OBS:** menu **Ferramentas → Configurações do servidor WebSocket**. Marque **Ativar servidor WebSocket**, deixe
   **Ativar autenticação** marcado e a porta em 4455. Clique em **Aplicar**.
3. **No Claude:** abra **Configurações → Aplicativo de desktop → Gerenciar** (ao lado de Extensões) **→ Configurações
   avançadas → Instalar Extensão…**, escolha o arquivo e confirme. Em versões mais antigas, o caminho começa em
   **Configurações → Extensões**.
4. O Claude pede a **Senha do WebSocket do OBS**. Volte à janela do passo 2, clique em **Mostrar informações da
   conexão**, copie a **senha do servidor**, cole no Claude e ative a extensão.
5. Abra uma conversa nova e peça: *"Veja a versão do OBS e me mostre o que está no ar."*

A senha fica guardada pelo Claude naquele PC. **Não mande a senha por chat nem tire print dela**: quem tem a senha
consegue ler a chave da transmissão. Também não abra a porta 4455 no roteador.

### Se der errado

| O Claude diz | O que fazer |
|---|---|
| `CONNECTION_FAILED` com "recusou" ou 10061 | O OBS está fechado ou falta marcar **Ativar servidor WebSocket**. |
| `CONNECTION_FAILED` com "failed to identify" | A senha está errada. Copie de novo do OBS e cole nas configurações da extensão. |
| O OBS abriu em modo de segurança | Nesse modo o OBS 33 não liga o WebSocket. Feche e abra normalmente. |
| A janela de instalação fecha sozinha | Atualize o Claude. Se continuar, troque `.mcpb` por `.zip` no nome, extraia e use **Instalar extensão descompactada…**. |

## O que dá para pedir

- "Crie a cena CAM FRENTE com a webcam" · "Corte para a CAM LADO" · "Esmaeça em meio segundo"
- "Monte a notícia *título* com esta foto e a câmera da frente na janelinha, e me mostre antes de pôr no ar"
- "Monte o card do Mercado São João com telefone e Instagram"
- "Ponha o vídeo do patrocinador sem som" · "Esconda o GC" · "Abaixe o microfone 3 dB"
- "A transmissão está perdendo quadros?" · "Comece a gravar"

Para ver uma arte antes de ela ir ao ar, deixe o **Modo estúdio** do OBS ligado (preview e programa).

## Travas

- **Chave da transmissão:** o Claude não lê nem troca. As ferramentas que mostram a chave foram retiradas.
- **Senhas de câmera IP:** aparecem como `***`.
- **Pedem o seu "sim" antes:** começar ou parar a transmissão e a gravação, apagar cena, fonte, filtro ou perfil,
  trocar de perfil ou coleção, mudar a resolução e disparar atalhos. A lista está em
  [`obs_controller/policy.py`](obs_controller/policy.py).
- Trocar de cena **não** pede confirmação: o corte acontece na hora.

## Artes animadas

Ficam em `layouts/` e são copiadas para `C:\Users\<você>\OBS controller\layouts`, onde o OBS as lê mesmo com o Claude
fechado. As que vêm no pacote voltam ao original a cada início. Para mudar uma, salve com outro nome: ela aparece como
layout novo na próxima vez que o Claude abrir.

| Layout | Campos | Câmera na janela |
|---|---|---|
| `noticia` | titulo, imagem, chamada | sim |
| `patrocinio_card` | nome, frase, telefone, instagram, logo | não |

Fotos da internet são baixadas antes, para a arte não depender da conexão na hora de ir ao ar.

## O que já funciona e o que falta

| O quê | Situação |
|---|---|
| Trocar cena e câmera, mudar textos e áudio, ver a tela | pronto |
| Notícia e card de patrocinador animados | pronto, quando você pede |
| Vídeo do patrocinador sem som | pronto, quando você pede; falta voltar sozinho no fim |
| Notícia e patrocinador entrando sozinhos a cada 10 minutos | a fazer |
| Pausar quando o operador mexe e voltar sozinho | a fazer |
| GC (faixa, relógio, programa) | a fazer; mostrar e esconder um GC que já está no OBS funciona |
| Painel no navegador, com usuários e histórico | a fazer |
| Usar pelo claude.ai de qualquer lugar | a fazer; hoje só no Claude do PC do OBS |
| Transmitir para mais de um lugar ao mesmo tempo | a fazer; o OBS sozinho manda para um só e precisa de um plugin |

## Para mexer no código

```powershell
uv run --group dev pytest
```

```powershell
uv run python scripts/empacotar.py
```

O segundo gera `dist/obs-controller.mcpb`. Ao mudar a versão, troque em `manifest.json` e em `pyproject.toml`. As versões
das dependências estão travadas no `uv.lock`; ao atualizar o obs-mcp, um teste falha até a lista de travas ser revista.
