"""Anúncio sumiu (detalhe 404 / "Este veículo já foi vendido"): marca vendido na hora, devolve 410
e o cron dos stories puxa o próximo elegível. HTTP sempre mockado: nada aqui abre a rede."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app import db
from app.encarte import source
from app.scraper import ListingGone, ScraperError
from app.scraper.detail import scrape_detail, says_sold
from app.services.pack import daily_stories
from test_bot_api import _auth, _seed_pending, bot_env, offline_render  # noqa: F401
from test_instagram import ig_env  # noqa: F401
from test_stories_auto import _stories

REAL_GET_DETAIL = source.get_detail  # offline_render troca get_detail; aqui queremos o real
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TRACKER = "https://www.unionrioveiculos.com.br/Veiculo/tracker-1.0-turbo-flex-ltz-automatico-flex-2026/5575766/detalhes"
SOLD_PAGE = "<html><body><h1>Ops!</h1><p>Este ve&iacute;culo j&aacute; foi <b>VENDIDO</b>.</p></body></html>"


def _client(handler, follow=True):
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=follow)


# --- scraper ------------------------------------------------------------------

def test_detail_404_is_listing_gone_without_retry():
    hits = []

    def handler(request):
        hits.append(request.url.path)
        return httpx.Response(404, text="not found")

    with pytest.raises(ListingGone):
        scrape_detail(TRACKER, _client(handler))
    assert len(hits) == 1


@pytest.mark.parametrize("text", [
    SOLD_PAGE,
    "<p>este veiculo ja foi vendido</p>",
    "<div>ESTE   VEÍCULO\n JÁ FOI VENDIDO</div>",
])
def test_detail_says_sold_is_listing_gone(text):
    assert says_sold(text)
    with pytest.raises(ListingGone):
        scrape_detail(TRACKER, _client(lambda r: httpx.Response(200, text=text)))


def test_normal_detail_page_is_not_sold():
    html = (FIXTURES / "detail_tracker_5575766.html").read_text(encoding="utf-8")
    assert not says_sold(html)
    assert not says_sold("<p>carro vendido por nós com garantia</p>")


@pytest.mark.parametrize("status", [500, 502, 503, 403])
def test_server_errors_are_not_listing_gone(status):
    with pytest.raises(ScraperError) as caught:
        scrape_detail(TRACKER, _client(lambda r: httpx.Response(status)))
    assert not isinstance(caught.value, ListingGone)


@pytest.mark.parametrize("exc", [httpx.ConnectError("x"), httpx.ReadTimeout("x"), httpx.ConnectTimeout("x")])
def test_network_errors_are_not_listing_gone(exc):
    def handler(request):
        raise exc

    with pytest.raises(ScraperError) as caught:
        scrape_detail(TRACKER, _client(handler))
    assert not isinstance(caught.value, ListingGone)


def test_parse_error_is_not_listing_gone():
    with pytest.raises(ScraperError) as caught:
        scrape_detail(TRACKER, _client(lambda r: httpx.Response(200, text="<html><p>layout novo</p></html>")))
    assert not isinstance(caught.value, ListingGone)


# --- get_detail marca vendido -----------------------------------------------------

def _car_row(conn, car_id):
    return conn.execute("SELECT active, sold_at FROM cars WHERE id = ?", (car_id,)).fetchone()


def _sold_alerts(conn, car_id):
    return conn.execute("SELECT COUNT(*) FROM sold_alerts WHERE car_id = ?", (car_id,)).fetchone()[0]


@pytest.fixture
def scrape_as(monkeypatch, conn):
    """scrape por external_id: valor = exceção a levantar (ou None = TRACKER_SAMPLE)."""
    behaviour: dict[str, Exception | None] = {}

    def fake(car):
        exc = behaviour.get(car.external_id)
        if exc is not None:
            raise exc
        return source.TRACKER_SAMPLE

    source.clear_cache(conn)
    monkeypatch.setattr(source, "_scrape", fake)
    monkeypatch.setattr(source, "get_detail", REAL_GET_DETAIL)
    yield behaviour
    source.clear_cache(conn)


def test_listing_gone_marks_sold_and_cancels_ticket(client, conn, car, scrape_as):
    from app.services.queries import get_car

    new_id, old_id = _seed_pending(car, conn)
    pending = conn.execute("SELECT COUNT(*) FROM tickets WHERE car_id = ? AND status = 'pending'",
                           (new_id,)).fetchone()[0]
    assert pending == 1
    scrape_as["2"] = ListingGone("404")
    with pytest.raises(ListingGone):
        REAL_GET_DETAIL(get_car(conn, new_id), conn)
    row = _car_row(conn, new_id)
    assert row["active"] == 0 and row["sold_at"]
    assert _sold_alerts(conn, new_id) == 1
    assert conn.execute("SELECT status FROM tickets WHERE car_id = ?", (new_id,)).fetchone()[0] == "cancelled"
    # de novo: idempotente, não duplica o aviso
    with pytest.raises(ListingGone):
        REAL_GET_DETAIL(get_car(conn, new_id), conn)
    assert _sold_alerts(conn, new_id) == 1
    assert _car_row(conn, old_id)["active"] == 1
    # sai da fila dos stories
    ids = [s["id"] for s in daily_stories(conn, recentes=5, antigos=5)["stories"]]
    assert new_id not in ids and old_id in ids


def test_reappearing_in_listing_reactivates(conn, car, scrape_as):
    from app.services.queries import get_car
    from app.services.sync import run_poll

    new_id, _old = _seed_pending(car, conn)
    scrape_as["2"] = ListingGone("404")
    with pytest.raises(ListingGone):
        REAL_GET_DETAIL(get_car(conn, new_id), conn)
    assert _car_row(conn, new_id)["active"] == 0
    run_poll(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=10_000_000),
                    car("2", "CHEVROLET TRACKER 1.0 TURBO 2024", price=12_000_000)])
    row = _car_row(conn, new_id)
    assert row["active"] == 1 and row["sold_at"] is None


@pytest.mark.parametrize("exc", [ScraperError("HTTP 503"), ScraperError("timeout"), ScraperError("sem título")])
def test_other_scraper_errors_do_not_mark_sold(client, conn, car, scrape_as, exc):
    new_id, _old = _seed_pending(car, conn)
    scrape_as["2"] = exc
    r = client.get(f"/encarte/{new_id}/photos.json")
    assert r.status_code == 502
    row = _car_row(conn, new_id)
    assert row["active"] == 1 and row["sold_at"] is None and _sold_alerts(conn, new_id) == 0


def test_routes_answer_410_and_mark_sold(client, conn, car, scrape_as):
    new_id, _old = _seed_pending(car, conn)
    scrape_as["2"] = ListingGone("diz vendido")
    r = client.get(f"/encarte/{new_id}/photos.json")
    assert r.status_code == 410
    assert "vendido/anúncio removido" in r.json()["detail"]
    assert _car_row(conn, new_id)["active"] == 0


def test_simulated_publish_also_marks_sold(client, bot_env, conn, car, scrape_as):
    new_id, _old = _seed_pending(car, conn)
    scrape_as["2"] = ListingGone("404")
    r = client.post(f"/api/instagram/publicar/{new_id}/story?simular=true", headers=_auth(), json={})
    assert r.status_code == 410
    assert _car_row(conn, new_id)["active"] == 0


# --- cron dos stories -----------------------------------------------------------

def _config(client, recentes=1, antigos=0):
    assert client.post("/api/stories-auto/config", headers=_auth(),
                       json={"ativo": True, "recentes": recentes, "antigos": antigos}).status_code == 200


def test_cron_replaces_sold_car_with_next_eligible(client, bot_env, ig_env, offline_render, conn, car, scrape_as):
    new_id, old_id = _seed_pending(car, conn)
    _config(client)
    assert [s["id"] for s in daily_stories(conn, recentes=1, antigos=0)["stories"]] == [new_id]
    scrape_as["2"] = ListingGone("404")
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["erros"] == [{"id": new_id, "erro": "vendido/anúncio removido"}]
    assert body["publicados"] == [{"id": old_id, "media_id": "media-1"}]
    assert _stories(conn, new_id) == [] and len(_stories(conn, old_id)) == 1
    assert _car_row(conn, new_id)["active"] == 0
    log = client.get("/api/stories-auto/log?limite=1", headers=_auth()).json()["log"][0]
    assert log["erros"] == [{"id": new_id, "erro": "vendido/anúncio removido"}]


def test_cron_simulated_replaces_sold_car(client, bot_env, offline_render, conn, car, scrape_as):
    new_id, old_id = _seed_pending(car, conn)
    _config(client)
    scrape_as["2"] = ListingGone("diz vendido")
    body = client.get("/api/cron/stories-do-dia?simular=true", headers=_auth()).json()
    assert body["simulado"] is True
    assert body["erros"] == [{"id": new_id, "erro": "vendido/anúncio removido"}]
    assert body["publicados"] == [{"id": old_id, "media_id": None}]


def test_cron_transient_error_does_not_pull_replacement(client, bot_env, ig_env, offline_render, conn, car,
                                                       scrape_as):
    new_id, old_id = _seed_pending(car, conn)
    _config(client)
    scrape_as["2"] = ScraperError("HTTP 503")
    body = client.get("/api/cron/stories-do-dia", headers=_auth()).json()
    assert body["publicados"] == []
    assert len(body["erros"]) == 1 and body["erros"][0]["id"] == new_id
    assert "Falha ao ler o anúncio" in body["erros"][0]["erro"]
    assert _car_row(conn, new_id)["active"] == 1
    assert _stories(conn, old_id) == []


def test_sold_flag_leaves_daily_queue(conn, car):
    new_id, old_id = _seed_pending(car, conn)
    from app.services.sold import mark_gone

    assert mark_gone(conn, new_id, db.to_iso(db.now())) is True
    assert mark_gone(conn, new_id, db.to_iso(db.now())) is False
    ids = [s["id"] for s in daily_stories(conn, recentes=5, antigos=5)["stories"]]
    assert ids == [old_id]
