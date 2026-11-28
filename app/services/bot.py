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
        "ORDER BY posted_at DESC, id DESC",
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


def latest_post(conn, car_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, car_id, kind, posted_at, origin FROM car_posts WHERE car_id = ? "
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


def treat_price_alert(conn, alert_id: int) -> bool:
    """Dispensa o alerta de queda (o mesmo `dismissed` do botão do painel). Idempotente."""
    if not valid_id(alert_id):
        return False
    row = conn.execute("SELECT id FROM price_alerts WHERE id = ?", (alert_id,)).fetchone()
    if row is None:
        return False
    conn.execute("UPDATE price_alerts SET dismissed = 1 WHERE id = ?", (alert_id,))
    conn.commit()
    return True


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
        "posts": {"feed": slot.get("feed"), "story": slot.get("story")},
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

    `estoque`: à venda (ativos, não vendidos), mais novo primeiro. A data de entrada é a
    mesma do Painel da Equipe: min(first_seen, listed_at). `proximo_id` é o mais novo
    que ainda não está postado — é o carro das 7h–8h.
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
               WHERE c.external_id NOT LIKE ?
               ORDER BY p.posted_at, p.id""",
            (DEMO_PREFIX + "%",)):
        slot = posts.setdefault(item["car_id"], {"feed": None, "story": None, "last": None})
        data = db.from_iso(item["posted_at"]).isoformat()
        slot[item["kind"]] = data
        slot["last"] = {"tipo": item["kind"], "data": data, "origem": item["origin"]}

    open_alerts: dict[int, int] = {}
    alert_rows = conn.execute(
        """SELECT a.id, a.car_id, a.old_price_cents, a.new_price_cents, a.created_at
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
    proximo = next((c["id"] for c in estoque if not c["postado"]), None)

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
