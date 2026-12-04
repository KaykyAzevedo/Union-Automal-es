"""Pacote semanal e stories do dia.

O pacote semanal (substitui a pasta manual do Drive) sai sempre do estoque ATUAL: só
carros à venda (vendido sai sozinho), preço atual do banco, e três seções:
"Novos da semana" (entrada nos últimos 7 dias), "Baixou o preço" (queda nos últimos 7
dias ou alerta de preço caiu aberto) e "Demais carros". O manifesto é gerado na hora;
as artes usam o cache do story_png, cuja chave leva o preço atual e o antigo (preço
mudou ou carro vendeu = outra arte / fora da lista).

Limites da Vercel (4,5 MB por resposta, 300 s): cada story do pacote sai em JPEG de até
PACK_JPEG_MAX (~0,85 MB) e o ZIP é dividido em partes de STORIES_PER_PART stories
(5 × 0,85 MB < 4,5 MB). O painel monta o ZIP inteiro no navegador baixando um story
por vez; o bot baixa parte a parte (`/api/pacote-stories.zip?parte=N`).
"""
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


def _filename(seq: int, drop: bool, label: dict, car_id: int, ext: str = "png") -> str:
    tag = "PRECO-BAIXOU-" if drop else ""
    stem = _slug("-".join(p for p in (label["marca"], label["modelo"], str(label["ano"] or "")) if p))
    return f"{seq:02d}-{tag}{stem}-{car_id}.{ext}"


NEW_DAYS = 7
SECTIONS = (
    ("novos", "Novos da semana", "1 - Novos da semana", "🆕"),
    ("baixou", "Baixou o preço", "2 - Baixou o preço", "🔻"),
    ("demais", "Demais carros", "3 - Demais carros", "🚘"),
)
STORIES_PER_PART = 5
PACK_JPEG_MAX = 850_000


def _recent_drops(conn, today: date) -> dict[int, dict]:
    """Queda por carro: alerta aberto OU criado nos últimos NEW_DAYS dias. `old` = o maior preço
    antigo entre eles; `created_at` = o alerta mais recente (ordem da lista)."""
    since = today - timedelta(days=NEW_DAYS - 1)
    found: dict[int, dict] = {}
    for row in conn.execute(
            """SELECT car_id, old_price_cents, created_at, dismissed FROM price_alerts ORDER BY created_at, id"""):
        created = db.from_iso(row["created_at"])
        if row["dismissed"] and (created is None or created.astimezone(db.TZ).date() < since):
            continue
        item = found.setdefault(row["car_id"], {"old": row["old_price_cents"], "created_at": row["created_at"]})
        item["old"] = max(item["old"], row["old_price_cents"])
        item["created_at"] = row["created_at"]
    return found


def _is_new(row, entrada: date | None, today: date) -> bool:
    if entrada is None or (row["in_baseline"] and not row["listed_at"]):
        return False  # registro inicial sem data do site: entrada real desconhecida
    return entrada >= today - timedelta(days=NEW_DAYS - 1)


def _reais(cents: int | None) -> str:
    if cents is None:
        return "consulte"
    return "R$ " + f"{int(cents) // 100:,}".replace(",", ".")


def weekly_pack(conn, today: date | None = None) -> dict:
    """Stories de todos os carros à venda com foto, no preço atual, em três seções.

    Não gera imagem. `stories` (lista plana, compatível): quedas primeiro, depois do mais novo
    para o mais antigo. `secoes`: a mesma lista agrupada (novos, baixou, demais); um carro novo
    que já baixou fica em "Baixou o preço". Cada item traz `story_url` (o story.png de sempre) e
    `story_jpg_url` (o do pacote: preço atual e selo BAIXOU quando caiu).
    """
    today = today or db.now().date()
    drops = _recent_drops(conn, today)
    ready, skipped = [], []
    for row in _rows(conn):
        if not _for_sale(row):
            continue
        if not row["photo_url"]:
            skipped.append({"id": row["id"], "nome": row["name"], "motivo": "sem foto principal"})
            continue
        drop = drops.get(row["id"])
        if drop is not None and not (row["price_cents"] is not None and row["price_cents"] < drop["old"]):
            drop = None  # preço voltou a subir (ou sumiu): sem selo
        entrada = _entry(row)
        secao = "baixou" if drop is not None else ("novos" if _is_new(row, entrada, today) else "demais")
        ready.append({"row": row, "label": _label(row), "alert": drop, "entrada": entrada, "secao": secao})
    ready.sort(key=lambda item: (
        0 if item["alert"] is not None else 1,
        -(db.from_iso(item["alert"]["created_at"]).timestamp() if item["alert"] is not None else 0),
        -(item["entrada"].toordinal() if item["entrada"] else 0),
        -item["row"]["id"],
    ))
    counters = {key: 0 for key, *_ in SECTIONS}
    folders = {key: folder for key, _t, folder, _e in SECTIONS}
    stories = []
    for seq, item in enumerate(ready, start=1):
        row, label, alert = item["row"], item["label"], item["alert"]
        drop = alert is not None
        counters[item["secao"]] += 1
        stories.append({
            "ordem": seq,
            "id": row["id"],
            "nome": row["name"],
            "nome_curto": label["curto"],
            "modelo": label["modelo"],
            "ano": label["ano"],
            "arquivo": _filename(seq, drop, label, row["id"]),
            "secao": item["secao"],
            "pasta": folders[item["secao"]],
            "arquivo_pacote": _filename(counters[item["secao"]], drop, label, row["id"], "jpg"),
            "entrada": item["entrada"].isoformat() if item["entrada"] else None,
            "preco_baixou": drop,
            "preco_anterior_centavos": alert["old"] if drop else None,
            "preco_atual_centavos": row["price_cents"],
            "story_url": f"/api/carros/{row['id']}/story.png",
            "story_jpg_url": f"/api/pacote-stories/{row['id']}.jpg",
        })
    secoes = []
    for key, title, folder, emoji in SECTIONS:
        items = [s for s in stories if s["secao"] == key]
        if key != "baixou":
            items.sort(key=lambda s: (s["entrada"] or "", s["id"]), reverse=True)
        else:
            items.sort(key=lambda s: (-(s["preco_anterior_centavos"] - (s["preco_atual_centavos"] or 0)), s["id"]))
        secoes.append({"chave": key, "titulo": title, "pasta": folder, "emoji": emoji, "total": len(items),
                       "stories": items})
    # numeração do arquivo dentro da pasta segue a ordem da seção
    for secao in secoes:
        for n, story in enumerate(secao["stories"], start=1):
            story["arquivo_pacote"] = re.sub(r"^\d+", f"{n:02d}", story["arquivo_pacote"])
    ordered = [s for secao in secoes for s in secao["stories"]]
    parts = [ordered[i:i + STORIES_PER_PART] for i in range(0, len(ordered), STORIES_PER_PART)]
    mensagem = _weekly_message(today, stories, skipped)
    return {
        "gerado_em": db.now().isoformat(),
        "data": today.isoformat(),
        "total": len(stories),
        "mensagem": mensagem,
        "whatsapp": whatsapp_text(today, secoes),
        "stories": stories,
        "secoes": secoes,
        "zip": {
            "stories_por_parte": STORIES_PER_PART,
            "partes": [{"parte": n, "url": f"/api/pacote-stories.zip?parte={n}", "ids": [s["id"] for s in part]}
                       for n, part in enumerate(parts, start=1)],
        },
        "sem_foto": skipped,
    }


def whatsapp_text(today: date, secoes: list[dict]) -> str:
    """Lista para o WhatsApp, nas mesmas seções, com o preço atual e o contato da loja."""
    from ..encarte.caption import CONTACT

    lines = [f"🚗 *Estoque Union Veículos* — {today.strftime('%d/%m/%Y')}"]
    for secao in secoes:
        if not secao["stories"]:
            continue
        lines += ["", f"{secao['emoji']} *{secao['titulo']}*"]
        for story in secao["stories"]:
            if story["preco_baixou"]:
                lines.append(f"• {story['nome_curto']} — de ~{_reais(story['preco_anterior_centavos'])}~ "
                             f"por *{_reais(story['preco_atual_centavos'])}*")
            else:
                lines.append(f"• {story['nome_curto']} — {_reais(story['preco_atual_centavos'])}")
    lines += ["", CONTACT]
    return "\n".join(lines) + "\n"


def pack_item(conn, car_id: int, today: date | None = None) -> dict | None:
    pack = weekly_pack(conn, today)
    return next((s for s in pack["stories"] if s["id"] == car_id), None)


def story_jpeg(conn, item: dict) -> bytes:
    """Story do pacote em JPEG: preço atual do banco e, se caiu, o selo BAIXOU. Fotos = a
    escolha salva do Editor ou a heurística (a mesma do story.png)."""
    import io

    import httpx
    from fastapi import HTTPException
    from PIL import Image

    from .. import main as panel
    from ..encarte.render import story_png

    car = panel._car_or_404(conn, item["id"])
    detail = panel._detail_or_502(car, conn)
    if item["preco_atual_centavos"] is not None:
        from dataclasses import replace

        detail = replace(detail, price_cents=item["preco_atual_centavos"])
    url_top, url_int = panel._story_urls(detail, None, conn, car.id)
    try:
        png = story_png(detail, url_top, url_int, old_price_cents=item["preco_anterior_centavos"])
    except (httpx.HTTPError, OSError) as exc:
        raise HTTPException(502, f"Falha ao baixar/abrir a foto: {exc}") from exc
    image = Image.open(io.BytesIO(png)).convert("RGB")
    for quality in (85, 78, 70, 62, 55):
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality, optimize=True)
        if buf.tell() <= PACK_JPEG_MAX:
            break
    return buf.getvalue()


def pack_zip(conn, parte: int | None = None, today: date | None = None, render=None) -> tuple[bytes, str]:
    """ZIP com as pastas "1 - Novos da semana", "2 - Baixou o preço", "3 - Demais carros" e
    whatsapp.txt. `parte` (1-based) = só aquele pedaço de STORIES_PER_PART stories (cabe na
    Vercel); sem `parte`, tudo (local). ValueError se a parte não existe."""
    import zipfile
    from io import BytesIO

    render = render or story_jpeg
    pack = weekly_pack(conn, today)
    ordered = [s for secao in pack["secoes"] for s in secao["stories"]]
    name = f"stories-semana-{pack['data']}"
    if parte is not None:
        total = max(1, -(-len(ordered) // STORIES_PER_PART))
        if not 1 <= parte <= total:
            raise ValueError(f"parte inválida: 1 a {total}")
        ordered = ordered[(parte - 1) * STORIES_PER_PART: parte * STORIES_PER_PART]
        name += f"-parte-{parte}-de-{total}"
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:  # JPEG já é comprimido
        for story in ordered:
            zf.writestr(f"{story['pasta']}/{story['arquivo_pacote']}", render(conn, story))
        if parte in (None, 1):
            zf.writestr("whatsapp.txt", pack["whatsapp"].encode("utf-8"))
    return buf.getvalue(), name + ".zip"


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
