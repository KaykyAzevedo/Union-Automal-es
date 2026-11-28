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

### `GET /api/pacote-stories`

Pacote da segunda, 8h. Não devolve ZIP: um story PNG fica em torno de 3 MB e o estoque inteiro estoura os 4,5 MB e o tempo da função. A rota devolve o manifesto e o texto do WhatsApp. O bot baixa um `story_url` por vez (a mesma rota de sempre).

- Todos os carros à venda com foto. Vendidos ficam de fora.
- Quem baixou de preço (alerta ainda aberto) vem primeiro. O arquivo leva `PRECO-BAIXOU` e o modelo/ano, por exemplo `01-PRECO-BAIXOU-chevrolet-tracker-2026-12.png`.
- `mensagem`: título com a data, total de carros e uma linha `preço antigo → preço novo` para cada queda. No fim, quem ficou de fora por falta de foto.
- `sem_foto`: a mesma lista em JSON.

```bash
curl -sS -H "Authorization: Bearer $BOT_API_TOKEN" \
  https://union-automal-es.vercel.app/api/pacote-stories
```

```json
{
  "data": "2026-12-01",
  "total": 28,
  "mensagem": "Stories da semana — 01/12/2026\n28 carros com foto\n\nPreço baixou:\n• Chevrolet Tracker 2026: R$ 129.900,00 → R$ 119.900,00\n",
  "stories": [
    {"ordem": 1, "id": 12, "arquivo": "01-PRECO-BAIXOU-chevrolet-tracker-2026-12.png",
     "preco_baixou": true, "story_url": "/api/carros/12/story.png"}
  ],
  "sem_foto": [{"id": 9, "nome": "CHERY TIGGO 7 ...", "motivo": "sem foto principal"}]
}
```

### Arquivos

Reusam a geração do Editor (mesmos query params opcionais: `photos`, `price`, `adj_cover`,
`adj_top`, `adj_int`). Sem `photos`, o encarte usa todas as fotos na ordem do site.
O story, sem `photos`, usa a **foto principal** (a primeira, a frente) e a **foto do interior**
escolhida pela ordem da loja: volta externa, porta aberta, depois o painel aberto.

| Fotos no anúncio | Interior (0-based) | O que é, na sessão da loja |
|---|---|---|
| 1 | 0 | a única foto, nas duas posições |
| 2 a 7 | a do meio | galeria curta, sem a sequência completa |
| 8 a 10 | 6 | 5 externas, pula a porta, painel |
| 11 ou 12 | 7 | 6 externas, pula a porta, painel |
| 13 ou mais | 8 | 7 externas, pula a porta, painel |

Conferido no estoque real (nov/2026): Tracker 11 fotos → interior 7; BMW 320i e Audi A5 12 fotos → 7; Corolla 10 fotos → 6; RAV4 14 fotos → 8. O Editor já abre com essa dupla marcada; dá para trocar. `?photos=0,3` (0-based) força principal e interior.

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

Não há ZIP de lote: a soma dos Stories estoura o limite. O bot percorre a fila e baixa um
por um. Baixar estes arquivos **não** marca o carro como postado — chame `POST .../postado`
depois que o Instagram confirmar.

`price` (reais inteiros, ex. `125900`) só muda a arte e a legenda daquela resposta. Não grava no banco.
