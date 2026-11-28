"""Rotas do Instagram: publicação (Bearer do bot) e JPEG público assinado.

A Meta baixa o JPEG sem o Bearer. Quem autoriza essa URL é o HMAC na query,
com expiração curta, chaveada pelo BOT_API_TOKEN. O token do Instagram não
aparece na URL, no JSON nem no log.
"""
from __future__ import annotations

import os

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from . import db
from .bot_api import require_bot
from .services.ig_publish import (
    PublishBlocked,
    feed_link_ok,
    parse_exp,
    publish_car,
    render_feed_jpeg,
    render_story_jpeg,
    status_payload,
    story_link_ok,
)

router = APIRouter()
NO_STORE = {"Cache-Control": "no-store"}
_LINK_ERROR = "link inválido ou expirado"


class PublicarIn(BaseModel):
    legenda: str | None = None
    fotos: list[int] | None = None
    preco: str | None = None
    adj_cover: str | None = None
    adj_top: str | None = None
    adj_int: str | None = None


def _safe(detail: str) -> str:
    for name in ("IG_ACCESS_TOKEN", "BOT_API_TOKEN"):
        secret = os.environ.get(name) or ""
        if secret and secret in detail:
            detail = detail.replace(secret, "[omitido]")
    return detail


def _blocked(exc: PublishBlocked) -> JSONResponse:
    payload = {"ok": False, "detail": _safe(exc.detail)}
    payload.update(exc.extra)
    return JSONResponse(payload, status_code=exc.status, headers=NO_STORE)


def run_publish(conn, request: Request, car_id: int, kind: str, body: PublicarIn | None, *,
                origin: str, forcar: bool, simular: bool):
    data = body or PublicarIn()
    try:
        payload = publish_car(
            conn, request, car_id, kind,
            origin=origin, forcar=forcar, simular=simular,
            legenda=data.legenda, fotos=data.fotos, preco=data.preco,
            adj_cover=data.adj_cover, adj_top=data.adj_top, adj_int=data.adj_int,
        )
    except PublishBlocked as exc:
        return _blocked(exc)
    return JSONResponse(payload, headers=NO_STORE)


def _hmac_secret() -> str:
    from .services.ig_publish import _secret

    try:
        return _secret()
    except PublishBlocked as exc:
        raise HTTPException(exc.status, _safe(exc.detail)) from None


def _jpeg(data: bytes) -> Response:
    return Response(data, media_type="image/jpeg", headers={
        "Cache-Control": "public, max-age=120",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Disposition": "inline",
    })


@router.get("/api/instagram/midia/{car_id}/feed/{index}.jpg")
def midia_feed(car_id: int, index: int, exp: str | None = None, photos: str | None = None,
               price: str | None = None, adj: str | None = None, sig: str | None = None,
               conn=Depends(db.get_conn)):
    secret = _hmac_secret()
    expires = parse_exp(exp)
    photos_q, price_q, adj_q = photos or "", price or "", adj or ""
    if expires is None or not feed_link_ok(
            car_id, index, photos_q, price_q, adj_q, expires, sig, secret=secret):
        raise HTTPException(400, _LINK_ERROR)
    return _jpeg(render_feed_jpeg(conn, car_id, index, photos_q or None, price_q or None, adj_q or None))


@router.get("/api/instagram/midia/{car_id}/story.jpg")
def midia_story(car_id: int, exp: str | None = None, photos: str | None = None,
                price: str | None = None, adj_top: str | None = None, adj_int: str | None = None,
                sig: str | None = None, conn=Depends(db.get_conn)):
    secret = _hmac_secret()
    expires = parse_exp(exp)
    photos_q, price_q = photos or "", price or ""
    top_q, int_q = adj_top or "", adj_int or ""
    if expires is None or not story_link_ok(
            car_id, photos_q, price_q, top_q, int_q, expires, sig, secret=secret):
        raise HTTPException(400, _LINK_ERROR)
    return _jpeg(render_story_jpeg(
        conn, car_id, photos_q or None, price_q or None, top_q or None, int_q or None))


@router.get("/api/instagram/status", dependencies=[Depends(require_bot)])
def api_instagram_status():
    payload = status_payload()
    if payload.get("erro"):
        payload["erro"] = _safe(str(payload["erro"]))
    return JSONResponse(payload, headers=NO_STORE)


@router.post("/api/instagram/publicar/{car_id}/feed", dependencies=[Depends(require_bot)])
def api_publicar_feed(car_id: int, request: Request, forcar: bool = False, simular: bool = False,
                      body: PublicarIn | None = Body(default=None), conn=Depends(db.get_conn)):
    return run_publish(conn, request, car_id, "feed", body, origin="api", forcar=forcar, simular=simular)


@router.post("/api/instagram/publicar/{car_id}/story", dependencies=[Depends(require_bot)])
def api_publicar_story(car_id: int, request: Request, forcar: bool = False, simular: bool = False,
                       body: PublicarIn | None = Body(default=None), conn=Depends(db.get_conn)):
    return run_publish(conn, request, car_id, "story", body, origin="api", forcar=forcar, simular=simular)
