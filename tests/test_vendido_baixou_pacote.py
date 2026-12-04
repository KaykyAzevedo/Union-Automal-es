"""Legenda VENDIDO, carrossel BAIXOU O PREÇO e pacote de stories da semana.
A Graph API é sempre falsa (FakeIG / httpx.MockTransport): nada aqui publica nem abre a rede."""
from __future__ import annotations

import io
import zipfile
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from PIL import Image

from app import db
from app.services.prices import run_price_check
from app.services.sync import run_poll
from test_bot_api import TOKEN, _auth, bot_env, offline_render  # noqa: F401
from test_instagram import IG_TOKEN, USER, _client, _publishes, ig_env  # noqa: F401

BMW = "BMW 320I 2.0 M SPORT 2020"
TRACKER = "CHEVROLET TRACKER 1.0 TURBO FLEX LTZ AUTOMÁTICO 2025/2026"


def _ids(conn) -> dict[str, int]:
    return {r["external_id"]: r["id"] for r in conn.execute("SELECT id, external_id FROM cars")}


def _sell(conn, car_id):
    from app.services.sold import mark_gone

    assert mark_gone(conn, car_id, db.to_iso(db.now()))


def _old(conn, car_id, days=30):
    when = db.to_iso(db.now() - timedelta(days=days))
    conn.execute("UPDATE cars SET first_seen = ?, listed_at = NULL WHERE id = ?", (when, car_id))
    conn.commit()


def _feed_rows(conn, car_id):
    return [dict(r) for r in conn.execute(
        "SELECT ig_media_id, permalink, caption, campanha, origin, sold_caption_at FROM car_posts "
        "WHERE car_id = ? AND kind = 'feed' ORDER BY id", (car_id,))]


# --- Feature 1: publicar grava media_id/permalink/legenda; vendido mantém ------------

def test_feed_publish_persists_media_permalink_caption_and_survives_sale(client, ig_env, car, conn, offline_render):
    run_poll(conn, [car("1", BMW)])
    run_poll(conn, [car("1", BMW), car("2", TRACKER, price=12_990_000)])
    new_id = _ids(conn)["2"]
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0, 1]})
    assert r.status_code == 200, r.text
    rows = _feed_rows(conn, new_id)
    assert len(rows) == 1
    assert rows[0]["ig_media_id"] == r.json()["ig_media_id"]
    assert rows[0]["permalink"] == r.json()["permalink"] and rows[0]["permalink"].startswith("https://")
    assert rows[0]["caption"].startswith("🚘 CHEVROLET TRACKER") and rows[0]["campanha"] is None

    _sell(conn, new_id)
    # a próxima coleta sem o carro também não apaga nada
    run_poll(conn, [car("1", BMW)])
    assert _feed_rows(conn, new_id) == rows
    fila = client.get("/api/fila", headers=_auth()).json()
    vendido = next(v for v in fila["vendidos"] if v["carro"]["id"] == new_id)
    assert vendido["carro"]["posts"]["feed"] is not None


def test_permalink_failure_is_tolerated(client, ig_env, car, conn, offline_render, monkeypatch):
    run_poll(conn, [car("1", BMW)])
    run_poll(conn, [car("1", BMW), car("2", TRACKER)])
    new_id = _ids(conn)["2"]
    monkeypatch.setattr(ig_env, "permalink", lambda media_id: None)
    r = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0]})
    assert r.status_code == 200 and r.json()["permalink"] is None
    row = _feed_rows(conn, new_id)[0]
    assert row["ig_media_id"] == r.json()["ig_media_id"] and row["permalink"] is None and row["caption"]


# --- marcar-vendido ------------------------------------------------------------------

def test_marcar_vendido_404_409_200(client, ig_env, car, conn, offline_render):
    run_poll(conn, [car("1", BMW)])
    run_poll(conn, [car("1", BMW), car("2", TRACKER)])
    old_id, new_id = _ids(conn)["1"], _ids(conn)["2"]
    assert client.post("/api/instagram/marcar-vendido/999", headers=_auth()).status_code == 404
    assert client.post(f"/api/instagram/marcar-vendido/{new_id}").status_code == 401
    assert client.post(f"/api/instagram/marcar-vendido/{new_id}", headers=_auth()).status_code == 409

    published = client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0, 1]}).json()
    calls_before = list(ig_env.calls)
    _sell(conn, new_id)
    r = client.post(f"/api/instagram/marcar-vendido/{new_id}", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    original = _feed_rows(conn, new_id)[0]["caption"]
    assert body["id"] == new_id
    assert body["legenda"] == "🔴 VENDIDO\n\n" + original
    assert body["legenda"].split("\n")[:2] == ["🔴 VENDIDO", ""]
    assert body["media_id"] == published["ig_media_id"] and body["permalink"] == published["permalink"]
    assert body["legenda_origem"] == "post" and body["legenda_vendido_em"]
    assert _feed_rows(conn, new_id)[0]["sold_caption_at"]
    assert ig_env.calls == calls_before  # nada no Instagram

    # vendido sem post gravado: legenda regenerada pelo builder do Editor, sem link
    _sell(conn, old_id)
    fallback = client.post(f"/api/instagram/marcar-vendido/{old_id}", headers=_auth()).json()
    assert fallback["legenda"].startswith("🔴 VENDIDO\n\n🚘 BMW")
    assert fallback["permalink"] is None and fallback["media_id"] is None and fallback["legenda_origem"] == "gerada"

    conn.execute("UPDATE cars SET not_sale = 1 WHERE id = ?", (old_id,))
    conn.commit()
    assert client.post(f"/api/instagram/marcar-vendido/{old_id}", headers=_auth()).status_code == 409


def test_vendido_prefix_not_duplicated():
    from app.services.sold_caption import vendido_caption

    once = vendido_caption("🚘 CARRO\n💰 R$ 1,00")
    assert vendido_caption(once) == once


def test_panel_lists_sold_with_feed_post(client, ig_env, car, conn, offline_render):
    run_poll(conn, [car("1", BMW)])
    run_poll(conn, [car("1", BMW), car("2", TRACKER)])
    new_id = _ids(conn)["2"]
    client.post(f"/api/instagram/publicar/{new_id}/feed", headers=_auth(), json={"fotos": [0]})
    _sell(conn, new_id)
    page = client.get("/instagram/legendas-vendido")
    assert page.status_code == 200
    assert "🔴 VENDIDO" in page.text and "Abrir post" in page.text and "Copiar" in page.text
    assert f'id="car-{new_id}"' in page.text
    assert "/instagram/legendas-vendido" in client.get("/").text


# --- backfill (só leitura) -------------------------------------------------------------

def _media(mid, caption, ts="2026-11-21T11:00:00+0000"):
    return {"id": mid, "caption": caption, "permalink": f"https://www.instagram.com/p/{mid}/", "timestamp": ts}


def _bf_cars():
    from app.services.sold_caption import _title_key

    def c(i, name, ano, ano_fab=None, precos=()):
        return {"id": i, "name": name, "title": _title_key(name), "ano": ano, "ano_fab": ano_fab,
                "precos": set(precos)}

    return [c(1, "TOYOTA COROLLA 2.0 XEI 2022", 2022, precos={10_000_000}),
            c(2, "TOYOTA COROLLA 2.0 XEI 2024", 2024),
            c(3, "JEEP COMPASS 1.3 T270 LONGITUDE 2023/2024", 2024, 2023)]


def test_backfill_matching_only_when_unique_and_confident():
    from app.services.sold_caption import match_media

    media = [
        _media("m1", "🚘 TOYOTA COROLLA 2.0 XEI\n📅 Ano: 2022\n💰 R$ 100.000,00"),
        _media("m2", "🚘 JEEP COMPASS 1.3 T270 LONGITUDE\n📅 Ano: 2023/2024"),
        _media("m3", "🚘 JEEP COMPASS 1.3 T270 LONGITUDE\n📅 Ano: 2023/2024\nrepost"),  # 2 posts p/ o mesmo carro
        _media("m4", "TOYOTA COROLLA 2.0 XEI sem ano nem preço"),
        _media("m5", "🔻 BAIXOU O PREÇO!\n🚘 Toyota COROLLA 2022 — de R$ 1,00"),
    ]
    pairs, ambiguous = match_media(media, _bf_cars())
    assert [(p["media"]["id"], p["car"]["id"]) for p in pairs] == [("m1", 1)]
    assert {a["media_id"] for a in ambiguous} == {"m2", "m3"}


def test_backfill_route_simular_does_not_write_then_writes(client, ig_env, car, conn, monkeypatch):
    run_poll(conn, [car("1", "TOYOTA COROLLA 2.0 XEI 2022", price=10_000_000)])
    car_id = _ids(conn)["1"]
    asked = []

    def recent_media(limit):
        asked.append(limit)
        return [_media("m1", "🚘 TOYOTA COROLLA 2.0 XEI\n📅 Ano: 2022"), _media("m9", "outro post")]

    monkeypatch.setattr(ig_env, "recent_media", recent_media, raising=False)
    r = client.post("/api/instagram/backfill-posts", headers=_auth())
    assert r.status_code == 200 and r.json()["simulado"] is True
    assert [p["carro_id"] for p in r.json()["propostas"]] == [car_id]
    assert _feed_rows(conn, car_id) == []
    r = client.post("/api/instagram/backfill-posts?simular=false&limite=50", headers=_auth())
    assert r.json()["gravados"] == 1 and asked == [200, 50]
    row = _feed_rows(conn, car_id)[0]
    assert row["ig_media_id"] == "m1" and row["origin"] == "backfill" and row["permalink"].endswith("/m1/")
    posted_at = conn.execute("SELECT posted_at FROM car_posts WHERE car_id = ?", (car_id,)).fetchone()[0]
    assert posted_at.startswith("2026-11-21T08:00:00")
    # de novo: mídia já registrada não entra
    assert client.post("/api/instagram/backfill-posts?simular=false", headers=_auth()).json()["gravados"] == 0
    assert _publishes(ig_env) == []


def test_recent_media_paginates_by_cursor_and_only_gets():
    seen = []

    def handler(request: httpx.Request):
        assert request.method == "GET" and IG_TOKEN not in str(request.url)
        seen.append(dict(parse_qs(urlsplit(str(request.url)).query)))
        after = parse_qs(urlsplit(str(request.url)).query).get("after", [None])[0]
        if after is None:
            return httpx.Response(200, json={"data": [{"id": "a"}, {"id": "b"}],
                                             "paging": {"cursors": {"after": "CUR"}, "next": "https://x?access_token=T"}})
        return httpx.Response(200, json={"data": [{"id": "c"}], "paging": {"cursors": {"after": "Z"}}})

    with _client(handler) as client:
        items = client.recent_media(limit=10, page_size=2)
    assert [i["id"] for i in items] == ["a", "b", "c"]
    assert seen[0]["fields"] == ["id,caption,permalink,timestamp"] and seen[1]["after"] == ["CUR"]


# --- Feature 2: BAIXOU O PREÇO ----------------------------------------------------------

def _drops(conn, car, specs):
    """specs: [(ext, nome, preço antigo, preço novo)]. Cria baseline e baixa os preços."""
    run_poll(conn, [car(e, n, price=old) for e, n, old, _new in specs])
    run_price_check(conn, [car(e, n, price=new) for e, n, _old, new in specs])
    return _ids(conn)


def test_baixou_ordering_max_fotos_and_exclusions(conn, car):
    from app.services import baixou

    specs = [(str(i), f"MARCA MODELO{i} 1.0 2020", 10_000_000 + i * 1_000_000, 10_000_000 + i * 1_000_000 - 500_000)
             for i in range(1, 12)]
    specs.append(("big", "JAGUAR F-PACE 3.0 P340 SE 2022/2023", 31_990_000, 27_990_000))
    specs.append(("pct", "FIAT MOBI 1.0 LIKE 2020", 5_000_000, 4_500_000))  # mesma queda que... maior %
    specs.append(("sold", "AUDI Q3 2.0 2024", 30_000_000, 20_000_000))
    specs.append(("posted", "BMW X4 2.0 2022", 30_000_000, 21_000_000))
    ids = _drops(conn, car, specs)
    _sell(conn, ids["sold"])
    from app.services.bot import mark_price_flag

    posted_alert = conn.execute("SELECT id FROM price_alerts WHERE car_id = ?", (ids["posted"],)).fetchone()[0]
    mark_price_flag(conn, posted_alert, "postado")

    drops = baixou.candidates(conn)
    car_ids = [d.car_id for d in drops]
    assert ids["sold"] not in car_ids and ids["posted"] not in car_ids
    assert car_ids[0] == ids["big"] and drops[0].drop_cents == 4_000_000
    # 500k de queda: empate, a de maior % (Mobi: 10%) vem antes dos MODELOs
    assert car_ids[1] == ids["pct"]
    assert len(baixou.select(conn, None)) == 10
    assert drops[0].label == "Jaguar F-PACE 2023"
    chosen = baixou.select(conn, baixou.parse_fotos(f"{ids['3']},{ids['big']}"))
    assert [d.car_id for d in chosen] == [ids["3"], ids["big"]]
    with pytest.raises(ValueError):
        baixou.select(conn, [ids["sold"]])
    with pytest.raises(ValueError):
        baixou.parse_fotos(",".join(str(i) for i in range(1, 12)))
    with pytest.raises(ValueError):
        baixou.parse_fotos("1,1")


def test_baixou_caption_style(conn, car):
    from app.services import baixou

    _drops(conn, car, [("a", "JAGUAR F-PACE 3.0 P340 SE 2022/2023", 31_990_000, 27_990_000),
                       ("b", "AUDI A5 2.0 TFSI 2022", 22_990_000, 21_990_000)])
    text = baixou.build_caption(baixou.candidates(conn))
    assert text.startswith("🔻 BAIXOU O PREÇO!")
    assert "🚘 Jaguar F-PACE 2023 — de R$ 319.900,00 por R$ 279.900,00" in text
    assert "(21) 99647-9014" in text and "#BaixouOPreço" in text and "#UnionVeiculos" in text
    assert len(text) <= 2200


def test_baixou_listing_and_previews(client, bot_env, car, conn, offline_render):
    ids = _drops(conn, car, [("a", "JAGUAR F-PACE 3.0 P340 SE 2022/2023", 31_990_000, 27_990_000),
                             ("b", "AUDI A5 2.0 TFSI 2022", 22_990_000, 21_990_000)])
    r = client.get("/api/instagram/preco-baixou", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert [s["carro_id"] for s in body["slides"]] == [ids["a"], ids["b"]] and body["formato"] == "carrossel"
    assert client.get(f"/api/instagram/preco-baixou?fotos={ids['b']}", headers=_auth()).json()["itens"] == 1
    assert client.get("/api/instagram/preco-baixou?fotos=abc", headers=_auth()).status_code == 400
    jpg = client.get(f"/api/instagram/preco-baixou/{ids['a']}.jpg", headers=_auth())
    assert jpg.status_code == 200 and jpg.content.startswith(b"\xff\xd8")
    assert Image.open(io.BytesIO(jpg.content)).size == (1080, 1350)
    assert client.get("/api/instagram/preco-baixou/999.jpg", headers=_auth()).status_code == 404
    panel = client.get("/instagram/preco-baixou").json()
    assert panel["slides"][0]["preview_url"] == f"/instagram/preco-baixou/{ids['a']}.jpg"
    assert "baixou-panel" in client.get("/").text


def test_render_baixou_is_1080x1350():
    from app.encarte.baixou import render_baixou
    from app.encarte.source import TRACKER_SAMPLE

    img = render_baixou(TRACKER_SAMPLE, Image.new("RGB", (800, 600), (90, 90, 90)), 13_990_000, 12_990_000)
    assert img.size == (1080, 1350) and img.mode == "RGB"
    from app.services.ig_publish import to_jpeg
    from app.encarte.render import to_png

    data = to_jpeg(to_png(img), 0.8, 1.91)
    assert data.startswith(b"\xff\xd8") and Image.open(io.BytesIO(data)).size == (1080, 1350)


def test_publicar_preco_baixou_simular_no_graph_no_marks(client, ig_env, car, conn, offline_render):
    ids = _drops(conn, car, [("a", "JAGUAR F-PACE 3.0 P340 SE 2022/2023", 31_990_000, 27_990_000),
                             ("b", "AUDI A5 2.0 TFSI 2022", 22_990_000, 21_990_000)])
    r = client.post("/api/instagram/publicar-preco-baixou?simular=true", headers=_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["simulado"] is True and body["postado"] is False and body["formato"] == "carrossel"
    assert len(body["imagens"]) == 2 and "/api/instagram/midia/baixou/" in body["imagens"][0]
    assert body["legenda"].startswith("🔻 BAIXOU O PREÇO!")
    assert _publishes(ig_env) == [] and ig_env.published == []
    assert conn.execute("SELECT COUNT(*) FROM price_alerts WHERE posted_at IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM car_posts").fetchone()[0] == 0
    # a URL assinada que a Meta baixaria funciona sem Bearer e devolve o slide
    url = urlsplit(body["imagens"][0])
    jpg = client.get(url.path + "?" + url.query)
    assert jpg.status_code == 200 and Image.open(io.BytesIO(jpg.content)).size == (1080, 1350)
    assert client.get(url.path + "?" + url.query.replace("old=", "old=1")).status_code == 400
    # fotos pela query, na ordem pedida
    one = client.post(f"/api/instagram/publicar-preco-baixou?simular=true&fotos={ids['b']}", headers=_auth()).json()
    assert one["carros"] == [ids["b"]] and one["formato"] == "imagem"
    bad = client.post("/api/instagram/publicar-preco-baixou?simular=true", headers=_auth(), json={"fotos": [999]})
    assert bad.status_code == 400


def test_publicar_preco_baixou_real_marks_and_lock(client, ig_env, car, conn, offline_render):
    ids = _drops(conn, car, [("a", "JAGUAR F-PACE 3.0 P340 SE 2022/2023", 31_990_000, 27_990_000),
                             ("b", "AUDI A5 2.0 TFSI 2022", 22_990_000, 21_990_000),
                             ("c", "FIAT MOBI 1.0 LIKE 2020", 5_000_000, 4_500_000)])
    # trava: outro pedido em andamento → 409 sem chamar a Graph API
    conn.execute("INSERT INTO ig_publish_inflight (car_id, kind, started_at) VALUES (0, 'baixou', ?)",
                 (db.to_iso(db.now()),))
    conn.commit()
    locked = client.post("/api/instagram/publicar-preco-baixou", headers=_auth(),
                         json={"fotos": [ids["a"], ids["b"]]})
    assert locked.status_code == 409 and locked.json()["em_andamento"] is True
    assert _publishes(ig_env) == []
    conn.execute("DELETE FROM ig_publish_inflight")
    conn.commit()

    r = client.post("/api/instagram/publicar-preco-baixou", headers=_auth(), json={"fotos": [ids["a"], ids["b"]]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["postado"] is True and body["ig_media_id"] and body["permalink"].startswith("https://")
    call = _publishes(ig_env)[0]
    assert call[0] == "carousel" and len(call[1]) == 2 and call[2].startswith("🔻 BAIXOU O PREÇO!")
    for key in ("a", "b"):
        rows = _feed_rows(conn, ids[key])
        assert rows[0]["campanha"] == "baixou" and rows[0]["ig_media_id"] == body["ig_media_id"]
        assert rows[0]["permalink"] == body["permalink"] and rows[0]["caption"] == call[2]
        assert conn.execute("SELECT posted_at FROM price_alerts WHERE car_id = ?", (ids[key],)).fetchone()[0]
    assert conn.execute("SELECT posted_at FROM price_alerts WHERE car_id = ?", (ids["c"],)).fetchone()[0] is None
    assert conn.execute("SELECT COUNT(*) FROM ig_publish_inflight").fetchone()[0] == 0
    # o carrossel não conta como o post do próprio carro (fila/editor)
    fila = client.get("/api/fila", headers=_auth()).json()
    assert next(c for c in fila["estoque"] if c["id"] == ids["a"])["ultimo_feed"] is None
    # já postados saem da lista; o que sobrou vira post de imagem única
    single = client.post("/api/instagram/publicar-preco-baixou", headers=_auth())
    assert single.status_code == 200 and single.json()["carros"] == [ids["c"]]
    assert _publishes(ig_env)[-1][0] == "single"
    empty = client.post("/api/instagram/publicar-preco-baixou", headers=_auth())
    assert empty.status_code == 404


# --- Feature 3: pacote de stories --------------------------------------------------------

def test_story_with_seal_renders():
    from app.encarte.render import render_story
    from app.encarte.source import TRACKER_SAMPLE

    top, interior = Image.new("RGB", (800, 600), (120, 20, 20)), Image.new("RGB", (800, 600), (40, 40, 40))
    plain = render_story(TRACKER_SAMPLE, top, interior)
    sealed = render_story(TRACKER_SAMPLE, top, interior, old_price_cents=13_990_000)
    assert plain.size == sealed.size == (1080, 1920)
    assert plain.tobytes() != sealed.tobytes()
    # preço antigo menor/igual ao atual: sem selo
    assert render_story(TRACKER_SAMPLE, top, interior, old_price_cents=12_990_000).tobytes() == plain.tobytes()


def _pack_setup(conn, car):
    run_poll(conn, [car("old", "BMW 320I 2.0 M SPORT 2020", price=20_000_000),
                    car("drop", "AUDI A5 2.0 TFSI 2022", price=22_990_000),
                    car("gone", "FIAT MOBI 1.0 2020", price=4_000_000)])
    run_poll(conn, [car("old", "BMW 320I 2.0 M SPORT 2020", price=20_000_000),
                    car("drop", "AUDI A5 2.0 TFSI 2022", price=22_990_000),
                    car("gone", "FIAT MOBI 1.0 2020", price=4_000_000),
                    car("new", "CHEVROLET TRACKER 1.0 TURBO 2026", price=12_990_000)])
    ids = _ids(conn)
    for key in ("old", "drop", "gone"):
        _old(conn, ids[key])
    run_price_check(conn, [car("drop", "AUDI A5 2.0 TFSI 2022", price=21_990_000)], track=False)
    _sell(conn, ids["gone"])
    return ids


def test_pack_groups_excludes_sold_and_uses_current_price(client, bot_env, car, conn):
    ids = _pack_setup(conn, car)
    pack = client.get("/api/pacote-stories", headers=_auth()).json()
    groups = {s["chave"]: [i["id"] for i in s["stories"]] for s in pack["secoes"]}
    assert groups == {"novos": [ids["new"]], "baixou": [ids["drop"]], "demais": [ids["old"]]}
    assert ids["gone"] not in [s["id"] for s in pack["stories"]]
    drop = next(s for s in pack["stories"] if s["id"] == ids["drop"])
    assert drop["preco_atual_centavos"] == 21_990_000 and drop["preco_anterior_centavos"] == 22_990_000
    assert drop["pasta"] == "2 - Baixou o preço" and drop["arquivo_pacote"].startswith("01-PRECO-BAIXOU-")
    assert drop["story_jpg_url"] == f"/api/pacote-stories/{ids['drop']}.jpg"
    # o preço muda de novo: o pacote acompanha
    run_price_check(conn, [car("drop", "AUDI A5 2.0 TFSI 2022", price=20_990_000)], track=False)
    pack = client.get("/api/pacote-stories", headers=_auth()).json()
    assert next(s for s in pack["stories"] if s["id"] == ids["drop"])["preco_atual_centavos"] == 20_990_000
    # alerta dispensado há mais de 7 dias não conta mais como "baixou"
    conn.execute("UPDATE price_alerts SET dismissed = 1, created_at = ?",
                 (db.to_iso(db.now() - timedelta(days=10)),))
    conn.commit()
    pack = client.get("/api/pacote-stories", headers=_auth()).json()
    assert {s["chave"]: s["total"] for s in pack["secoes"]} == {"novos": 1, "baixou": 0, "demais": 2}


def test_whatsapp_text(client, bot_env, car, conn):
    ids = _pack_setup(conn, car)
    text = client.get("/api/pacote-stories/whatsapp.txt", headers=_auth()).text
    assert text.index("*Novos da semana*") < text.index("*Baixou o preço*") < text.index("*Demais carros*")
    assert "Audi A5 2.0 TFSI 2022 — de ~R$ 229.900~ por *R$ 219.900*" in text
    assert "Chevrolet TRACKER 1.0 TURBO 2026 — R$ 129.900" in text
    assert "FIAT MOBI" not in text.upper()
    assert "(21) 99647-9014" in text and "unionrioveiculos.com.br" in text
    assert ids


def test_pack_zip_structure(client, bot_env, car, conn, offline_render, monkeypatch):
    from app.services import pack

    ids = _pack_setup(conn, car)
    r = client.get("/api/pacote-stories.zip", headers=_auth())
    assert r.status_code == 200
    archive = zipfile.ZipFile(io.BytesIO(r.content))
    names = archive.namelist()
    assert names[-1] == "whatsapp.txt"
    folders = [n.split("/")[0] for n in names[:-1]]
    assert folders == ["1 - Novos da semana", "2 - Baixou o preço", "3 - Demais carros"]
    assert names[1].endswith(f"-{ids['drop']}.jpg") and "PRECO-BAIXOU" in names[1]
    story = Image.open(io.BytesIO(archive.read(names[1])))
    assert story.size == (1080, 1920) and story.format == "JPEG"
    assert len(archive.read(names[1])) <= pack.PACK_JPEG_MAX

    monkeypatch.setattr(pack, "STORIES_PER_PART", 2)
    p2 = zipfile.ZipFile(io.BytesIO(client.get("/api/pacote-stories.zip?parte=2", headers=_auth()).content))
    assert p2.namelist() == [f"3 - Demais carros/01-bmw-320i-2-0-m-sport-2020-{ids['old']}.jpg"]
    assert client.get("/api/pacote-stories.zip?parte=3", headers=_auth()).status_code == 400
    one = client.get(f"/api/pacote-stories/{ids['drop']}.jpg", headers=_auth())
    assert one.status_code == 200 and one.content.startswith(b"\xff\xd8")
    assert client.get(f"/api/pacote-stories/{ids['gone']}.jpg", headers=_auth()).status_code == 404

    # na Vercel, ZIP acima do limite vira 413 com o caminho das partes
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr("app.bot_api.VERCEL_BODY_LIMIT", 10)
    big = client.get("/api/pacote-stories.zip", headers=_auth())
    assert big.status_code == 413 and "parte=" in big.json()["error"]


def test_pack_panel_page(client, car, conn):
    _pack_setup(conn, car)
    page = client.get("/pacote-stories")
    assert page.status_code == 200
    for text in ("Novos da semana", "Baixou o preço", "Demais carros", "pack-whatsapp", "Baixar ZIP"):
        assert text in page.text
    assert 'href="/pacote-stories"' in client.get("/").text
