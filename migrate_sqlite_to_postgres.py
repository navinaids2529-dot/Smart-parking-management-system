"""
One-time Smart Parking SQLite -> PostgreSQL migration.

Run from the project root after installing requirements:
    python migrate_sqlite_to_postgres.py

Set DATABASE_URL in your local environment to the Neon connection string.
Never paste the connection string into chat or commit it to Git.

Safety:
- Opens the SQLite source in read-only mode.
- Creates the PostgreSQL schema if needed.
- Refuses to import if any destination table already contains rows.
- Imports all tables and updates identity sequences in one transaction.
- Preserves existing SQLite IDs and verifies every table's row count.
"""

import os
import sqlite3
import sys
from pathlib import Path

import psycopg
from psycopg import sql


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_BACKUP = BASE_DIR / "backups" / "parking_before_postgresql.db"
DEFAULT_SQLITE = DEFAULT_BACKUP if DEFAULT_BACKUP.is_file() else BASE_DIR / "parking.db"
SQLITE_FILE = Path(os.environ.get("SQLITE_DB_FILE", DEFAULT_SQLITE))
SCHEMA_FILE = BASE_DIR / "postgres_schema.sql"
DATABASE_URL = os.environ.get("DATABASE_URL")

# Import referenced/parent tables before dependent tables.
TABLES = (
    "users",
    "admins",
    "parking_slots",
    "parking_charges",
    "vehicles",
    "feedback",
    "search_history",
    "payments",
    "payment_vehicles",
    "password_reset_otps",
    "login_history",
    "admin_notifications",
)

IDENTITY_TABLES = (
    "users",
    "admins",
    "parking_slots",
    "vehicles",
    "feedback",
    "search_history",
    "payments",
    "payment_vehicles",
    "login_history",
    "admin_notifications",
)


def main():
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL is not set. Set it locally; do not add it to source code."
        )
    if not SQLITE_FILE.is_file():
        raise FileNotFoundError(
            f"SQLite database not found: {SQLITE_FILE}. "
            "Set SQLITE_DB_FILE to the backed-up parking.db path if needed."
        )
    if not SCHEMA_FILE.is_file():
        raise FileNotFoundError(f"Schema file not found: {SCHEMA_FILE}")

    # mode=ro ensures this script never writes to the SQLite source.
    source_uri = f"{SQLITE_FILE.resolve().as_uri()}?mode=ro"
    source = sqlite3.connect(source_uri, uri=True)
    source.row_factory = sqlite3.Row

    try:
        source_tables = {
            row[0]
            for row in source.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        missing = sorted(set(TABLES) - source_tables)
        if missing:
            raise RuntimeError(
                "SQLite source is missing tables: " + ", ".join(missing)
            )

        source_counts = {
            table: source.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]
            for table in TABLES
        }

        print("SQLite source:", SQLITE_FILE.resolve())
        print("Source row counts:")
        for table in TABLES:
            print(f"  {table}: {source_counts[table]}")

        schema = SCHEMA_FILE.read_text(encoding="utf-8")

        # The connection context commits on success and rolls back on error.
        with psycopg.connect(DATABASE_URL) as target:
            with target.cursor() as cursor:
                # Static schema file maintained in this repository.
                for statement in schema.split(";"):
                    statement = statement.strip()
                    if statement:
                        cursor.execute(statement)

                # Never mix this one-time import with existing destination data.
                populated = {}
                for table in TABLES:
                    cursor.execute(
                        sql.SQL("SELECT COUNT(*) FROM {}").format(
                            sql.Identifier(table)
                        )
                    )
                    count = cursor.fetchone()[0]
                    if count:
                        populated[table] = count

                if populated:
                    details = ", ".join(
                        f"{table}={count}" for table, count in populated.items()
                    )
                    raise RuntimeError(
                        "Destination is not empty; import cancelled "
                        f"({details}). No destination rows were overwritten."
                    )

                imported = {}
                for table in TABLES:
                    columns = [
                        row["name"]
                        for row in source.execute(
                            f'PRAGMA table_info("{table}")'
                        ).fetchall()
                    ]
                    if not columns:
                        raise RuntimeError(f"No columns found for {table}")

                    insert_statement = sql.SQL(
                        "INSERT INTO {} ({}) VALUES ({})"
                    ).format(
                        sql.Identifier(table),
                        sql.SQL(", ").join(
                            sql.Identifier(column) for column in columns
                        ),
                        sql.SQL(", ").join(
                            sql.Placeholder() for _ in columns
                        ),
                    )

                    rows = source.execute(
                        f'SELECT * FROM "{table}"'
                    ).fetchall()
                    if rows:
                        values = [
                            tuple(row[column] for column in columns)
                            for row in rows
                        ]
                        cursor.executemany(insert_statement, values)

                    imported[table] = len(rows)

                # Move identity sequences beyond the preserved legacy IDs.
                for table in IDENTITY_TABLES:
                    sequence_statement = sql.SQL(
                        """
                        SELECT setval(
                            pg_get_serial_sequence(%s, 'id'),
                            COALESCE(MAX(id), 1),
                            MAX(id) IS NOT NULL
                        )
                        FROM {}
                        """
                    ).format(sql.Identifier(table))
                    cursor.execute(sequence_statement, (table,))

                # Verify all imported row counts before committing.
                mismatches = []
                for table in TABLES:
                    cursor.execute(
                        sql.SQL("SELECT COUNT(*) FROM {}").format(
                            sql.Identifier(table)
                        )
                    )
                    actual = cursor.fetchone()[0]
                    expected = source_counts[table]
                    if actual != expected:
                        mismatches.append(
                            f"{table}: expected {expected}, got {actual}"
                        )

                if mismatches:
                    raise RuntimeError(
                        "Row-count verification failed: "
                        + "; ".join(mismatches)
                    )

        print("\nMigration completed and verified.")
        print("Imported row counts:")
        for table in TABLES:
            print(f"  {table}: {imported[table]}")

    finally:
        source.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nMIGRATION STOPPED: {exc}", file=sys.stderr)
        sys.exit(1)
