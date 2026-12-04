"""Conexão (SQLite local ou Postgres na nuvem) e schema.

- DATABASE_URL (ou POSTGRES_URL) definido → Postgres via app.pgcompat (mesma API
  do sqlite3: `?`, row["col"], lastrowid). Lido a cada connect().
- Senão → SQLite em UNION_DB_PATH, ou /tmp/union/union.db na Vercel (VERCEL=1,
  efêmero!), ou data/union.db.
"""
from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "union.db"
TZ = ZoneInfo("America/Sao_Paulo")
log = logging.getLogger(__name__)

TABLES = ["cars", "price_history", "tickets", "price_alerts", "sold_alerts", "car_expenses", "runs", "detail_cache",
          "users", "customers", "car_posts", "stories_auto", "stories_auto_log", "ig_publish_inflight"]

# F15: funcionários criados sem senha (password_hash NULL): só entram depois que o admin gera a provisória
SEED_USERS = [
    ("arthur", "Arthur", "comprador,vendedor"),
    ("marcelo", "Marcelo", "comprador,vendedor"),
    ("beto", "Beto", "vendedor"),
    ("thiago", "Thiago", "vendedor"),
    ("haroldo", "Haroldo", "documentador"),
    ("ruan", "Ruan", "chefe"),
]

# ATENÇÃO: no Postgres este script é dividido em comandos por app.pgcompat.split_statements
# (comentários `--` são removidos antes). tests/test_pgcompat_split.py confere cada comando.
SCHEMA = """
CREATE TABLE IF NOT EXISTS cars (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id  TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    name_key     TEXT NOT NULL,
    photo_url    TEXT,
    price_cents  INTEGER,
    url          TEXT NOT NULL,
    posted       INTEGER NOT NULL DEFAULT 0,
    active       INTEGER NOT NULL DEFAULT 1,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    missing_count INTEGER NOT NULL DEFAULT 0,  -- coletas seguidas sem o carro
    sold_at      TEXT,
    in_baseline  INTEGER NOT NULL DEFAULT 0,  -- entrou no registro inicial (1ª coleta): entrada real desconhecida
    listed_at    TEXT,                         -- data de cadastro no site (Last-Modified da foto), se disponível
    listed_at_checked TEXT,                    -- última tentativa de obter listed_at (1x por dia)
    brand        TEXT,                         -- marca em caixa de exibição (app.scraper.brand_from_name)
    cost_cents   INTEGER,                      -- valor pago na compra (equipe)
    sale_price_cents INTEGER,                  -- valor real da venda (NULL: usa price_cents, estimativa)
    story_top    INTEGER,                      -- escolha manual da foto de cima do story (0-based)
    story_int    INTEGER,                      -- escolha manual do painel do story (0-based)
    not_sale     INTEGER NOT NULL DEFAULT 0    -- 1 = sumiu do site mas NAO foi venda (anuncio retirado)
);
CREATE INDEX IF NOT EXISTS ix_cars_name_key ON cars(name_key);

CREATE TABLE IF NOT EXISTS price_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id       INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    price_cents  INTEGER,
    recorded_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_price_history_car ON price_history(car_id);

CREATE TABLE IF NOT EXISTS tickets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id       INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending | done
    created_at   TEXT NOT NULL,
    done_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_tickets_status ON tickets(status);

CREATE TABLE IF NOT EXISTS price_alerts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id           INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    old_price_cents  INTEGER NOT NULL,
    new_price_cents  INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    dismissed        INTEGER NOT NULL DEFAULT 0,
    posted_at        TEXT,                       -- post do novo preco no Instagram
    art_updated_at   TEXT                        -- artes e posts ja com o preco novo
);

CREATE TABLE IF NOT EXISTS sold_alerts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id       INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    created_at   TEXT NOT NULL,
    dismissed    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS car_expenses (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id       INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    description  TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_car_expenses_car ON car_expenses(car_id);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,          -- poll | price_check | daily
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    ok           INTEGER,
    summary      TEXT,
    error        TEXT
);

CREATE TABLE IF NOT EXISTS detail_cache (
    external_id  TEXT PRIMARY KEY,
    data         TEXT NOT NULL,          -- JSON do CarDetail
    fetched_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,          -- minusculo, sem acento nem espaco
    name          TEXT NOT NULL,                 -- nome de exibicao
    roles         TEXT NOT NULL DEFAULT '',      -- cargos separados por virgula (so rotulo, nao muda permissao)
    password_hash TEXT,                          -- NULL = ainda sem senha (nao entra)
    must_change   INTEGER NOT NULL DEFAULT 1,    -- 1 = senha provisoria, troca no proximo acesso
    pw_version    INTEGER NOT NULL DEFAULT 0,    -- sobe a cada troca, reset ou desativacao (derruba sessoes)
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login    TEXT
);

CREATE TABLE IF NOT EXISTS customers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    phone           TEXT NOT NULL,           -- so digitos, com DDD, sem o 55
    email           TEXT,
    birth_day       INTEGER NOT NULL,
    birth_month     INTEGER NOT NULL,
    birth_year      INTEGER,                 -- ano e opcional
    car_text        TEXT,                    -- carro comprado (texto livre)
    purchase_date   TEXT,                    -- data da compra (ISO)
    notes           TEXT,
    created_by      INTEGER,                 -- users.id de quem cadastrou (NULL: admin ou senha unica)
    created_by_name TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    greeted_year    INTEGER,                 -- ano do ultimo parabens enviado
    greeted_by_name TEXT,
    greeted_at      TEXT
);
CREATE INDEX IF NOT EXISTS ix_customers_birthday ON customers(birth_month, birth_day);

CREATE TABLE IF NOT EXISTS car_posts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    car_id     INTEGER NOT NULL REFERENCES cars(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,            -- feed | story
    posted_at   TEXT NOT NULL,            -- instante do post (America/Sao_Paulo)
    origin      TEXT NOT NULL,            -- api | painel
    ig_media_id TEXT,                     -- id da mídia na Graph API, quando publicou por aqui
    permalink   TEXT,                     -- URL do post no Instagram
    caption     TEXT,                     -- legenda publicada (base da legenda VENDIDO)
    campanha    TEXT,                     -- NULL = post do próprio carro, 'baixou' = carrossel BAIXOU O PREÇO
    sold_caption_at TEXT                  -- quando a legenda VENDIDO foi gerada/copiada no painel
);
CREATE INDEX IF NOT EXISTS ix_car_posts_car ON car_posts(car_id, posted_at);

CREATE TABLE IF NOT EXISTS stories_auto (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    ativo     INTEGER NOT NULL DEFAULT 0,   -- 0 = cron só registra desligado
    recentes  INTEGER NOT NULL DEFAULT 3,
    antigos   INTEGER NOT NULL DEFAULT 2
);

CREATE TABLE IF NOT EXISTS stories_auto_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    simulado    INTEGER NOT NULL DEFAULT 0,
    resultado   TEXT NOT NULL,               -- desligado | executou
    publicados  TEXT NOT NULL DEFAULT '[]',  -- JSON [{id, media_id}]
    erros       TEXT NOT NULL DEFAULT '[]'   -- JSON [{id, erro} ou {erro}]
);

-- publicação na Graph API em andamento (car_id, kind): um retry/pedido paralelo recebe 409
-- em vez de postar de novo. Linha antiga (função morta no meio) vence em ig_publish.INFLIGHT_TTL.
CREATE TABLE IF NOT EXISTS ig_publish_inflight (
    car_id     INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    started_at TEXT NOT NULL,
    PRIMARY KEY (car_id, kind)
);
"""
# Postgres: mesmo schema, só a PK autoincremento muda
PG_SCHEMA = SCHEMA.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")


def now() -> datetime:
    return datetime.now(TZ).replace(microsecond=0)


def to_iso(dt: datetime) -> str:
    return dt.isoformat()


def from_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def is_vercel() -> bool:
    return os.environ.get("VERCEL") == "1"


def database_url() -> str | None:
    return os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or None


def db_path() -> Path:
    if os.environ.get("UNION_DB_PATH"):
        return Path(os.environ["UNION_DB_PATH"])
    return Path("/tmp/union/union.db") if is_vercel() else DEFAULT_DB_PATH


def is_postgres(conn) -> bool:
    return getattr(conn, "is_postgres", False)


def connect(path: str | Path | None = None):
    """Abre conexão. `path` explícito → sempre SQLite (aceita ':memory:').
    Sem `path`: DATABASE_URL/POSTGRES_URL → Postgres; senão SQLite em db_path()."""
    if path is None and database_url():
        from .pgcompat import PgConnection

        return PgConnection(database_url())
    target = str(path) if path is not None else str(db_path())
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: o FastAPI abre a dependência get_conn numa thread do
    # pool e roda o endpoint em outra. Cada conexão continua sendo de UMA requisição,
    # usada sequencialmente, então é seguro.
    conn = sqlite3.connect(target, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if target != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


# colunas adicionadas depois da 1ª versão: (tabela, coluna, definição)
MIGRATIONS = [
    ("cars", "missing_count", "INTEGER NOT NULL DEFAULT 0"),
    ("cars", "sold_at", "TEXT"),
    ("cars", "in_baseline", "INTEGER NOT NULL DEFAULT 0"),
    ("cars", "listed_at", "TEXT"),
    ("cars", "listed_at_checked", "TEXT"),
    ("cars", "brand", "TEXT"),
    ("cars", "cost_cents", "INTEGER"),
    ("cars", "sale_price_cents", "INTEGER"),
    ("cars", "not_sale", "INTEGER NOT NULL DEFAULT 0"),
    ("price_alerts", "posted_at", "TEXT"),
    ("price_alerts", "art_updated_at", "TEXT"),
    ("car_posts", "ig_media_id", "TEXT"),
    ("car_posts", "permalink", "TEXT"),
    ("cars", "story_top", "INTEGER"),
    ("cars", "story_int", "INTEGER"),
    ("car_posts", "caption", "TEXT"),
    ("car_posts", "campanha", "TEXT"),
    ("car_posts", "sold_caption_at", "TEXT"),
]


def _columns(conn, table: str) -> set[str]:
    if is_postgres(conn):
        return {r[0] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?", (table,))}
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def seed_users(conn) -> None:
    """F15: garante os funcionários iniciais. Só insere username que ainda não existe: nunca
    reativa, renomeia nem mexe em senha de quem já está no banco. Idempotente."""
    existing = {r[0] for r in conn.execute("SELECT username FROM users")}
    for username, name, roles in SEED_USERS:
        if username in existing:
            continue  # no Postgres até o INSERT que não grava gasta um número da sequência
        conn.execute(
            """INSERT INTO users (username, name, roles, created_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (username) DO NOTHING""", (username, name, roles, to_iso(now())))
    conn.commit()


def migrate(conn) -> None:
    """Adiciona colunas que faltam em bancos antigos. Idempotente, não apaga dados."""
    for table, column, definition in MIGRATIONS:
        if column in _columns(conn, table):
            continue  # no Postgres até o ALTER ... IF NOT EXISTS pede lock exclusivo: só roda se faltar
        if_missing = "IF NOT EXISTS " if is_postgres(conn) else ""  # outra instância pode ter criado agora
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {if_missing}{column} {definition}")
    # Backfill único para bancos anteriores à F6: o registro inicial são os carros com o
    # menor first_seen (todos inseridos com o mesmo timestamp). Só roda se ninguém tiver a flag.
    conn.execute(
        """UPDATE cars SET in_baseline = 1
           WHERE external_id NOT LIKE 'demo-%'
             AND first_seen = (SELECT MIN(first_seen) FROM cars WHERE external_id NOT LIKE 'demo-%')
             AND NOT EXISTS (SELECT 1 FROM cars WHERE in_baseline = 1)"""
    )
    # F9: carro sem foto não conta como postado. Corrige os que entraram como posted=1 sem foto
    # (baseline antigo) e nunca tiveram chamado, para ganharem chamado quando a foto aparecer.
    # Idempotente: posted=1 só vem de baseline com foto ou de chamado concluído.
    conn.execute(
        """UPDATE cars SET posted = 0
           WHERE posted = 1 AND active = 1 AND photo_url IS NULL
             AND external_id NOT LIKE 'demo-%'
             AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.car_id = cars.id)"""
    )
    # F13: marca dos carros anteriores à coluna (o nome já traz a marca na frente)
    missing_brand = conn.execute("SELECT id, name FROM cars WHERE brand IS NULL").fetchall()
    if missing_brand:
        from .services.finance import brand_of

        for row in missing_brand:
            conn.execute("UPDATE cars SET brand = ? WHERE id = ?", (brand_of(row["name"]), row["id"]))
    seed_users(conn)
    conn.commit()


class LockTimeout(Exception):
    """Não foi possível obter o lock dentro do prazo (outra instância está trabalhando)."""


def lock_url() -> str | None:
    """URL DIRETA (sem pooler) para a conexão que segura locks de sessão.

    Com PgBouncer em modo transação (URL pooled do Neon), um lock de sessão fica no
    backend errado. Ordem: DATABASE_URL_UNPOOLED > POSTGRES_URL_NON_POOLING > URL
    principal sem o "-pooler" do host Neon > URL principal."""
    url = os.environ.get("DATABASE_URL_UNPOOLED") or os.environ.get("POSTGRES_URL_NON_POOLING")
    if url:
        return url
    url = database_url()
    return url.replace("-pooler.", ".", 1) if url and "-pooler." in url else url


@contextlib.contextmanager
def advisory_lock(conn, key: str, wait: float = 20.0, required: bool = True):
    """Lock entre instâncias (Postgres); no SQLite não faz nada e rende True.

    Seguro com pooler e com função morta no meio: usa uma conexão PRÓPRIA, direta e
    autocommit (fechá-la solta o lock), e nunca espera para sempre: tenta
    pg_try_advisory_lock até `wait` segundos. Sem lock no prazo: levanta
    LockTimeout se `required`, senão rende False (o chamador segue sem lock).
    Commits na conexão de trabalho `conn` não afetam o lock."""
    if not is_postgres(conn):
        yield True
        return
    import time

    import psycopg

    from .pgcompat import normalize_url

    lock_conn = psycopg.connect(normalize_url(lock_url()), autocommit=True, connect_timeout=10,
                                prepare_threshold=None)
    try:
        deadline = time.monotonic() + wait
        while True:
            acquired = lock_conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (key,)).fetchone()[0]
            if acquired or time.monotonic() >= deadline:
                break
            time.sleep(0.25)
        if not acquired:
            log.warning("lock %r ocupado há mais de %.0fs", key, wait)
            if required:
                raise LockTimeout(key)
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    lock_conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))
                except Exception:  # a conexão vai ser fechada de qualquer jeito
                    pass
    finally:
        lock_conn.close()


def init_db(conn=None) -> None:
    """Cria tabelas e aplica migrações (idempotente, nos dois bancos)."""
    own = conn is None
    conn = conn or connect()
    try:
        # várias instâncias frias da Vercel podem subir juntas: serializa o DDL
        with advisory_lock(conn, "union:init_db", wait=15, required=False):
            conn.executescript(PG_SCHEMA if is_postgres(conn) else SCHEMA)
            migrate(conn)
            conn.commit()
    finally:
        if own:
            conn.close()


def truncate_all(conn) -> None:
    """Zera todas as tabelas (testes) e recria os funcionários iniciais (como um banco novo).
    Postgres: TRUNCATE ... RESTART IDENTITY CASCADE."""
    if is_postgres(conn):
        conn.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE")
    else:
        for table in reversed(TABLES):
            conn.execute(f"DELETE FROM {table}")
        if conn.execute("SELECT name FROM sqlite_master WHERE name = 'sqlite_sequence'").fetchone():
            conn.execute("DELETE FROM sqlite_sequence")
    seed_users(conn)
    conn.commit()


def get_conn():
    """Dependency FastAPI: uma conexão por request."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
