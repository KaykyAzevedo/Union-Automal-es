"""API do bot de social media: o mesmo status Postado do painel, mais o histórico.

Status Postado hoje (não muda de significado):
- `cars.posted = 1` é o que o Estoque, a Equipe e o filtro Postados leem.
- Vira 1 no registro inicial (1ª coleta, carro com foto, sem chamado) ou quando um
  chamado pendente é concluído (`tickets.status = 'done'`). O botão Feito do painel
  faz isso. Baixar ZIP, Stories ou legenda NÃO altera `posted`.
- Carro ativo sem foto e sem nenhum chamado não permanece postado: a migração F9
  zera `posted` nesse caso. Por isso, ao marcar um carro assim, gravamos um chamado
  já concluído — é o mesmo vínculo que o Feito cria, não um status novo.

Este módulo grava `car_posts` (feed ou story) e, no mesmo passo, liga `cars.posted`
e conclui o chamado pendente. A fila do dia só lê esses dados.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .. import db
from ..scraper.brands import split_brand
from .aging import _date
from .finance import valid_id
from .sold import DEMO_PREFIX

KINDS = ("feed", "story")
ORIGINS = ("api", "painel")
_YEAR_TAIL = re.compile(r"^(.*?)(?:\s+((?:19|20)\d{2})(?:/((?:19|20)\d{2}))?)\s*$")


class PostError(ValueError):
    """tipo ou data que o chamador mandou e a gente recusa (vira HTTP 400)."""


def normalize_kind(tipo: str | None) -> str:
    kind = (tipo or "").strip().lower()
    if kind not in KINDS:
        raise PostError("tipo deve ser feed ou story")
    return kind


def parse_posted_at(value: str | None, now: datetime | None = None) -> datetime:
    """Data opcional do post. Vazio = agora. `AAAA-MM-DD` = esse dia às 08:00 em São Paulo
    (a janela em que o bot posta). ISO 8601 com hora também vale. Recusa lixo, futuro
    distante e data anterior a 2020."""
    now = now or db.now()
    raw = (value or "").strip()
    if not raw:
        return now
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            parsed = datetime.fromisoformat(raw).replace(tzinfo=db.TZ, hour=8, minute=0)
        else:
            parsed = datetime.fromisoformat(raw)
            parsed = parsed.replace(tzinfo=db.TZ) if parsed.tzinfo is None else parsed.astimezone(db.TZ)
    except ValueError as exc:
        raise PostError("data inválida: use AAAA-MM-DD ou ISO 8601") from exc
    parsed = parsed.replace(microsecond=0)
    if parsed.date() > (now.astimezone(db.TZ).date() + timedelta(days=1)):
        raise PostError("data no futuro")
    if parsed.year < 2020:
        raise PostError("data antiga demais")
    return parsed


def split_listing_name(name: str | None) -> dict:
    """Nome do estoque ('BMW 320i 2.0 M SPORT 2022' ou '... 2023/2024') → modelo e anos.

    O ano vem no fim, como o parser da listagem grava. Sem ano no fim, `ano` fica null
    e o modelo é o nome sem a marca.
    """
    text = " ".join((name or "").split())
    year_fab = year_model = None
    base = text
    match = _YEAR_TAIL.match(text)
    if match and match.group(1).strip() and match.group(2):
        base = match.group(1).strip()
        year_fab = int(match.group(2)) if match.group(3) else None
        year_model = int(match.group(3) or match.group(2))
    _brand, rest = split_brand(base)
    return {"modelo": rest or None, "ano": year_model, "ano_fab": year_fab}


def _post_dict(row, repetido: bool = False, chamado_concluido: bool = False) -> dict:
    posted_at = row["posted_at"]
    if not isinstance(posted_at, str):
        posted_at = db.to_iso(posted_at)
    return {
        "ok": True,
        "id": row["id"],
        "carro_id": row["car_id"],
        "postado": True,
        "tipo": row["kind"],
        "data": db.from_iso(posted_at).isoformat(),
        "origem": row["origin"],
        "repetido": repetido,
        "chamado_concluido": chamado_concluido,
    }


def _find_same_day(conn, car_id: int, kind: str, day: date):
    rows = conn.execute(
        "SELECT id, car_id, kind, posted_at, origin FROM car_posts WHERE car_id = ? AND kind = ? "
        "AND campanha IS NULL ORDER BY posted_at DESC, id DESC",
        (car_id, kind),
    )
    for row in rows:
        if db.from_iso(row["posted_at"]).astimezone(db.TZ).date() == day:
            return row
    return None


def _ensure_posted(conn, car, when_iso: str) -> bool:
    """Liga cars.posted e conclui chamado pendente. Devolve True se fechou um pendente agora.

    Sem nenhum chamado e sem foto, cria um chamado já concluído: é o que impede a migração
    F9 de desmarcar o carro na próxima subida do app.
    """
    pending = conn.execute(
        "SELECT id FROM tickets WHERE car_id = ? AND status = 'pending'", (car.id,)
    ).fetchall()
    closed = False
    if pending:
        conn.execute(
            "UPDATE tickets SET status = 'done', done_at = ? WHERE car_id = ? AND status = 'pending'",
            (when_iso, car.id),
        )
        closed = True
    elif (not car.photo_url and car.active and not str(car.external_id).startswith(DEMO_PREFIX)
          and conn.execute("SELECT 1 FROM tickets WHERE car_id = ?", (car.id,)).fetchone() is None):
        conn.execute(
            "INSERT INTO tickets (car_id, status, created_at, done_at) VALUES (?, 'done', ?, ?)",
            (car.id, when_iso, when_iso),
        )
    conn.execute("UPDATE cars SET posted = 1 WHERE id = ?", (car.id,))
    return closed


def mark_car_posted(conn, car_id: int, kind: str, when: datetime | None = None,
                    origin: str = "api") -> dict | None:
    """Registra o post e marca o carro como postado. None se o carro não existe.

    O mesmo tipo no mesmo dia (fuso de São Paulo) não duplica o histórico: devolve o
    registro que já existe com `repetido: true`, mas ainda garante `posted` e o chamado.
    `kind` já normalizado (feed|story). `origin` é api ou painel.
    """
    if kind not in KINDS or origin not in ORIGINS:
        raise PostError("tipo ou origem inválidos")
    if not valid_id(car_id):
        return None
    from .queries import get_car

    car = get_car(conn, car_id)
    if car is None:
        return None
    when = when or db.now()
    when_iso = db.to_iso(when)
    day = when.astimezone(db.TZ).date()
    existing = _find_same_day(conn, car_id, kind, day)
    closed = _ensure_posted(conn, car, when_iso if existing is None else existing["posted_at"])
    if existing is not None:
        conn.commit()
        return _post_dict(existing, repetido=True, chamado_concluido=closed)
    cur = conn.execute(
        "INSERT INTO car_posts (car_id, kind, posted_at, origin) VALUES (?, ?, ?, ?)",
        (car_id, kind, when_iso, origin),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id, car_id, kind, posted_at, origin FROM car_posts WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return _post_dict(row, repetido=False, chamado_concluido=closed)


def record_ig_post(conn, car_id: int, kind: str, media_id: str, permalink: str | None,
                   origin: str = "api", *, caption: str | None = None, campanha: str | None = None,
                   commit: bool = True) -> dict | None:
    """Grava o post feito pela Graph API e liga o mesmo status Postado do painel.

    Sempre insere uma linha nova (o `forcar=true` da publicação pode repetir o dia).
    O botão manual continua sem duplicar o mesmo tipo no mesmo dia. `caption` é a legenda
    publicada (vira a base da legenda VENDIDO); `campanha` = None no post do próprio carro,
    'baixou' no carrossel BAIXOU O PREÇO (uma linha por carro, o mesmo media_id).
    A linha não depende do carro estar à venda: marcar vendido não apaga nada.
    """
    if kind not in KINDS or origin not in ORIGINS:
        raise PostError("tipo ou origem inválidos")
    if not media_id or len(media_id) > 64 or any(ch.isspace() for ch in media_id):
        raise PostError("ig_media_id inválido")
    if permalink is not None and (not permalink.startswith("https://") or len(permalink) > 500):
        permalink = None
    if not valid_id(car_id):
        return None
    from .queries import get_car

    car = get_car(conn, car_id)
    if car is None:
        return None
    when = db.now()
    when_iso = db.to_iso(when)
    # o carrossel BAIXOU não é o post do carro: não liga `posted` nem fecha chamado
    closed = _ensure_posted(conn, car, when_iso) if campanha is None else False
    cur = conn.execute(
        "INSERT INTO car_posts (car_id, kind, posted_at, origin, ig_media_id, permalink, caption, campanha) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (car_id, kind, when_iso, origin, media_id, permalink, caption, campanha),
    )
    if commit:
        conn.commit()
    row = conn.execute(
        "SELECT id, car_id, kind, posted_at, origin, ig_media_id, permalink FROM car_posts WHERE id = ?",
        (cur.lastrowid,),
    ).fetchone()
    body = _post_dict(row, repetido=False, chamado_concluido=closed)
    body["ig_media_id"] = row["ig_media_id"]
    body["permalink"] = row["permalink"]
    return body


def kind_times(conn, car_id: int) -> dict:
    """Último instante de cada tipo (`feed` e `story`), ou None se esse tipo nunca foi gravado."""
    found: dict[str, datetime | None] = {"feed": None, "story": None}
    rows = conn.execute(
        "SELECT kind, posted_at FROM car_posts WHERE car_id = ? AND campanha IS NULL "
        "ORDER BY posted_at DESC, id DESC",
        (car_id,),
    )
    for row in rows:
        if row["kind"] in found and found[row["kind"]] is None:
            found[row["kind"]] = db.from_iso(row["posted_at"])
    return found


def post_marks(conn, car) -> dict:
    """Estado dos botões do Editor. Só conta o post do próprio carro (`campanha IS NULL`):
    aparecer no carrossel BAIXOU O PREÇO não é o post do carro.

    Feed fica marcado se existe histórico `feed`, ou se o carro já está `posted` sem
    nenhum histórico (registro inicial ou Feito antigo: o post do feed já contava).
    Stories só fica marcado com histórico `story` — o registro inicial não postou story.
    """
    times = kind_times(conn, car.id)
    feed_at, story_at = times["feed"], times["story"]
    legacy_feed = bool(car.posted) and feed_at is None and story_at is None
    links = {"feed": None, "story": None}
    media = {"feed": None, "story": None}
    rows = conn.execute(
        "SELECT kind, permalink, ig_media_id FROM car_posts WHERE car_id = ? AND campanha IS NULL "
        "ORDER BY posted_at DESC, id DESC",
        (car.id,),
    )
    for row in rows:
        slot = row["kind"]
        if slot in links and links[slot] is None:
            links[slot] = row["permalink"]
            media[slot] = row["ig_media_id"]
    return {
        "feed_marked": feed_at is not None or legacy_feed,
        "story_marked": story_at is not None,
        "feed_at": feed_at,
        "story_at": story_at,
        "legacy_feed": legacy_feed,
        "feed_permalink": links["feed"],
        "story_permalink": links["story"],
        "feed_media_id": media["feed"],
        "story_media_id": media["story"],
    }


def latest_post(conn, car_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, car_id, kind, posted_at, origin FROM car_posts WHERE car_id = ? AND campanha IS NULL "
        "ORDER BY posted_at DESC, id DESC LIMIT 1",
        (car_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "kind": row["kind"],
        "posted_at": db.from_iso(row["posted_at"]),
        "origin": row["origin"],
    }


def _price_alert_row(conn, alert_id: int):
    if not valid_id(alert_id):
        return None
    return conn.execute(
        """SELECT id, posted_at, art_updated_at, dismissed
           FROM price_alerts WHERE id = ?""",
        (alert_id,),
    ).fetchone()


def _price_alert_body(row) -> dict:
    posted = db.from_iso(row["posted_at"]).isoformat() if row["posted_at"] else None
    art = db.from_iso(row["art_updated_at"]).isoformat() if row["art_updated_at"] else None
    done = posted is not None and art is not None
    return {
        "ok": True,
        "alerta_id": row["id"],
        "postado_novo_preco": posted,
        "artes_atualizadas": art,
        "concluido": done,
        "tratado": done,
    }


def mark_price_flag(conn, alert_id: int, which: str, when: datetime | None = None) -> dict | None:
    """Marca post do novo preço, atualização das artes, ou os dois.

    Não apaga uma data já gravada. Quando as duas existem, o alerta fica dispensado
    (`dismissed = 1`) e sai do Painel e da fila: é o mesmo fim do /tratado.
    """
    if which not in ("postado", "artes", "ambos"):
        raise PostError("status de preço inválido")
    row = _price_alert_row(conn, alert_id)
    if row is None:
        return None
    when_iso = db.to_iso(when or db.now())
    if which in ("postado", "ambos") and not row["posted_at"]:
        conn.execute("UPDATE price_alerts SET posted_at = ? WHERE id = ?", (when_iso, alert_id))
    if which in ("artes", "ambos") and not row["art_updated_at"]:
        conn.execute("UPDATE price_alerts SET art_updated_at = ? WHERE id = ?", (when_iso, alert_id))
    fresh = _price_alert_row(conn, alert_id)
    if fresh["posted_at"] and fresh["art_updated_at"] and not fresh["dismissed"]:
        conn.execute("UPDATE price_alerts SET dismissed = 1 WHERE id = ?", (alert_id,))
        fresh = _price_alert_row(conn, alert_id)
    conn.commit()
    return _price_alert_body(fresh)


def treat_price_alert(conn, alert_id: int, when: datetime | None = None) -> dict | None:
    """Os dois status de uma vez (post do novo preço e artes). Idempotente."""
    return mark_price_flag(conn, alert_id, "ambos", when)


def treat_sold_alert(conn, alert_id: int) -> bool:
    """Dispensa o aviso de vendido (o mesmo `dismissed` do botão do painel). Idempotente."""
    if not valid_id(alert_id):
        return False
    row = conn.execute("SELECT id FROM sold_alerts WHERE id = ?", (alert_id,)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE sold_alerts SET dismissed = 1 WHERE id = ?", (alert_id,))
    conn.commit()
    return True


def _previous_price(newest_first: list, current: int | None) -> int | None:
    for price in newest_first:
        if price is not None and price != current:
            return price
    return None


def _arquivos(car_id: int) -> dict:
    base = f"/api/carros/{car_id}"
    return {
        "encarte_zip": f"{base}/encarte.zip",
        "slide_png": f"{base}/encarte/{{n}}.png",
        "story_png": f"{base}/story.png",
        "legenda_txt": f"{base}/legenda.txt",
        "fotos_json": f"{base}/fotos.json",
    }


def _car_payload(row, today: date, history: list, posts: dict, open_alert_id, sold: bool,
                 price_dropped: bool, sold_alert_id=None) -> dict:
    first_seen, listed = _date(row["first_seen"]), _date(row["listed_at"])
    since = min(first_seen, listed) if listed and first_seen else (listed or first_seen)
    end = _date(row["sold_at"]) if row["sold_at"] else today
    days = max(0, (end - since).days) if since and end else 0
    described = split_listing_name(row["name"])
    slot = posts.get(row["id"]) or {}
    return {
        "id": row["id"],
        "anuncio_id": row["external_id"],
        "nome": row["name"],
        "marca": row["brand"],
        "modelo": described["modelo"],
        "ano": described["ano"],
        "ano_fab": described["ano_fab"],
        "dias_estoque": days,
        "entrada": since.isoformat() if since else None,
        "entrada_estimada": bool(row["in_baseline"]),
        "postado": bool(row["posted"]),
        "ultimo_post": slot.get("last"),
        # Datas do último feed e do último story (None se esse tipo nunca foi registrado).
        # O registro inicial deixa postado=true com as duas datas null: não houve story.
        "ultimo_feed": slot.get("feed"),
        "ultimo_story": slot.get("story"),
        "posts": {"feed": slot.get("feed"), "story": slot.get("story")},
        "tem_fotos": bool(row["photo_url"]),
        "preco_atual_centavos": row["price_cents"],
        "preco_anterior_centavos": _previous_price(history, row["price_cents"]),
        "vendido": sold,
        "preco_caiu": price_dropped,
        "alerta_preco_id": open_alert_id,
        "alerta_vendido_id": sold_alert_id,
        "url": row["url"],
        "arquivos": _arquivos(row["id"]),
        "_since": since,
    }


def daily_queue(conn, today: date | None = None) -> dict:
    """Fila da manhã.

    `estoque`: à venda (ativos, não vendidos), mais novo primeiro. `entrada` (e o mesmo
    valor usado em `dias_estoque`) é a data de entrada: o menor entre `listed_at`
    (cadastro no site, quando a foto principal informa) e o dia de `first_seen` (quando
    o app viu o carro). `proximo_id` é o mais novo ainda não postado que tem foto.
    `preco_caiu` e `vendidos`: alertas ainda não dispensados (o mesmo "não tratado" do
    painel). "Não foi venda" fica de fora dos vendidos.
    Carros demo não entram.
    """
    today = today or db.now().date()
    rows = conn.execute(
        """SELECT id, external_id, name, brand, price_cents, url, posted, active, first_seen,
                  listed_at, in_baseline, sold_at, photo_url
           FROM cars WHERE external_id NOT LIKE ?""",
        (DEMO_PREFIX + "%",),
    ).fetchall()
    by_id = {r["id"]: r for r in rows}

    history: dict[int, list] = {}
    for item in conn.execute(
            """SELECT ph.car_id, ph.price_cents FROM price_history ph
               JOIN cars c ON c.id = ph.car_id
               WHERE c.external_id NOT LIKE ?
               ORDER BY ph.recorded_at DESC, ph.id DESC""",
            (DEMO_PREFIX + "%",)):
        history.setdefault(item["car_id"], []).append(item["price_cents"])

    posts: dict[int, dict] = {}
    for item in conn.execute(
            """SELECT p.car_id, p.kind, p.posted_at, p.origin FROM car_posts p
               JOIN cars c ON c.id = p.car_id
               WHERE c.external_id NOT LIKE ? AND p.campanha IS NULL
               ORDER BY p.posted_at, p.id""",
            (DEMO_PREFIX + "%",)):
        slot = posts.setdefault(item["car_id"], {"feed": None, "story": None, "last": None})
        data = db.from_iso(item["posted_at"]).isoformat()
        slot[item["kind"]] = data
        slot["last"] = {"tipo": item["kind"], "data": data, "origem": item["origin"]}

    open_alerts: dict[int, int] = {}
    alert_rows = conn.execute(
        """SELECT a.id, a.car_id, a.old_price_cents, a.new_price_cents, a.created_at,
                  a.posted_at, a.art_updated_at
           FROM price_alerts a JOIN cars c ON c.id = a.car_id
           WHERE a.dismissed = 0 AND c.external_id NOT LIKE ?
           ORDER BY a.created_at, a.id""",
        (DEMO_PREFIX + "%",),
    ).fetchall()
    for item in alert_rows:
        open_alerts[item["car_id"]] = item["id"]

    sold_rows = conn.execute(
        """SELECT s.id, s.car_id, s.created_at
           FROM sold_alerts s JOIN cars c ON c.id = s.car_id
           WHERE s.dismissed = 0 AND c.not_sale = 0 AND c.external_id NOT LIKE ?
           ORDER BY s.created_at, s.id""",
        (DEMO_PREFIX + "%",),
    ).fetchall()
    open_sold = {item["car_id"]: item["id"] for item in sold_rows}

    def payload(row, sold: bool) -> dict:
        body = _car_payload(
            row, today, history.get(row["id"], []), posts,
            open_alerts.get(row["id"]), sold, row["id"] in open_alerts, open_sold.get(row["id"]),
        )
        body.pop("_since", None)
        return body

    estoque = []
    for row in rows:
        if not row["active"] or row["sold_at"]:
            continue
        body = _car_payload(
            row, today, history.get(row["id"], []), posts,
            open_alerts.get(row["id"]), False, row["id"] in open_alerts, open_sold.get(row["id"]),
        )
        estoque.append(body)
    estoque.sort(key=lambda c: (c["_since"] or date.min, c["id"]), reverse=True)
    for body in estoque:
        body.pop("_since", None)
    proximo = next((c["id"] for c in estoque if not c["postado"] and c["tem_fotos"]), None)

    def alert_car(car_id: int, sold: bool) -> dict | None:
        row = by_id.get(car_id)
        return payload(row, sold) if row is not None else None

    quedas = []
    for item in alert_rows:
        carro = alert_car(item["car_id"], sold=bool(by_id.get(item["car_id"]) and by_id[item["car_id"]]["sold_at"]))
        if carro is None:
            continue
        quedas.append({
            "alerta_id": item["id"],
            "desde": db.from_iso(item["created_at"]).isoformat(),
            "preco_anterior_centavos": item["old_price_cents"],
            "preco_novo_centavos": item["new_price_cents"],
            "postado_novo_preco": db.from_iso(item["posted_at"]).isoformat() if item["posted_at"] else None,
            "artes_atualizadas": db.from_iso(item["art_updated_at"]).isoformat() if item["art_updated_at"] else None,
            "carro": carro,
        })
    vendidos = []
    for item in sold_rows:
        carro = alert_car(item["car_id"], sold=True)
        if carro is None:
            continue
        vendidos.append({
            "alerta_id": item["id"],
            "desde": db.from_iso(item["created_at"]).isoformat(),
            "carro": carro,
        })

    return {
        "gerado_em": db.now().isoformat(),
        "proximo_id": proximo,
        "estoque": estoque,
        "preco_caiu": quedas,
        "vendidos": vendidos,
    }
