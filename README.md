# Union Veículos — Painel da social media

App que acompanha o estoque do site <https://www.unionrioveiculos.com.br>. Uma
**verificação diária às 18:00 (America/Sao_Paulo)** faz uma coleta do site e aplica tudo
(o botão **Verificar agora** do painel roda a mesma verificação na hora):

- **Carros novos (F1):** cada carro novo vira um *chamado pendente* com foto no painel.
  O botão **Feito** marca o carro como postado.
- **Queda de preço (F2):** os preços são revisados (casando por id do anúncio e, como
  fallback, pelo nome). Quedas geram alertas "preço antigo → preço atual" no painel.
  Todo preço fica no histórico.
- **Carro vendido (F3):** carro que some do site em 2 verificações seguidas (2 dias) é
  marcado como vendido: aviso no painel + notificação, e o chamado pendente dele é
  cancelado. Se voltar ao site, é reativado sozinho.
- **Editor de encarte (F4):** em `/editor`, escolha um carro e gere o post do Instagram
  (1080x1350): capa com a foto principal na moldura + fotos seguintes, legenda pronta e
  download em ZIP.

Stack: Python 3.13 · FastAPI · SQLite · APScheduler · httpx + BeautifulSoup · Jinja2 + HTMX.

## Rodar (Windows, jeito fácil)

Dê dois cliques em **`run.bat`**. Ele cria o `.venv`, instala as dependências, sobe o
servidor e abre <http://127.0.0.1:8000> no navegador. Deixe a janela aberta: os jobs só
rodam enquanto o app estiver no ar.

## Rodar manualmente

```bat
py -3.13 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Testes: `pip install -r requirements-dev.txt` e depois `pytest`

Antes de publicar, rode nos DOIS bancos (a produção é Postgres): `powershell -ExecutionPolicy Bypass -File tests\run_both.ps1`.
Ele usa um PostgreSQL 16 portátil em `%LOCALAPPDATA%\union-pg`, porta 55432 (baixa sozinho na 1ª vez; sem Docker, WSL ou administrador).

## Como funciona

- Banco: `data/union.db` (SQLite, criado sozinho e migrado sozinho em versões novas).
  Tabelas `cars`, `tickets`, `price_history`, `price_alerts`, `sold_alerts`, `runs` (log de
  cada execução).
- **Primeira execução:** com o banco vazio, o estoque atual entra como *já postado*
  (baseline), sem gerar chamados. Daí em diante só carros novos geram chamado.
- Se o site falhar, a execução é registrada como erro e nada é alterado.
- Notificação do Windows (winotify) ao surgir carro novo, queda de preço ou carro vendido.
- Botões de admin no painel: *verificar agora* e *revisar preços agora*.
- `GET /health` mostra os jobs agendados e as estatísticas.

## Painel da Equipe (`/equipe`)

Tela para os funcionários (celular), somente leitura: carros em estoque ordenados por
dias em estoque, com sugestão de redução de preço. Regras em `app/services/aging.py`
(constantes `TIERS`):

- **Relógio** = dias desde a última redução de preço (subida não conta), ou desde a
  entrada se nunca baixou. 30–44 dias → −3%; 45–59 → −5%; 60+ → −8%.
- **Preço sugerido** arredondado para baixo terminando em 900 (R$ 126.003 → R$ 125.900).
- **Entrada:** data de cadastro obtida do site quando disponível; senão o dia em que o app
  viu o carro pela 1ª vez. Carros do registro inicial (1ª coleta) mostram
  "há pelo menos X dias", porque a entrada real é anterior.

## Clientes e aniversários (`/equipe/clientes`)

Visível e editável por **admin e equipe**; todos veem todos os clientes, com o nome de quem
cadastrou. Regras em `app/services/customers.py`, tabela `customers`.

- **Cadastro:** nome, WhatsApp (com DDD), aniversário (dia e mês; ano opcional), e-mail,
  carro comprado, data da compra e observações. Sem CPF. O mesmo WhatsApp não entra duas vezes.
- **Aniversariantes:** a tela mostra os de hoje, os dos próximos 7 dias e os do resto do
  mês (data de America/Sao_Paulo; 29/02 conta em 28/02 nos anos não bissextos). A aba
  **Clientes** ganha um selo com quantos fazem aniversário hoje.
- **O site não envia mensagem sozinho.** O botão "Dar parabéns no WhatsApp" abre o WhatsApp
  de quem está logado com a mensagem pronta (link `wa.me`), e a pessoa aperta enviar. Depois
  marca **"enviado"**, que fica registrado no ano com o nome de quem enviou (dá para desfazer).
  Só dá para marcar no próprio dia do aniversário.
- **Excluir:** só o admin ou o funcionário que cadastrou aquele cliente.
- **Dados pessoais:** nome, telefone e e-mail nunca vão para log nem para a URL. Formulário
  com erro é mostrado de novo com o que foi digitado, sem redirecionar. A busca (`?q=`) é
  a única exceção: o texto procurado aparece na URL.

## Vendas e financeiro (`/equipe/vendas`, `/equipe/carro/{id}`)

Visível e editável por **admin e equipe** (tudo sob `/equipe/*`). Regras em
`app/services/finance.py`:

- **Venda** = carro marcado como vendido pela verificação (sumiu do site por 2 coletas).
  O mês da venda é o de `sold_at` no fuso de São Paulo. Se o carro reaparecer no site, sai
  das vendas sozinho. `/equipe/vendas?mes=YYYY-MM` escolhe o mês (padrão: mês atual).
- **Faturamento** = valor real da venda digitado pela equipe; sem ele, o último preço do
  site (aparece como estimativa).
- **Por carro** (`/equipe/carro/{id}`): a equipe registra o **valor pago** na compra, o
  **valor da venda** e as **despesas** (descrição + valor). Valores em reais: `45000`,
  `45.000` ou `45.000,50`. Campo vazio no valor pago = limpar; vazio na venda = voltar ao
  preço do site.
- **Lucro** = venda − valor pago − despesas, só para carros com valor pago. Carro vendido
  sem valor pago entra no faturamento, mas não no gasto nem no lucro (contado em
  "sem custo"). O mesmo vale para carro vendido sem valor de venda ("sob consulta" no site
  e nada digitado): fica fora do gasto e do lucro até alguém informar a venda.
- Valores até R$ 20.000.000,00. Se um carro vendido reaparecer no site, o valor de venda
  digitado é apagado (valor pago e despesas ficam).
- **Gasto do mês** = valor pago + despesas dos carros vendidos naquele mês.
  **Investido em estoque** = valor pago + despesas dos carros ainda à venda.
- **Não foi venda:** "vendido" significa só que o carro sumiu do site. Se a loja tirou o
  anúncio por outro motivo, a equipe marca **"Não foi venda"** na página do carro
  (`POST /equipe/carro/{id}/nao-venda`, dá para desfazer). O carro sai do faturamento, do
  lucro, das marcas, do histórico e dos "vendidos em 30 dias", e aparece em "Retirados do
  site" no fim da tela de vendas. Valor pago e despesas ficam guardados. Se o carro voltar
  ao site, a marca é apagada sozinha.
- **Marcas**: ranking das marcas mais vendidas no mês (quantidade; desempate por
  faturamento). A marca vem do nome do anúncio (`cars.brand`).
- Banco: colunas `cars.brand`, `cars.cost_cents`, `cars.sale_price_cents`, `cars.not_sale` e tabela
  `car_expenses`, criadas pela migração automática (SQLite e Postgres).

## Modo demo

Para mostrar o painel com exemplos (chamados, queda de preço, vendido):

```bat
.venv\Scripts\python -m app.demo seed    :: cria/recria dados demo
.venv\Scripts\python -m app.demo clear   :: remove só os dados demo
```

Os dados demo usam `external_id` com prefixo `demo-` e não interferem na detecção real.

## Fontes do encarte

Padrão (PC e nuvem): **Saira**, fonte livre (licença OFL, em
`app/assets/fonts/saira/OFL.txt`), empacotada no repositório para a arte sair igual em
qualquer lugar. Se os arquivos da **TT Lakes Neue** (`.ttf`/`.otf`, nome contendo "Lakes")
forem colocados em `app/assets/fonts/`, eles passam a ter prioridade — só use uma versão
licenciada para uso comercial. Toda a configuração (peso/largura por texto) fica em
`app/encarte/fonts.py` (`FONTS`).

## Deploy na Vercel (Hobby) + Neon Postgres

Na nuvem o app roda como uma Vercel Function (detecção automática do FastAPI em
`app/main.py`, variável `app`). Diferenças em relação ao app local:

- **Banco:** Postgres (Neon) via `DATABASE_URL`. Sem ela, o app usa SQLite (local).
  As tabelas são criadas/migradas sozinhas no primeiro acesso.
- **Agendamento:** o APScheduler fica desligado (`VERCEL=1`). Os jobs são rotas HTTP
  protegidas por `Authorization: Bearer <CRON_SECRET>`:
  - `GET /cron/daily` — verificação diária completa, pelo Vercel Cron `0 21 * * *`
    (21:00 UTC = 18:00 BRT, no `vercel.json`). **No plano Hobby a Vercel pode disparar em
    qualquer minuto dessa hora** (18:00–18:59). Para rodar na hora: botão *Verificar
    agora* no painel, ou GitHub → *Actions → Poll estoque → Run workflow* (só manual).
  - `GET /api/cron/stories-do-dia` — stories do dia no Instagram, pelo Vercel Cron
    `0 10 * * *` (10:00 UTC = 7:00 BRT, no `vercel.json`). Mudar o horário é editar
    esse arquivo. Começa desligado (`ativo` falso). Aceita o `CRON_SECRET` ou o
    Bearer do bot. Ver [docs/api-bot.md](docs/api-bot.md).
  - `GET /cron/poll` e `GET /cron/price-check` continuam por compatibilidade (só novos/
    vendidos ou só preços); não são agendados.
  - Respostas JSON: `200 {ok: true, job, result}`; falha no site → `502 {ok: false, error}`;
    Bearer errado → `401`; `CRON_SECRET` ausente → `503`.
- **Login** (tela única: usuário + senha):
  - **admin** (usuário em branco ou `admin` + `APP_PASSWORD`, social media): acesso total.
  - **funcionários** (um login por pessoa, tabela `users`): só o **Painel da Equipe** (`/equipe` e
    `/equipe/*`: dias em estoque, sugestões de redução de preço, vendas e financeiro dos carros).
    O cargo (comprador, vendedor, documentador, chefe) é só um rótulo: todos têm o mesmo acesso.
  - **Senhas dos funcionários:** em **Usuários** (`/admin/usuarios`, só admin) o botão
    "Gerar senha provisória" mostra a senha **uma única vez** na tela. O admin repassa, e a
    pessoa é obrigada a criar a própria senha no primeiro acesso (`/equipe/senha`, mínimo 8
    caracteres). Esqueceu a senha: gere outra provisória (a anterior para de funcionar e a
    sessão aberta cai). Desativar um funcionário derruba a sessão dele na hora. O banco guarda
    só o hash (scrypt com salt por usuário), nunca a senha.
  - **Funcionários iniciais:** arthur, marcelo, beto, thiago, haroldo e ruan são criados sem
    senha na primeira partida (não entram até o admin gerar a provisória). O app nunca recria,
    reativa nem altera quem já está na tabela. Novos funcionários: formulário em **Usuários**.
  - **Senha única antiga** (`STAFF_PASSWORD`, usuário em branco ou `equipe`): continua valendo
    só enquanto existir funcionário ativo sem senha. Quando todos os ativos tiverem senha, ela
    para de funcionar sozinha e as sessões dela caem. Sem `STAFF_PASSWORD` nunca vale.
  - Na Vercel sem `APP_PASSWORD` o app responde 503. Local sem senhas → tudo aberto (admin).
- **Arquivos:** só `/tmp` é gravável (cache de fotos). O detalhe do anúncio fica em cache
  na tabela `detail_cache` (10 min), então as 11 prévias do editor fazem um único acesso
  ao site mesmo em instâncias diferentes.
- **ZIP do encarte:** montado no navegador (limite de 4,5 MB por resposta da Vercel).
- **Avisos:** WhatsApp via CallMeBot (sem notificação do Windows).

### Variáveis de ambiente (Settings → Environment Variables, ambiente Production)

| Variável | Obrigatória | Valor |
|---|---|---|
| `DATABASE_URL` | sim | Injetada pela integração Neon (aceita também `POSTGRES_URL`). Use a URL *pooled*. |
| `APP_PASSWORD` | sim | Senha do painel (perfil admin). |
| `STAFF_PASSWORD` | opcional | Senha única antiga da equipe, só na transição para o login individual (para de valer quando todos os funcionários ativos tiverem senha). Deve ser diferente da `APP_PASSWORD`. |
| `SESSION_SECRET` | sim | Texto aleatório longo (assina o cookie de login). |
| `CRON_SECRET` | sim | Texto aleatório com 16+ caracteres (a Vercel Cron envia no header). |
| `BOT_API_TOKEN` | para a API do bot | Texto aleatório com 16+ caracteres, diferente de `APP_PASSWORD`, `STAFF_PASSWORD` e `CRON_SECRET`. Header `Authorization: Bearer`. Não commitar. Ver [docs/api-bot.md](docs/api-bot.md). |
| `APP_URL` | recomendada | URL de produção, ex. `https://union-painel.vercel.app` (links no WhatsApp). |
| `WHATSAPP_PHONE` | opcional | Ex. `5521999999999`. |
| `CALLMEBOT_APIKEY` | opcional | Chave do CallMeBot. Sem ela (ou sem o telefone), não há aviso. |

### Passo a passo

1. Suba o repositório para o GitHub e importe o projeto na Vercel (Framework: FastAPI,
   detectado sozinho). Não precisa de Build Command.
2. **Storage → Neon → Create/Connect** e conecte ao projeto (isso cria `DATABASE_URL`).
3. Cadastre `APP_PASSWORD`, `SESSION_SECRET`, `CRON_SECRET`, `APP_URL`, `STAFF_PASSWORD` (e, se quiser,
   `WHATSAPP_PHONE` + `CALLMEBOT_APIKEY`). Faça **Redeploy** depois de mudar variáveis.
4. **Deployment Protection:** se a proteção (Vercel Authentication) estiver ligada no
   domínio de produção, o Vercel Cron e o workflow manual levam 401 em `/cron/daily`. Deixe a produção
   pública (o app já tem login próprio) ou use *Protection Bypass for Automation*.
5. No GitHub: **Settings → Secrets and variables → Actions** → secrets `APP_URL` e
   `CRON_SECRET` (mesmos valores da Vercel), só para o disparo manual em *Actions →
   Poll estoque → Run workflow*.
6. Primeira verificação no banco novo: o estoque atual entra como já postado
   (baseline), sem chamados.

Limites do Hobby considerados: função até 60 s (`maxDuration` no `vercel.json`),
resposta até 4,5 MB (cada slide PNG tem ~1,6 MB), 1 cron por dia.

## API do bot

O bot de postagem não usa mais o login da equipe. A API (`/api/fila`, marcar postado,
baixar encarte/story/legenda) autentica com `BOT_API_TOKEN`. O status **Postado** continua
sendo `cars.posted` (o botão **Feito** e o botão novo do Editor/Estoque gravam a mesma
coisa; baixar arquivo não marca). Rotas, exemplos com curl e o que configurar na Vercel:
[docs/api-bot.md](docs/api-bot.md).

## Variáveis de ambiente (app local)

| Variável | Efeito |
|---|---|
| `UNION_DB_PATH` | caminho do SQLite (padrão `data/union.db`) |
| `UNION_DISABLE_SCHEDULER=1` | não inicia os jobs (testes) |
| `UNION_MOCK_SCRAPER=1` | usa dados falsos em vez do site |
| `UNION_DISABLE_NOTIFY=1` | desliga notificações do Windows |
| `UNION_DATA_DIR` | pasta de caches (padrão `data/`; na Vercel `/tmp/union`) |
| `DATABASE_URL` | usa Postgres em vez do SQLite (ver Deploy) |

## Estrutura

```
app/
  main.py        rotas FastAPI + templates
  db.py          conexão e schema SQLite
  models.py      Car, Ticket, PriceAlert
  scheduler.py   APScheduler local (verificação diária 18:00)
  scraper/       coleta do site
  services/      sync (carros novos), prices (queda), matching, queries, jobs, notify
  templates/ static/   painel (Jinja2 + HTMX)
tests/
```
