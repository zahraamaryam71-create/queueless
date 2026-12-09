import sqlite3
import os

def _path():
    return os.environ.get("DB_PATH", "queue.db")


def get_db():
    conn = sqlite3.connect(_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS services (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT    NOT NULL,
            prefix          TEXT    NOT NULL UNIQUE,
            avg_service_time INTEGER NOT NULL DEFAULT 5
        );

        CREATE TABLE IF NOT EXISTS counters (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id         INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
            name               TEXT    NOT NULL,
            current_ticket_id  INTEGER REFERENCES tickets(id)
        );

        CREATE TABLE IF NOT EXISTS tickets (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            service_id   INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
            token_number INTEGER NOT NULL,
            token_label  TEXT    NOT NULL,
            name         TEXT    NOT NULL,
            phone        TEXT    NOT NULL,
            status       TEXT    NOT NULL DEFAULT 'waiting'
                            CHECK(status IN ('waiting','serving','served','noshow','cancelled')),
            priority     INTEGER NOT NULL DEFAULT 0
                            CHECK(priority IN (0,1,2)),
            created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
            called_at    TEXT,
            counter_id   INTEGER REFERENCES counters(id)
        );

        CREATE INDEX IF NOT EXISTS idx_tickets_service_status
            ON tickets(service_id, status);
        CREATE INDEX IF NOT EXISTS idx_tickets_phone_service
            ON tickets(phone, service_id, status);
    """)

    conn.commit()
    conn.close()
