"""Stories do dia publicados pelo cron. Reusa a fila e o publicar que já existem."""
from __future__ import annotations

import json
import logging

from fastapi import HTTPException

from .. import db

log = logging.getLogger("union.stories_auto")

RECENTES = 3
ANTIGOS = 2
_MAX = 20
# 404 (carro/anúncio não existe) e 410 (detalhe deu 404 ou "já foi vendido"; ver main._detail_or_502).
# Só esses puxam substituto; 5xx/502/timeout seguem como erro comum.
_GONE = {404, 410}
GONE_ERRO = "vendido/anúncio removido"


def get_config(conn) -> dict:
    row = conn.execute("SELECT ativo, recentes, antigos FROM stories_auto WHERE id = 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO stories_auto (id, ativo, recentes, antigos) VALUES (1, 0, ?, ?)",
            (RECENTES, ANTIGOS),
        )
        conn.commit()
        return {"ativo": False, "recentes": RECENTES, "antigos": ANTIGOS}
    return {"ativo": bool(row["ativo"]), "recentes": int(row["recentes"]), "antigos": int(row["antigos"])}


def set_config(conn, *, ativo: bool | None, recentes: int | None, antigos: int | None) -> dict:
    current = get_config(conn)
    if recentes is None:
        recentes = current["recentes"]
    if antigos is None:
        antigos = current["antigos"]
    if isinstance(recentes, bool) or isinstance(antigos, bool):
        raise ValueError("recentes e antigos: 0 a 20")
    if not (0 <= int(recentes) <= _MAX and 0 <= int(antigos) <= _MAX):
        raise ValueError("recentes e antigos: 0 a 20")
    if ativo is None:
        ativo = current["ativo"]
    conn.execute(
        "UPDATE stories_auto SET ativo = ?, recentes = ?, antigos = ? WHERE id = 1",
        (1 if ativo else 0, int(recentes), int(antigos)),
    )
    conn.commit()
    return get_config(conn)


def list_log(conn, limite: int) -> list[dict]:
    if not 1 <= limite <= 100:
        raise ValueError("limite: 1 a 100")
    rows = conn.execute(
        """SELECT id, started_at, finished_at, simulado, resultado, publicados, erros
           FROM stories_auto_log ORDER BY id DESC LIMIT ?""",
        (limite,),
    ).fetchall()
    out = []
    for row in rows:
        out.append({
            "id": row["id"],
            "inicio": row["started_at"],
            "fim": row["finished_at"],
            "simulado": bool(row["simulado"]),
            "resultado": row["resultado"],
            "publicados": json.loads(row["publicados"]),
            "erros": json.loads(row["erros"]),
        })
    return out


def _quota_remaining():
    from .ig_publish import build_client

    with build_client() as client:
        return client.publishing_limit().remaining


def _finish(conn, log_id: int, *, simulado: bool, resultado: str, publicados: list, erros: list) -> None:
    conn.execute(
        """UPDATE stories_auto_log
           SET finished_at = ?, simulado = ?, resultado = ?, publicados = ?, erros = ?
           WHERE id = ?""",
        (db.to_iso(db.now()), 1 if simulado else 0, resultado,
         json.dumps(publicados, ensure_ascii=False), json.dumps(erros, ensure_ascii=False), log_id),
    )
    conn.commit()


def run_stories_auto(conn, request, *, simular: bool) -> dict:
    """Publica a fila do dia. Desligado só grava o log. Simular não publica nem marca."""
    from .ig_publish import PublishBlocked, publish_car
    from .pack import daily_stories

    cfg = get_config(conn)
    cur = conn.execute(
        """INSERT INTO stories_auto_log (started_at, simulado, resultado, publicados, erros)
           VALUES (?, ?, 'executou', '[]', '[]')""",
        (db.to_iso(db.now()), 1 if simular else 0),
    )
    log_id = cur.lastrowid
    conn.commit()
    publicados: list[dict] = []
    erros: list[dict] = []
    resultado = "executou"
    try:
        if not cfg["ativo"]:
            resultado = "desligado"
            log.info("stories-auto desligado")
            return _body(simular, resultado, publicados, erros)
        batch = daily_stories(conn, recentes=cfg["recentes"], antigos=cfg["antigos"])
        remaining = None
        if not simular:
            try:
                remaining = _quota_remaining()
            except Exception:
                log.warning("stories-auto: não deu para ler a cota")
                erros.append({"erro": "não deu para ler a cota"})
                return _body(simular, resultado, publicados, erros)
            if remaining < 1:
                erros.append({"erro": "cota esgotada"})
                return _body(simular, resultado, publicados, erros)
        queue = list(batch["stories"])
        tried = {item["id"] for item in queue}
        while queue:
            item = queue.pop(0)
            if remaining is not None and len(publicados) >= remaining:
                erros.append({"erro": "cota esgotada"})
                break
            car_id = item["id"]
            try:
                result = publish_car(
                    conn, request, car_id, "story",
                    origin="api", forcar=_story_antigo(item), simular=simular,
                )
            except HTTPException as exc:
                if exc.status_code in _GONE:
                    # vendido / anúncio removido (já marcado vendido no detalhe): registra e
                    # completa a cota com o próximo elegível do mesmo papel, como no 409
                    log.info("stories-auto: car=%s vendido/anúncio removido, pulando", car_id)
                    erros.append({"id": car_id, "erro": GONE_ERRO})
                    _pull_next(conn, item, tried, queue)
                    continue
                if exc.status_code == 422:
                    erros.append({"id": car_id, "erro": "Anúncio sem fotos"})
                else:
                    erros.append({"id": car_id, "erro": str(exc.detail)})
                continue
            except PublishBlocked as exc:
                if exc.status == 429:
                    erros.append({"erro": "cota esgotada"})
                    break
                if exc.status == 409:
                    # já tem story: não deixa buraco, entra o próximo elegível do mesmo papel
                    log.info("stories-auto: car=%s já tinha story, pulando", car_id)
                    _pull_next(conn, item, tried, queue)
                    continue
                erros.append({"id": car_id, "erro": exc.detail})
                continue
            publicados.append({"id": result["carro_id"], "media_id": result.get("ig_media_id")})
        return _body(simular, resultado, publicados, erros)
    finally:
        _finish(conn, log_id, simulado=simular, resultado=resultado, publicados=publicados, erros=erros)


def _story_antigo(item: dict) -> bool:
    """Só força quando o último story passou da pausa de 48h (o publicar recusaria para sempre)."""
    from .pack import STORY_PAUSA

    ultimo = db.from_iso(item.get("ultimo_story"))
    return ultimo is not None and ultimo <= db.now() - STORY_PAUSA


def _pull_next(conn, item: dict, tried: set[int], queue: list) -> None:
    """Põe no fim da fila o próximo elegível do mesmo papel (não deixa buraco na cota)."""
    extra = _next_eligible(conn, item["papel"], tried)
    if extra is not None:
        tried.add(extra["id"])
        queue.append(extra)


def _next_eligible(conn, papel: str, tried: set[int]) -> dict | None:
    from .pack import daily_stories

    recente = papel == "recente"
    found = daily_stories(conn, recentes=1 if recente else 0, antigos=0 if recente else 1, excluir=tried)
    return found["stories"][0] if found["stories"] else None


def _body(simular: bool, resultado: str, publicados: list, erros: list) -> dict:
    return {
        "ok": True,
        "desligado": resultado == "desligado",
        "simulado": simular,
        "resultado": resultado,
        "publicados": publicados,
        "erros": erros,
    }
