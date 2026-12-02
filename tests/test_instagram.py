"""Publicação no Instagram. A Graph API é sempre mockada: nada aqui posta de verdade."""
from __future__ import annotations

import io
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from app import db
from app.services.instagram import (
    GraphAPIError,
    GraphTimeout,
    InstagramClient,
    PublishingLimit,
    PublishResult,
)
from app.services.ig_publish import feed_image_url, to_jpeg
from test_bot_api import TOKEN, _auth, _posted, _posts, _seed_pending, bot_env, offline_render  # noqa: F401

IG_TOKEN = "ig-segredo-que-nao-pode-vazar"
IG_USER = "17841406120669026"
USER = IG_USER


class FakeIG:
    def __init__(self):
        self.calls = []
        self.limit = PublishingLimit(used=0, total=50, duration=86400)
        self.fail = None
        self.fail_on = "publish"
        self.n = 0
        self.published = []  # creation_ids que chegaram ao media_publish

    def publishing_limit(self):
        self.calls.append("limit")
        if self.fail is not None and self.fail_on == "limit":
            raise self.fail
        return self.limit

    def username(self):
        self.calls.append("username")
        if self.fail is not None and self.fail_on == "username":
            raise self.fail
        return "union_veiculos"

    def _prepared(self, kind):
        if self.fail is not None and self.fail_on == "publish":
            raise self.fail
        return f"creation-{kind}"

    # publish_car usa prepare_* → media_publish → permalink; o media_publish é o que posta
    def prepare_single(self, url, caption):
        self.calls.append(("single", url, caption))
        return self._prepared("single")

    def prepare_carousel(self, urls, caption):
        self.calls.append(("carousel", list(urls), caption))
        return self._prepared("carousel"), {"total": 0.0}

    def prepare_story(self, url):
        self.calls.append(("story", url))
        return self._prepared("story")

    def media_publish(self, creation_id):
        self.published.append(creation_id)
        if self.fail is not None and self.fail_on == "media_publish":
            raise self.fail
        self.n += 1
        return f"media-{self.n}"

    def permalink(self, media_id):
        return f"https://www.instagram.com/p/code{media_id.split('-')[-1]}/"

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


@pytest.fixture
def ig_env(bot_env, monkeypatch):
    monkeypatch.setenv("IG_ACCESS_TOKEN", IG_TOKEN)
    monkeypatch.setenv("IG_USER_ID", IG_USER)
    fake = FakeIG()
    monkeypatch.setattr("app.services.ig_publish.build_client", lambda: fake)
    return fake


def _publishes(fake):
    return [call for call in fake.calls if isinstance(call, tuple)]


def _path_query(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + ("?" + parts.query if parts.query else "")


# --- cliente (httpx mockado, sem rede) ------------------------------------

def _client(handler, **kw):
    options = dict(poll_interval=0, poll_timeout=5)
    options.update(kw)
    return InstagramClient(
        token=IG_TOKEN, user_id=USER, version="v21.0",
        transport=httpx.MockTransport(handler), **options,
    )


def _assert_no_token(request: httpx.Request):
    assert request.headers["authorization"] == f"Bearer {IG_TOKEN}"
    blob = str(request.url) + request.content.decode()
    assert "access_token" not in blob
    assert IG_TOKEN not in str(request.url)
    assert IG_TOKEN not in request.content.decode()


def test_carousel_polls_children_then_publishes():
    seen = []
    polls = {}

    def handler(request: httpx.Request):
        _assert_no_token(request)
        path = request.url.path
        body = request.content.decode()
        seen.append((request.method, path, body))
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "media-9"})
        if path.endswith("/media") and request.method == "POST":
            # filhos são criados em paralelo: o id sai da URL (1.jpg → c1), o pai é c3
            form = parse_qs(body)
            if form.get("media_type") == ["CAROUSEL"]:
                return httpx.Response(200, json={"id": "c3"})
            name = form["image_url"][0].rsplit("/", 1)[-1].split(".")[0]
            return httpx.Response(200, json={"id": f"c{name}"})
        if "status_code" in str(request.url):
            cid = path.rstrip("/").split("/")[-1]
            polls[cid] = polls.get(cid, 0) + 1
            code = "IN_PROGRESS" if polls[cid] == 1 else "FINISHED"
            return httpx.Response(200, json={"status_code": code, "id": cid})
        if "permalink" in str(request.url):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/p/AbC/", "id": "media-9"})
        return httpx.Response(500, json={"error": {"message": "inesperado", "code": 1}})

    with _client(handler) as client:
        result = client.publish_carousel(
            ["https://app.test/1.jpg", "https://app.test/2.jpg"], "Legenda do carro",
        )
    assert result.media_id == "media-9"
    assert result.permalink == "https://www.instagram.com/p/AbC/"
    posts = [(method, path, parse_qs(body)) for method, path, body in seen if method == "POST"]
    children = sorted((item for item in posts if item[1].endswith("/media") and "is_carousel_item" in item[2]),
                      key=lambda item: item[2]["image_url"][0])
    parent = next(item for item in posts if item[1].endswith("/media") and "media_type" in item[2])
    assert children[0][2]["is_carousel_item"] == ["true"]
    assert "caption" not in children[0][2] and "media_type" not in children[0][2]
    assert children[1][2]["is_carousel_item"] == ["true"]
    assert parent[2]["media_type"] == ["CAROUSEL"]
    assert parent[2]["children"] == ["c1,c2"]
    assert parent[2]["caption"] == ["Legenda do carro"]
    assert "image_url" not in parent[2]
    publish = next(item for item in posts if item[1].endswith("/media_publish"))
    assert publish[2]["creation_id"] == ["c3"]
    # o publish só acontece depois que os dois filhos e o pai ficaram FINISHED
    assert set(polls) == {"c1", "c2", "c3"} and list(polls)[-1] == "c3"
    assert all(count == 2 for count in polls.values())
    publish_at = next(i for i, (method, path, _body) in enumerate(seen) if path.endswith("/media_publish"))
    assert sum(1 for method, path, _body in seen[:publish_at] if "status_code" in path or method == "GET") == 6


def test_story_and_single_image_shapes():
    def script(media_type=None):
        seen = []

        def handler(request: httpx.Request):
            _assert_no_token(request)
            path = request.url.path
            body = request.content.decode()
            seen.append((request.method, path, parse_qs(body)))
            if path.endswith("/media_publish"):
                return httpx.Response(200, json={"id": "media-1"})
            if path.endswith("/media"):
                return httpx.Response(200, json={"id": "c1"})
            if "status_code" in str(request.url):
                return httpx.Response(200, json={"status_code": "FINISHED"})
            if "permalink" in str(request.url):
                return httpx.Response(200, json={"permalink": "https://www.instagram.com/stories/union_veiculos/1/"})
            return httpx.Response(500, json={"error": {"message": "inesperado", "code": 1}})

        return seen, handler

    seen, handler = script()
    with _client(handler) as client:
        story = client.publish_story("https://app.test/story.jpg")
    assert story.permalink.startswith("https://www.instagram.com/stories/")
    create = next(item for item in seen if item[1].endswith("/media"))
    assert create[2]["media_type"] == ["STORIES"]
    assert "caption" not in create[2] and "is_carousel_item" not in create[2]

    seen, handler = script()
    with _client(handler) as client:
        single = client.publish_single("https://app.test/1.jpg", "só a capa")
    assert single.media_id == "media-1"
    create = next(item for item in seen if item[1].endswith("/media"))
    assert create[2]["caption"] == ["só a capa"]
    assert "is_carousel_item" not in create[2] and "media_type" not in create[2]


def test_graph_error_hides_the_token_and_stops():
    def handler(request: httpx.Request):
        _assert_no_token(request)
        if request.url.path.endswith("/media"):
            return httpx.Response(400, json={"error": {
                "message": f"token {IG_TOKEN} inválido", "type": "OAuthException",
                "code": 190, "error_subcode": 463, "fbtrace_id": "abc",
            }})
        raise AssertionError("não devia publicar")

    with _client(handler) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.publish_single("https://app.test/1.jpg", "x")
    text = str(caught.value)
    assert IG_TOKEN not in text
    assert "190" in text and "463" in text and "[omitido]" in text


def test_container_error_and_timeout_do_not_publish():
    def error_handler(request: httpx.Request):
        if request.url.path.endswith("/media_publish"):
            raise AssertionError("publicou mesmo com erro")
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status_code": "ERROR", "status": f"falhou {IG_TOKEN}"})

    with _client(error_handler) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.publish_story("https://app.test/story.jpg")
    assert IG_TOKEN not in str(caught.value)
    assert "ERROR" in str(caught.value)

    def slow(request: httpx.Request):
        if request.url.path.endswith("/media_publish"):
            raise AssertionError("publicou no timeout")
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "c1"})
        return httpx.Response(200, json={"status_code": "IN_PROGRESS"})

    with _client(slow, poll_timeout=0) as client:
        with pytest.raises(GraphTimeout):
            client.publish_single("https://app.test/1.jpg", "x")


def test_publishing_limit_and_username():
    def handler(request: httpx.Request):
        _assert_no_token(request)
        if request.url.path.endswith("/content_publishing_limit"):
            return httpx.Response(200, json={"data": [{
                "quota_usage": 4,
                "config": {"quota_total": 50, "quota_duration": 86400},
            }]})
        if "username" in str(request.url):
            return httpx.Response(200, json={"username": "union_veiculos", "id": USER})
        return httpx.Response(500, json={"error": {"message": "inesperado", "code": 1}})

    with _client(handler) as client:
        limit = client.publishing_limit()
        assert (limit.used, limit.total, limit.duration, limit.remaining) == (4, 50, 86400, 46)
        assert client.username() == "union_veiculos"


def test_network_error_does_not_leak_the_token():
    def handler(request: httpx.Request):
        raise httpx.ConnectError("falha")

    with _client(handler) as client:
        with pytest.raises(GraphAPIError) as caught:
            client.username()
    assert IG_TOKEN not in str(caught.value)
    assert "rede" in str(caught.value)


def test_jpeg_rejects_bad_ratio_and_accepts_feed_size():
    tiny = io.BytesIO()
    Image.new("RGB", (100, 100), (1, 2, 3)).save(tiny, "PNG")
    with pytest.raises(Exception):
        to_jpeg(tiny.getvalue(), 0.8, 1.91)
    ok = io.BytesIO()
    Image.new("RGB", (1080, 1350), (10, 20, 30)).save(ok, "PNG")
    data = to_jpeg(ok.getvalue(), 0.8, 1.91)
    assert data.startswith(b"\xff\xd8") and len(data) < 4_500_000
    assert Image.open(io.BytesIO(data)).size == (1080, 1350)


# --- rotas ----------------------------------------------------------------

def test_feed_carousel_marks_posted_and_story_too(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    headers = _auth()
    feed = client.post(
        f"/api/instagram/publicar/{new_id}/feed", headers=headers,
        json={"fotos": [0, 3], "legenda": "Legenda do teste"},
    )
    assert feed.status_code == 200, feed.text
    body = feed.json()
    assert body["ok"] is True and body["simulado"] is False and body["postado"] is True
    assert body["formato"] == "carrossel" and body["itens"] == 2 and body["fotos"] == [0, 3]
    assert body["ig_media_id"] == "media-1" and body["permalink"].startswith("https://www.instagram.com/p/")
    assert body["origem"] == "api" and IG_TOKEN not in feed.text
    assert _posted(conn, new_id) == 1
    assert conn.execute("SELECT status FROM tickets WHERE car_id = ?", (new_id,)).fetchone()[0] == "done"
    row = conn.execute(
        "SELECT kind, origin, ig_media_id, permalink FROM car_posts WHERE car_id = ?", (new_id,)
    ).fetchone()
    assert (row["kind"], row["origin"], row["ig_media_id"]) == ("feed", "api", "media-1")
    assert row["permalink"].startswith("https://")
    kinds = [call[0] for call in _publishes(ig_env)]
    assert kinds == ["carousel"]

    story = client.post(f"/api/instagram/publicar/{new_id}/story", headers=headers, json={})
    assert story.status_code == 200, story.text
    assert story.json()["formato"] == "story" and story.json()["itens"] == 1
    assert [p["kind"] for p in _posts(conn, new_id)] == ["feed", "story"]
    assert _publishes(ig_env)[-1][0] == "story"
    page = client.get(f"/editor/{new_id}").text
    assert ">✓ Feed postado</button>" in page and ">✓ Stories postado</button>" in page
    assert "instagram.com/p/" in page
    fila = client.get("/api/fila", headers=headers).json()
    car_body = next(item for item in fila["estoque"] if item["id"] == new_id)
    assert car_body["ultimo_feed"] and car_body["ultimo_story"] and car_body["postado"] is True


def test_single_image_default_truncates_to_ten_and_panel_origin(client, ig_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    one = client.post(
        f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0]},
    )
    assert one.status_code == 200 and one.json()["formato"] == "imagem"
    assert _publishes(ig_env)[-1][0] == "single"
    # o anúncio de amostra tem 11 fotos: sem índices, o painel publica as 10 primeiras
    wide = client.post(f"/instagram/publicar/{new_id}/feed?forcar=true", json={})
    assert wide.status_code == 200, wide.text
    body = wide.json()
    assert body["origem"] == "painel" and body["formato"] == "carrossel"
    assert body["itens"] == 10 and body["cortado"] is True and body["fotos"] == list(range(10))
    assert _publishes(ig_env)[-1][0] == "carousel"
    assert len(_publishes(ig_env)[-1][1]) == 10


def test_idempotent_409_unless_forced(client, ig_env, car, conn, offline_render):
    new_id, old_id = _seed_pending(car, conn)
    headers = _auth()
    assert client.post(f"/api/instagram/publicar/{new_id}/feed", headers=headers,
                       json={"fotos": [0]}).status_code == 200
    again = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=headers, json={"fotos": [0]})
    assert again.status_code == 409
    assert again.json()["detail"] == "feed já postado"
    assert again.json()["permalink"].startswith("https://")
    assert len(_publishes(ig_env)) == 1
    assert _posts(conn, new_id) and len(list(_posts(conn, new_id))) == 1
    forced = client.post(
        f"/api/instagram/publicar/{new_id}/feed?forcar=true", headers=headers, json={"fotos": [0]},
    )
    assert forced.status_code == 200 and forced.json()["ig_media_id"] == "media-2"
    assert len(_publishes(ig_env)) == 2
    assert len(list(_posts(conn, new_id))) == 2
    # registro inicial: feed já conta como postado, story não
    legacy = client.post(f"/api/instagram/publicar/{old_id}/feed", headers=headers, json={"fotos": [0]})
    assert legacy.status_code == 409 and legacy.json()["permalink"] is None
    assert len(_publishes(ig_env)) == 2
    story = client.post(f"/api/instagram/publicar/{old_id}/story", headers=headers, json={})
    assert story.status_code == 200 and story.json()["tipo"] == "story"


def test_no_photos_graph_error_timeout_and_quota_do_not_mark(client, ig_env, car, conn, offline_render):
    bare = car("9", "VW GOL 1.0 2018", photo=None)
    from app.services.sync import run_poll

    run_poll(conn, [bare])
    bare_id = conn.execute("SELECT id FROM cars WHERE external_id = '9'").fetchone()[0]
    missing = client.post(f"/api/instagram/publicar/{bare_id}/feed", headers=_auth(), json={})
    assert missing.status_code == 422
    assert _publishes(ig_env) == [] and _posted(conn, bare_id) == 0

    new_id, _old = _seed_pending(car, conn)
    from dataclasses import replace

    from app.encarte import source

    def empty(car_row, conn=None):
        return replace(source.TRACKER_SAMPLE, photos=[])

    monkey = source
    original = monkey.get_detail
    monkey.get_detail = empty
    try:
        empty_res = client.post(f"/api/instagram/publicar/{new_id}/story", headers=_auth(), json={})
    finally:
        monkey.get_detail = original
    assert empty_res.status_code == 422
    assert _posted(conn, new_id) == 0 and _publishes(ig_env) == []

    ig_env.fail = GraphAPIError(f"Graph API: recusado {IG_TOKEN} (código 100)")
    failed = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0, 1]})
    assert failed.status_code == 502 and IG_TOKEN not in failed.text
    assert _posted(conn, new_id) == 0 and _posts(conn, new_id) == []

    ig_env.fail = GraphTimeout("a mídia não ficou pronta a tempo. Nada foi publicado.")
    timed = client.post(f"/api/instagram/publicar/{new_id}/story", headers=_auth(), json={})
    assert timed.status_code == 504 and _posts(conn, new_id) == []

    ig_env.fail = None
    ig_env.limit = PublishingLimit(used=50, total=50, duration=86400)
    before = len(_publishes(ig_env))
    quota = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0]})
    assert quota.status_code == 429 and "50" in quota.json()["detail"]
    assert _posted(conn, new_id) == 0
    assert len(_publishes(ig_env)) == before


def test_simular_ignores_already_posted_and_does_not_mark(client, ig_env, car, conn, offline_render):
    new_id, old_id = _seed_pending(car, conn)
    headers = _auth()
    assert client.post(f"/api/carros/{new_id}/postado", headers=headers, json={"tipo": "feed"}).status_code == 200
    assert client.post(f"/api/carros/{new_id}/postado", headers=headers, json={"tipo": "story"}).status_code == 200
    before = list(_posts(conn, new_id))
    feed = client.post(f"/api/instagram/publicar/{new_id}/feed?simular=true", headers=headers, json={"fotos": [0]})
    story = client.post(f"/api/instagram/publicar/{new_id}/story?simular=true", headers=headers, json={})
    legacy = client.post(f"/api/instagram/publicar/{old_id}/feed?simular=true", headers=headers, json={"fotos": [0]})
    for response in (feed, story, legacy):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["simulado"] is True and body["postado"] is False and "ig_media_id" not in body
    assert list(_posts(conn, new_id)) == before
    assert _publishes(ig_env) == []
    real = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=headers, json={"fotos": [0]})
    assert real.status_code == 409


def test_simular_does_not_publish_and_serves_signed_jpeg(client, bot_env, car, conn, offline_render, monkeypatch):
    new_id, _old = _seed_pending(car, conn)
    called = {"n": 0}

    def boom():
        called["n"] += 1
        raise AssertionError("simular sem token do Instagram não fala com a Graph API")

    monkeypatch.setattr("app.services.ig_publish.build_client", boom)
    sim = client.post(f"/api/instagram/publicar/{new_id}/feed?simular=true", headers=_auth(), json={"fotos": [0, 1]})
    assert sim.status_code == 200, sim.text
    body = sim.json()
    assert body["simulado"] is True and body["postado"] is False and "ig_media_id" not in body
    assert body["formato"] == "carrossel" and len(body["imagens"]) == 2
    assert called["n"] == 0
    assert _posted(conn, new_id) == 0 and _posts(conn, new_id) == []
    assert IG_TOKEN not in sim.text and TOKEN not in body["imagens"][0]

    img = client.get(_path_query(body["imagens"][0]), follow_redirects=False)
    assert img.status_code == 200
    assert img.headers["content-type"].startswith("image/jpeg")
    assert img.content.startswith(b"\xff\xd8")
    assert Image.open(io.BytesIO(img.content)).size == (1080, 1350)
    story = client.post(f"/api/instagram/publicar/{new_id}/story?simular=true", headers=_auth(), json={})
    assert story.status_code == 200 and story.json()["formato"] == "story"
    story_img = client.get(_path_query(story.json()["imagens"][0]), follow_redirects=False)
    assert story_img.status_code == 200
    assert Image.open(io.BytesIO(story_img.content)).size == (1080, 1920)

    broken = _path_query(body["imagens"][0])
    broken = broken[:-1] + ("a" if broken[-1] != "a" else "b")
    assert client.get(broken, follow_redirects=False).status_code == 400
    expired = feed_image_url("http://testserver", TOKEN, new_id, 0, "0", "", "", 1)
    assert client.get(_path_query(expired), follow_redirects=False).status_code == 400
    too_far = feed_image_url("http://testserver", TOKEN, new_id, 0, "0", "", "", int(time.time()) + 10_000)
    assert client.get(_path_query(too_far), follow_redirects=False).status_code == 400

    monkeypatch.setenv("APP_PASSWORD", "senha-do-painel-123")
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "y" * 24)
    client.cookies.clear()
    anon = client.get(_path_query(body["imagens"][0]), follow_redirects=False)
    assert anon.status_code == 200 and anon.content.startswith(b"\xff\xd8")
    assert client.get(f"/api/instagram/midia/{new_id}/feed/0.jpg", follow_redirects=False).status_code == 400
    blocked = client.post(f"/api/instagram/publicar/{new_id}/feed", follow_redirects=False)
    assert blocked.status_code == 401


def test_status_never_returns_the_token(client, bot_env, monkeypatch):
    plain = client.get("/api/instagram/status", headers=_auth())
    assert plain.status_code == 200
    body = plain.json()
    assert body["configurado"] is False and body["username"] is None and body["cota"] is None
    assert "IG_ACCESS_TOKEN" in body["faltando"] and "access_token" not in plain.text

    monkeypatch.setenv("IG_ACCESS_TOKEN", IG_TOKEN)
    monkeypatch.setenv("IG_USER_ID", IG_USER)
    fake = FakeIG()
    monkeypatch.setattr("app.services.ig_publish.build_client", lambda: fake)
    ok = client.get("/api/instagram/status", headers=_auth())
    assert ok.status_code == 200
    data = ok.json()
    assert data["configurado"] is True and data["username"] == "union_veiculos"
    assert data["ig_user_id"] == IG_USER and data["versao"] == "v21.0"
    assert data["cota"] == {"usados": 0, "limite": 50, "janela_segundos": 86400}
    assert IG_TOKEN not in ok.text and data["erro"] is None

    fake.fail = GraphAPIError(f"Graph API: {IG_TOKEN} expirou (código 190)")
    fake.fail_on = "username"
    bad = client.get("/api/instagram/status", headers=_auth())
    assert bad.status_code == 200 and bad.json()["configurado"] is True
    assert bad.json()["username"] is None and IG_TOKEN not in bad.text
    assert "[omitido]" in bad.json()["erro"]


def test_missing_ig_env_is_503_and_ui_has_the_real_warning(client, bot_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    denied = client.post(f"/api/instagram/publicar/{new_id}/story", headers=_auth(), json={})
    assert denied.status_code == 503 and "IG_ACCESS_TOKEN" in denied.json()["detail"]
    assert _posted(conn, new_id) == 0
    editor = client.get(f"/editor/{new_id}").text
    assert "Publicar no Feed" in editor and "Publicar Story" in editor
    assert 'id="ig-feed-bar"' in editor and 'id="ig-story-bar"' in editor
    assert "/static/ig-publish.js" in editor
    script = client.get("/static/ig-publish.js").text
    assert "Isso vai publicar de verdade no @union_veiculos" in script
    cars = client.get("/cars").text
    assert cars.count("Publicar no Feed") >= 1 and cars.count("Publicar Story") >= 1
    assert client.post("/api/instagram/publicar/999999/feed", headers=_auth(), json={}).status_code == 404


def test_staff_cannot_publish(client, monkeypatch, car, conn):
    monkeypatch.setenv("APP_PASSWORD", "senha-do-painel-123")
    monkeypatch.setenv("STAFF_PASSWORD", "senha-equipe-456")
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "z" * 24)
    monkeypatch.setenv("BOT_API_TOKEN", TOKEN)
    new_id, _old = _seed_pending(car, conn)
    client.post("/login", data={"username": "equipe", "password": "senha-equipe-456"})
    assert client.post(f"/instagram/publicar/{new_id}/feed", json={"fotos": [0]},
                       follow_redirects=False).status_code == 403
    assert _posted(conn, new_id) == 0


def test_migrate_adds_instagram_columns(tmp_db):
    conn = db.connect()
    conn.execute("ALTER TABLE car_posts DROP COLUMN ig_media_id")
    conn.execute("ALTER TABLE car_posts DROP COLUMN permalink")
    conn.commit()
    db.migrate(conn)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(car_posts)")}
    assert {"ig_media_id", "permalink"} <= cols
    conn.close()


def test_routes_are_registered():
    from test_roles import all_routes

    routes = set(all_routes())
    assert ("POST", "/api/instagram/publicar/1/feed") in routes
    assert ("POST", "/api/instagram/publicar/1/story") in routes
    assert ("GET", "/api/instagram/status") in routes
    assert ("GET", "/api/instagram/midia/1/feed/1.jpg") in routes
    assert ("GET", "/api/instagram/midia/1/story.jpg") in routes
    assert ("POST", "/instagram/publicar/1/feed") in routes
    assert ("POST", "/instagram/publicar/1/story") in routes
