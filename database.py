"""Small compatibility layer for SQLite (local) and PostgreSQL (Neon).

The Flask app can keep its existing conn.execute(...), fetchone(), fetchall(),
commit(), rollback(), and close() call pattern while the SQL is migrated.
"""

import re
import sqlite3

import psycopg
from psycopg.rows import dict_row


DATABASE_URL = None

IDENTITY_TABLES = {
    "users", "admins", "parking_slots", "vehicles", "feedback",
    "search_history", "payments", "payment_vehicles", "login_history",
    "admin_notifications",
}

DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)


class HybridRow(dict):
    """Mapping row that also supports SQLite-style integer indexing."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


def _hybrid_row(cursor):
    names = [column.name for column in cursor.description]
    return HybridRow(zip(names, cursor.fetchone()))


def _replace_qmarks(statement):
    """Replace ? placeholders outside SQL quoted strings/comments only."""
    output = []
    i = 0
    quote = None
    while i < len(statement):
        char = statement[i]
        if quote:
            output.append(char)
            if char == quote:
                if i + 1 < len(statement) and statement[i + 1] == quote:
                    output.append(statement[i + 1])
                    i += 1
                else:
                    quote = None
        elif char in ("'", '"'):
            quote = char
            output.append(char)
        elif char == "-" and statement[i:i + 2] == "--":
            end = statement.find("\n", i)
            if end == -1:
                output.append(statement[i:])
                break
            output.append(statement[i:end + 1])
            i = end
        elif char == "?":
            output.append("%s")
        else:
            output.append(char)
        i += 1
    return "".join(output)


def _postgres_sql(statement):
    query = statement.strip()
    if re.fullmatch(r"SELECT\s+changes\s*\(\s*\)", query, re.I):
        return "SELECT 1 AS changes"
    if re.fullmatch(r"SELECT\s+last_insert_rowid\s*\(\s*\)", query, re.I):
        return "SELECT LASTVAL() AS last_insert_rowid"
    query = re.sub(r"\bBEGIN\s+IMMEDIATE\b", "BEGIN", query, flags=re.I)
    query = re.sub(r"\bORDER\s+BY\s+rowid\s+DESC\b", "ORDER BY id DESC", query, flags=re.I)
    query = re.sub(
        r"STRFTIME\(\s*'%Y-%m'\s*,\s*payment_time\s*\)",
        "TO_CHAR(TO_TIMESTAMP(payment_time, 'YYYY-MM-DD HH24:MI:SS'), 'YYYY-MM')",
        query,
        flags=re.I,
    )
    # payment_time is stored as ISO text (YYYY-MM-DD HH:MM:SS).
    query = re.sub(r"\bDATE\(\s*payment_time\s*\)", "CAST(payment_time AS DATE)", query, flags=re.I)

    ignore = bool(re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", query, re.I))
    query = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", query, flags=re.I)

    replace = bool(re.search(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", query, re.I))
    query = re.sub(r"\bINSERT\s+OR\s+REPLACE\s+INTO\b", "INSERT INTO", query, flags=re.I)

    query = _replace_qmarks(query)
    query = re.sub(r"\bCURRENT_TIMESTAMP\b", "CURRENT_TIMESTAMP::TEXT", query, flags=re.I)

    if ignore and not re.search(r"\bON\s+CONFLICT\b", query, re.I):
        query = query.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

    if replace:
        match = re.search(
            r"INSERT\s+INTO\s+([a-zA-Z_][\w]*)\s*\(([^)]+)\)",
            query,
            re.I,
        )
        if not match:
            raise ValueError("Could not safely translate INSERT OR REPLACE.")
        table = match.group(1)
        columns = [part.strip().strip('"') for part in match.group(2).split(",")]
        if table != "password_reset_otps" or "user_id" not in columns:
            raise ValueError(
                f"INSERT OR REPLACE is not configured safely for table {table}."
            )
        updates = [name for name in columns if name != "user_id"]
        if not updates:
            raise ValueError("INSERT OR REPLACE has no update columns.")
        clause = ", ".join(f"{name}=EXCLUDED.{name}" for name in updates)
        query = query.rstrip().rstrip(";") + f" ON CONFLICT (user_id) DO UPDATE SET {clause}"

    return query


class PostgreSQLCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid
        self.rowcount = cursor.rowcount

    def fetchone(self):
        row = self._cursor.fetchone()
        return HybridRow(row) if row is not None else None

    def fetchall(self):
        return [HybridRow(row) for row in self._cursor.fetchall()]

    def __iter__(self):
        for row in self._cursor:
            yield HybridRow(row)


class PostgreSQLConnection:
    def __init__(self, url):
        self._connection = psycopg.connect(url, row_factory=dict_row)
        self._last_changes = 0

    def execute(self, statement, parameters=()):
        original = statement.strip()
        if re.fullmatch(r"BEGIN\s+IMMEDIATE", original, re.I):
            # Match SQLite's serialized write intent: hold a transaction-scoped
            # advisory lock until commit/rollback to prevent entry/payment races.
            cursor = self._connection.execute(
                "SELECT pg_advisory_xact_lock(731942610)"
            )
            return PostgreSQLCursor(cursor)
        if re.fullmatch(r"SELECT\s+changes\s*\(\s*\)", original, re.I):
            cursor = self._connection.execute(
                "SELECT %s AS changes", (self._last_changes,)
            )
            return PostgreSQLCursor(cursor)

        query = _postgres_sql(statement)
        wants_id = bool(
            re.match(r"INSERT\s+INTO\s+([a-zA-Z_][\w]*)", query, re.I)
            and re.match(r"INSERT\s+INTO\s+([a-zA-Z_][\w]*)", query, re.I).group(1)
            in IDENTITY_TABLES
            and not re.search(r"\bRETURNING\b", query, re.I)
        )
        if wants_id:
            query = query.rstrip().rstrip(";") + " RETURNING id"

        cursor = self._connection.execute(query, parameters or ())
        self._last_changes = max(cursor.rowcount, 0)
        lastrowid = None
        if wants_id:
            returned = cursor.fetchone()
            if returned:
                lastrowid = returned["id"]
        return PostgreSQLCursor(cursor, lastrowid)

    def executemany(self, statement, parameters):
        query = _postgres_sql(statement)
        cursor = self._connection.cursor()
        cursor.executemany(query, parameters)
        self._last_changes = max(cursor.rowcount, 0)
        return PostgreSQLCursor(cursor)

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def connect(database_file, database_url=None):
    """Open PostgreSQL when DATABASE_URL is configured; otherwise SQLite."""
    if database_url:
        return PostgreSQLConnection(database_url)
    connection = sqlite3.connect(database_file)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection
