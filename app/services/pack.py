"""Pacote semanal e stories do dia. Só lista e monta texto: cada PNG sai em
GET /api/carros/{id}/story.png (cabe na Vercel; gerar os ~40 de uma vez não cabe
no tempo nem nos 4,5 MB)."""
from __future__ import annotations

import random
import re
import unicodedata
from datetime import date, timedelta

from .. import db
from ..services.formatting import brl
from .aging import _date
from .bot import split_listing_name
from .sold import DEMO_PREFIX


def _slug(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or "carro"


def _rows(conn):
    return conn.execute(
        """SELECT id, external_id, name, brand, price_cents, url, posted, active, first_seen,
                  listed_at, in_baseline, sold_at, photo_url
           FROM cars WHERE external_id NOT LIKE ?""",
        (DEMO_PREFIX + "%",),
    ).fetchall()


def _entry(row) -> date | None:
    first, listed = _date(row["first_seen"]), _date(row["listed_at"])
    if listed and first:
        return min(first, listed)
    return listed or first


def _for_sale(row) -> bool:
    return bool(row["active"]) and not row["sold_at"]


def _label(row) -> dict:
    described = split_listing_name(row["name"])
    ano = described["ano"]
    modelo = described["modelo"] or row["name"]
    marca = row["brand"] or ""
    curto = " ".join(p for p in (marca, modelo, str(ano) if ano else "") if p)
    return {"modelo": modelo, "ano": ano, "marca": marca, "curto": curto or row["name"]}


def _open_drops(conn) -> dict[int, dict]:
    """Último alerta de queda ainda aberto por carro: preço de antes e o novo."""
    found: dict[int, dict] = {}
    rows = conn.execute(
        """SELECT id, car_id, old_price_cents, new_price_cents, created_at, posted_at, art_updated_at
           FROM price_alerts WHERE dismissed = 0 ORDER BY created_at, id"""
    ).fetchall()
    for row in rows:
        found[row["car_id"]] = row
    return found


def _filename(seq: int, drop: bool, label: dict, car_id: int) -> str:
    tag = "PRECO-BAIXOU-" if drop else ""
    stem = _slug("-".join(p for p in (label["marca"], label["modelo"], str(label["ano"] or "")) if p))
    return f"{seq:02d}-{tag}{stem}-{car_id}.png"


def weekly_pack(conn, today: date | None = None) -> dict:
    """Stories de todos os carros à venda com foto. Quedas de preço vêm primeiro.

    Não gera PNG. Cada item traz `story_url` para baixar um story por vez.
    """
    today = today or db.now().date()
    drops = _open_drops(conn)
    ready, skipped = [], []
    for row in _rows(conn):
        if not _for_sale(row):
            continue
        if not row["photo_url"]:
            skipped.append({"id": row["id"], "nome": row["name"], "motivo": "sem foto principal"})
            continue
        label = _label(row)
        alert = drops.get(row["id"])
        ready.append({
            "row": row,
            "label": label,
            "alert": alert,
            "entrada": _entry(row),
        })
    ready.sort(key=lambda item: (
        0 if item["alert"] is not None else 1,
        -(db.from_iso(item["alert"]["created_at"]).timestamp() if item["alert"] is not None else 0),
        -(item["entrada"].toordinal() if item["entrada"] else 0),
        -item["row"]["id"],
    ))
    stories = []
    for seq, item in enumerate(ready, start=1):
        row, label, alert = item["row"], item["label"], item["alert"]
        drop = alert is not None
        stories.append({
            "ordem": seq,
            "id": row["id"],
            "nome": row["name"],
            "nome_curto": label["curto"],
            "modelo": label["modelo"],
            "ano": label["ano"],
            "arquivo": _filename(seq, drop, label, row["id"]),
            "preco_baixou": drop,
            "preco_anterior_centavos": alert["old_price_cents"] if drop else None,
            "preco_atual_centavos": row["price_cents"],
            "story_url": f"/api/carros/{row['id']}/story.png",
        })
    mensagem = _weekly_message(today, stories, skipped)
    return {
        "gerado_em": db.now().isoformat(),
        "data": today.isoformat(),
        "total": len(stories),
        "mensagem": mensagem,
        "stories": stories,
        "sem_foto": skipped,
    }


def _weekly_message(today: date, stories: list[dict], skipped: list[dict]) -> str:
    lines = [
        f"Stories da semana — {today.strftime('%d/%m/%Y')}",
        f"{len(stories)} carros com foto",
        "",
    ]
    drops = [s for s in stories if s["preco_baixou"]]
    if drops:
        lines.append("Preço baixou:")
        for story in drops:
            lines.append(
                f"• {story['nome_curto']}: {brl(story['preco_anterior_centavos'])} → {brl(story['preco_atual_centavos'])}"
            )
    else:
        lines.append("Nenhum preço baixou.")
    if skipped:
        lines += ["", f"Sem foto ({len(skipped)}), fora do pacote:"]
        lines += [f"• {item['nome']}" for item in skipped]
    return "\n".join(lines).strip() + "\n"


STORY_PAUSA = timedelta(hours=48)


def daily_stories(conn, *, recentes: int = 3, antigos: int = 2, dias_minimo: int = 21,
                  today: date | None = None, excluir: set[int] | frozenset[int] = frozenset()) -> dict:
    """Mais novos à venda + alguns que já estão há tempo e já foram postados.

    O sorteio dos antigos usa a data do dia como semente (a mesma segunda devolve
    a mesma lista) e prefere quem está há mais tempo sem story (`ultimo_story` null
    ou mais antigo). Sem foto não entra, nem quem teve story nas últimas 48h
    (`STORY_PAUSA`): a cota é completada com os próximos. `excluir` pula ids.
    """
    today = today or db.now().date()
    posts: dict[int, str | None] = {}
    for item in conn.execute(
            """SELECT car_id, posted_at FROM car_posts WHERE kind = 'story' ORDER BY posted_at, id"""):
        posts[item["car_id"]] = db.from_iso(item["posted_at"]).isoformat()
    pausa_ate = db.now() - STORY_PAUSA
    pool = []
    for row in _rows(conn):
        if not _for_sale(row) or not row["photo_url"] or row["id"] in excluir:
            continue
        ultimo = posts.get(row["id"])
        if ultimo is not None and db.from_iso(ultimo) > pausa_ate:
            continue
        entrada = _entry(row)
        dias = max(0, (today - entrada).days) if entrada else 0
        pool.append({
            "row": row,
            "entrada": entrada,
            "dias": dias,
            "ultimo_story": posts.get(row["id"]),
            "label": _label(row),
        })
    pool.sort(key=lambda item: (item["entrada"] or date.min, item["row"]["id"]), reverse=True)
    chosen_ids = [item["row"]["id"] for item in pool[:recentes]]
    recent_items = pool[:recentes]
    candidates = [
        item for item in pool
        if item["row"]["id"] not in chosen_ids and item["row"]["posted"] and item["dias"] >= dias_minimo
    ]
    candidates.sort(key=lambda item: (item["ultimo_story"] is not None, item["ultimo_story"] or "", -item["dias"]))
    shortlist_n = max(antigos, min(len(candidates), max(antigos * 3, antigos)))
    shortlist = candidates[:shortlist_n]
    rng = random.Random(today.toordinal())
    if len(shortlist) > antigos:
        picked = rng.sample(shortlist, antigos)
        picked.sort(key=lambda item: (item["ultimo_story"] is not None, item["ultimo_story"] or ""))
    else:
        picked = shortlist
    stories = [_daily_item(item, "recente", i) for i, item in enumerate(recent_items, start=1)]
    stories += [_daily_item(item, "antigo", i) for i, item in enumerate(picked, start=len(stories) + 1)]
    return {
        "gerado_em": db.now().isoformat(),
        "data": today.isoformat(),
        "recentes": recentes,
        "antigos": antigos,
        "dias_minimo": dias_minimo,
        "stories": stories,
    }


def _daily_item(item, papel: str, ordem: int) -> dict:
    row, label = item["row"], item["label"]
    return {
        "ordem": ordem,
        "papel": papel,
        "id": row["id"],
        "nome": row["name"],
        "nome_curto": label["curto"],
        "entrada": item["entrada"].isoformat() if item["entrada"] else None,
        "dias_estoque": item["dias"],
        "postado": bool(row["posted"]),
        "ultimo_story": item["ultimo_story"],
        "arquivo": _filename(ordem, False, label, row["id"]),
        "story_url": f"/api/carros/{row['id']}/story.png",
    }
