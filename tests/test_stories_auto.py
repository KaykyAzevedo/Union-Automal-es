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
