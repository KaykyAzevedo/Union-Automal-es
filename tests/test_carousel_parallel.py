"""Carrossel de 10 fotos: filhos em paralelo, prepare_carousel sem publicar, e idempotência
(marca de publicação em andamento + registro gravado logo após o media_publish).
A Graph API é sempre mockada (httpx.MockTransport / FakeIG): nada aqui posta de verdade."""
from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from app import db
from app.services import instagram
from app.services.instagram import CAROUSEL_MAX, GraphAPIError, GraphTimeout
from test_bot_api import _auth, _posts, _seed_pending, bot_env, offline_render  # noqa: F401
from test_instagram import IG_TOKEN, _client, _publishes, ig_env  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent
URLS = [f"https://app.test/{i}.jpg" for i in range(1, CAROUSEL_MAX + 1)]


class Graph:
    """Graph API falsa e thread-safe. Conta concorrência e quantas consultas cada container teve."""

    def __init__(self, *, delay=0.05, rounds=2, status=None):
        self.lock = threading.Lock()
        self.delay = delay
        self.rounds = rounds  # consultas até FINISHED
        self.status = status or {}  # container → status_code fixo
        self.active = self.peak = 0
        self.polls: dict[str, int] = {}
        self.posts: list[dict] = []
        self.published: list[str] = []

    def __call__(self, request: httpx.Request):
        assert IG_TOKEN not in str(request.url) and IG_TOKEN not in request.content.decode()
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            return self._answer(request)
        finally:
            with self.lock:
                self.active -= 1

    def _answer(self, request):
        path = request.url.path
        if request.method == "POST" and path.endswith("/media_publish"):
            creation = parse_qs(request.content.decode())["creation_id"][0]
            with self.lock:
                self.published.append(creation)
            return httpx.Response(200, json={"id": "media-77"})
        if request.method == "POST" and path.endswith("/media"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            with self.lock:
                self.posts.append(form)
            if form.get("media_type") == "CAROUSEL":
                return httpx.Response(200, json={"id": "parent"})
            name = form["image_url"].rsplit("/", 1)[-1].split(".")[0]
            return httpx.Response(200, json={"id": f"child{name}"})
        if "status_code" in str(request.url):
            cid = path.rstrip("/").split("/")[-1]
            with self.lock:
                self.polls[cid] = self.polls.get(cid, 0) + 1
                n = self.polls[cid]
            code = self.status.get(cid) or ("FINISHED" if n >= self.rounds else "IN_PROGRESS")
            return httpx.Response(200, json={"status_code": code, "status": "detalhe", "id": cid})
        if "permalink" in str(request.url):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/X/"})
        return httpx.Response(500, json={"error": {"message": "inesperado"}})


def _children(graph):
    return [p for p in graph.posts if p.get("is_carousel_item") == "true"]


def test_ten_photos_create_and_poll_children_in_parallel():
    graph = Graph(delay=0.1)
    started = time.monotonic()
    with _client(graph, workers=10) as client:
        result = client.publish_carousel(URLS, "Legenda")
    elapsed = time.monotonic() - started
    assert result.media_id == "media-77" and result.permalink == "https://www.instagram.com/p/X/"
    assert graph.peak >= 5  # em série seria 1
    # em série: 10 criações + 20 consultas = 30 × 0,1 s; em paralelo ~2-3 rodadas de 0,1 s + pai
    assert elapsed < 1.5
    parent = next(p for p in graph.posts if p.get("media_type") == "CAROUSEL")
    assert parent["children"] == ",".join(f"child{i}" for i in range(1, 11))  # ordem dos slides
    assert parent["caption"] == "Legenda"
    assert all("caption" not in p for p in _children(graph))
    assert graph.published == ["parent"]
    assert all(graph.polls[f"child{i}"] == 2 for i in range(1, 11)) and graph.polls["parent"] == 2


def test_prepare_carousel_does_not_publish_and_returns_timings():
    graph = Graph(delay=0)
    with _client(graph) as client:
        creation_id, timings = client.prepare_carousel(URLS, "Legenda")
    assert creation_id == "parent"
    assert graph.published == []
    assert set(timings) >= {"criar_filhos", "filhos_prontos", "criar_carrossel", "carrossel_pronto", "total"}
    assert timings["filhos"] == 10
    assert all(isinstance(v, (int, float)) and v >= 0 for v in timings.values())


def test_child_error_fails_fast_without_waiting_or_publishing():
    graph = Graph(delay=0, rounds=10_000, status={"child4": "ERROR"})
    with _client(graph, children_timeout=60) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.publish_carousel(URLS, "x")
    assert "ERROR" in str(caught.value)
    assert graph.published == []
    assert not any(p.get("media_type") == "CAROUSEL" for p in graph.posts)
    assert max(graph.polls.values()) == 1  # uma rodada só: não esperou os outros


def test_children_timeout_does_not_publish():
    graph = Graph(delay=0, rounds=10_000)
    with _client(graph, children_timeout=0) as client:
        with pytest.raises(GraphTimeout) as caught:
            client.publish_carousel(URLS, "x")
    assert "Nada foi publicado" in str(caught.value)
    assert graph.published == [] and not any(p.get("media_type") == "CAROUSEL" for p in graph.posts)


def test_carousel_container_has_its_own_timeout():
    graph = Graph(delay=0, rounds=1, status={"parent": "IN_PROGRESS"})
    with _client(graph, children_timeout=60, carousel_timeout=0) as client:
        with pytest.raises(GraphTimeout):
            client.prepare_carousel(URLS, "x")
    assert graph.published == []


def test_child_creation_error_stops_before_parent():
    graph = Graph(delay=0)
    original = graph._answer

    def answer(request):
        if request.method == "POST" and b"7.jpg" in request.content:
            return httpx.Response(400, json={"error": {"message": "imagem inválida", "code": 9004}})
        return original(request)

    graph._answer = answer
    with _client(graph, sleep=lambda _s: None) as client:
        with pytest.raises(GraphAPIError):
            client.publish_carousel(URLS, "x")
    assert graph.published == [] and not any(p.get("media_type") == "CAROUSEL" for p in graph.posts)


# --- retentativa do filho quando a Meta não consegue baixar a imagem (9004 / 2207052) -------------

FETCH_ERROR = {"message": "Only photo or video can be accepted as media type.",
               "code": 9004, "error_subcode": 2207052, "type": "OAuthException"}


def _flaky_graph(failures: int, *, target=b"3.jpg", error=None, status=400):
    """Graph em que o POST do filho `target` falha `failures` vezes antes de funcionar."""
    graph = Graph(delay=0, rounds=1)
    original = graph._answer
    graph.attempts = 0

    def answer(request):
        if request.method == "POST" and request.url.path.endswith("/media") and target in request.content:
            with graph.lock:
                graph.attempts += 1
                n = graph.attempts
            if n <= failures:
                return httpx.Response(status, json={"error": error or FETCH_ERROR})
        return original(request)

    graph._answer = answer
    return graph


def test_graph_error_exposes_code_and_subcode():
    graph = _flaky_graph(1)
    with _client(graph) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.create_image_container("https://app.test/3.jpg", is_carousel_item=True)
    err = caught.value
    assert err.code == 9004 and err.subcode == 2207052 and err.http_status == 400
    assert err.media_fetch_failed
    assert not GraphAPIError("x", code=100).media_fetch_failed
    assert GraphAPIError("x", code="9004").media_fetch_failed
    assert GraphAPIError("x", code=1, subcode=2207052).media_fetch_failed


def test_child_fetch_error_is_retried_and_counted():
    graph = _flaky_graph(1)
    sleeps = []
    with _client(graph, sleep=sleeps.append) as client:
        creation_id, timings = client.prepare_carousel(URLS, "x")
    assert creation_id == "parent" and graph.published == []
    assert graph.attempts == 2
    assert sleeps.count(instagram.CHILD_RETRY_DELAY) == 1
    assert timings["retentativas"] == 1 and timings["filhos"] == 10
    parent = next(p for p in graph.posts if p.get("media_type") == "CAROUSEL")
    assert parent["children"] == ",".join(f"child{i}" for i in range(1, 11))  # ordem mantida


def test_subcode_alone_is_retried():
    error = {"message": "falhou ao baixar", "code": 1, "error_subcode": 2207052}
    graph = _flaky_graph(2, error=error)
    with _client(graph, sleep=lambda _s: None) as client:
        _creation, timings = client.prepare_carousel(URLS, "x")
    assert graph.attempts == 3 and timings["retentativas"] == 2


def test_no_retries_reported_as_zero():
    with _client(Graph(delay=0, rounds=1)) as client:
        _creation, timings = client.prepare_carousel(URLS, "x")
    assert timings["retentativas"] == 0


def test_persistent_fetch_error_gives_up_after_two_retries():
    graph = _flaky_graph(100)
    sleeps = []
    with _client(graph, sleep=sleeps.append) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.prepare_carousel(URLS, "x")
    assert caught.value.code == 9004
    assert graph.attempts == 1 + instagram.CHILD_RETRIES == 3
    assert sleeps.count(instagram.CHILD_RETRY_DELAY) == 2
    assert graph.published == [] and not any(p.get("media_type") == "CAROUSEL" for p in graph.posts)


def test_other_child_errors_are_not_retried():
    graph = _flaky_graph(1, error={"message": "parâmetro inválido", "code": 100})
    sleeps = []
    with _client(graph, sleep=sleeps.append) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.prepare_carousel(URLS, "x")
    assert caught.value.code == 100
    assert graph.attempts == 1 and sleeps == []
    assert not any(p.get("media_type") == "CAROUSEL" for p in graph.posts)


def test_http_error_without_graph_body_is_not_retried():
    graph = Graph(delay=0)
    original = graph._answer
    calls = []

    def answer(request):
        if request.method == "POST" and b"3.jpg" in request.content:
            calls.append(1)
            return httpx.Response(502, text="bad gateway")
        return original(request)

    graph._answer = answer
    with _client(graph, sleep=lambda _s: None) as client:
        with pytest.raises(GraphAPIError):
            client.prepare_carousel(URLS, "x")
    assert len(calls) == 1


def test_child_retry_respects_children_deadline():
    # prazo dos filhos menor que a espera da retentativa: falha na hora, sem dormir
    graph = _flaky_graph(1)
    sleeps = []
    with _client(graph, sleep=sleeps.append,
                 children_timeout=instagram.CHILD_RETRY_DELAY - 1) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.prepare_carousel(URLS, "x")
    assert caught.value.code == 9004
    assert graph.attempts == 1 and sleeps == []


def test_child_retry_stops_when_deadline_runs_out_between_attempts():
    # relógio falso: cada sleep avança o tempo; a 2ª retentativa já passaria do prazo
    now = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    graph = _flaky_graph(100)
    with _client(graph, sleep=sleep, clock=lambda: now[0],
                 children_timeout=instagram.CHILD_RETRY_DELAY * 1.5) as client:
        with pytest.raises(GraphAPIError):
            client.prepare_carousel(URLS, "x")
    assert graph.attempts == 2 and sleeps == [instagram.CHILD_RETRY_DELAY]


def test_timeouts_fit_vercel_max_duration():
    cfg = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    max_duration = cfg["functions"]["app/main.py"]["maxDuration"]
    assert max_duration == 300
    assert instagram.CAROUSEL_MAX == 10
    assert instagram.CHILDREN_POLL_TIMEOUT + instagram.CAROUSEL_POLL_TIMEOUT + 60 <= max_duration
    from app.services.ig_publish import INFLIGHT_TTL

    assert INFLIGHT_TTL > max_duration


# --- idempotência no publicar ----------------------------------------------------

def _inflight(conn):
    return list(conn.execute("SELECT car_id, kind, started_at FROM ig_publish_inflight"))


def test_record_written_before_permalink_and_marker_cleared(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    seen = {}

    def permalink(media_id):
        rows = list(conn.execute("SELECT ig_media_id FROM car_posts WHERE car_id = ? AND kind = 'feed'",
                                 (new_id,)))
        seen["rows"] = [r[0] for r in rows]
        seen["inflight"] = len(_inflight(conn))
        return "https://www.instagram.com/p/late/"

    ig_env.permalink = permalink
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["formato"] == "carrossel" and body["itens"] == 10  # padrão: 10 fotos, sem cortar para menos
    assert seen == {"rows": [body["ig_media_id"]], "inflight": 1}
    assert body["permalink"] == "https://www.instagram.com/p/late/"
    stored = conn.execute("SELECT permalink FROM car_posts WHERE car_id = ? AND kind = 'feed'",
                          (new_id,)).fetchone()[0]
    assert stored == "https://www.instagram.com/p/late/"
    assert _inflight(conn) == []
    [(kind, urls, _caption)] = _publishes(ig_env)
    assert kind == "carousel" and len(urls) == 10


def test_in_progress_marker_blocks_second_request(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    conn.execute("INSERT INTO ig_publish_inflight (car_id, kind, started_at) VALUES (?, 'feed', ?)",
                 (new_id, db.to_iso(db.now())))
    conn.commit()
    r = client.post(f"/api/instagram/publicar/{new_id}/feed?forcar=true", headers=_auth(), json={})
    assert r.status_code == 409
    assert r.json()["em_andamento"] is True and "andamento" in r.json()["detail"]
    assert _publishes(ig_env) == [] and ig_env.published == []
    # outro tipo do mesmo carro não fica bloqueado
    assert client.post(f"/api/instagram/publicar/{new_id}/story", headers=_auth(), json={}).status_code == 200


def test_stale_marker_expires(client, ig_env, car, conn, offline_render):
    from app.services.ig_publish import INFLIGHT_TTL

    new_id, _old = _seed_pending(car, conn)
    old = db.now() - timedelta(seconds=INFLIGHT_TTL + 5)
    conn.execute("INSERT INTO ig_publish_inflight (car_id, kind, started_at) VALUES (?, 'feed', ?)",
                 (new_id, db.to_iso(old)))
    conn.commit()
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={})
    assert r.status_code == 200, r.text
    assert _inflight(conn) == []


def test_ambiguous_media_publish_keeps_marker_so_retry_gets_409(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    ig_env.fail = GraphAPIError("falha de rede com a Graph API")  # sem http_status: pode ter postado
    ig_env.fail_on = "media_publish"
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={})
    assert r.status_code == 502 and "pode ter saído" in r.json()["detail"]
    assert len(_inflight(conn)) == 1 and _posts(conn, new_id) == []
    ig_env.fail = None
    retry = client.post(f"/api/instagram/publicar/{new_id}/feed?forcar=true", headers=_auth(), json={})
    assert retry.status_code == 409 and retry.json()["em_andamento"] is True
    assert len(ig_env.published) == 1  # o retry não chegou ao media_publish


def test_refused_media_publish_releases_marker(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    ig_env.fail = GraphAPIError("Graph API: recusado (código 100)", http_status=400, code=100)
    ig_env.fail_on = "media_publish"
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={})
    assert r.status_code == 502
    assert _inflight(conn) == [] and _posts(conn, new_id) == []
    ig_env.fail = None
    assert client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={}).status_code == 200


def test_error_before_publish_releases_marker(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    ig_env.fail = GraphTimeout("a mídia não ficou pronta a tempo. Nada foi publicado.")
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={})
    assert r.status_code == 504
    assert _inflight(conn) == [] and ig_env.published == []


def test_concurrent_requests_publish_once(client, ig_env, car, conn, offline_render):
    """Dois pedidos ao mesmo tempo: um publica, o outro recebe 409."""
    new_id, _old = _seed_pending(car, conn)
    gate = threading.Event()
    original = ig_env.prepare_carousel

    def slow_prepare(urls, caption):
        gate.wait(5)
        return original(urls, caption)

    ig_env.prepare_carousel = slow_prepare
    results = []

    def call():
        results.append(client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={}))

    first = threading.Thread(target=call)
    first.start()
    deadline = time.monotonic() + 5
    while not _inflight(conn) and time.monotonic() < deadline:
        time.sleep(0.01)
    call()
    gate.set()
    first.join(10)
    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]
    assert len(ig_env.published) == 1
    assert len([p for p in _posts(conn, new_id) if p["kind"] == "feed"]) == 1
