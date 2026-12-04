# API do bot de social media

O bot posta de manhã (7h–8h) sem abrir o painel no navegador. A sessão da equipe e a
senha compartilhada não autorizam estas rotas. O token também não abre o painel.

Produção: `https://union-automal-es.vercel.app`

## Como o status Postado funciona

O Estoque (filtros Pendentes/Postados), a Equipe e o Painel leem **uma** flag: `cars.posted`.

Ela fica 1 só nestes casos:

1. **Registro inicial.** Na primeira coleta, com o banco vazio, o estoque entra como já
   postado (`posted = 1`, sem chamado), desde que o anúncio tenha foto.
2. **Botão Feito** do Painel (`POST /tickets/{id}/done`). Conclui o chamado
   (`tickets.status = done`, `done_at`) e liga `cars.posted`. É o que tira o carro de
   **Para postar**.

Baixar o ZIP, o Stories ou a legenda **não** muda `posted`. Carro ativo sem foto e sem
nenhum chamado também não permanece postado (a migração zera a flag).

A API não cria um status paralelo. `POST /api/carros/{id}/postado` grava uma linha em
`car_posts` (feed ou story, com data) **e** faz o mesmo que o Feito: `cars.posted = 1` e
chamado pendente vira `done`. O botão **Marcar postado** do Estoque e os botões
**Feed postado** / **Stories postado** do Editor chamam a mesma função (com a sessão do
painel, origem `painel`).

`POST /api/instagram/publicar/{id}/feed` e `.../story`, quando a Graph API confirma a
publicação, fazem o mesmo e ainda guardam `ig_media_id`, `permalink` (lido com
`GET /{media-id}?fields=permalink` logo depois; se essa leitura falhar fica `null`) e, no
feed, a legenda publicada (`car_posts.caption`, base da legenda VENDIDO). Não chame
`/postado` de novo depois de um 200: já ficou marcado. Se a publicação falhar, nada é marcado.

O mesmo tipo no mesmo dia (fuso America/Sao_Paulo) não duplica o histórico: a resposta
vem com `"repetido": true`. Feed e Stories no mesmo dia são dois registros.

Alertas de **preço caiu** e **vendido** continuam sendo `price_alerts.dismissed` e
`sold_alerts.dismissed` — os mesmos botões de dispensar do Painel. A API só os marca
como tratados.

A tabela `car_posts` é criada sozinha na subida do app (SQLite e Postgres). Não há SQL
manual. As colunas novas (`caption`, `campanha`, `sold_caption_at`) entram pela mesma
migração idempotente das outras.

Marcar o carro como vendido (2 coletas sem ele, ou o anúncio dar 404/"já foi vendido")
**não apaga** o histórico: o post do feed continua em `car_posts` e em `vendidos[].carro.posts.feed`.
Quando `posts.feed` vem `null` num vendido, é porque aquele carro foi postado antes deste
histórico existir (registro inicial, Feito antigo ou post feito direto no app). Para esses,
veja `POST /api/instagram/backfill-posts`.

`campanha`: `null` é o post do próprio carro. `baixou` é o carrossel BAIXOU O PREÇO (uma
linha por carro, o mesmo `ig_media_id`). Linhas de campanha **não** contam como o post do
carro: não mudam `postado`, `ultimo_feed`, `ultimo_post` nem a trava "feed já postado".

## Variável na Vercel

Settings → Environment Variables → Production, depois **Redeploy**.

| Variável | Valor |
|---|---|
| `BOT_API_TOKEN` | Texto aleatório com 16+ caracteres. **Não** pode ser igual a `APP_PASSWORD`, `STAFF_PASSWORD` nem `CRON_SECRET`. Também assina a URL da imagem que o Instagram baixa (HMAC, 15 min). |
| `IG_ACCESS_TOKEN` | Token de usuário do sistema (não expira) com `instagram_basic`, `instagram_content_publish`, `instagram_manage_comments` e `instagram_manage_messages`. Já está na Vercel. **Não** colocar no git, em log nem na resposta. |
| `IG_USER_ID` | `17841406120669026` (a conta @union_veiculos). |
| `IG_GRAPH_VERSION` | Opcional. Padrão `v21.0`. A base é `https://graph.facebook.com/{versão}`. |

Gerar localmente (não cole o resultado no git):

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Sem `BOT_API_TOKEN`, a API responde `503`. Token errado: `401` com `{"detail":"não autorizado"}`.
O token só vai no header. Na query string ele é ignorado.

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/fila
```

## Rotas

Preços em **centavos** (R$ 89.900,00 = `8990000`). Datas em America/Sao_Paulo.

### `GET /api/fila`

Carros à venda, o mais novo primeiro (data de entrada = a mesma do Painel da Equipe:
o menor entre o dia em que o app viu o carro e a data de cadastro no site, quando existe).

- `proximo_id`: o mais novo que ainda **não** está postado **e tem foto**. Carro sem foto fica de fora. `null` se não houver.
- `estoque[]`, e o objeto `carro` dentro de `preco_caiu[]` e `vendidos[]`, trazem os mesmos campos do carro:
  - `entrada` (**data de entrada no estoque**, `AAAA-MM-DD`): o dia mais antigo entre `listed_at` (cadastro no site, quando a data da foto principal existe) e `first_seen` (o dia em que o app viu o carro pela primeira vez). É a mesma conta do Painel da Equipe. `entrada_estimada: true` = carro do registro inicial, a entrada real pode ser anterior.
  - `dias_estoque`: dias desde `entrada` (no vendido, até a data da venda).
  - `ultimo_feed` e `ultimo_story`: data/hora ISO do último post daquele tipo, ou `null` se esse tipo nunca foi registrado. O consumidor que escolhe Stories usa `ultimo_story`. O registro inicial deixa `postado: true` com as duas datas `null` (não houve story).
  - `ultimo_post`: o mais recente entre os dois, `{tipo, data, origem}` ou `null`. Continua valendo.
  - `posts.feed` / `posts.story`: as mesmas datas de `ultimo_feed` / `ultimo_story`.
  - `tem_fotos`: `true` se o anúncio tem foto principal (`cars.photo_url`). Sem ela não dá para montar story/encarte. Não consulta o site na hora.
  - também `id`, `anuncio_id`, `nome`, `marca`, `modelo`, `ano`, `ano_fab`, `postado`, preços, `vendido`, `preco_caiu`, `alerta_preco_id`, `url`, `arquivos`.
- `preco_caiu[]`: alertas de queda ainda abertos (`alerta_id`, preços antigo/novo, `carro`, `postado_novo_preco`, `artes_atualizadas`). Cada um é uma data ISO ou `null`. O alerta sai da lista quando os dois estão preenchidos.
- `vendidos[]`: avisos de vendido ainda não dispensados. Carro marcado como "não foi venda" não entra.

Para misturar Stories novos com carros antigos: ordene `estoque` por `entrada` (a lista já vem do mais novo para o mais antigo), pegue os recentes com `tem_fotos` e `ultimo_story` null, e sorteie alguns com `dias_estoque` alto. A API não sorteia: a resposta é estável.

Exemplo (campos novos em um carro):

```json
{
  "id": 12,
  "entrada": "2026-11-20",
  "entrada_estimada": false,
  "dias_estoque": 8,
  "postado": true,
  "ultimo_feed": "2026-11-21T08:00:00-03:00",
  "ultimo_story": null,
  "ultimo_post": {"tipo": "feed", "data": "2026-11-21T08:00:00-03:00", "origem": "api"},
  "posts": {"feed": "2026-11-21T08:00:00-03:00", "story": null},
  "tem_fotos": true
}
```

Ordem sugerida de manhã: postar `proximo_id`, depois cada item de `preco_caiu`, depois cada `vendidos`.

Carro vendido em geral **já saiu do site**: gerar encarte/story pode responder 502. Use o
nome e o preço da fila para o texto; não dependa do ZIP.

### `POST /api/carros/{id}/postado`

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"tipo":"feed"}' \
  https://union-automal-es.vercel.app/api/carros/12/postado
```

| Campo | |
|---|---|
| `tipo` | `feed` ou `story` |
| `data` | opcional. `AAAA-MM-DD` (vale 08:00 em São Paulo) ou ISO 8601. Sem data = agora. |

Resposta `200`:

```json
{"ok": true, "id": 4, "carro_id": 12, "postado": true, "tipo": "feed",
 "data": "2026-11-28T08:00:00-03:00", "origem": "api", "repetido": false,
 "chamado_concluido": true}
```

`404` carro inexistente. `400` tipo ou data inválidos.

### Publicar no Instagram

Publica de verdade no @union_veiculos pela Graph API e, no sucesso, marca o postado
(feed ou story) com `ig_media_id`, `permalink` e a data. O botão verde do painel acompanha.

A imagem é a arte do editor, convertida para JPEG (a API só aceita JPEG em URL pública).
Feed: 1080×1350 (entre 4:5 e 1,91:1). Story: 1080×1920 (9:16). Até 4,5 MB, que é o teto
da Vercel e cabe no limite de 8 MB do Instagram. A URL leva um HMAC (chave = `BOT_API_TOKEN`)
e expira em 15 minutos. Quem baixa é o servidor da Meta, sem o Bearer. Não compartilhe essa
URL: ela não tem o token, mas quem a tem nesse intervalo vê a arte.

Limites da API, para não contar com o que ela não faz:

- Story sai sem figurinha, música e link.
- Carrossel: no máximo 10 imagens. Uma foto só vira post único, não carrossel.
- 50 publicações em 24 horas (feed, carrossel e story contam). A rota consulta
  `content_publishing_limit` antes e responde `429` se a cota acabou.
- Sem `?simular=true` a rota **publica**. Use `simular=true` no preview para ver as URLs
  e a legenda sem criar container e sem marcar postado. A simulação ignora o "já postado"
  (o registro inicial deixa o estoque inteiro marcado; não precisa de `forcar`). Pode ler a
  cota (é um GET). Não chama `media` nem `media_publish` e não grava `car_posts`.

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/instagram/status

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/instagram/publicar/12/feed?simular=true"

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"legenda":"texto opcional","fotos":[0,3,4]}' \
  https://union-automal-es.vercel.app/api/instagram/publicar/12/feed

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/instagram/publicar/12/story
```

`GET /api/instagram/status` não devolve o token. `configurado` diz se `IG_ACCESS_TOKEN` e
`IG_USER_ID` estão preenchidos. `username` é a conta conectada. `cota` é
`{usados, limite, janela_segundos}`. Se a leitura falhar, `erro` traz a mensagem da Graph
API (também sem o token) e `username` fica `null`.

Body opcional do feed: `legenda` (até 2200 caracteres; sem ela vale a legenda do editor),
`fotos` (índices 0-based, a mesma ordem do encarte; sem ela, as primeiras fotos do site,
no máximo 10 — a resposta vem com `"cortado": true` quando o anúncio tinha mais),
`preco` (reais inteiros, só na arte e na legenda gerada) e `adj_cover` (`z,cx,cy`, o
enquadramento da capa). O story aceita `fotos` com exatamente 2 índices (sem eles, a
principal e o interior automáticos), `preco`, `adj_top` e `adj_int`.

`200`:

```json
{"ok": true, "simulado": false, "carro_id": 12, "tipo": "feed", "formato": "carrossel",
 "itens": 3, "fotos": [0, 3, 4], "cortado": false,
 "ig_media_id": "17890000000000001", "permalink": "https://www.instagram.com/p/AbC/",
 "postado": true, "data": "2026-11-28T21:10:00-03:00", "origem": "api", "id": 9}
```

`formato` é `imagem` (1 foto), `carrossel` (2 a 10) ou `story`. Com `?simular=true` a
resposta traz `simulado: true`, `postado: false`, `imagens` (as URLs assinadas) e `legenda`,
e não traz `ig_media_id`.

`?forcar=true` publica de novo mesmo que aquele tipo já esteja marcado. Sem isso, a rota
responde `409` (`feed já postado` ou `story já postado`) e não chama a Graph API. O feed
do registro inicial (postado sem histórico) também conta como já postado. O story não:
o registro inicial não publicou story. `?simular=true` não entra nessa trava: devolve o
plano mesmo com o carro já postado, sem publicar e sem marcar.

`422` anúncio sem foto (também em `story.png`, `fotos.json` e `legenda.txt`; não é 502). `400` índice, legenda ou ajuste inválido. `503` falta
`IG_ACCESS_TOKEN`, `IG_USER_ID` ou o `BOT_API_TOKEN` (este último também é a chave do HMAC).
`429` cota esgotada. `502` a Graph API recusou. `504` a mídia não ficou pronta a tempo
(nada foi publicado; pode tentar de novo). `404` carro inexistente.

O painel tem os mesmos POST em `/instagram/publicar/{id}/feed` e `.../story` (sessão de
admin, não o Bearer). Os botões **Publicar no Feed** e **Publicar Story** pedem confirmação
antes de chamar.

### Legenda VENDIDO: `POST /api/instagram/marcar-vendido/{id}`

A Graph API não edita a legenda de um post publicado. Esta rota **não escreve no Instagram**:
devolve a legenda pronta para colar à mão no post (Editar, no app).

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/instagram/marcar-vendido/12
```

`200`:

```json
{"ok": true, "id": 12, "nome": "CHEVROLET TRACKER ... 2025/2026", "vendido_em": "2026-12-03T18:00:00-03:00",
 "permalink": "https://www.instagram.com/p/AbC/", "media_id": "17890000000000001", "post_id": 9,
 "campanha": null, "legenda": "🔴 VENDIDO\n\n🚘 CHEVROLET TRACKER ...", "legenda_origem": "post",
 "legenda_vendido_em": "2026-12-04T10:00:00-03:00"}
```

- `legenda`: a legenda original com `🔴 VENDIDO` na primeira linha e uma linha em branco.
  Sem legenda gravada (post antigo), é gerada de novo pelo mesmo modelo do Editor, com o
  detalhe já guardado do anúncio ou, sem ele, o nome e o último preço (`legenda_origem: "gerada"`).
- `permalink` e `media_id`: o post do feed do próprio carro (o mais recente); sem ele, o do
  carrossel BAIXOU em que ele entrou; `null` se nenhum foi registrado.
- Cada chamada grava `legenda_vendido_em` (quando a legenda foi gerada/copiada).

`404` carro inexistente. `409` carro não está vendido (ou foi marcado "não foi venda").

No painel: **Painel → Editar legenda à mão** (`/instagram/legendas-vendido`, também no card
de cada vendido): lista os vendidos que têm post do feed, cada um com a legenda numa caixa,
o botão **Copiar** (copia e registra a data) e **Abrir post**.

### `POST /api/instagram/backfill-posts` (recuperar posts antigos, só leitura)

Lê a mídia recente da conta (`GET /{ig-user}/media?fields=id,caption,permalink,timestamp`,
paginado, até `limite` itens, padrão 200, máx. 500) e casa com carros que ainda não têm post
do feed registrado. **Padrão: `simular=true`**, que só devolve as propostas. Nunca escreve no Instagram.

Só casa quando é seguro: a legenda tem o título inteiro do anúncio (nome sem o ano, 3+ palavras)
**e** o ano do anúncio na linha `Ano:` ou um preço que o carro já teve; e o par é único (a mídia
casa um carro só e o carro uma mídia só). O resto volta em `ambiguos`, sem gravar.

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/instagram/backfill-posts?simular=true"

# gravar as propostas
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/instagram/backfill-posts?simular=false"
```

Resposta: `analisados`, `ja_registrados`, `propostas[]` (`media_id`, `permalink`, `data`,
`carro_id`, `nome`), `ambiguos[]`, `gravados`. Com `simular=false` cada proposta vira uma
linha `car_posts` (feed, origem `backfill`, data do post, `ig_media_id`, `permalink`,
legenda) e o carro fica Postado como no publicar.

### Carrossel BAIXOU O PREÇO

Um post no feed com os carros que baixaram de preço. Entram os alertas de `preco_caiu[]`
ainda sem `postado_novo_preco`, de carros à venda (vendido sai) com foto e preço atual
abaixo do antigo. Vários alertas abertos do mesmo carro viram um slide: **de** = o maior preço
antigo, **por** = o preço atual. Ordem: maior queda em reais, depois maior queda em %. No
máximo 10. Um carro só vira post de imagem única.

Arte 1080×1350 no estilo do encarte: a capa do carro (marca, modelo, versão, KM, ano), faixa
**BAIXOU O PREÇO**, o preço antigo riscado e o novo em destaque.

```bash
# lista (o mesmo que o painel mostra) e a prévia de cada slide
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/instagram/preco-baixou
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" -o slide.jpg \
  https://union-automal-es.vercel.app/api/instagram/preco-baixou/23.jpg

# simular: monta URLs (domínio público de produção) e legenda, não chama a Graph API
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/instagram/publicar-preco-baixou?simular=true"

# publicar só estes carros, nesta ordem
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" -H "Content-Type: application/json" \
  -d '{"fotos": [23, 1, 38]}' \
  https://union-automal-es.vercel.app/api/instagram/publicar-preco-baixou
```

`fotos` aqui são **ids de carro** (não índices de foto), na ordem dos slides: `?fotos=23,1,38`
na query ou `"fotos": [23, 1, 38]` no body (o body vence). Body também aceita `legenda`
(até 2200). Sem `fotos`, as 10 maiores quedas.

`GET /api/instagram/preco-baixou` devolve `total_candidatos`, `itens`, `formato`, `legenda` e
`slides[]` (`ordem`, `carro_id`, `nome`, `titulo`, `preco_anterior_centavos`,
`preco_novo_centavos`, `queda_centavos`, `queda_pct`, `alerta_ids`, `preview_url`).

Legenda gerada: `🔻 BAIXOU O PREÇO!`, uma linha por carro `🚘 Jaguar F-PACE 2023 — de R$ 319.900,00
por R$ 279.900,00`, o contato da loja e `#UnionVeiculos #BaixouOPreço #Seminovos #CarrosRJ #RioDeJaneiro`.

A publicação real usa o mesmo caminho do feed normal (filhos criados e consultados em
paralelo, cota, `media_publish`, permalink) e a mesma trava de pedido em andamento: um
segundo pedido enquanto o primeiro publica recebe `409` com `em_andamento: true`. No 200:
cada carro ganha uma linha `car_posts` (`campanha: "baixou"`, mesmo `ig_media_id`,
`permalink` e legenda) e os alertas usados ganham `postado_novo_preco` (o mesmo
`price_alerts.posted_at` do botão "Postar novo preço"). `simular=true` não grava nada.

`400` `fotos` inválido, repetido, mais de 10, ou carro fora da lista. `404` nenhuma queda
esperando post. `409` em andamento, carro vendido no meio do caminho, ou queda já postada.
Demais códigos iguais ao publicar do feed.

A imagem que a Meta baixa é `/api/instagram/midia/baixou/{id}.jpg?exp=&old=&new=&sig=`
(HMAC com os dois preços, 15 min, sem Bearer).

No painel: **Painel → Carrossel BAIXOU O PREÇO** (abaixo de "Preço caiu"): **Ver prévia**
mostra as miniaturas e a legenda; **Publicar no Feed** pede confirmação.

### Queda de preço: dois status

Cada alerta tem duas datas, independentes:

| Campo | Significado |
|---|---|
| `postado_novo_preco` | Já houve post no Instagram da Union sobre o preço novo. |
| `artes_atualizadas` | O preço novo já entrou nas artes e nos posts. |

Enquanto uma das duas for `null`, o alerta continua no Painel e em `preco_caiu`, com o texto do que falta. O botão correspondente fica em alerta (laranja) até marcar e verde depois. `data` é opcional (`AAAA-MM-DD` ou ISO); sem ela, vale agora.

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"data":"2026-11-28"}' \
  https://union-automal-es.vercel.app/api/alertas-preco/4/postado

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/alertas-preco/4/artes-atualizadas
```

`200`:

```json
{"ok": true, "alerta_id": 4, "postado_novo_preco": "2026-11-28T08:00:00-03:00",
 "artes_atualizadas": null, "concluido": false, "tratado": false}
```

**`POST /api/alertas-preco/{id}/tratado`** marca os dois de uma vez (o botão "Concluir os dois" do Painel faz o mesmo). `tratado` / `concluido` ficam `true` só quando as duas datas existem; aí o alerta sai da lista (`dismissed`). Chamar de novo não apaga a data que já estava. Alertas antigos já dispensados continuam fora da lista, sem essas datas: não dá para saber, depois, qual dos dois foi feito.

Vendidos seguem só com dispensar:

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/vendidos/2/tratado
```

### `GET /api/stories-do-dia`

Stories do dia: os mais novos à venda com foto, mais alguns que já estão há tempo no estoque, já foram postados e estão há mais tempo sem story. Sem foto não entra. O sorteio dos antigos é estável no dia (a semente é a data).

| Parâmetro | Padrão | |
|---|---|---|
| `recentes` | 3 | quantos mais novos (0–20) |
| `antigos` | 2 | quantos do estoque antigo (0–20) |
| `dias_minimo` | 21 | só entra no grupo antigo com pelo menos estes dias de estoque |

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/stories-do-dia?recentes=3&antigos=2"
```

Cada item traz `papel` (`recente` ou `antigo`), `ultimo_story`, `dias_estoque` e `story_url` (`/api/carros/{id}/story.png`, principal + interior automáticos).

### Stories automáticos

`GET /api/cron/stories-do-dia` publica essa mesma fila no @union_veiculos. A Vercel chama todo dia às **10:00 UTC** (7h em Brasília), no `vercel.json`. Mudar o horário é editar esse arquivo e fazer deploy. O header aceita `Authorization: Bearer $CRON_SECRET` ou o Bearer do bot. `?simular=true` monta os stories sem publicar e sem marcar `ultimo_story`.

A configuração fica no banco, desligada por padrão. Com `ativo` falso o cron só grava `desligado` no log e não publica. `recentes` e `antigos` seguem os mesmos limites do stories-do-dia (0 a 20; padrão 3 e 2).

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/stories-auto/config

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"ativo": true, "recentes": 3, "antigos": 2}' \
  https://union-automal-es.vercel.app/api/stories-auto/config

curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  "https://union-automal-es.vercel.app/api/stories-auto/log?limite=10"
```

O cron consulta a cota de 50 posts em 24 h antes de publicar e para se não houver vaga. Carro sem foto (422) é pulado. Cada story publicado grava `ultimo_story` pela mesma função da publicação manual. O log de cada execução traz início, fim, se foi simulado, os carros (`id` e `media_id`) e os erros.

### Pacote de stories da semana: `GET /api/pacote-stories`

Substitui a pasta manual do Drive. Sempre gerado na hora a partir do estoque **atual**:
vendido sai sozinho, preço é o atual do banco. Três seções:

| `secao` | Pasta no ZIP | Quem entra |
|---|---|---|
| `novos` | `1 - Novos da semana` | entrada nos últimos 7 dias (carro do registro inicial sem data do site não conta) |
| `baixou` | `2 - Baixou o preço` | queda nos últimos 7 dias ou alerta de preço caiu aberto, com o preço atual abaixo do antigo. Tem prioridade sobre "novos" |
| `demais` | `3 - Demais carros` | o resto |

O story do pacote é o story de sempre (mesmas fotos: escolha do Editor ou a heurística),
no preço atual. Quem baixou leva o selo **BAIXOU O PREÇO** com o preço antigo riscado e o
novo em destaque. Carro sem foto fica em `sem_foto`.

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" https://union-automal-es.vercel.app/api/pacote-stories
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" -o 12.jpg https://union-automal-es.vercel.app/api/pacote-stories/12.jpg
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" https://union-automal-es.vercel.app/api/pacote-stories/whatsapp.txt
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" -o parte1.zip "https://union-automal-es.vercel.app/api/pacote-stories.zip?parte=1"
```

Resposta (campos antigos continuam: `stories[]` na mesma ordem de antes, com `arquivo`,
`preco_baixou`, `story_url`; `mensagem`; `sem_foto`):

```json
{
  "data": "2026-12-04",
  "total": 28,
  "whatsapp": "🚗 *Estoque Union Veículos* — 04/12/2026\n\n🆕 *Novos da semana*\n• ...",
  "secoes": [
    {"chave": "novos", "titulo": "Novos da semana", "pasta": "1 - Novos da semana", "total": 3, "stories": [...]},
    {"chave": "baixou", "titulo": "Baixou o preço", "pasta": "2 - Baixou o preço", "total": 10, "stories": [...]},
    {"chave": "demais", "titulo": "Demais carros", "pasta": "3 - Demais carros", "total": 15, "stories": [...]}
  ],
  "stories": [
    {"ordem": 1, "id": 23, "secao": "baixou", "pasta": "2 - Baixou o preço",
     "arquivo": "01-PRECO-BAIXOU-jaguar-f-pace-3-0-...-2023-23.png",
     "arquivo_pacote": "01-PRECO-BAIXOU-jaguar-f-pace-3-0-...-2023-23.jpg",
     "preco_baixou": true, "preco_anterior_centavos": 31990000, "preco_atual_centavos": 27990000,
     "story_url": "/api/carros/23/story.png", "story_jpg_url": "/api/pacote-stories/23.jpg"}
  ],
  "zip": {"stories_por_parte": 5, "partes": [{"parte": 1, "url": "/api/pacote-stories.zip?parte=1", "ids": [41, 40, 39, 23, 1]}]},
  "sem_foto": []
}
```

- `GET /api/pacote-stories/{id}.jpg`: o story do pacote (JPEG 1080×1920, até ~0,85 MB). `404` se o carro não está no pacote.
- `GET /api/pacote-stories/whatsapp.txt`: o texto para o WhatsApp — os carros nas três seções com o preço atual (queda como `de ~R$ X~ por *R$ Y*`) e o contato da loja.
- `GET /api/pacote-stories.zip?parte=N`: ZIP com as pastas acima (`whatsapp.txt` vai na parte 1). As partes e os ids de cada uma estão em `zip.partes`.

**Tamanho na Vercel.** A resposta de uma função é cortada em 4,5 MB, e o pacote inteiro
(~40 stories) passa disso mesmo em JPEG. Por isso cada story do pacote sai em JPEG de até
~0,85 MB e o ZIP é servido em partes de 5 stories (5 × 0,85 MB < 4,5 MB; renderizar 5 cabe com
folga nos 300 s). Sem `parte`, a rota tenta o ZIP inteiro: funciona localmente, e na Vercel
responde `413` em JSON se passar do limite. O painel (**Stories** no menu, `/pacote-stories`)
mostra as três seções com miniaturas, baixa cada story, copia o texto do WhatsApp e monta o
ZIP inteiro **no navegador**, baixando um story por vez — nenhuma resposta passa do limite.

### Arquivos

Reusam a geração do Editor (mesmos query params opcionais: `photos`, `price`, `adj_cover`,
`adj_top`, `adj_int`). Sem `photos`, o encarte usa todas as fotos na ordem do site.
O story, sem `photos`, usa a **foto principal** (a primeira, a frente) e o **painel**.
A escolha olha a imagem: o painel é o primeiro quadro, a partir do 4º, em que o topo
está bem mais claro que a parte de baixo (para-brisa contra o assoalho). A porta
aberta e o close do volante ficam de fora. Se a foto não abrir, cai na conta pelo
tamanho da galeria:

| Fotos no anúncio | Interior (0-based), só no fallback |
|---|---|
| 1 | 0, a mesma nas duas posições |
| 2 a 7 | a do meio |
| 8 a 10 | 6 |
| 11 ou 12 | 7 |
| 13 ou mais | 8 |

`?photos=0,3` (0-based) força principal e interior e ignora a escolha salva.

A escolha feita no Editor fica no servidor, por carro (`story_top` e `story_int`).
`story.png`, `fotos.json`, o pacote de stories e os stories do dia usam essa dupla
quando os dois índices ainda existem na galeria. `fotos.json` marca o caso com
`story_motivo: "escolha manual"` e devolve os índices em `default_top` e
`default_int`. Sem escolha, ou com índice que não cabe mais, volta a heurística
do painel. O navegador guarda a mesma dupla só como cache.

```bash
# gravar a capa (0) e o painel (7)
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"topo": 0, "interior": 7}' \
  https://union-automal-es.vercel.app/api/carros/12/story-escolha

# o mesmo com a lista de índices
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"fotos": [0, 7]}' \
  https://union-automal-es.vercel.app/api/carros/12/story-escolha

# voltar à heurística
curl -sS -X DELETE -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/carros/12/story-escolha
```

`400` se o índice é negativo, passa de 59, as duas fotos são iguais (exceto
`0,0` num anúncio de uma foto só), ou o índice não existe na galeria daquele
anúncio (`o índice não existe neste anúncio (N fotos)`). Nesse último caso nada
é gravado. Se a página da loja não abrir, o POST aceita do mesmo jeito e o
`fotos.json` volta à heurística quando o índice não cabe. `404` se o carro não
existe. O painel grava a mesma coisa em `POST` e `DELETE /carros/{id}/story-escolha`,
com a sessão do admin. O Editor chama esse POST quando a foto do story muda.

No carrossel do feed, só 10 fotos entram. A primeira da seleção é a capa, a que
leva o preço. As nove seguintes vêm depois. O aviso do Editor diz isso quando
a seleção passa de 10.

O primeiro slide de um carro, numa instância fria da Vercel, junta o import do
Pillow e das fontes, o download da foto e a renderização. Um slide chegou a levar
cerca de 10 s. Os seguintes reusam o cache da foto e o da arte. Separar o import
não encolhe esse primeiro slide, porque é ele que precisa do Pillow.

O plano Hobby da Vercel corta a resposta em **4,5 MB**. Um slide cabe (~1,6 MB); o ZIP de
um anúncio com muitas fotos não. Na Vercel, ZIP acima do limite responde `413` em JSON em
vez de um erro opaco. O caminho que cabe em produção é baixar slide a slide.

Dois contadores, não misturar:

- **`/api/carros/{id}/encarte/{n}.png` é 1-based.** `n=1` é a capa, salva como `01.png`. `n=2` é o segundo slide da seleção. `n=0` responde 404.
- **`?photos=` é 0-based**, igual ao Editor: são os índices das fotos do anúncio. A primeira foto do site é `0`. Vale no ZIP, no slide e no story. `encarte/1.png?photos=0,3` é a capa feita com a foto 0; `encarte/2.png?photos=0,3` é o slide da foto 3 (a quarta do anúncio). `story.png?photos=0,3` usa a foto 0 em cima e a 3 no interior.

A rota antiga do Editor, `/encarte/{id}/slide/{n}.png`, numera o slide do zero (`0` = capa). A API do bot não: lá a capa é `1`.

```bash
# quantas fotos, para saber até que n pedir
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/carros/12/fotos.json

curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  -o 01.png \
  https://union-automal-es.vercel.app/api/carros/12/encarte/1.png

curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  -o legenda.txt \
  https://union-automal-es.vercel.app/api/carros/12/legenda.txt

curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  -o story.png \
  https://union-automal-es.vercel.app/api/carros/12/story.png

# ZIP quando couber (local, ou anúncio com poucas fotos)
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  -o encarte.zip \
  "https://union-automal-es.vercel.app/api/carros/12/encarte.zip?photos=0,1"
```

O ZIP de lote dos Stories é o do pacote (`/api/pacote-stories.zip?parte=N`), em partes que
cabem no limite. Baixar estes arquivos **não** marca o carro como postado. Quem publica pela rota
`/api/instagram/publicar` não precisa chamar `/postado` depois: o 200 já marcou. Quem posta
na mão chama `POST .../postado` depois que o Instagram confirmar.

`price` (reais inteiros, ex. `125900`) só muda a arte e a legenda daquela resposta. Não grava no banco.
