"""Stories automáticos: cron, configuração e log. A Graph API fica mockada."""
from __future__ import annotations

from dataclasses import replace

import pytest

from app import db
from app.services.instagram import PublishingLimit
from test_bot_api import TOKEN, _auth, _posts, _seed_pending, bot_env, offline_render  # noqa: F401
from test_instagram import IG_TOKEN, IG_USER, ig_env  # noqa: F401

CRON = "cron-secret-stories-1"


def _stories(conn, car_id):
    return [row for row in _posts(conn, car_id) if row["kind"] == "story"]


def test_config_defaults_and_update(client, bot_env):
    got = client.get("/api/stories-auto/config", headers=_auth())
    assert got.status_code == 200
    assert got.json() == {"ativo": False, "recentes": 3, "antigos": 2}
    saved = client.post("/api/stories-auto/config", headers=_auth(),
                        json={"ativo": True, "recentes": 1, "antigos": 0})
    assert saved.status_code == 200
    assert saved.json() == {"ativo": True, "recentes": 1, "antigos": 0}
    assert client.post("/api/stories-auto/config", headers=_auth(),
                       json={"recentes": 21}).status_code == 400
    assert client.get("/api/stories-auto/config").status_code == 401


def test_cron_off_only_logs(client, bot_env, monkeypatch, car, conn):
    monkeypatch.setenv("CRON_SECRET", CRON)
    new_id, _old = _seed_pending(car, conn)
    r = client.get("/api/cron/stories-do-dia", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 200
    body = r.json()
    assert body["desligado"] is True and body["resultado"] == "desligado"
    assert body["publicados"] == [] and body["simulado"] is False
    assert _stories(conn, new_id) == []
    log = client.get("/api/stories-auto/log?limite=1", headers=_auth()).json()["log"]
    assert len(log) == 1 and log[0]["resultado"] == "desligado" and log[0]["fim"]
    assert client.get("/api/cron/stories-do-dia", headers=_auth("errado")).status_code == 401
    assert client.get("/api/cron/stories-do-dia", headers=_auth()).status_code == 200


def test_cron_needs_some_secret(client):
    assert client.get("/api/cron/stories-do-dia").status_code == 503


def test_simular_does_not_publish_or_mark(client, bot_env, offline_render, car, conn):
    new_id, _old = _seed_pending(car, conn)
    assert client.post("/api/stories-auto/config", headers=_auth(),
                       json={"ativo": True, "recentes": 1, "antigos": 0}).status_code == 200
    r = client.get("/api/cron/stories-do-dia?simular=true", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["simulado"] is True and body["desligado"] is False
    assert body["publicados"] == [{"id": new_id, "media_id": None}]
    assert _stories(conn, new_id) == []
    row = client.get("/api/stories-auto/log?limite=1", headers=_auth()).json()["log"][0]
    assert row["simulado"] is True and row["publicados"] == [{"id": new_id, "media_id": None}]


def test_publishes_story_and_marks(client, bot_env, ig_env, offline_render, car, conn):
    new_id, old_id = _seed_pending(car, conn)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 1, "antigos": 0})
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["publicados"] == [{"id": new_id, "media_id": "media-1"}]
    assert body["erros"] == []
    assert [row["kind"] for row in _posts(conn, new_id)] == ["story"]
    assert _stories(conn, old_id) == []
    assert [call for call in ig_env.calls if isinstance(call, tuple)] == [("story", ig_env.calls[-1][1])]
    assert IG_TOKEN not in r.text


def test_skips_car_without_photos(client, bot_env, ig_env, offline_render, monkeypatch, car, conn):
    from app.encarte import source

    new_id, old_id = _seed_pending(car, conn)
    sample = source.TRACKER_SAMPLE

    def get_detail(car, conn=None):
        if car.external_id == "2":
            return replace(sample, photos=[], external_id="2")
        return sample

    monkeypatch.setattr(source, "get_detail", get_detail)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 2, "antigos": 0})
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["publicados"] == [{"id": old_id, "media_id": "media-1"}]
    assert body["erros"] == [{"id": new_id, "erro": "Anúncio sem fotos"}]
    assert _stories(conn, new_id) == []
    assert [row["kind"] for row in _posts(conn, old_id)] == ["story"]


def test_stops_when_quota_is_gone(client, bot_env, ig_env, offline_render, car, conn):
    new_id, old_id = _seed_pending(car, conn)
    ig_env.limit = PublishingLimit(used=49, total=50, duration=86400)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 2, "antigos": 0})
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["publicados"]) == 1
    assert {"erro": "cota esgotada"} in body["erros"]
    published = {new_id, old_id}
    marked = {cid for cid in (new_id, old_id) if _stories(conn, cid)}
    assert marked == {body["publicados"][0]["id"]} and marked < published
    stories = [call for call in ig_env.calls if isinstance(call, tuple)]
    assert len(stories) == 1

    ig_env.limit = PublishingLimit(used=50, total=50, duration=86400)
    ig_env.calls.clear()
    again = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert again.json()["publicados"] == []
    assert again.json()["erros"] == [{"erro": "cota esgotada"}]
    assert ig_env.calls == ["limit"]


def test_log_limit(client, bot_env, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", CRON)
    headers = {"Authorization": f"Bearer {CRON}"}
    client.get("/api/cron/stories-do-dia", headers=headers)
    client.get("/api/cron/stories-do-dia", headers=headers)
    assert len(client.get("/api/stories-auto/log?limite=1", headers=_auth()).json()["log"]) == 1
    assert len(client.get("/api/stories-auto/log?limite=2", headers=_auth()).json()["log"]) == 2
    assert client.get("/api/stories-auto/log?limite=0", headers=_auth()).status_code == 400


def test_cron_with_local_host_uses_public_url(client, bot_env, ig_env, offline_render, monkeypatch, car, conn):
    monkeypatch.setenv("APP_URL", "https://union-automal-es.vercel.app")
    new_id, _old = _seed_pending(car, conn)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 1, "antigos": 0})
    headers = {**_auth(), "Host": "localhost", "x-vercel-cron": "1"}
    r = client.get("/api/cron/stories-do-dia", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["publicados"] == [{"id": new_id, "media_id": "media-1"}]
    [(kind, url)] = [call for call in ig_env.calls if isinstance(call, tuple)]
    assert kind == "story"
    assert url.startswith("https://union-automal-es.vercel.app/api/instagram/midia/")
    assert url.split("?")[0].endswith("/story.jpg")


DEPLOY_HOST = "union-automal-fjgtskcgo-kaykyfreitas8-2758s-projects.vercel.app"
PROD_URL = "https://union-automal-es.vercel.app"


def _story_url_for(client, ig_env, car, conn, headers):
    new_id, _old = _seed_pending(car, conn)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 1, "antigos": 0})
    r = client.get("/api/cron/stories-do-dia", headers={**_auth(), **headers})
    assert r.status_code == 200, r.text
    assert r.json()["publicados"] == [{"id": new_id, "media_id": "media-1"}]
    [(kind, url)] = [call for call in ig_env.calls if isinstance(call, tuple)]
    assert kind == "story"
    return url


@pytest.fixture
def vercel_env(monkeypatch):
    for key in ("VERCEL_ENV", "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_URL", PROD_URL)
    return monkeypatch


def test_production_deployment_host_uses_public_url(client, bot_env, ig_env, offline_render, vercel_env, car, conn):
    vercel_env.setenv("VERCEL_ENV", "production")
    url = _story_url_for(client, ig_env, car, conn, {"Host": DEPLOY_HOST})
    assert url.startswith(PROD_URL + "/api/instagram/midia/")


def test_vercel_cron_user_agent_uses_public_url(client, bot_env, ig_env, offline_render, vercel_env, car, conn):
    url = _story_url_for(client, ig_env, car, conn, {"Host": DEPLOY_HOST, "User-Agent": "vercel-cron/1.0"})
    assert url.startswith(PROD_URL + "/api/instagram/midia/")


def test_host_equal_to_vercel_url_uses_public_url(client, bot_env, ig_env, offline_render, vercel_env, car, conn):
    vercel_env.setenv("VERCEL_ENV", "preview")
    vercel_env.setenv("VERCEL_URL", DEPLOY_HOST)
    url = _story_url_for(client, ig_env, car, conn, {"Host": DEPLOY_HOST})
    assert url.startswith(PROD_URL + "/api/instagram/midia/")


def _stock(conn, cars, story_hours=None):
    """cars: [(ext, dias_no_estoque, posted)]. story_hours: {ext: horas desde o último story}."""
    from datetime import timedelta

    now = db.now()
    ids = {}
    for ext, dias, posted in cars:
        when = db.to_iso(now - timedelta(days=dias))
        cur = conn.execute(
            """INSERT INTO cars (external_id, name, name_key, photo_url, price_cents, url, posted, active,
                                 first_seen, last_seen)
               VALUES (?, ?, ?, ?, 5000000, 'u', ?, 1, ?, ?)""",
            (ext, f"CARRO {ext} 1.0 2022", f"carro {ext} 1.0 2022", f"https://img.test/{ext}.jpg",
             posted, when, when),
        )
        ids[ext] = cur.lastrowid
    for ext, hours in (story_hours or {}).items():
        conn.execute(
            "INSERT INTO car_posts (car_id, kind, posted_at, origin) VALUES (?, 'story', ?, 'api')",
            (ids[ext], db.to_iso(now - timedelta(hours=hours))),
        )
    conn.commit()
    return ids


def test_cron_skips_story_from_last_48h_and_fills_quota(client, bot_env, ig_env, offline_render, conn):
    # r1 é o mais novo. r1..r3 tiveram story ontem; r5 teve há 3 dias (pode voltar).
    ids = _stock(conn, [("r1", 1, 0), ("r2", 2, 0), ("r3", 3, 0), ("r4", 4, 0), ("r5", 5, 0), ("r6", 6, 0),
                        ("a1", 40, 1), ("a2", 50, 1)],
                 story_hours={"r1": 24, "r2": 24, "r3": 24, "r5": 72, "a1": 24, "a2": 72})
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 3, "antigos": 1})
    dia = client.get("/api/stories-do-dia?recentes=3&antigos=1", headers=_auth()).json()
    assert [(s["papel"], s["id"]) for s in dia["stories"]] == [
        ("recente", ids["r4"]), ("recente", ids["r5"]), ("recente", ids["r6"]), ("antigo", ids["a2"])]
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["erros"] == []
    assert [p["id"] for p in body["publicados"]] == [ids["r4"], ids["r5"], ids["r6"], ids["a2"]]
    for ext in ("r1", "r2", "r3", "a1"):
        assert len(_stories(conn, ids[ext])) == 1
    for ext in ("r5", "a2"):
        assert len(_stories(conn, ids[ext])) == 2


def test_cron_refused_as_already_posted_takes_next(client, bot_env, ig_env, offline_render, monkeypatch, conn):
    from app.services import ig_publish

    ids = _stock(conn, [("r1", 1, 0), ("r2", 2, 0), ("r3", 3, 0), ("r4", 4, 0)])
    real = ig_publish._already

    def already(conn_, car, kind):
        if car.id == ids["r1"]:
            return ig_publish.PublishBlocked(409, "story já postado", carro_id=car.id, tipo=kind)
        return real(conn_, car, kind)

    monkeypatch.setattr(ig_publish, "_already", already)
    client.post("/api/stories-auto/config", headers=_auth(),
                json={"ativo": True, "recentes": 2, "antigos": 0})
    r = client.get("/api/cron/stories-do-dia", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert [p["id"] for p in body["publicados"]] == [ids["r2"], ids["r3"]]
    assert body["erros"] == []
    assert _stories(conn, ids["r1"]) == [] and _stories(conn, ids["r4"]) == []
