"""Перевод запросов из SQLite в Postgres. Сама база для этих тестов не нужна."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db import PG_SCHEMA, _Row, to_pg  # noqa: E402


def test_placeholders_and_serial_returning():
    sql, ret = to_pg("INSERT INTO outbox(chat_id, method, payload, created_at) VALUES (?, ?, ?, ?)")
    assert sql.endswith("VALUES (%s, %s, %s, %s) RETURNING id") and ret


def test_insert_or_ignore():
    sql, ret = to_pg("INSERT OR IGNORE INTO deposits(tx_hash, amount) VALUES (?, ?)")
    assert sql.startswith("INSERT INTO deposits")
    assert "ON CONFLICT DO NOTHING RETURNING id" in sql and ret
    sql, ret = to_pg("INSERT OR IGNORE INTO declined(user_id, order_id) VALUES (?, ?)")
    assert sql.endswith("ON CONFLICT DO NOTHING") and not ret


def test_insert_or_replace():
    sql, ret = to_pg("INSERT OR REPLACE INTO admin_input(admin_id, kind, draft) VALUES (?, ?, ?)")
    assert "ON CONFLICT (admin_id) DO UPDATE SET kind = EXCLUDED.kind, draft = EXCLUDED.draft" in sql
    assert not ret


def test_plain_statements_untouched():
    assert to_pg("SELECT * FROM users WHERE id = ?") == ("SELECT * FROM users WHERE id = %s", False)
    sql, ret = to_pg("INSERT INTO users(id, username) VALUES (?, ?)")
    assert not ret and "RETURNING" not in sql


def test_percent_is_escaped():
    assert to_pg("SELECT '100%' WHERE a = ?")[0] == "SELECT '100%%' WHERE a = %s"


def test_row_supports_name_and_index():
    row = _Row(zip(["a", "b"], [5, 6]))
    assert row[0] == 5 and row["b"] == 6 and dict(row) == {"a": 5, "b": 6}


def test_schema_uses_bigint():
    assert "INTEGER" not in PG_SCHEMA
    assert "BIGSERIAL PRIMARY KEY" in PG_SCHEMA and "AUTOINCREMENT" not in PG_SCHEMA
