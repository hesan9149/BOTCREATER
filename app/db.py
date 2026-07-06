import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional


def db_path() -> str:
    path = os.getenv("DB_PATH", "botmaker.sqlite")
    parent = Path(path).parent
    if str(parent) not in (".", ""):
        parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    con = sqlite3.connect(db_path())
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db() -> None:
    with connect() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                balance INTEGER DEFAULT 0,
                is_blocked INTEGER DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS referrals (
                invited_id INTEGER PRIMARY KEY,
                inviter_id INTEGER NOT NULL,
                points INTEGER NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS states (
                scope TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                state TEXT NOT NULL,
                data_json TEXT DEFAULT '{}',
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (scope, user_id)
            );

            CREATE TABLE IF NOT EXISTS child_bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                token TEXT NOT NULL,
                username TEXT NOT NULL,
                template_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                secret TEXT NOT NULL,
                is_active INTEGER DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS bot_config (
                bot_id INTEGER PRIMARY KEY,
                data_json TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                item TEXT NOT NULL,
                amount TEXT DEFAULT '',
                extra TEXT DEFAULT '',
                status TEXT DEFAULT 'new',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )


def upsert_user(user: dict[str, Any]) -> None:
    if not user:
        return
    with connect() as con:
        con.execute(
            """
            INSERT INTO users(user_id, first_name, username)
            VALUES(?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name, username=excluded.username
            """,
            (user.get("id"), user.get("first_name", ""), user.get("username", "")),
        )


def set_state(scope: str, user_id: int, state: str, data: Optional[dict[str, Any]] = None) -> None:
    with connect() as con:
        con.execute(
            """
            INSERT INTO states(scope, user_id, state, data_json, updated_at)
            VALUES(?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(scope, user_id) DO UPDATE SET state=excluded.state, data_json=excluded.data_json, updated_at=CURRENT_TIMESTAMP
            """,
            (scope, user_id, state, json.dumps(data or {}, ensure_ascii=False)),
        )


def get_state(scope: str, user_id: int) -> Optional[dict[str, Any]]:
    with connect() as con:
        row = con.execute("SELECT * FROM states WHERE scope=? AND user_id=?", (scope, user_id)).fetchone()
    if not row:
        return None
    return {"state": row["state"], "data": json.loads(row["data_json"] or "{}")}


def clear_state(scope: str, user_id: int) -> None:
    with connect() as con:
        con.execute("DELETE FROM states WHERE scope=? AND user_id=?", (scope, user_id))


def create_child_bot(owner_id: int, token: str, username: str, template_id: int, title: str, secret: str, config: dict[str, Any]) -> int:
    with connect() as con:
        cur = con.execute(
            "INSERT INTO child_bots(owner_id, token, username, template_id, title, secret) VALUES(?, ?, ?, ?, ?, ?)",
            (owner_id, token, username, template_id, title, secret),
        )
        bot_id = int(cur.lastrowid)
        con.execute("INSERT INTO bot_config(bot_id, data_json) VALUES(?, ?)", (bot_id, json.dumps(config, ensure_ascii=False)))
    return bot_id


def get_child_bot(bot_id: int) -> Optional[dict[str, Any]]:
    with connect() as con:
        row = con.execute("SELECT * FROM child_bots WHERE id=?", (bot_id,)).fetchone()
    return dict(row) if row else None


def get_child_bot_by_secret(bot_id: int, secret: str) -> Optional[dict[str, Any]]:
    with connect() as con:
        row = con.execute("SELECT * FROM child_bots WHERE id=? AND secret=? AND is_active=1", (bot_id, secret)).fetchone()
    return dict(row) if row else None


def list_owner_bots(owner_id: int) -> list[dict[str, Any]]:
    with connect() as con:
        rows = con.execute("SELECT * FROM child_bots WHERE owner_id=? ORDER BY id DESC", (owner_id,)).fetchall()
    return [dict(r) for r in rows]


def get_config(bot_id: int) -> dict[str, Any]:
    with connect() as con:
        row = con.execute("SELECT data_json FROM bot_config WHERE bot_id=?", (bot_id,)).fetchone()
    return json.loads(row["data_json"]) if row else {}


def save_config(bot_id: int, config: dict[str, Any]) -> None:
    with connect() as con:
        con.execute(
            """
            INSERT INTO bot_config(bot_id, data_json, updated_at)
            VALUES(?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(bot_id) DO UPDATE SET data_json=excluded.data_json, updated_at=CURRENT_TIMESTAMP
            """,
            (bot_id, json.dumps(config, ensure_ascii=False)),
        )


def add_order(bot_id: int, user_id: int, item: str, amount: str = "", extra: str = "") -> int:
    with connect() as con:
        cur = con.execute(
            "INSERT INTO orders(bot_id, user_id, item, amount, extra) VALUES(?, ?, ?, ?, ?)",
            (bot_id, user_id, item, amount, extra),
        )
        return int(cur.lastrowid)


def list_orders(bot_id: int, limit: int = 10) -> list[dict[str, Any]]:
    with connect() as con:
        rows = con.execute("SELECT * FROM orders WHERE bot_id=? ORDER BY id DESC LIMIT ?", (bot_id, limit)).fetchall()
    return [dict(r) for r in rows]


def get_user_balance(user_id: int) -> int:
    with connect() as con:
        row = con.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    return int(row["balance"] or 0) if row else 0


def add_user_points(user_id: int, points: int) -> int:
    points = int(points)
    with connect() as con:
        con.execute("INSERT OR IGNORE INTO users(user_id, balance) VALUES(?, 0)", (user_id,))
        con.execute("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id=?", (points, user_id))
        row = con.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
    return int(row["balance"] or 0) if row else 0


def spend_user_points(user_id: int, points: int) -> bool:
    points = int(points)
    with connect() as con:
        row = con.execute("SELECT balance FROM users WHERE user_id=?", (user_id,)).fetchone()
        balance = int(row["balance"] or 0) if row else 0
        if balance < points:
            return False
        con.execute("UPDATE users SET balance = balance - ? WHERE user_id=?", (points, user_id))
        return True


def register_referral(invited_id: int, inviter_id: int, points: int) -> bool:
    if not invited_id or not inviter_id or invited_id == inviter_id:
        return False
    with connect() as con:
        exists = con.execute("SELECT invited_id FROM referrals WHERE invited_id=?", (invited_id,)).fetchone()
        if exists:
            return False
        con.execute(
            "INSERT INTO referrals(invited_id, inviter_id, points) VALUES(?, ?, ?)",
            (invited_id, inviter_id, int(points)),
        )
        con.execute("INSERT OR IGNORE INTO users(user_id, balance) VALUES(?, 0)", (inviter_id,))
        con.execute("UPDATE users SET balance = COALESCE(balance, 0) + ? WHERE user_id=?", (int(points), inviter_id))
        return True


def count_referrals(inviter_id: int) -> int:
    with connect() as con:
        row = con.execute("SELECT COUNT(*) AS c FROM referrals WHERE inviter_id=?", (inviter_id,)).fetchone()
    return int(row["c"] or 0) if row else 0


def list_all_child_bots() -> list[dict[str, Any]]:
    with connect() as con:
        rows = con.execute("SELECT * FROM child_bots WHERE is_active=1 ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]
