"""Carrossel BAIXOU O PREÇO no feed, a partir dos alertas de queda (preco_caiu[]).

Entram os carros com alerta aberto (`price_alerts.dismissed = 0`) ainda sem post do novo
preço (`posted_at` NULL, o `postado_novo_preco` da API), à venda (ativo, sem `sold_at`),
com foto e com o preço atual abaixo do antigo. Vários alertas abertos do mesmo carro viram
um slide: "de" = o maior preço antigo entre eles, "por" = o preço atual do carro.
Ordem: maior queda em centavos, depois maior queda em %, depois id. No máximo 10 slides.

A publicação reusa a do feed normal (ig_publish._graph_publish: filhos em paralelo,
polling, permalink) e a mesma marca em andamento (ig_publish_inflight, chave (0, 'baixou')).
Depois do post real: uma linha em car_posts por carro (campanha 'baixou', o mesmo
media_id/permalink/legenda) e `posted_at` nos alertas usados. Simular não grava nada.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from fastapi import HTTPException

from .. import db
from ..encarte.caption import CONTACT, FIXED_TAGS
from ..encarte.render import fmt_brand
from .bot import split_listing_name
from .instagram import CAROUSEL_MAX
from .sold import DEMO_PREFIX

log = logging.getLogger("union.instagram")

CAMPANHA = "baixou"
INFLIGHT_CAR = 0
INFLIGHT_KIND = "baixou"
HEADLINE = "🔻 BAIXOU O PREÇO!"
TAGS = ["#UnionVeiculos", "#BaixouOPreço"] + FIXED_TAGS
_ENGINE = re.compile(r"^\d+[.,]\d")


@dataclass
class Drop:
    car_id: int
    name: str
    brand: str
    old_cents: int
    new_cents: int
    alert_ids: list[int] = field(default_factory=list)
    since: str | None = None

    @property
    def drop_cents(self) -> int:
        return self.old_cents - self.new_cents

    @property
    def pct(self) -> float:
        return self.drop_cents * 100.0 / self.old_cents if self.old_cents else 0.0

    @property
    def label(self) -> str:
        return short_label(self.name, self.brand)


def short_label(name: str, brand: str | None) -> str:
    """'JAGUAR F-PACE 3.0 P340 ... 2022/2023' → 'Jaguar F-PACE 2023': marca, modelo até a
    motorização (no máximo 3 palavras) e o ano-modelo. Sem raspar o site."""
    parts = split_listing_name(name)
    words = []
    for word in (parts["modelo"] or "").split():
        if _ENGINE.match(word) or len(words) == 3:
            break
        words.append(word)
    text = " ".join(p for p in (fmt_brand(brand or ""), " ".join(words), str(parts["ano"] or "")) if p)
    return text or name


def candidates(conn) -> list[Drop]:
    rows = conn.execute(
        f"""SELECT a.id, a.car_id, a.old_price_cents, a.new_price_cents, a.created_at,
                   c.name, c.brand, c.price_cents
            FROM price_alerts a JOIN cars c ON c.id = a.car_id
            WHERE a.dismissed = 0 AND a.posted_at IS NULL
              AND c.active = 1 AND c.sold_at IS NULL AND c.photo_url IS NOT NULL
              AND c.external_id NOT LIKE '{DEMO_PREFIX}%'
            ORDER BY a.created_at, a.id"""
    ).fetchall()
    found: dict[int, Drop] = {}
    for row in rows:
        item = found.get(row["car_id"])
        current = row["price_cents"] if row["price_cents"] is not None else row["new_price_cents"]
        if item is None:
            item = found[row["car_id"]] = Drop(row["car_id"], row["name"], row["brand"] or "",
                                               row["old_price_cents"], current, since=row["created_at"])
        item.old_cents = max(item.old_cents, row["old_price_cents"])
        item.alert_ids.append(row["id"])
    drops = [d for d in found.values() if d.new_cents < d.old_cents]
    drops.sort(key=lambda d: (-d.drop_cents, -d.pct, d.car_id))
    return drops


def parse_fotos(value) -> list[int] | None:
    """`fotos`: ids de carro na ordem dos slides. Aceita '12,5,9' (query) ou [12, 5, 9] (JSON)."""
    if value is None:
        return None
    if isinstance(value, str):
        raw = [p.strip() for p in value.split(",") if p.strip()]
        if not raw:
            return None
        if not all(p.isascii() and p.isdigit() for p in raw):
            raise ValueError("fotos deve ser uma lista de ids de carro, ex.: 12,5,9")
        ids = [int(p) for p in raw]
    else:
        if any(isinstance(i, bool) or not isinstance(i, int) or i < 1 for i in value):
            raise ValueError("fotos deve ser uma lista de ids de carro, ex.: [12, 5, 9]")
        ids = list(value)
    if not ids:
        return None
    if len(ids) != len(set(ids)):
        raise ValueError("fotos tem carro repetido")
    if len(ids) > CAROUSEL_MAX:
        raise ValueError("o carrossel aceita no máximo 10 carros")
    return ids


def select(conn, fotos: list[int] | None) -> list[Drop]:
    """Sem `fotos`: as 10 maiores quedas. Com `fotos`: esses carros, nessa ordem (ValueError
    se algum não está na lista de candidatos)."""
    drops = candidates(conn)
    if fotos is None:
        return drops[:CAROUSEL_MAX]
    by_id = {d.car_id: d for d in drops}
    missing = [i for i in fotos if i not in by_id]
    if missing:
        raise ValueError("fora da lista do BAIXOU (vendido, sem queda aberta ou já postado): "
                         + ", ".join(str(i) for i in missing))
    return [by_id[i] for i in fotos]


def _money(cents: int) -> str:
    reais, cent = divmod(int(cents), 100)
    return "R$ " + f"{reais:,}".replace(",", ".") + f",{cent:02d}"


def build_caption(drops: list[Drop]) -> str:
    lines = [f"🚘 {d.label} — de {_money(d.old_cents)} por {_money(d.new_cents)}" for d in drops]
    intro = "Preço novo nesta oportunidade:" if len(drops) == 1 else "Preço novo nestas oportunidades:"
    blocks = [HEADLINE, intro + "\n\n" + "\n".join(lines),
              "Arraste para o lado para ver cada carro. Chama no WhatsApp e agende sua visita!" if len(drops) > 1
              else "Chama no WhatsApp e agende sua visita!",
              CONTACT, " ".join(TAGS)]
    return "\n\n".join(blocks)


def slide_payload(d: Drop, ordem: int, preview: str) -> dict:
    return {
        "ordem": ordem,
        "carro_id": d.car_id,
        "nome": d.name,
        "titulo": d.label,
        "preco_anterior_centavos": d.old_cents,
        "preco_novo_centavos": d.new_cents,
        "queda_centavos": d.drop_cents,
        "queda_pct": round(d.pct, 2),
        "alerta_ids": list(d.alert_ids),
        "preview_url": preview.format(id=d.car_id),
    }


def listing(conn, fotos=None, *, preview: str = "/api/instagram/preco-baixou/{id}.jpg") -> dict:
    drops = select(conn, parse_fotos(fotos))
    total = len(candidates(conn))
    return {
        "ok": True,
        "total_candidatos": total,
        "itens": len(drops),
        "formato": None if not drops else ("imagem" if len(drops) == 1 else "carrossel"),
        "slides": [slide_payload(d, i, preview) for i, d in enumerate(drops, start=1)],
        "legenda": build_caption(drops) if drops else None,
    }


def drop_for(conn, car_id: int) -> Drop:
    found = next((d for d in candidates(conn) if d.car_id == car_id), None)
    if found is None:
        raise HTTPException(404, "carro fora da lista do BAIXOU O PREÇO")
    return found


def render_jpeg(conn, car_id: int, old_cents: int, new_cents: int) -> bytes:
    """JPEG 1080x1350 do slide (o mesmo que a Meta baixa), foto = 1ª do anúncio."""
    import httpx

    from .. import main as panel
    from ..encarte.baixou import baixou_png
    from .ig_publish import ImageSpecError, _ratio_for, to_jpeg

    detail = panel._detail_or_502(panel._car_or_404(conn, car_id), conn)
    if not detail.photos:
        raise HTTPException(422, "Anúncio sem fotos")
    try:
        png = baixou_png(detail, detail.photos[0], old_cents, new_cents)
    except (httpx.HTTPError, OSError) as exc:
        log.warning("baixou jpeg car=%s falhou ao abrir a foto (%s)", car_id, type(exc).__name__)
        raise HTTPException(502, f"Falha ao baixar/abrir a foto: {exc}") from exc
    try:
        return to_jpeg(png, *_ratio_for("feed"))
    except ImageSpecError as exc:
        raise HTTPException(422, str(exc)) from exc


def _check_details(conn, drops: list[Drop]) -> None:
    """Cada carro ainda tem anúncio e foto (mesma checagem do publicar normal, via cache)."""
    from .. import main as panel
    from .ig_publish import PublishBlocked

    for d in drops:
        try:
            detail = panel._detail_or_502(panel._car_or_404(conn, d.car_id), conn)
        except HTTPException as exc:
            if exc.status_code == 410:
                raise PublishBlocked(409, f"{d.label} foi vendido ou saiu do site; atualize a lista",
                                     carro_id=d.car_id) from None
            raise
        if not detail.photos:
            raise PublishBlocked(422, f"{d.label}: anúncio sem fotos", carro_id=d.car_id)


def publish(conn, request, *, fotos=None, legenda: str | None = None, simular: bool, origin: str) -> dict:
    from .bot import mark_price_flag, record_ig_post
    from .ig_publish import (
        PublishBlocked,
        _Ambiguous,
        _cota,
        _graph_publish,
        _https_ok,
        _inflight_acquire,
        _inflight_release,
        _secret,
        baixou_image_url,
        build_client,
        config_problem,
        issue_exp,
        public_base,
    )
    from .instagram import GraphAPIError, InstagramNotConfigured

    try:
        drops = select(conn, parse_fotos(fotos))
    except ValueError as exc:
        raise PublishBlocked(400, str(exc)) from None
    if not drops:
        raise PublishBlocked(404, "nenhum carro com preço baixado esperando post")
    _check_details(conn, drops)
    if legenda is None:
        caption = build_caption(drops)
    else:
        caption = legenda.replace("\r\n", "\n").replace("\r", "\n")
        if len(caption) > 2200:
            raise PublishBlocked(400, "legenda passa de 2200 caracteres")
    secret = _secret()
    exp = issue_exp()
    base = public_base(request)
    urls = [baixou_image_url(base, secret, d.car_id, d.old_cents, d.new_cents, exp) for d in drops]
    formato = "imagem" if len(drops) == 1 else "carrossel"
    slides = [slide_payload(d, i, "/api/instagram/preco-baixou/{id}.jpg") for i, d in enumerate(drops, start=1)]
    body = {"ok": True, "tipo": "feed", "campanha": CAMPANHA, "formato": formato, "itens": len(drops),
            "carros": [d.car_id for d in drops], "slides": slides, "legenda": caption}
    ig_ready = config_problem() is None
    if simular:
        cota = None
        if ig_ready:
            try:
                with build_client() as client:
                    cota = _cota(client.publishing_limit())
            except (GraphAPIError, InstagramNotConfigured) as exc:
                log.warning("baixou simular: leitura da cota falhou (%s)", type(exc).__name__)
        return {**body, "simulado": True, "postado": False, "imagens": urls, "cota": cota}
    if not ig_ready:
        raise PublishBlocked(503, config_problem() or "Instagram não configurado")
    if any(not _https_ok(url) for url in urls):
        raise PublishBlocked(422, "a URL pública da imagem precisa ser https para o Instagram")
    if not _inflight_acquire(conn, INFLIGHT_CAR, INFLIGHT_KIND):
        raise PublishBlocked(409, "publicação do BAIXOU O PREÇO já em andamento; tente de novo em alguns minutos",
                             tipo="feed", campanha=CAMPANHA, em_andamento=True)
    keep_marker = False
    try:
        # outro pedido pode ter postado entre a lista e a marca
        posted = [i for d in drops for i in d.alert_ids if conn.execute(
            "SELECT posted_at FROM price_alerts WHERE id = ?", (i,)).fetchone()["posted_at"]]
        if posted:
            raise PublishBlocked(409, "preço novo já postado para parte destes carros; atualize a lista",
                                 alerta_ids=posted)

        def record(media_id: str):
            rows = []
            for d in drops:
                saved = record_ig_post(conn, d.car_id, "feed", media_id, None, origin=origin, caption=caption,
                                       campanha=CAMPANHA, commit=False)
                if saved is not None:
                    rows.append(saved)
            conn.commit()
            when = db.now()
            for d in drops:
                for alert_id in d.alert_ids:
                    mark_price_flag(conn, alert_id, "postado", when)
            return rows

        saved, media_id, permalink, timings = _graph_publish(
            conn, INFLIGHT_CAR, "feed", urls, caption, story=False, slide_count=len(urls), origin=origin,
            record=record)
    except _Ambiguous as exc:
        keep_marker = True
        raise exc.blocked from None
    finally:
        if not keep_marker:
            _inflight_release(conn, INFLIGHT_CAR, INFLIGHT_KIND)
    log.info("instagram BAIXOU publicado carros=%s media=%s tempos=%s", body["carros"], media_id, timings)
    return {**body, "simulado": False, "postado": True, "ig_media_id": media_id, "permalink": permalink,
            "data": saved["data"], "origem": origin}
