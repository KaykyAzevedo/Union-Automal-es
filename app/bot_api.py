"""API do bot (token próprio, sem sessão do painel).

Rotas sob /api/fila, /api/carros/, /api/alertas-preco/, /api/vendidos/ e
/api/instagram/ (publicar e status). O JPEG em /api/instagram/midia/ fica de fora:
a Meta baixa sem Bearer, e a URL vai assinada.
O middleware de login deixa essas rotas passarem; quem autoriza é o
`Authorization: Bearer <BOT_API_TOKEN>`. O token não abre o painel e o cookie
de sessão não abre a API. CRON_SECRET, APP_PASSWORD e STAFF_PASSWORD não servem,
exceto em GET /api/cron/stories-do-dia, que também aceita o CRON_SECRET.
"""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from . import db
from .services import bot
from .services.bot import PostError

MIN_TOKEN = 16
# Resposta máxima de uma função na Vercel (Hobby). Abaixo disso o ZIP ainda cabe.
VERCEL_BODY_LIMIT = 4_500_000

router = APIRouter()


_BOT_EXACT = ("/api/fila", "/api/pacote-stories", "/api/stories-do-dia", "/api/instagram/status",
              "/api/cron/stories-do-dia", "/api/instagram/preco-baixou", "/api/instagram/publicar-preco-baixou",
              "/api/instagram/backfill-posts", "/api/pacote-stories.zip")
_BOT_PREFIXES = ("/api/fila/", "/api/pacote-stories/", "/api/stories-do-dia/",
                 "/api/carros/", "/api/alertas-preco/", "/api/vendidos/",
                 "/api/instagram/publicar/", "/api/stories-auto/",
                 "/api/instagram/preco-baixou/", "/api/instagram/marcar-vendido/")


def is_bot_api(path: str) -> bool:
    return path in _BOT_EXACT or path.startswith(_BOT_PREFIXES)


def _banned_secrets() -> set[str]:
    return {value for value in (
        os.environ.get("APP_PASSWORD"),
        os.environ.get("STAFF_PASSWORD"),
        os.environ.get("CRON_SECRET"),
    ) if value}


def token_problem() -> str | None:
    """None se BOT_API_TOKEN está utilizável. Senão a mensagem do 503, sem revelar o segredo."""
    token = os.environ.get("BOT_API_TOKEN") or ""
    if not token:
        return "BOT_API_TOKEN não configurado"
    if len(token) < MIN_TOKEN:
        return "BOT_API_TOKEN precisa ter 16 caracteres ou mais"
    if token in _banned_secrets():
        return "BOT_API_TOKEN não pode ser igual a APP_PASSWORD, STAFF_PASSWORD ou CRON_SECRET"
    return None


def configured_token() -> str | None:
    return None if token_problem() else os.environ["BOT_API_TOKEN"]


def bearer_matches(header: str | None, secret: str) -> bool:
    expected = f"Bearer {secret}".encode()
    given = (header or "").encode()
    if len(given) != len(expected):
        return False
    return hmac.compare_digest(given, expected)


def request_authorized(request: Request) -> bool:
    secret = configured_token()
    return bool(secret) and bearer_matches(request.headers.get("authorization"), secret)


def cron_or_bot(request: Request) -> None:
    """Vercel Cron manda o CRON_SECRET. O bot também pode disparar o mesmo GET."""
    header = request.headers.get("authorization")
    cron = os.environ.get("CRON_SECRET") or ""
    if cron and bearer_matches(header, cron):
        return
    problem = token_problem()
    if problem is None and bearer_matches(header, os.environ["BOT_API_TOKEN"]):
        return
    if not cron and problem:
        raise HTTPException(status_code=503, detail="CRON_SECRET ou BOT_API_TOKEN não configurado")
    raise HTTPException(status_code=401, detail="não autorizado")


def require_bot(request: Request) -> None:
    problem = token_problem()
    if problem:
        raise HTTPException(status_code=503, detail=problem)
    if not bearer_matches(request.headers.get("authorization"), os.environ["BOT_API_TOKEN"]):
        raise HTTPException(status_code=401, detail="não autorizado")


class PostadoIn(BaseModel):
    tipo: str
    data: str | None = None


class QuandoIn(BaseModel):
    data: str | None = None


def _guard_vercel_size(response: Response) -> Response:
    """Na Vercel, ZIP grande estoura o limite da plataforma e o cliente vê um erro opaco.
    Devolve 413 com o caminho dos slides, que cabem um a um."""
    body = getattr(response, "body", None)
    if db.is_vercel() and isinstance(body, (bytes, bytearray)) and len(body) > VERCEL_BODY_LIMIT:
        return JSONResponse(
            {"ok": False, "error": "arquivo maior que 4,5 MB, limite da Vercel. "
             "Baixe os slides em /api/carros/{id}/encarte/{n}.png (n começa em 1 = 01.png) "
             "e a legenda em /api/carros/{id}/legenda.txt."},
            status_code=413,
        )
    return response


@router.get("/api/fila", dependencies=[Depends(require_bot)])
def api_fila(conn=Depends(db.get_conn)):
    return bot.daily_queue(conn)


@router.post("/api/carros/{car_id}/postado", dependencies=[Depends(require_bot)])
def api_postado(car_id: int, body: PostadoIn, conn=Depends(db.get_conn)):
    try:
        kind = bot.normalize_kind(body.tipo)
        when = bot.parse_posted_at(body.data)
    except PostError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = bot.mark_car_posted(conn, car_id, kind, when=when, origin="api")
    if result is None:
        raise HTTPException(status_code=404, detail="Carro não encontrado")
    return result


def _alert_when(body: QuandoIn | None):
    try:
        return bot.parse_posted_at(body.data if body else None)
    except PostError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/alertas-preco/{alert_id}/postado", dependencies=[Depends(require_bot)])
def api_preco_postado(alert_id: int, body: QuandoIn | None = Body(default=None), conn=Depends(db.get_conn)):
    result = bot.mark_price_flag(conn, alert_id, "postado", _alert_when(body))
    if result is None:
        raise HTTPException(status_code=404, detail="Alerta não encontrado")
    return result


@router.post("/api/alertas-preco/{alert_id}/artes-atualizadas", dependencies=[Depends(require_bot)])
def api_preco_artes(alert_id: int, body: QuandoIn | None = Body(default=None), conn=Depends(db.get_conn)):
    result = bot.mark_price_flag(conn, alert_id, "artes", _alert_when(body))
    if result is None:
        raise HTTPException(status_code=404, detail="Alerta não encontrado")
    return result


@router.post("/api/alertas-preco/{alert_id}/tratado", dependencies=[Depends(require_bot)])
def api_preco_tratado(alert_id: int, body: QuandoIn | None = Body(default=None), conn=Depends(db.get_conn)):
    """Os dois status (post do novo preço e artes). Sai da fila quando os dois existem."""
    result = bot.treat_price_alert(conn, alert_id, _alert_when(body))
    if result is None:
        raise HTTPException(status_code=404, detail="Alerta não encontrado")
    return result


@router.get("/api/pacote-stories", dependencies=[Depends(require_bot)])
def api_pacote_stories(conn=Depends(db.get_conn)):
    from .services.pack import weekly_pack

    return weekly_pack(conn)


def pack_story_response(conn, car_id: int, download: bool = False) -> Response:
    """Story do pacote (JPEG, preço atual, selo BAIXOU). 404 se o carro não está no pacote
    (vendido, sem foto ou inexistente)."""
    from .services.pack import pack_item, story_jpeg

    item = pack_item(conn, car_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Carro fora do pacote (vendido, sem foto ou inexistente)")
    disposition = "attachment" if download else "inline"
    return Response(story_jpeg(conn, item), media_type="image/jpeg", headers={
        "Cache-Control": "private, max-age=120",
        "Content-Disposition": f'{disposition}; filename="{item["arquivo_pacote"]}"',
    })


def pack_zip_response(conn, parte: int | None) -> Response:
    from .services.pack import pack_zip

    try:
        data, name = pack_zip(conn, parte)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response = Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    body_limit = VERCEL_BODY_LIMIT
    if db.is_vercel() and len(data) > body_limit:
        return JSONResponse(
            {"ok": False, "error": "arquivo maior que 4,5 MB, limite da Vercel. "
             "Baixe por partes: /api/pacote-stories.zip?parte=1, 2, ... (lista em /api/pacote-stories → zip.partes)."},
            status_code=413)
    return response


@router.get("/api/pacote-stories/whatsapp.txt", dependencies=[Depends(require_bot)])
def api_pacote_whatsapp(conn=Depends(db.get_conn)):
    from fastapi.responses import PlainTextResponse

    from .services.pack import weekly_pack

    return PlainTextResponse(weekly_pack(conn)["whatsapp"], media_type="text/plain; charset=utf-8")


@router.get("/api/pacote-stories/{car_id}.jpg", dependencies=[Depends(require_bot)])
def api_pacote_story(car_id: int, conn=Depends(db.get_conn)):
    return pack_story_response(conn, car_id, download=True)


@router.get("/api/pacote-stories.zip", dependencies=[Depends(require_bot)])
def api_pacote_zip(parte: int | None = None, conn=Depends(db.get_conn)):
    return pack_zip_response(conn, parte)


class StoriesAutoConfigIn(BaseModel):
    ativo: bool | None = None
    recentes: int | None = None
    antigos: int | None = None


@router.get("/api/stories-auto/config", dependencies=[Depends(require_bot)])
def api_stories_auto_config_get(conn=Depends(db.get_conn)):
    from .services.stories_auto import get_config

    return get_config(conn)


@router.post("/api/stories-auto/config", dependencies=[Depends(require_bot)])
def api_stories_auto_config_post(body: StoriesAutoConfigIn | None = Body(default=None),
                                 conn=Depends(db.get_conn)):
    from .services.stories_auto import set_config

    data = body or StoriesAutoConfigIn()
    try:
        return set_config(conn, ativo=data.ativo, recentes=data.recentes, antigos=data.antigos)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/stories-auto/log", dependencies=[Depends(require_bot)])
def api_stories_auto_log(limite: int = 20, conn=Depends(db.get_conn)):
    from .services.stories_auto import list_log

    try:
        return {"log": list_log(conn, limite)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cron/stories-do-dia")
def api_cron_stories_do_dia(request: Request, simular: bool = False, conn=Depends(db.get_conn)):
    """10:00 UTC no vercel.json (7h em Brasília). Mudar o horário é editar esse arquivo."""
    from .services.stories_auto import run_stories_auto

    cron_or_bot(request)
    return run_stories_auto(conn, request, simular=simular)


@router.get("/api/stories-do-dia", dependencies=[Depends(require_bot)])
def api_stories_do_dia(recentes: int = 3, antigos: int = 2, dias_minimo: int = 21,
                       conn=Depends(db.get_conn)):
    if not (0 <= recentes <= 20 and 0 <= antigos <= 20 and 0 <= dias_minimo <= 365):
        raise HTTPException(status_code=400, detail="recentes e antigos: 0 a 20; dias_minimo: 0 a 365")
    from .services.pack import daily_stories

    return daily_stories(conn, recentes=recentes, antigos=antigos, dias_minimo=dias_minimo)


@router.post("/api/vendidos/{alert_id}/tratado", dependencies=[Depends(require_bot)])
def api_vendido_tratado(alert_id: int, conn=Depends(db.get_conn)):
    if not bot.treat_sold_alert(conn, alert_id):
        raise HTTPException(status_code=404, detail="Aviso de vendido não encontrado")
    return {"ok": True, "alerta_id": alert_id, "tratado": True}


def _files():
    # Import tardio: bot_api é carregado pelo auth durante a subida do main.
    from . import main as panel

    return panel


@router.get("/api/carros/{car_id}/encarte.zip", dependencies=[Depends(require_bot)])
def api_encarte_zip(car_id: int, photos: str | None = None, price: str | None = None,
                    adj_cover: str | None = None, conn=Depends(db.get_conn)):
    return _guard_vercel_size(_files().encarte_zip(car_id, photos, price, adj_cover, conn))


@router.get("/api/carros/{car_id}/encarte/{n}.png", dependencies=[Depends(require_bot)])
def api_encarte_slide(car_id: int, n: int, photos: str | None = None, price: str | None = None,
                      adj_cover: str | None = None, conn=Depends(db.get_conn)):
    """Slide 1 = 01.png (a capa). O editor numera do zero; aqui o número é o do arquivo."""
    if n < 1:
        raise HTTPException(status_code=404, detail="Slide inexistente")
    response = _files().encarte_slide(car_id, n - 1, photos, price, adj_cover, conn)
    response.headers["Content-Disposition"] = f'attachment; filename="{n:02d}.png"'
    return _guard_vercel_size(response)


@router.get("/api/carros/{car_id}/story.png", dependencies=[Depends(require_bot)])
def api_story(car_id: int, photos: str | None = None, price: str | None = None,
              adj_top: str | None = None, adj_int: str | None = None, conn=Depends(db.get_conn)):
    response = _files().encarte_story(car_id, photos, price, adj_top, adj_int, conn)
    disposition = response.headers.get("content-disposition", "")
    if disposition.startswith("inline;"):
        response.headers["Content-Disposition"] = "attachment;" + disposition[len("inline;"):]
    elif "filename=" not in disposition:
        response.headers["Content-Disposition"] = 'attachment; filename="story.png"'
    return _guard_vercel_size(response)


@router.get("/api/carros/{car_id}/legenda.txt", dependencies=[Depends(require_bot)])
def api_legenda(car_id: int, price: str | None = None, conn=Depends(db.get_conn)):
    response = _files().encarte_caption(car_id, price, conn)
    response.headers["Content-Disposition"] = 'attachment; filename="legenda.txt"'
    return response


@router.get("/api/carros/{car_id}/fotos.json", dependencies=[Depends(require_bot)])
def api_fotos(car_id: int, conn=Depends(db.get_conn)):
    """Quantas fotos o anúncio tem, para o bot pedir os slides 1..N sem adivinhar."""
    return _files().encarte_photos(car_id, conn)


class StoryEscolhaIn(BaseModel):
    topo: int | None = None
    interior: int | None = None
    fotos: list[int] | None = None


def _story_escolha_save(conn, car_id: int, body: StoryEscolhaIn | None):
    from .services.story_pick import indices_from_payload, save_story_choice

    data = body or StoryEscolhaIn()
    try:
        top, interior = indices_from_payload(data.topo, data.interior, data.fotos)
        ok = save_story_choice(conn, car_id, top, interior)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Carro não encontrado")
    return {"ok": True, "carro_id": car_id, "topo": top, "interior": interior}


def _story_escolha_clear(conn, car_id: int):
    from .services.story_pick import clear_story_choice

    if not clear_story_choice(conn, car_id):
        raise HTTPException(status_code=404, detail="Carro não encontrado")
    return {"ok": True, "carro_id": car_id, "escolha": None}


@router.post("/api/carros/{car_id}/story-escolha", dependencies=[Depends(require_bot)])
def api_story_escolha(car_id: int, body: StoryEscolhaIn | None = Body(default=None),
                      conn=Depends(db.get_conn)):
    """Grava a dupla do story (capa, painel). story.png sem ?photos= passa a usar isso."""
    return _story_escolha_save(conn, car_id, body)


@router.delete("/api/carros/{car_id}/story-escolha", dependencies=[Depends(require_bot)])
def api_story_escolha_limpar(car_id: int, conn=Depends(db.get_conn)):
    return _story_escolha_clear(conn, car_id)
