"""API do bot: token, fila, postado (o mesmo cars.posted) e arquivos do editor."""
from __future__ import annotations

import io
import zipfile
from datetime import timedelta

import pytest
from PIL import Image

from app import db
from app.encarte.caption import build_caption
from app.services.bot import parse_posted_at, split_listing_name
from app.services.prices import run_price_check
from app.services.sync import run_poll

TOKEN = "bot-token-teste-123"
PASSWORD = "senha-do-painel-123"


@pytest.fixture
def bot_env(monkeypatch):
    monkeypatch.setenv("BOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("SESSION_SECRET", "segredo-de-sessao-" + "x" * 16)


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def _seed_pending(car, conn):
    """Baseline postado + um carro novo pendente. Devolve (id_novo, id_baseline)."""
    run_poll(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=10_000_000)])
    run_poll(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=10_000_000),
                    car("2", "CHEVROLET TRACKER 1.0 TURBO 2024", price=12_000_000)])
    ids = {r["external_id"]: r["id"] for r in conn.execute("SELECT id, external_id FROM cars")}
    return ids["2"], ids["1"]


def _posted(conn, car_id) -> int:
    return conn.execute("SELECT posted FROM cars WHERE id = ?", (car_id,)).fetchone()[0]


def _posts(conn, car_id) -> list:
    return list(conn.execute(
        "SELECT kind, origin FROM car_posts WHERE car_id = ? ORDER BY id", (car_id,)))


# --- nome -------------------------------------------------------------------

def test_split_listing_name_year_and_brand():
    one = split_listing_name("BMW 320i 2.0 M SPORT 2022")
    assert one == {"modelo": "320i 2.0 M SPORT", "ano": 2022, "ano_fab": None}
    both = split_listing_name("LAND ROVER RANGE ROVER SPORT 3.0 HSE 2023/2024")
    assert both["modelo"] == "RANGE ROVER SPORT 3.0 HSE"
    assert (both["ano_fab"], both["ano"]) == (2023, 2024)
    assert split_listing_name("FIAT ARGO 1.0")["ano"] is None


def test_parse_posted_at_date_only_is_morning_and_rejects_garbage():
    morning = parse_posted_at("2026-11-28")
    assert (morning.hour, morning.minute) == (8, 0) and morning.date().isoformat() == "2026-11-28"
    # 07:30 UTC = 04:30 em America/Sao_Paulo (UTC-3, sem horário de verão)
    assert parse_posted_at("2026-11-28T07:30:00Z").strftime("%H:%M") == "04:30"
    assert parse_posted_at("2026-11-28T07:30:00-03:00").strftime("%H:%M") == "07:30"
    with pytest.raises(ValueError):
        parse_posted_at("amanhã")
    with pytest.raises(ValueError):
        parse_posted_at("2019-01-01")
    with pytest.raises(ValueError):
        parse_posted_at((db.now() + timedelta(days=3)).date().isoformat())


# --- auth -------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/api/fila", "/api/carros/1/legenda.txt", "/api/carros/1/story.png"])
def test_missing_token_config_is_503(client, path):
    r = client.get(path, headers=_auth("qualquer"), follow_redirects=False)
    assert r.status_code == 503
    assert "BOT_API_TOKEN" in r.json()["detail"]


def test_short_token_is_503(client, monkeypatch):
    monkeypatch.setenv("BOT_API_TOKEN", "curto")
    assert client.get("/api/fila", headers=_auth("curto")).status_code == 503


@pytest.mark.parametrize("env, value", [
    ("APP_PASSWORD", "mesma-senha-do-painel"),
    ("CRON_SECRET", "mesmo-segredo-cron-1"),
    ("STAFF_PASSWORD", "mesma-senha-da-equipe"),
])
def test_token_cannot_reuse_other_secrets(client, monkeypatch, env, value):
    monkeypatch.setenv("BOT_API_TOKEN", value)
    monkeypatch.setenv(env, value)
    if env != "APP_PASSWORD":
        monkeypatch.setenv("APP_PASSWORD", "outra-senha-admin-123")
    r = client.get("/api/fila", headers=_auth(value))
    assert r.status_code == 503
    assert env in r.json()["detail"]


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer errado-token-xx"},
    {"Authorization": TOKEN},
    {"Authorization": f"Basic {TOKEN}"},
    {"Authorization": "Bearer "},
    {"Authorization": f"Bearer {TOKEN}x"},
])
def test_bad_bearer_is_401_json_not_login_redirect(client, bot_env, headers):
    r = client.get("/api/fila?a=1", headers=headers, follow_redirects=False)
    assert r.status_code == 401
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["detail"] == "não autorizado"
    assert "login" not in r.headers.get("location", "")


def test_token_in_query_string_is_ignored(client, bot_env):
    assert client.get(f"/api/fila?token={TOKEN}", follow_redirects=False).status_code == 401


def test_cron_and_panel_passwords_do_not_open_the_api(client, monkeypatch):
    monkeypatch.setenv("BOT_API_TOKEN", TOKEN)
    monkeypatch.setenv("CRON_SECRET", "cron-secret-diferente")
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "y" * 24)
    assert client.get("/api/fila", headers=_auth("cron-secret-diferente")).status_code == 401
    assert client.get("/api/fila", headers=_auth(PASSWORD)).status_code == 401
    client.post("/login", data={"username": "admin", "password": PASSWORD})
    assert client.get("/api/fila", follow_redirects=False).status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 200
    assert client.get("/api/fila", headers=_auth()).status_code == 200


def test_local_open_panel_still_requires_the_token(client, bot_env):
    """Sem APP_PASSWORD o painel fica aberto, a API não."""
    assert client.get("/").status_code == 200
    assert client.get("/api/fila", follow_redirects=False).status_code == 401
    assert client.get("/api/fila", headers=_auth()).status_code == 200


def test_staff_without_token_stays_on_the_panel(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("STAFF_PASSWORD", "senha-equipe-456")
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "z" * 24)
    monkeypatch.setenv("BOT_API_TOKEN", TOKEN)
    assert client.post("/login", data={"username": "equipe", "password": "senha-equipe-456"},
                       follow_redirects=False).status_code == 303
    r = client.get("/api/fila", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/equipe"
    assert client.post("/api/carros/1/postado", json={"tipo": "feed"},
                       follow_redirects=False).status_code == 403
    # o token vale mesmo com o cookie da equipe
    assert client.get("/api/fila", headers=_auth()).status_code == 200


# --- postado ----------------------------------------------------------------

def test_mark_posted_closes_ticket_and_is_the_panel_status(client, bot_env, car, conn):
    new_id, _old = _seed_pending(car, conn)
    assert _posted(conn, new_id) == 0
    assert "Para postar" in client.get("/").text
    r = client.post(f"/api/carros/{new_id}/postado", headers=_auth(), json={"tipo": "feed"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["postado"] is True and body["tipo"] == "feed"
    assert body["origem"] == "api" and body["repetido"] is False and body["chamado_concluido"] is True
    assert _posted(conn, new_id) == 1
    assert conn.execute("SELECT status FROM tickets WHERE car_id = ?", (new_id,)).fetchone()[0] == "done"
    assert client.get("/health").json()["stats"]["pending"] == 0
    page = client.get("/cars").text
    assert 'pill-ok">Postado' in page and 'pill-warn">Pendente' not in page


def test_story_same_day_feed_and_repeat(client, bot_env, car, conn):
    new_id, _old = _seed_pending(car, conn)
    headers = _auth()
    assert client.post(f"/api/carros/{new_id}/postado", headers=headers, json={"tipo": "Feed"}).status_code == 200
    again = client.post(f"/api/carros/{new_id}/postado", headers=headers,
                        json={"tipo": "feed", "data": db.now().date().isoformat()}).json()
    assert again["repetido"] is True and again["chamado_concluido"] is False
    story = client.post(f"/api/carros/{new_id}/postado", headers=headers, json={"tipo": "story"}).json()
    assert story["repetido"] is False and story["tipo"] == "story"
    assert [tuple(p) for p in _posts(conn, new_id)] == [("feed", "api"), ("story", "api")]
    fila = client.get("/api/fila", headers=headers).json()
    car_body = next(c for c in fila["estoque"] if c["id"] == new_id)
    assert car_body["postado"] is True and car_body["ultimo_post"]["tipo"] == "story"
    assert car_body["posts"]["feed"] and car_body["posts"]["story"]
    assert car_body["ultimo_feed"] == car_body["posts"]["feed"]
    assert car_body["ultimo_story"] == car_body["posts"]["story"]
    assert car_body["ultimo_story"] == car_body["ultimo_post"]["data"]
    assert car_body["tem_fotos"] is True and car_body["entrada"]


def test_optional_date_and_invalid_tipo_does_not_write(client, bot_env, car, conn):
    new_id, _old = _seed_pending(car, conn)
    bad = client.post(f"/api/carros/{new_id}/postado", headers=_auth(), json={"tipo": "reels"})
    assert bad.status_code == 400
    assert _posted(conn, new_id) == 0 and _posts(conn, new_id) == []
    assert client.post(f"/api/carros/{new_id}/postado", headers=_auth(), json={}).status_code == 422
    ok = client.post(f"/api/carros/{new_id}/postado", headers=_auth(),
                     json={"tipo": "story", "data": "2026-11-01T09:15:00-03:00"})
    assert ok.status_code == 200 and ok.json()["data"].startswith("2026-11-01T09:15:00")
    assert client.post("/api/carros/999999/postado", headers=_auth(), json={"tipo": "feed"}).status_code == 404


def test_photoless_mark_survives_migration(client, bot_env, car, conn):
    run_poll(conn, [car("9", "VW GOL 1.0 2018", photo=None)])
    car_id = conn.execute("SELECT id FROM cars WHERE external_id = '9'").fetchone()[0]
    assert _posted(conn, car_id) == 0
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE car_id = ?", (car_id,)).fetchone()[0] == 0
    assert client.post(f"/api/carros/{car_id}/postado", headers=_auth(), json={"tipo": "feed"}).status_code == 200
    db.migrate(conn)
    assert _posted(conn, car_id) == 1
    assert conn.execute("SELECT status FROM tickets WHERE car_id = ?", (car_id,)).fetchone()[0] == "done"


def test_feito_button_writes_the_same_history_once(client, car, conn):
    new_id, _old = _seed_pending(car, conn)
    ticket_id = conn.execute("SELECT id FROM tickets WHERE car_id = ?", (new_id,)).fetchone()[0]
    assert client.post(f"/tickets/{ticket_id}/done").status_code == 200
    assert client.post(f"/tickets/{ticket_id}/done").status_code == 200
    assert [tuple(p) for p in _posts(conn, new_id)] == [("feed", "painel")]
    assert _posted(conn, new_id) == 1


def test_estoque_and_editor_buttons(client, bot_env, car, conn, monkeypatch):
    from app.encarte import source
    from app.scraper import ScraperError

    new_id, old_id = _seed_pending(car, conn)

    def boom(*_a, **_k):
        raise ScraperError("offline")

    monkeypatch.setattr(source, "get_detail", boom)
    html = client.get("/cars").text
    # pendente: alerta, sem verde de "já feito"; o do registro inicial já está verde
    assert 'class="btn btn-warn btn-sm"' in html and ">Marcar postado</button>" in html
    assert 'class="btn btn-success btn-sm is-marked"' in html and ">✓ Postado</span>" in html
    fresh = client.get(f"/editor/{new_id}").text
    assert fresh.count(">Marcar feed</button>") == 1 and fresh.count(">Marcar Stories</button>") == 1
    assert 'aria-pressed="false"' in fresh and ">✓ Feed postado</button>" not in fresh
    legacy = client.get(f"/editor/{old_id}").text
    assert ">✓ Feed postado</button>" in legacy and ">Marcar Stories</button>" in legacy
    r = client.post(f"/carros/{new_id}/postado", data={"tipo": "feed", "next": "/cars"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/cars?msg=posted"
    page = client.get("/cars?msg=posted").text
    assert "Carro marcado como postado" in page
    assert "Marcar postado" not in page
    assert page.count(">✓ Postado</span>") == 2
    editor = client.get(f"/editor/{new_id}").text
    assert ">✓ Feed postado</button>" in editor and ">Marcar Stories</button>" in editor
    assert "Baixar o encarte ou o Stories não marca" not in editor  # já tem histórico do feed
    partial = client.post(f"/carros/{new_id}/postado", data={"tipo": "story", "next": f"/editor/{new_id}"},
                          headers={"HX-Request": "true"})
    assert partial.status_code == 200 and "<html" not in partial.text.lower()
    assert 'id="post-mark"' in partial.text
    assert ">✓ Stories postado</button>" in partial.text and ">✓ Feed postado</button>" in partial.text
    assert 'btn-success' in partial.text and ">Marcar Stories</button>" not in partial.text
    again = client.get(f"/editor/{new_id}").text
    assert ">✓ Stories postado</button>" in again and ">Marcar Stories</button>" not in again
    assert [p["kind"] for p in _posts(conn, new_id)] == ["feed", "story"]
    # next aberto não sai do app
    assert client.post(f"/carros/{new_id}/postado", data={"tipo": "feed", "next": "https://evil.test"},
                       follow_redirects=False).headers["location"] == "/cars?msg=posted"


def test_staff_cannot_mark_from_the_button(client, monkeypatch, car, conn):
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("STAFF_PASSWORD", "senha-equipe-456")
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "z" * 24)
    new_id, _old = _seed_pending(car, conn)
    client.post("/login", data={"username": "equipe", "password": "senha-equipe-456"})
    assert client.post(f"/carros/{new_id}/postado", data={"tipo": "feed"},
                       follow_redirects=False).status_code == 403
    assert _posted(conn, new_id) == 0


# --- fila -------------------------------------------------------------------

def test_fila_orders_by_entry_and_lists_unhandled(client, bot_env, car, conn):
    new_id, old_id = _seed_pending(car, conn)
    conn.execute("UPDATE cars SET listed_at = '2020-01-15' WHERE id = ?", (new_id,))
    conn.commit()
    run_price_check(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=9_000_000),
                           car("2", "CHEVROLET TRACKER 1.0 TURBO 2024", price=12_000_000)])
    fila = client.get("/api/fila", headers=_auth()).json()
    assert [c["id"] for c in fila["estoque"]] == [old_id, new_id]
    newest, older = fila["estoque"]
    assert newest["id"] == old_id and newest["postado"] is True and newest["entrada_estimada"] is True
    assert newest["marca"] == "BMW" and newest["modelo"] == "320i 2.0 M SPORT" and newest["ano"] == 2020
    assert newest["preco_atual_centavos"] == 9_000_000
    assert newest["preco_anterior_centavos"] == 10_000_000
    assert newest["preco_caiu"] is True and newest["alerta_preco_id"]
    assert newest["tem_fotos"] is True and newest["ultimo_feed"] is None and newest["ultimo_story"] is None
    assert newest["entrada"] and fila["preco_caiu"][0]["carro"]["tem_fotos"] is True
    assert fila["preco_caiu"][0]["carro"]["ultimo_story"] is None
    assert newest["vendido"] is False and newest["dias_estoque"] >= 0
    assert older["postado"] is False and older["ano"] == 2024 and older["entrada"] == "2020-01-15"
    assert older["entrada_estimada"] is False
    assert fila["proximo_id"] == new_id
    assert fila["preco_caiu"][0]["preco_anterior_centavos"] == 10_000_000
    assert fila["preco_caiu"][0]["preco_novo_centavos"] == 9_000_000
    assert fila["preco_caiu"][0]["carro"]["id"] == old_id
    assert "arquivos" in newest and newest["arquivos"]["legenda_txt"].endswith("/legenda.txt")

    # some duas vezes → vendido, sai do estoque e entra na lista de não tratados
    stay = [car("1", "BMW 320i 2.0 M SPORT 2020", price=9_000_000)]
    run_poll(conn, stay)
    run_poll(conn, stay)
    fila = client.get("/api/fila", headers=_auth()).json()
    assert [c["id"] for c in fila["estoque"]] == [old_id]
    assert fila["proximo_id"] is None
    assert len(fila["vendidos"]) == 1 and fila["vendidos"][0]["carro"]["id"] == new_id
    assert fila["vendidos"][0]["carro"]["vendido"] is True

    sold_id = fila["vendidos"][0]["alerta_id"]
    price_id = fila["preco_caiu"][0]["alerta_id"]
    assert client.post(f"/api/alertas-preco/{price_id}/tratado", headers=_auth()).json()["tratado"] is True
    assert client.post(f"/api/alertas-preco/{price_id}/tratado", headers=_auth()).status_code == 200
    assert client.post(f"/api/vendidos/{sold_id}/tratado", headers=_auth()).status_code == 200
    fila = client.get("/api/fila", headers=_auth()).json()
    assert fila["preco_caiu"] == [] and fila["vendidos"] == []
    assert client.post("/api/alertas-preco/999/tratado", headers=_auth()).status_code == 404
    assert client.post("/api/vendidos/999/tratado", headers=_auth()).status_code == 404


def test_not_sale_is_absent_from_vendidos(client, bot_env, car, conn):
    run_poll(conn, [car("1"), car("2")])
    stay = [car("1")]
    run_poll(conn, stay)
    run_poll(conn, stay)
    conn.execute("UPDATE cars SET not_sale = 1 WHERE external_id = '2'")
    conn.commit()
    assert client.get("/api/fila", headers=_auth()).json()["vendidos"] == []


# --- arquivos (a mesma geração do editor; baixar não posta) ----------------

@pytest.fixture
def offline_render(monkeypatch):
    from app.encarte import photos, source

    monkeypatch.setattr(source, "get_detail", lambda car, conn=None: source.TRACKER_SAMPLE)

    def fetch(url, client=None):
        buf = io.BytesIO()
        Image.new("RGB", (640, 480), (30, 60, 90)).save(buf, "JPEG")
        return buf.getvalue()

    monkeypatch.setattr(photos, "fetch_bytes", fetch)


def test_files_reuse_editor_and_do_not_mark_posted(client, bot_env, car, conn, offline_render):
    new_id, _old = _seed_pending(car, conn)
    headers = _auth()
    caption = client.get(f"/api/carros/{new_id}/legenda.txt", headers=headers)
    assert caption.status_code == 200
    assert caption.headers["content-disposition"] == 'attachment; filename="legenda.txt"'
    from app.encarte.source import TRACKER_SAMPLE

    assert caption.text == client.get(f"/encarte/{new_id}/caption.txt").text
    assert caption.text == build_caption(TRACKER_SAMPLE)
    priced = client.get(f"/api/carros/{new_id}/legenda.txt?price=125900", headers=headers).text
    assert priced == client.get(f"/encarte/{new_id}/caption.txt?price=125900").text
    assert priced != caption.text

    slide = client.get(f"/api/carros/{new_id}/encarte/1.png?photos=0", headers=headers)
    assert slide.status_code == 200 and slide.content.startswith(b"\x89PNG")
    assert 'filename="01.png"' in slide.headers["content-disposition"]
    assert slide.content == client.get(f"/encarte/{new_id}/slide/0.png?photos=0").content
    assert client.get(f"/api/carros/{new_id}/encarte/0.png", headers=headers).status_code == 404

    story = client.get(f"/api/carros/{new_id}/story.png", headers=headers)
    assert story.status_code == 200 and story.content.startswith(b"\x89PNG")
    assert "attachment;" in story.headers["content-disposition"]
    assert story.content == client.get(f"/encarte/{new_id}/story.png").content

    zipped = client.get(f"/api/carros/{new_id}/encarte.zip?photos=0", headers=headers)
    assert zipped.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(zipped.content))
    assert archive.namelist() == ["01.png", "legenda.txt"]
    assert archive.read("legenda.txt").decode("utf-8") == caption.text

    fotos = client.get(f"/api/carros/{new_id}/fotos.json", headers=headers).json()
    assert fotos["car_id"] == new_id and len(fotos["photos"]) >= 2
    assert _posted(conn, new_id) == 0 and _posts(conn, new_id) == []
    assert client.get(f"/api/carros/{new_id}/story.png", follow_redirects=False).status_code == 401


def test_vercel_rejects_oversized_zip(client, bot_env, car, conn, offline_render, monkeypatch):
    new_id, _old = _seed_pending(car, conn)
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr("app.bot_api.VERCEL_BODY_LIMIT", 10)
    r = client.get(f"/api/carros/{new_id}/encarte.zip?photos=0", headers=_auth())
    assert r.status_code == 413 and "4,5 MB" in r.json()["error"]
    assert _posted(conn, new_id) == 0


def test_proximo_ignora_carro_sem_foto(client, bot_env, car, conn):
    new_id, _old = _seed_pending(car, conn)
    conn.execute("UPDATE cars SET photo_url = NULL WHERE id = ?", (new_id,))
    conn.commit()
    fila = client.get("/api/fila", headers=_auth()).json()
    assert fila["proximo_id"] is None
    sem = next(c for c in fila["estoque"] if c["id"] == new_id)
    assert sem["tem_fotos"] is False and sem["postado"] is False


def test_preco_tem_dois_status(client, bot_env, car, conn):
    _seed_pending(car, conn)
    from app.services.prices import run_price_check

    run_price_check(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=9_000_000),
                           car("2", "CHEVROLET TRACKER 1.0 TURBO 2024", price=12_000_000)])
    fila = client.get("/api/fila", headers=_auth()).json()
    alerta = fila["preco_caiu"][0]["alerta_id"]
    assert fila["preco_caiu"][0]["postado_novo_preco"] is None
    assert fila["preco_caiu"][0]["artes_atualizadas"] is None
    painel = client.get("/").text
    assert "Postar novo preço" in painel and "Atualizar artes" in painel
    assert "Falta postar o novo preço" in painel and "btn-warn" in painel
    r = client.post(f"/api/alertas-preco/{alerta}/postado", headers=_auth(),
                    json={"data": "2026-11-28T08:10:00-03:00"})
    assert r.status_code == 200 and r.json()["tratado"] is False
    assert r.json()["postado_novo_preco"].startswith("2026-11-28T08:10:00")
    card = client.get("/").text
    assert "✓ Postado em" in card and "Falta atualizar as artes" in card
    assert "btn-success" in card and "Atualizar artes" in card
    assert client.post(f"/alerts/{alerta}/artes").status_code == 200
    assert client.get("/api/fila", headers=_auth()).json()["preco_caiu"] == []
    assert "Falta atualizar as artes" not in client.get("/").text
    assert "Postar novo preço" not in client.get("/").text
    # tratado marca os dois de uma vez e não apaga data já gravada
    run_price_check(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=8_000_000),
                           car("2", "CHEVROLET TRACKER 1.0 TURBO 2024", price=12_000_000)])
    outro = client.get("/api/fila", headers=_auth()).json()["preco_caiu"][0]["alerta_id"]
    done = client.post(f"/api/alertas-preco/{outro}/tratado", headers=_auth()).json()
    assert done["tratado"] is True and done["artes_atualizadas"] and done["postado_novo_preco"]
    de_novo = client.post(f"/api/alertas-preco/{outro}/tratado", headers=_auth(),
                          json={"data": "2026-01-01"}).json()
    assert de_novo["postado_novo_preco"] == done["postado_novo_preco"]
    assert client.post("/api/alertas-preco/999/postado", headers=_auth()).status_code == 404


def test_pacote_e_stories_do_dia(client, bot_env, car, conn):
    from datetime import timedelta

    from app.services.prices import run_price_check

    new_id, old_id = _seed_pending(car, conn)
    antigo = db.to_iso(db.now() - timedelta(days=40))
    conn.execute("UPDATE cars SET first_seen = ?, listed_at = NULL, posted = 1 WHERE id = ?", (antigo, old_id))
    conn.execute("UPDATE cars SET photo_url = NULL WHERE id = ?", (new_id,))
    agora = db.to_iso(db.now())
    conn.execute(
        """INSERT INTO cars (external_id, name, name_key, photo_url, price_cents, url, posted, active,
                              first_seen, last_seen)
           VALUES ('8', 'HONDA CITY 2024', 'honda city 2024', 'https://img.test/8.jpg', 9000000, 'u', 0, 1,
                   ?, ?)""",
        (agora, agora),
    )
    conn.execute(
        """INSERT INTO cars (external_id, name, name_key, photo_url, price_cents, url, posted, active,
                              first_seen, last_seen, sold_at)
           VALUES ('9', 'FIAT MOBI 2020', 'fiat mobi 2020', 'https://img.test/9.jpg', 4000000, 'u', 0, 0,
                   ?, ?, ?)""",
        (antigo, antigo, antigo),
    )
    conn.commit()
    run_price_check(conn, [car("1", "BMW 320i 2.0 M SPORT 2020", price=9_000_000)])
    pacote = client.get("/api/pacote-stories", headers=_auth()).json()
    assert pacote["total"] == 2
    assert pacote["stories"][0]["id"] == old_id and pacote["stories"][0]["preco_baixou"] is True
    assert "PRECO-BAIXOU" in pacote["stories"][0]["arquivo"]
    assert pacote["stories"][0]["arquivo"].endswith(f"-{old_id}.png")
    assert "2020" in pacote["stories"][0]["arquivo"]
    assert pacote["stories"][0]["story_url"] == f"/api/carros/{old_id}/story.png"
    assert pacote["stories"][1]["preco_baixou"] is False
    assert "Preço baixou" in pacote["mensagem"] and "→" in pacote["mensagem"]
    assert pacote["sem_foto"][0]["id"] == new_id
    assert "fora do pacote" in pacote["mensagem"]
    assert all(item["nome"] != "FIAT MOBI 2020" for item in pacote["stories"])
    dia = client.get("/api/stories-do-dia?recentes=1&antigos=1&dias_minimo=21", headers=_auth()).json()
    assert [(s["papel"], s["id"]) for s in dia["stories"]] == [("recente", pacote["stories"][1]["id"]), ("antigo", old_id)]
    ids = [s["id"] for s in dia["stories"]]
    assert new_id not in ids
    assert dia["stories"][0]["story_url"].endswith("/story.png")
    de_novo = client.get("/api/stories-do-dia?recentes=1&antigos=1&dias_minimo=21", headers=_auth()).json()
    assert [s["id"] for s in de_novo["stories"]] == ids
    assert client.get("/api/stories-do-dia?recentes=99", headers=_auth()).status_code == 400


def test_login_page_still_works_with_the_api_mounted(client, monkeypatch):
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("SESSION_SECRET", "segredo-" + "w" * 24)
    monkeypatch.setenv("BOT_API_TOKEN", TOKEN)
    assert client.get("/login").status_code == 200
    assert client.get("/", follow_redirects=False).status_code == 303
    assert client.post("/login", data={"password": PASSWORD}, follow_redirects=False).status_code == 303
    assert client.get("/cars").status_code == 200
