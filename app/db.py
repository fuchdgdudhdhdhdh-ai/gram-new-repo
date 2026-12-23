"""База данных.

* PostgreSQL, когда задана переменная DATABASE_URL (так бот работает на Render).
* SQLite как запасной вариант: локальный запуск и тесты (файл или ":memory:").

У обоих классов один интерфейс: run / one / all / get / put / tx.
Один процесс, одно соединение, все изменения денег идут в транзакциях.
"""
from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY,
    username    TEXT NOT NULL DEFAULT '',
    first_name  TEXT NOT NULL DEFAULT '',
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    total_in    INTEGER NOT NULL DEFAULT 0,
    referrer_id INTEGER,
    tickets     INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS users_referrer ON users(referrer_id);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS admins (
    id INTEGER PRIMARY KEY,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS support_topics (
    user_id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS support_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS support_messages_user ON support_messages(user_id, id);

CREATE TABLE IF NOT EXISTS rates (
    day     TEXT PRIMARY KEY,
    rate    INTEGER NOT NULL,
    set_by  INTEGER NOT NULL,
    set_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS deposits (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_hash     TEXT NOT NULL UNIQUE,
    source      TEXT NOT NULL,
    amount      INTEGER NOT NULL,
    comment     TEXT NOT NULL,
    user_id     INTEGER,
    created_at  INTEGER NOT NULL
);

-- история всех изменений балансов
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    amount      INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    ref_id      INTEGER,
    note        TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sells (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    amount      INTEGER NOT NULL,
    rate        INTEGER NOT NULL,
    payout      INTEGER NOT NULL,
    phone       TEXT NOT NULL,
    bank        TEXT NOT NULL,
    name        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    reason      TEXT NOT NULL DEFAULT '',
    client_key  TEXT NOT NULL,
    reminded    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    closed_at   INTEGER,
    closed_by   INTEGER,
    UNIQUE (user_id, client_key)
);

CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    amount      INTEGER NOT NULL,
    rate        INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    created_by  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS buys (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    want          INTEGER NOT NULL,
    status        TEXT NOT NULL,
    order_id      INTEGER,
    requisites    TEXT NOT NULL DEFAULT '',
    receipt_file  TEXT NOT NULL DEFAULT '',
    receipt_uid   TEXT NOT NULL DEFAULT '',
    address       TEXT NOT NULL DEFAULT '',
    address_draft TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    payment_parts INTEGER NOT NULL DEFAULT 1,
    payment_limit INTEGER NOT NULL DEFAULT 1,
    payment_part  INTEGER NOT NULL DEFAULT 1,
    deadline      INTEGER,
    reminders     INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    changed_at    INTEGER NOT NULL
);
-- не больше одной незавершённой покупки на человека
CREATE UNIQUE INDEX IF NOT EXISTS buys_one_active ON buys(user_id)
    WHERE status NOT IN ('done', 'cancelled', 'rejected');

-- кому какой ордер уже не предлагать
CREATE TABLE IF NOT EXISTS declined (
    user_id  INTEGER NOT NULL,
    order_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, order_id)
);

-- чего бот ждёт от админа следующим сообщением
CREATE TABLE IF NOT EXISTS admin_input (
    admin_id   INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    ref_id     INTEGER,
    draft      TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

-- очередь уведомлений: не теряются при перезапуске
CREATE TABLE IF NOT EXISTS outbox (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id  INTEGER NOT NULL,
    method   TEXT NOT NULL,
    payload  TEXT NOT NULL,
    status   TEXT NOT NULL DEFAULT 'new',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at  INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox(status, id);
"""

TABLES = ("users", "settings", "admins", "rates", "deposits", "ledger", "sells", "orders",
          "buys", "declined", "admin_input", "outbox", "support_topics", "support_messages")


class _Common:
    """Настройки (ключ-значение): одинаково для обеих баз."""

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key = ?", key)
        return row["value"] if row else default

    def put(self, key: str, value) -> None:
        self.run(
            "INSERT INTO settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            key, str(value),
        )

    def clear_except_balances_and_active_orders(self) -> None:
        """Удалить операционные данные, сохранив балансы и действующие ордера."""
        with self.tx():
            for table in TABLES:
                if table not in ("users", "orders", "settings", "admins"):
                    self.run(f"DELETE FROM {table}")
            # Адрес и административные настройки сохраняются при очистке данных.
            self.run("DELETE FROM settings WHERE key NOT IN ('deposit_address', 'min_buy', 'support_username', 'operators_sleep')")
            self.run(
                "DELETE FROM orders WHERE status NOT IN ('open', 'offered', 'taken')"
            )
            # Привязки к удалённым заявкам исчезнут, поэтому занятые ордера
            # возвращаем в очередь, сохраняя их сумму, курс и идентификатор.
            self.run(
                "UPDATE orders SET status = 'open' WHERE status IN ('offered', 'taken')"
            )
            # Оставляем только Telegram ID и баланс; профильные и статистические
            # данные пользователей очищаются.
            self.run(
                "UPDATE users SET username = '', first_name = '', total_in = 0, "
                "referrer_id = NULL, tickets = 0, created_at = 0"
            )


# ---------------------------------------------------------------- SQLite

class Database(_Common):
    backup_name = "gram-bot-backup.sqlite"

    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        columns = {r[1] for r in self.conn.execute('PRAGMA table_info(buys)')}
        if 'payment_parts' not in columns:
            self.conn.execute('ALTER TABLE buys ADD COLUMN payment_parts INTEGER NOT NULL DEFAULT 1')
        if 'payment_part' not in columns:
            self.conn.execute('ALTER TABLE buys ADD COLUMN payment_part INTEGER NOT NULL DEFAULT 1')
        if 'payment_limit' not in columns:
            self.conn.execute('ALTER TABLE buys ADD COLUMN payment_limit INTEGER NOT NULL DEFAULT 1')

    @contextmanager
    def tx(self):
        """Транзакция. Вложенные вызовы присоединяются к внешней."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        else:
            self.conn.execute("COMMIT")

    def run(self, sql: str, *args) -> sqlite3.Cursor:
        return self.conn.execute(sql, args)

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def backup_to(self, path: Path) -> None:
        target = sqlite3.connect(path)
        try:
            self.conn.backup(target)
        finally:
            target.close()

    def close(self) -> None:
        self.conn.close()


# ------------------------------------------------------------ PostgreSQL

# Telegram ID и суммы в нано-GRAM не помещаются в 32 бита, поэтому везде BIGINT.
PG_SCHEMA = (SCHEMA
             .replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
             .replace("INTEGER", "BIGINT"))

# таблицы с автономером id: после INSERT нужен lastrowid (в Postgres это RETURNING)
_SERIAL = {"deposits", "ledger", "sells", "orders", "buys", "outbox"}
# INSERT OR REPLACE: по какому ключу заменять
_REPLACE_KEY = {"admin_input": "admin_id"}
_INSERT = re.compile(
    r"^\s*INSERT\s+(?:OR\s+(IGNORE|REPLACE)\s+)?INTO\s+(\w+)\s*(?:\(([^)]*)\))?", re.I)
# Один и тот же номер на всех: транзакции разных процессов идут по очереди
# (аналог BEGIN IMMEDIATE в SQLite; важно, пока при деплое живут две копии бота).
_LOCK_ID = 727_001


def to_pg(sql: str) -> tuple[str, bool]:
    """Переписывает запрос из диалекта SQLite в Postgres.
    Возвращает (запрос, нужно ли прочитать id из RETURNING)."""
    returning = False
    found = _INSERT.match(sql)
    if found:
        mode, table, cols = found.groups()
        mode = (mode or "").upper()
        head = f"INSERT INTO {table}" + (f" ({cols})" if cols else "")
        sql = head + sql[found.end():]
        if mode == "IGNORE":
            sql += " ON CONFLICT DO NOTHING"
        elif mode == "REPLACE":
            key = _REPLACE_KEY[table.lower()]
            names = [c.strip() for c in (cols or "").split(",")]
            sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in names if c != key)
            sql += f" ON CONFLICT ({key}) DO UPDATE SET {sets}"
        if table.lower() in _SERIAL and "RETURNING" not in sql.upper():
            sql += " RETURNING id"
            returning = True
    return sql.replace("%", "%%").replace("?", "%s"), returning


class _Row(dict):
    """Строка результата: row["имя"] и row[0], как у sqlite3.Row."""
    __slots__ = ()

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [c.name for c in (cursor.description or [])]
    return lambda values: _Row(zip(names, values))


def _numeric_loader():
    """SUM() по BIGINT в Postgres даёт Decimal. Целые числа возвращаем как int."""
    from psycopg.adapt import Loader

    class NumericLoader(Loader):
        def load(self, data):
            value = Decimal(bytes(data).decode())
            return int(value) if value == value.to_integral_value() else value

    return NumericLoader


class _Result:
    def __init__(self, rowcount: int, lastrowid: int | None):
        self.rowcount = rowcount
        self.lastrowid = lastrowid


class PgDatabase(_Common):
    backup_name = "gram-bot-backup.json"

    def __init__(self, url: str):
        self.url = url
        self.conn = None
        self._in_tx = False
        self._connect()
        for statement in PG_SCHEMA.split(";"):
            body = "\n".join(line for line in statement.splitlines()
                             if not line.strip().startswith("--")).strip()
            if body:
                self.conn.execute(body)
        self.conn.execute('ALTER TABLE buys ADD COLUMN IF NOT EXISTS payment_parts BIGINT NOT NULL DEFAULT 1')
        self.conn.execute('ALTER TABLE buys ADD COLUMN IF NOT EXISTS payment_part BIGINT NOT NULL DEFAULT 1')
        self.conn.execute('ALTER TABLE buys ADD COLUMN IF NOT EXISTS payment_limit BIGINT NOT NULL DEFAULT 1')

    # ---------- соединение ----------

    def _connect(self) -> None:
        import psycopg
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.close()
        self.conn = psycopg.connect(
            self.url, autocommit=True, row_factory=_row_factory,
            connect_timeout=15, application_name="gram-bot",
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
        )
        self.conn.adapters.register_loader("numeric", _numeric_loader())

    def _ensure(self) -> None:
        if self.conn is None or self.conn.closed or self.conn.broken:
            self._connect()

    def _exec(self, sql: str, args: tuple):
        import psycopg
        self._ensure()
        try:
            return self.conn.execute(sql, args)
        except (psycopg.OperationalError, psycopg.InterfaceError):
            if self._in_tx:
                raise
            self._connect()      # Render закрывает простаивающие соединения
            return self.conn.execute(sql, args)

    # ---------- запросы ----------

    @contextmanager
    def tx(self):
        """Транзакция. Вложенные вызовы присоединяются к внешней."""
        import psycopg
        if self._in_tx:
            yield
            return
        self._ensure()
        try:
            self.conn.execute("BEGIN")
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self._connect()
            self.conn.execute("BEGIN")
        self._in_tx = True
        try:
            self.conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
            yield
        except BaseException:
            self._in_tx = False
            self._rollback()
            raise
        else:
            self._in_tx = False
            try:
                self.conn.execute("COMMIT")
            except BaseException:
                self._rollback()
                raise

    def _rollback(self) -> None:
        try:
            self.conn.execute("ROLLBACK")
        except Exception:        # noqa: BLE001 — соединение умерло, откроем новое
            with contextlib.suppress(Exception):
                self.conn.close()

    def run(self, sql: str, *args) -> _Result:
        pg_sql, returning = to_pg(sql)
        cur = self._exec(pg_sql, args)
        last = None
        if returning:
            row = cur.fetchone()
            last = row["id"] if row else None
        return _Result(cur.rowcount, last)

    def one(self, sql: str, *args):
        return self._exec(to_pg(sql)[0], args).fetchone()

    def all(self, sql: str, *args) -> list:
        return self._exec(to_pg(sql)[0], args).fetchall()

    # ---------- копия и очистка ----------

    def backup_to(self, path: Path) -> None:
        """Выгрузка всех таблиц в JSON. Идёт по отдельному соединению:
        так она не мешается с транзакциями бота и видит согласованный снимок."""
        import psycopg
        dump: dict = {}
        with psycopg.connect(self.url, connect_timeout=15) as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            conn.read_only = True
            conn.adapters.register_loader("numeric", _numeric_loader())
            for table in TABLES:
                cur = conn.execute(f"SELECT * FROM {table} ORDER BY 1")
                dump[table] = {"columns": [c.name for c in cur.description],
                               "rows": [list(r) for r in cur.fetchall()]}
        Path(path).write_text(json.dumps(dump, ensure_ascii=False, default=str), "utf-8")

    def wipe(self) -> None:
        """Только для тестов: очистить все таблицы."""
        self.conn.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY")

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.conn.close()


def open_database(target: str):
    """postgresql://… открывает Postgres, всё остальное считается путём к SQLite."""
    if target.startswith(("postgres://", "postgresql://")):
        return PgDatabase(target)
    return Database(target)
