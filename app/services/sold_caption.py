"""Legenda VENDIDO para colar à mão e recuperação (só leitura) de posts antigos do feed.

A Graph API não edita a legenda de um post publicado. O painel entrega a legenda
original com "🔴 VENDIDO" na primeira linha, e a dona cola no app do Instagram.

De onde vem a legenda original: `car_posts.caption`, gravada em toda publicação real
do feed (rota normal e carrossel BAIXOU). Post antigo sem legenda gravada → a legenda
é gerada de novo pelo mesmo build_caption do Editor, a partir do detalhe já guardado
(detail_cache) ou, sem ele, do nome e do último preço do carro. Nada aqui raspa o site
nem escreve no Instagram.

Por que `posts.feed` vinha vazio nos vendidos: esses carros foram postados antes do
histórico existir (registro inicial / Feito antigo / post feito direto no app), então
não há linha em `car_posts`. Nada apaga a linha quando o carro é vendido (track_missing
e mark_gone só mexem em `cars`, `sold_alerts` e `tickets`). `backfill_posts` tenta
recuperar esses posts lendo a mídia recente da conta.
"""
from __future__ import annotations

import re
from datetime import datetime

from .. import db
from ..encarte.caption import build_caption
from .bot import split_listing_name
from .finance import valid_id
from .matching import normalize_name
from .sold import DEMO_PREFIX

SOLD_PREFIX = "🔴 VENDIDO"
BACKFILL_MAX = 500
BACKFILL_DEFAULT = 200


class NotFound(LookupError):
    pass


class NotSold(ValueError):
    pass


def vendido_caption(caption: str) -> str:
    """"🔴 VENDIDO", linha em branco, legenda original (sem duplicar o prefixo)."""
    text = (caption or "").replace("\r\n", "\n").strip("\n")
    if text.startswith(SOLD_PREFIX):
        text = text[len(SOLD_PREFIX):].lstrip("\n")
    return f"{SOLD_PREFIX}\n\n{text}"


def feed_post(conn, car_id: int):
    """Post do feed que leva o carro: o do próprio carro (campanha NULL) mais recente;
    sem ele, o mais recente de campanha (ex.: carrossel BAIXOU)."""
    return conn.execute(
        """SELECT id, car_id, posted_at, origin, ig_media_id, permalink, caption, campanha, sold_caption_at
           FROM car_posts WHERE car_id = ? AND kind = 'feed'
           ORDER BY CASE WHEN campanha IS NULL THEN 0 ELSE 1 END,
                    CASE WHEN ig_media_id IS NULL THEN 1 ELSE 0 END, posted_at DESC, id DESC
           LIMIT 1""",
        (car_id,),
    ).fetchone()


def _car_row(conn, car_id: int):
    return conn.execute(
        """SELECT id, external_id, name, brand, price_cents, url, photo_url, posted, active, first_seen,
                  last_seen, missing_count, sold_at, not_sale
           FROM cars WHERE id = ?""",
        (car_id,),
    ).fetchone()


def _fallback_detail(conn, row):
    """Detalhe para regenerar a legenda sem rede: detail_cache (mesmo vencido) ou nome + preço."""
    from dataclasses import replace

    from ..encarte.source import FakeCarDetail, stale_detail
    from ..models import Car

    car = Car.from_row(row)
    detail = stale_detail(conn, car)
    if detail is not None:
        return detail if row["price_cents"] is None else replace(detail, price_cents=row["price_cents"])
    parts = split_listing_name(row["name"])
    model = parts["modelo"] or row["name"]
    return FakeCarDetail(
        external_id=row["external_id"], url=row["url"], brand=row["brand"] or "", model=model, version="",
        name_no_year=model, year_fab=parts["ano_fab"], year_model=parts["ano"], km=None,
        price_cents=row["price_cents"],
    )


def sold_caption_payload(conn, car_id: int, *, mark: bool = True) -> dict:
    """Resposta do marcar-vendido. NotFound (404) / NotSold (409). `mark` grava sold_caption_at."""
    row = _car_row(conn, car_id) if valid_id(car_id) else None
    if row is None:
        raise NotFound("Carro não encontrado")
    if not row["sold_at"]:
        raise NotSold("o carro não está vendido")
    if row["not_sale"]:
        raise NotSold("o carro saiu do site mas foi marcado como \"não foi venda\"")
    post = feed_post(conn, car_id)
    original = post["caption"] if post is not None and post["caption"] else None
    base = original if original is not None else build_caption(_fallback_detail(conn, row))
    marked_at = post["sold_caption_at"] if post is not None else None
    if mark and post is not None:
        marked_at = db.to_iso(db.now())
        conn.execute("UPDATE car_posts SET sold_caption_at = ? WHERE id = ?", (marked_at, post["id"]))
        conn.commit()
    return {
        "ok": True,
        "id": row["id"],
        "nome": row["name"],
        "vendido_em": db.from_iso(row["sold_at"]).isoformat(),
        "permalink": post["permalink"] if post is not None else None,
        "media_id": post["ig_media_id"] if post is not None else None,
        "post_id": post["id"] if post is not None else None,
        "campanha": post["campanha"] if post is not None else None,
        "legenda": vendido_caption(base),
        "legenda_origem": "post" if original is not None else "gerada",
        "legenda_vendido_em": db.from_iso(marked_at).isoformat() if marked_at else None,
    }


def sold_with_posts(conn) -> list[dict]:
    """Painel "Editar legenda à mão": vendidos (sem "não foi venda") que têm post do feed."""
    rows = conn.execute(
        f"""SELECT DISTINCT c.id, c.sold_at FROM cars c JOIN car_posts p ON p.car_id = c.id
            WHERE p.kind = 'feed' AND c.sold_at IS NOT NULL AND c.not_sale = 0
              AND c.external_id NOT LIKE '{DEMO_PREFIX}%'
            ORDER BY c.sold_at DESC, c.id DESC"""
    ).fetchall()
    out = []
    for row in rows:
        item = sold_caption_payload(conn, row["id"], mark=False)
        car = _car_row(conn, row["id"])
        item["photo_url"] = car["photo_url"]
        item["preco_centavos"] = car["price_cents"]
        out.append(item)
    return out


# ---- backfill (só leitura no Instagram) ----------------------------------------

_YEAR_TAIL = re.compile(r"\s+(?:19|20)\d{2}(?:/(?:19|20)\d{2})?\s*$")
_ANO = re.compile(r"ano:?\s*((?:19|20)\d{2})(?:\s*/\s*((?:19|20)\d{2}))?", re.IGNORECASE)
_MIN_TITLE_WORDS = 3


def _title_key(name: str) -> str:
    return normalize_name(_YEAR_TAIL.sub("", name or ""))


def _money(cents: int) -> str:
    reais, cent = divmod(int(cents), 100)
    return "R$ " + f"{reais:,}".replace(",", ".") + f",{cent:02d}"


def _year_ok(caption: str, ano_fab, ano) -> bool:
    for match in _ANO.finditer(caption):
        first, second = int(match.group(1)), match.group(2) and int(match.group(2))
        years = {first, second} - {None}
        if ano in years and (ano_fab is None or ano_fab in years):
            return True
    return False


def match_media(media: list[dict], cars: list[dict]) -> tuple[list[dict], list[dict]]:
    """Casa mídia do Instagram com carros só quando é seguro.

    Um carro casa uma mídia quando a legenda contém o título inteiro do anúncio (nome sem o ano,
    normalizado, com pelo menos 3 palavras) E (o ano do anúncio na linha "Ano:" OU um preço que o
    carro já teve). Só vale par único: a mídia casa exatamente um carro e o carro exatamente uma
    mídia. O resto vai para `ambiguos`. `cars`: dicts com id, name, ano, ano_fab, precos (set de centavos).
    Devolve (pares, ambíguos)."""
    by_media: dict[str, list[dict]] = {}
    for item in media:
        caption = item.get("caption") or ""
        if not caption:
            continue
        norm = f" {normalize_name(caption)} "
        hits = []
        for car in cars:
            title = car["title"]
            if not title or len(title.split()) < _MIN_TITLE_WORDS or f" {title} " not in norm:
                continue
            year = car["ano"] is not None and _year_ok(caption, car["ano_fab"], car["ano"])
            price = any(_money(p) in caption for p in car["precos"])
            if year or price:
                hits.append(car)
        if hits:
            by_media[item["id"]] = hits
    by_car: dict[int, list[str]] = {}
    for media_id, hits in by_media.items():
        for car in hits:
            by_car.setdefault(car["id"], []).append(media_id)
    index = {item["id"]: item for item in media}
    pairs, ambiguous = [], []
    for media_id, hits in by_media.items():
        item = index[media_id]
        if len(hits) == 1 and len(by_car[hits[0]["id"]]) == 1:
            pairs.append({"media": item, "car": hits[0]})
        else:
            ambiguous.append({
                "media_id": media_id, "permalink": item.get("permalink"),
                "carros": sorted({car["id"] for car in hits}),
                "motivo": "mais de um carro" if len(hits) > 1 else "o carro casa mais de um post",
            })
    return pairs, ambiguous


def _backfill_cars(conn) -> list[dict]:
    taken = {r[0] for r in conn.execute(
        "SELECT DISTINCT car_id FROM car_posts WHERE kind = 'feed' AND ig_media_id IS NOT NULL AND campanha IS NULL")}
    prices: dict[int, set[int]] = {}
    for r in conn.execute("SELECT car_id, price_cents FROM price_history WHERE price_cents IS NOT NULL"):
        prices.setdefault(r["car_id"], set()).add(r["price_cents"])
    cars = []
    for r in conn.execute(f"SELECT id, name, price_cents FROM cars WHERE external_id NOT LIKE '{DEMO_PREFIX}%'"):
        parts = split_listing_name(r["name"])
        own = set(prices.get(r["id"], set()))
        if r["price_cents"] is not None:
            own.add(r["price_cents"])
        cars.append({"id": r["id"], "name": r["name"], "title": _title_key(r["name"]), "ano": parts["ano"],
                     "ano_fab": parts["ano_fab"], "precos": own, "tem_post": r["id"] in taken})
    return cars


def _ig_time(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    if re.search(r"[+-]\d{4}$", raw):
        raw = raw[:-2] + ":" + raw[-2:]
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=db.TZ)).astimezone(db.TZ).replace(microsecond=0)


def backfill_posts(conn, client, *, simular: bool = True, limite: int = BACKFILL_DEFAULT) -> dict:
    """Lê a mídia recente da conta (só GET) e propõe/grava o post do feed dos carros sem registro.

    `simular=True` (padrão) só devolve as propostas. Sem simular, grava em car_posts
    (kind feed, origem 'backfill', a data do post, media_id, permalink e legenda) e liga o
    status Postado como o publicar faz. Mídia já registrada e carro que já tem post com
    media_id ficam de fora."""
    from .bot import _ensure_posted
    from .queries import get_car

    if not 1 <= limite <= BACKFILL_MAX:
        raise ValueError(f"limite: 1 a {BACKFILL_MAX}")
    media = client.recent_media(limite)
    known = {r[0] for r in conn.execute("SELECT ig_media_id FROM car_posts WHERE ig_media_id IS NOT NULL")}
    fresh = [m for m in media if m.get("id") not in known]
    cars = [c for c in _backfill_cars(conn) if not c["tem_post"]]
    pairs, ambiguous = match_media(fresh, cars)
    propostas = []
    gravados = 0
    for pair in pairs:
        item, car = pair["media"], pair["car"]
        when = _ig_time(item.get("timestamp")) or db.now()
        permalink = item.get("permalink")
        if not (isinstance(permalink, str) and permalink.startswith("https://") and len(permalink) <= 500):
            permalink = None
        propostas.append({"media_id": item["id"], "permalink": permalink, "data": when.isoformat(),
                          "carro_id": car["id"], "nome": car["name"]})
        if simular:
            continue
        found = get_car(conn, car["id"])
        if found is None:
            continue
        _ensure_posted(conn, found, db.to_iso(when))
        conn.execute(
            """INSERT INTO car_posts (car_id, kind, posted_at, origin, ig_media_id, permalink, caption)
               VALUES (?, 'feed', ?, 'backfill', ?, ?, ?)""",
            (car["id"], db.to_iso(when), item["id"], permalink, item.get("caption")),
        )
        gravados += 1
    if not simular:
        conn.commit()
    return {"ok": True, "simulado": simular, "analisados": len(media), "ja_registrados": len(media) - len(fresh),
            "propostas": propostas, "ambiguos": ambiguous, "gravados": gravados}
