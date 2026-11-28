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

O mesmo tipo no mesmo dia (fuso America/Sao_Paulo) não duplica o histórico: a resposta
vem com `"repetido": true`. Feed e Stories no mesmo dia são dois registros.

Alertas de **preço caiu** e **vendido** continuam sendo `price_alerts.dismissed` e
`sold_alerts.dismissed` — os mesmos botões de dispensar do Painel. A API só os marca
como tratados.

A tabela `car_posts` é criada sozinha na subida do app (SQLite e Postgres). Não há SQL
manual.

## Variável na Vercel

Settings → Environment Variables → Production, depois **Redeploy**.

| Variável | Valor |
|---|---|
| `BOT_API_TOKEN` | Texto aleatório com 16+ caracteres. **Não** pode ser igual a `APP_PASSWORD`, `STAFF_PASSWORD` nem `CRON_SECRET`. |

Gerar localmente (não cole o resultado no git):

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Sem a variável, a API responde `503`. Token errado: `401` com `{"detail":"não autorizado"}`.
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

- `proximo_id`: o mais novo que ainda **não** está postado. É o carro das 7h–8h. `null` se não houver.
- `estoque[]`: `id`, `anuncio_id`, `nome`, `marca`, `modelo`, `ano`, `ano_fab`, `dias_estoque`,
  `entrada`, `entrada_estimada`, `postado`, `ultimo_post` (`{tipo, data, origem}` ou null),
  `posts.feed` / `posts.story`, `preco_atual_centavos`, `preco_anterior_centavos`,
  `vendido` (sempre false nesta lista), `preco_caiu`, `alerta_preco_id`, `url`, `arquivos`.
- `preco_caiu[]`: alertas de queda ainda não dispensados (`alerta_id`, preços antigo/novo, `carro`).
- `vendidos[]`: avisos de vendido ainda não dispensados. Carro marcado como "não foi venda" não entra.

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

### Tratar queda e vendido

São os mesmos "dispensar" do Painel. Idempotentes.

```bash
curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/alertas-preco/4/tratado

curl -sS -X POST -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/vendidos/2/tratado
```

`200` `{"ok": true, "alerta_id": 4, "tratado": true}`. `404` se o id não existe.

### Arquivos

Reusam a geração do Editor (mesmos query params opcionais: `photos`, `price`, `adj_cover`,
`adj_top`, `adj_int`). Sem `photos`, o encarte usa todas as fotos na ordem do site e o
Stories usa as duas primeiras.

O plano Hobby da Vercel corta a resposta em **4,5 MB**. Um slide cabe (~1,6 MB); o ZIP de
um anúncio com muitas fotos não. Na Vercel, ZIP acima do limite responde `413` em JSON em
vez de um erro opaco. O caminho que cabe em produção é baixar slide a slide.

`n` do slide **começa em 1** (`01.png` é a capa). O Editor, na rota antiga, numera do zero.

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

Não há ZIP de lote: a soma dos Stories estoura o limite. O bot percorre a fila e baixa um
por um. Baixar estes arquivos **não** marca o carro como postado — chame `POST .../postado`
depois que o Instagram confirmar.

`price` (reais inteiros, ex. `125900`) só muda a arte e a legenda daquela resposta. Não grava no banco.
