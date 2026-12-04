"""Publica um carro no Instagram e marca `car_posts` quando a Graph API confirma.

A imagem que a Meta baixa é a mesma arte do editor (feed 1080×1350, story
1080×1920), em JPEG, numa URL assinada com HMAC. O segredo é o BOT_API_TOKEN.
A URL expira em 15 minutos e não leva o token.

`simular=True` monta as URLs e, se as variáveis do Instagram existirem, só lê a
cota. Não cria container e não marca postado.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import logging
import os
import time
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException
from PIL import Image

from .. import db
from .instagram import (
    CAROUSEL_MAX,
    GraphAPIError,
    GraphTimeout,
    InstagramNotConfigured,
    PublishingLimit,
    build_client,
    config_problem,
)

log = logging.getLogger("union.instagram")

MEDIA_TTL = 15 * 60
JPEG_LIMIT = 4_500_000  # o menor entre o Instagram (8 MB) e o corpo da função na Vercel
FEED_RATIO_MIN = 4 / 5
FEED_RATIO_MAX = 1.91
STORY_RATIO = 9 / 16
RATIO_SLOP = 0.005
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "testserver"}


class PublishBlocked(Exception):
    def __init__(self, status: int, detail: str, **extra):
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.extra = extra


class ImageSpecError(Exception):
    pass


def _secret() -> str:
    from ..bot_api import configured_token, token_problem

    secret = configured_token()
    if not secret:
        raise PublishBlocked(503, token_problem() or "BOT_API_TOKEN não configurado")
    return secret


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def _feed_payload(car_id: int, index: int, photos: str, price: str, adj: str, exp: int) -> str:
    return f"v1\nfeed\n{car_id}\n{index}\n{photos}\n{price}\n{adj}\n{exp}"


def _story_payload(car_id: int, photos: str, price: str, adj_top: str, adj_int: str, exp: int) -> str:
    return f"v1\nstory\n{car_id}\n{photos}\n{price}\n{adj_top}\n{adj_int}\n{exp}"


def _baixou_payload(car_id: int, old: str, new: str, exp: int) -> str:
    return f"v1\nbaixou\n{car_id}\n{old}\n{new}\n{exp}"


def _sig_ok(secret: str, payload: str, sig: str | None) -> bool:
    if not isinstance(sig, str) or len(sig) != 64:
        return False
    return hmac.compare_digest(_sign(secret, payload), sig.lower())


def _exp_ok(exp: int, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if exp < now - 30:
        return False
    if exp > now + MEDIA_TTL + 60:
        return False
    return True


def issue_exp(now: float | None = None) -> int:
    now = time.time() if now is None else now
    return int(now) + MEDIA_TTL


def feed_link_ok(car_id: int, index: int, photos: str, price: str, adj: str,
                 exp: int, sig: str | None, *, secret: str, now: float | None = None) -> bool:
    if index < 0 or not _exp_ok(exp, now):
        return False
    return _sig_ok(secret, _feed_payload(car_id, index, photos, price, adj, exp), sig)


def story_link_ok(car_id: int, photos: str, price: str, adj_top: str, adj_int: str,
                  exp: int, sig: str | None, *, secret: str, now: float | None = None) -> bool:
    if not _exp_ok(exp, now):
        return False
    return _sig_ok(secret, _story_payload(car_id, photos, price, adj_top, adj_int, exp), sig)


def baixou_link_ok(car_id: int, old: str, new: str, exp: int, sig: str | None, *, secret: str,
                   now: float | None = None) -> bool:
    if not _exp_ok(exp, now):
        return False
    return _sig_ok(secret, _baixou_payload(car_id, old, new, exp), sig)


def baixou_image_url(base: str, secret: str, car_id: int, old_cents: int, new_cents: int, exp: int) -> str:
    """Slide BAIXOU O PREÇO: os dois preços vão assinados na URL (a Meta baixa exatamente o planejado)."""
    old, new = str(old_cents), str(new_cents)
    payload = _baixou_payload(car_id, old, new, exp)
    query = _query({"exp": str(exp), "old": old, "new": new}, secret, payload)
    return f"{base}/api/instagram/midia/baixou/{car_id}.jpg?{query}"


def _query(pairs: dict[str, str], secret: str, payload: str) -> str:
    items = [(key, value) for key, value in pairs.items() if value != ""]
    items.append(("sig", _sign(secret, payload)))
    return urlencode(items)


def feed_image_url(base: str, secret: str, car_id: int, index: int, photos: str, price: str,
                   adj: str, exp: int) -> str:
    payload = _feed_payload(car_id, index, photos, price, adj, exp)
    query = _query({"exp": str(exp), "photos": photos, "price": price, "adj": adj}, secret, payload)
    return f"{base}/api/instagram/midia/{car_id}/feed/{index}.jpg?{query}"


def story_image_url(base: str, secret: str, car_id: int, photos: str, price: str,
                    adj_top: str, adj_int: str, exp: int) -> str:
    payload = _story_payload(car_id, photos, price, adj_top, adj_int, exp)
    query = _query(
        {"exp": str(exp), "photos": photos, "price": price, "adj_top": adj_top, "adj_int": adj_int},
        secret, payload,
    )
    return f"{base}/api/instagram/midia/{car_id}/story.jpg?{query}"


def _host_allowed(name: str) -> bool:
    if name in _LOCAL_HOSTS:
        return True
    if name.endswith(".vercel.app") and name.count(".") >= 2:
        return True
    configured = os.environ.get("APP_URL") or os.environ.get("UNION_PANEL_URL") or ""
    if configured and "://" not in configured:
        configured = "https://" + configured
    host = (urlsplit(configured).hostname or "").lower()
    return bool(host) and name == host


_INTERNAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


def _configured_public_url() -> str:
    """APP_URL/UNION_PANEL_URL se não for local; senão o domínio que a Vercel injeta. "" se nada."""
    from .notify import app_url

    if os.environ.get("APP_URL") or os.environ.get("UNION_PANEL_URL"):
        url = app_url()
        if (urlsplit(url).hostname or "").lower() not in _INTERNAL_HOSTS | _LOCAL_HOSTS:
            return url
    for key in ("VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_URL"):
        value = (os.environ.get(key) or "").strip().rstrip("/")
        if value:
            return value if "://" in value else "https://" + value
    return ""


def public_base(request) -> str:
    """Host desta requisição, para a Meta baixar a imagem no mesmo deploy (preview inclusive).

    Usa a URL pública configurada (_configured_public_url) em vez do host quando:
    - o host é interno (localhost);
    - é o cron da Vercel (header x-vercel-cron ou User-Agent "vercel-cron/...");
    - VERCEL_ENV == "production", ou o host é o VERCEL_URL do deploy: essas URLs
      específicas ficam atrás da Deployment Protection (302 para o SSO), e a Meta
      não consegue baixar a imagem.
    Em preview (host *.vercel.app que não é o VERCEL_URL) segue valendo o host da requisição.
    """
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        proto = "https"
    name = (urlsplit("//" + host).hostname or "").lower() if host else ""
    user_agent = (request.headers.get("user-agent") or "").strip().lower()
    is_cron = bool(request.headers.get("x-vercel-cron")) or user_agent.startswith("vercel-cron")
    deployment = (os.environ.get("VERCEL_URL") or "").strip().rstrip("/")
    deployment_name = (urlsplit(deployment if "://" in deployment else "//" + deployment).hostname or "").lower()
    is_production = (os.environ.get("VERCEL_ENV") or "").strip().lower() == "production"
    if (name in _INTERNAL_HOSTS or is_cron or is_production
            or (deployment_name and name == deployment_name)):
        configured = _configured_public_url()
        if configured:
            return configured
    if name.endswith(".vercel.app"):
        proto = "https"
    if host and _host_allowed(name):
        return f"{proto}://{host}"
    from .notify import app_url

    return app_url()


def _blank(value: str | None) -> str:
    return (value or "").strip()


def parse_exp(value: str | None) -> int | None:
    raw = _blank(value)
    if not raw.isdigit():
        return None
    return int(raw)


def to_jpeg(png: bytes, ratio_min: float, ratio_max: float) -> bytes:
    """PNG da arte → JPEG baseline dentro da proporção do Instagram e de 4,5 MB."""
    try:
        image = Image.open(io.BytesIO(png))
    except OSError as exc:
        raise ImageSpecError("não foi possível abrir a arte") from exc
    if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", rgba.size, (255, 255, 255))
        flat.paste(rgba, mask=rgba.getchannel("A"))
        image = flat
    else:
        image = image.convert("RGB")
    width, height = image.size
    if width < 320 or height < 320:
        raise ImageSpecError("imagem pequena demais para o Instagram")
    ratio = width / height
    if not (ratio_min - RATIO_SLOP) <= ratio <= (ratio_max + RATIO_SLOP):
        raise ImageSpecError(f"proporção {ratio:.3f} fora do aceito pelo Instagram")
    for quality in (88, 80, 72, 64, 56):
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality, optimize=True, progressive=False)
        data = buf.getvalue()
        if len(data) <= JPEG_LIMIT and data.startswith(b"\xff\xd8"):
            return data
    raise ImageSpecError("JPEG maior que 4,5 MB, limite da Vercel")


def _ratio_for(kind: str) -> tuple[float, float]:
    if kind == "story":
        return STORY_RATIO - 0.02, STORY_RATIO + 0.02
    return FEED_RATIO_MIN, FEED_RATIO_MAX


def render_feed_jpeg(conn, car_id: int, index: int, photos: str | None, price: str | None,
                     adj: str | None) -> bytes:
    from .. import main as panel

    detail = panel._with_price(panel._detail_or_502(panel._car_or_404(conn, car_id), conn), price or None)
    urls = panel._chosen_urls(detail, photos or None)
    if not 0 <= index < len(urls):
        raise HTTPException(404, "Slide inexistente")
    cover_adj = panel.parse_adj(adj, "adj") if _blank(adj) else None
    png = panel._png(detail, urls[index], index == 0, cover_adj)
    try:
        return to_jpeg(png, *_ratio_for("feed"))
    except ImageSpecError as exc:
        raise HTTPException(422, str(exc)) from exc


def render_story_jpeg(conn, car_id: int, photos: str | None, price: str | None,
                      adj_top: str | None, adj_int: str | None) -> bytes:
    import httpx

    from .. import main as panel
    from ..encarte.render import story_png

    detail = panel._with_price(panel._detail_or_502(panel._car_or_404(conn, car_id), conn), price or None)
    url_top, url_int = panel._story_urls(detail, photos or None)
    top = panel.parse_adj(adj_top, "adj_top") if _blank(adj_top) else None
    interior = panel.parse_adj(adj_int, "adj_int") if _blank(adj_int) else None
    try:
        png = story_png(detail, url_top, url_int, top, interior)
    except (httpx.HTTPError, OSError) as exc:
        log.warning("story jpeg car=%s falhou ao abrir a foto (%s)", car_id, type(exc).__name__)
        raise HTTPException(502, f"Falha ao baixar/abrir a foto: {exc}") from exc
    try:
        return to_jpeg(png, *_ratio_for("story"))
    except ImageSpecError as exc:
        raise HTTPException(422, str(exc)) from exc


def _already(conn, car, kind: str) -> PublishBlocked | None:
    from .bot import post_marks

    marks = post_marks(conn, car)
    if kind == "feed" and not marks["feed_marked"]:
        return None
    if kind == "story" and not marks["story_marked"]:
        return None
    return PublishBlocked(
        409,
        "feed já postado" if kind == "feed" else "story já postado",
        carro_id=car.id,
        tipo=kind,
        ig_media_id=marks["feed_media_id"] if kind == "feed" else marks["story_media_id"],
        permalink=marks["feed_permalink"] if kind == "feed" else marks["story_permalink"],
    )


def _indices(fotos: list[int] | None, *, story: bool) -> str | None:
    if fotos is None:
        return None
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in fotos):
        raise PublishBlocked(400, "fotos deve ser uma lista de índices, ex.: 0,3,4")
    if story:
        if len(fotos) != 2:
            raise PublishBlocked(400, "o story usa 2 fotos, ex.: [0, 6]")
        return f"{fotos[0]},{fotos[1]}"
    unique = list(dict.fromkeys(fotos))
    if not unique:
        raise PublishBlocked(400, "fotos não pode ser vazia")
    if len(unique) > CAROUSEL_MAX:
        raise PublishBlocked(400, "o carrossel aceita no máximo 10 fotos")
    return ",".join(str(item) for item in unique)


def _https_ok(url: str) -> bool:
    if url.startswith("https://"):
        return True
    host = (urlsplit(url).hostname or "").lower()
    return host in _LOCAL_HOSTS


def _cota(limit: PublishingLimit) -> dict:
    return {"usados": limit.used, "limite": limit.total, "janela_segundos": limit.duration}


def publish_car(conn, request, car_id: int, kind: str, *, origin: str, forcar: bool, simular: bool,
                legenda: str | None = None, fotos: list[int] | None = None, preco: str | None = None,
                adj_cover: str | None = None, adj_top: str | None = None, adj_int: str | None = None) -> dict:
    from ..encarte.caption import build_caption
    from .finance import valid_id
    from .queries import get_car

    if kind not in {"feed", "story"}:
        raise PublishBlocked(400, "tipo deve ser feed ou story")
    if not valid_id(car_id):
        raise HTTPException(404, "Carro não encontrado")
    car = get_car(conn, car_id)
    if car is None:
        raise HTTPException(404, "Carro não encontrado")
    # simular só monta as URLs. O registro inicial deixa o estoque inteiro "postado",
    # e a simulação precisa passar mesmo assim. Não grava car_posts.
    if not forcar and not simular:
        blocked = _already(conn, car, kind)
        if blocked is not None:
            raise blocked
    if not car.photo_url:
        raise HTTPException(422, "Anúncio sem fotos")

    from .. import main as panel

    detail = panel._with_price(panel._detail_or_502(car, conn), preco or None)
    if not detail.photos:
        raise HTTPException(422, "Anúncio sem fotos")
    price_cents = panel.parse_manual_price(preco)
    price_q = "" if price_cents is None else str(price_cents // 100)
    story = kind == "story"
    photos_q = _indices(fotos, story=story)
    cortado = False
    if story:
        if photos_q is None:
            from .story_pick import resolve_story_choice

            pick = resolve_story_choice(conn, car.id, detail.photos)
            photos_q = f"{pick.top},{pick.interior}"
        panel._story_urls(detail, photos_q)
        slide_count = 1
        formato = "story"
        caption = None
    else:
        if photos_q is None:
            total = len(detail.photos)
            cortado = total > CAROUSEL_MAX
            photos_q = ",".join(str(i) for i in range(min(CAROUSEL_MAX, total)))
        chosen = panel._chosen_urls(detail, photos_q)
        slide_count = len(chosen)
        formato = "imagem" if slide_count == 1 else "carrossel"
        if legenda is None:
            caption = build_caption(detail)
        else:
            caption = legenda.replace("\r\n", "\n").replace("\r", "\n")
            if len(caption) > 2200:
                raise PublishBlocked(400, "legenda passa de 2200 caracteres")
    adj_cover_q = _blank(adj_cover)
    adj_top_q = _blank(adj_top)
    adj_int_q = _blank(adj_int)
    if adj_cover_q:
        panel.parse_adj(adj_cover_q, "adj_cover")
    if adj_top_q:
        panel.parse_adj(adj_top_q, "adj_top")
    if adj_int_q:
        panel.parse_adj(adj_int_q, "adj_int")

    secret = _secret()
    exp = issue_exp()
    base = public_base(request)
    if story:
        image_urls = [story_image_url(base, secret, car.id, photos_q, price_q, adj_top_q, adj_int_q, exp)]
    else:
        image_urls = [
            feed_image_url(base, secret, car.id, index, photos_q, price_q, adj_cover_q, exp)
            for index in range(slide_count)
        ]
    foto_ids = [int(part) for part in photos_q.split(",")]
    ig_ready = config_problem() is None
    if simular:
        cota = None
        if ig_ready:
            try:
                with build_client() as client:
                    cota = _cota(client.publishing_limit())
            except (GraphAPIError, InstagramNotConfigured) as exc:
                log.warning("instagram simular car=%s: leitura da cota falhou (%s)", car.id, type(exc).__name__)
                cota = None
        return {
            "ok": True,
            "simulado": True,
            "postado": False,
            "carro_id": car.id,
            "tipo": kind,
            "formato": formato,
            "itens": slide_count,
            "fotos": foto_ids,
            "cortado": cortado,
            "legenda": caption,
            "imagens": image_urls,
            "cota": cota,
        }
    if not ig_ready:
        raise PublishBlocked(503, config_problem() or "Instagram não configurado")
    if any(not _https_ok(url) for url in image_urls):
        raise PublishBlocked(422, "a URL pública da imagem precisa ser https para o Instagram")
    if not _inflight_acquire(conn, car.id, kind):
        raise PublishBlocked(
            409,
            f"publicação de {kind} deste carro já em andamento; tente de novo em alguns minutos",
            carro_id=car.id, tipo=kind, em_andamento=True,
        )
    # True = o media_publish pode ter postado e o registro não foi gravado: a marca fica até
    # vencer (INFLIGHT_TTL), para um retry não postar de novo
    keep_marker = False
    try:
        if not forcar:  # outro pedido pode ter postado entre o _already lá em cima e o marcador
            blocked = _already(conn, car, kind)
            if blocked is not None:
                raise blocked
        saved, media_id, permalink, timings = _graph_publish(
            conn, car.id, kind, image_urls, caption, story=story, slide_count=slide_count, origin=origin)
    except _Ambiguous as exc:
        keep_marker = True
        raise exc.blocked from None
    finally:
        if not keep_marker:
            _inflight_release(conn, car.id, kind)

    log.info("instagram publicado car=%s tipo=%s media=%s tempos=%s", car.id, kind, media_id, timings)
    return {
        "ok": True,
        "simulado": False,
        "carro_id": car.id,
        "tipo": kind,
        "formato": formato,
        "itens": slide_count,
        "fotos": foto_ids,
        "cortado": cortado,
        "ig_media_id": media_id,
        "permalink": permalink,
        "postado": True,
        "data": saved["data"],
        "origem": origin,
        "id": saved["id"],
    }


INFLIGHT_TTL = 330  # s: maxDuration da função (300, vercel.json) + folga


class _Ambiguous(Exception):
    """Falhou no media_publish ou logo depois: o post pode existir. Leva o PublishBlocked."""

    def __init__(self, blocked: PublishBlocked):
        super().__init__(blocked.detail)
        self.blocked = blocked


def _inflight_acquire(conn, car_id: int, kind: str) -> bool:
    """Marca (car_id, kind) como publicando. False se outro pedido marcou há menos de INFLIGHT_TTL."""
    now = db.now()
    stale = db.to_iso(now - timedelta(seconds=INFLIGHT_TTL))
    conn.execute("DELETE FROM ig_publish_inflight WHERE car_id = ? AND kind = ? AND started_at < ?",
                 (car_id, kind, stale))
    cur = conn.execute(
        """INSERT INTO ig_publish_inflight (car_id, kind, started_at) VALUES (?, ?, ?)
           ON CONFLICT (car_id, kind) DO NOTHING""",
        (car_id, kind, db.to_iso(now)),
    )
    conn.commit()
    return cur.rowcount == 1


def _inflight_release(conn, car_id: int, kind: str) -> None:
    try:
        conn.execute("DELETE FROM ig_publish_inflight WHERE car_id = ? AND kind = ?", (car_id, kind))
        conn.commit()
    except Exception:  # sem apagar, a marca só vence no INFLIGHT_TTL
        log.exception("instagram: falha ao liberar a marca de publicação car=%s tipo=%s", car_id, kind)


def _definitely_refused(exc: Exception) -> bool:
    """O media_publish voltou com erro HTTP da Graph API (não publicou). Rede/timeout/sem id: talvez."""
    return isinstance(exc, GraphAPIError) and exc.http_status is not None and exc.http_status >= 400


def _graph_publish(conn, car_id: int, kind: str, image_urls: list[str], caption: str | None, *,
                   story: bool, slide_count: int, origin: str, record=None):
    """Cota → container(s) prontos → media_publish → grava car_posts NA HORA → permalink.

    Devolve (registro, media_id, permalink, tempos). Erro antes do media_publish: PublishBlocked
    (nada foi postado). Erro no media_publish que pode ter postado, ou na gravação: _Ambiguous.

    `record(media_id)` grava o post e devolve a lista de linhas de car_posts (dicts com "id"),
    ou None se o carro sumiu. Padrão: uma linha do carro `car_id`, com a legenda publicada.
    O carrossel BAIXOU O PREÇO passa o seu (uma linha por carro do carrossel)."""
    from .bot import record_ig_post

    if record is None:
        def record(media_id: str):
            saved = record_ig_post(conn, car_id, kind, media_id, None, origin=origin, caption=caption)
            return None if saved is None else [saved]

    timings: dict = {}
    try:
        with build_client() as client:
            limit = client.publishing_limit()
            if limit.remaining < 1:
                hours = max(1, limit.duration // 3600)
                raise PublishBlocked(
                    429,
                    f"Limite de {limit.total} publicações em {hours}h atingido ({limit.used} usadas).",
                    cota=_cota(limit),
                )
            if story:
                creation_id = client.prepare_story(image_urls[0])
            elif slide_count == 1:
                creation_id = client.prepare_single(image_urls[0], caption)
            else:
                creation_id, timings = client.prepare_carousel(image_urls, caption)
            try:
                media_id = client.media_publish(creation_id)
            except (GraphAPIError, InstagramNotConfigured) as exc:
                if _definitely_refused(exc):
                    raise
                log.warning("instagram car=%s tipo=%s: media_publish sem resposta clara", car_id, kind)
                raise _Ambiguous(PublishBlocked(
                    502, f"{exc}. O post pode ter saído: confira o perfil antes de tentar de novo.",
                    carro_id=car_id, tipo=kind, em_andamento=True)) from None
            try:
                rows = record(media_id)
            except Exception:
                log.exception("instagram car=%s tipo=%s media=%s publicado, mas não gravou", car_id, kind, media_id)
                raise _Ambiguous(PublishBlocked(
                    500, f"publicado no Instagram (mídia {media_id}), mas não consegui gravar no painel",
                    carro_id=car_id, tipo=kind, ig_media_id=media_id)) from None
            if not rows:
                raise _Ambiguous(PublishBlocked(
                    404, "Carro não encontrado", carro_id=car_id, tipo=kind, ig_media_id=media_id))
            saved = rows[0]
            # GET /{media-id}?fields=permalink: falha vira None (o post já existe, não levanta)
            permalink = client.permalink(media_id)
    except (PublishBlocked, _Ambiguous):
        raise
    except GraphTimeout as exc:
        log.warning("instagram timeout car=%s tipo=%s", car_id, kind)
        raise PublishBlocked(504, str(exc)) from None
    except (GraphAPIError, InstagramNotConfigured) as exc:
        log.warning("instagram recusou car=%s tipo=%s: %s", car_id, kind, exc)
        raise PublishBlocked(502, str(exc)) from None
    if permalink is not None:
        for row in rows:
            conn.execute("UPDATE car_posts SET permalink = ? WHERE id = ?", (permalink, row["id"]))
            row["permalink"] = permalink
        conn.commit()
    return saved, media_id, permalink, timings


def status_payload() -> dict:
    """Leitura: username e cota. Nunca inclui o token."""
    version = "v21.0"
    try:
        from .instagram import graph_version

        version = graph_version()
    except InstagramNotConfigured:
        version = (os.environ.get("IG_GRAPH_VERSION") or "").strip() or version
    problem = config_problem()
    user = (os.environ.get("IG_USER_ID") or "").strip()
    body = {
        "ok": True,
        "configurado": problem is None,
        "username": None,
        "ig_user_id": user if user.isdigit() else None,
        "versao": version,
        "cota": None,
        "faltando": _missing_names(),
        "erro": None,
    }
    if problem:
        body["erro"] = problem
        return body
    try:
        with build_client() as client:
            body["username"] = client.username()
            body["cota"] = _cota(client.publishing_limit())
    except (GraphAPIError, InstagramNotConfigured) as exc:
        body["erro"] = str(exc)
        log.warning("instagram status falhou (%s)", type(exc).__name__)
    return body


def _missing_names() -> list[str]:
    missing = []
    if not (os.environ.get("IG_ACCESS_TOKEN") or "").strip():
        missing.append("IG_ACCESS_TOKEN")
    if not (os.environ.get("IG_USER_ID") or "").strip():
        missing.append("IG_USER_ID")
    return missing
