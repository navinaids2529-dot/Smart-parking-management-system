import os
import unittest
import uuid
from pathlib import Path

import psycopg
from psycopg import sql

from database import PostgreSQLConnection, _postgres_sql


class PostgreSQLSQLTranslationTests(unittest.TestCase):
    def test_question_marks_inside_url_literal_are_preserved(self):
        statement = "SELECT 'upi://pay?pa=merchant@example' AS link WHERE id = ?"
        translated = _postgres_sql(statement)
        self.assertIn("'upi://pay?pa=merchant@example'", translated)
        self.assertTrue(translated.endswith("id = %s"))

    def test_insert_or_ignore_becomes_on_conflict(self):
        statement = (
            "INSERT OR IGNORE INTO parking_slots "
            "(slot_number, vehicle_type, status) VALUES (?, ?, ?)"
        )
        translated = _postgres_sql(statement)
        self.assertIn("INSERT INTO parking_slots", translated)
        self.assertIn("ON CONFLICT DO NOTHING", translated)
        self.assertIn("VALUES (%s, %s, %s)", translated)

    def test_insert_or_replace_is_limited_to_otp_table(self):
        statement = (
            "INSERT OR REPLACE INTO password_reset_otps "
            "(user_id, otp_hash, expires_at, attempts) VALUES (?, ?, ?, ?)"
        )
        translated = _postgres_sql(statement)
        self.assertIn("ON CONFLICT (user_id) DO UPDATE SET", translated)

    def test_rowid_and_begin_immediate_are_translated(self):
        translated = _postgres_sql(
            "SELECT id FROM vehicles ORDER BY rowid DESC LIMIT 1"
        )
        self.assertIn("ORDER BY id DESC", translated)
        self.assertEqual(_postgres_sql("BEGIN IMMEDIATE"), "BEGIN")

    def test_monthly_and_daily_date_sql_are_translated(self):
        monthly = _postgres_sql(
            "SELECT STRFTIME('%Y-%m', payment_time) AS month FROM payments"
        )
        self.assertIn("TO_CHAR(TO_TIMESTAMP(payment_time", monthly)
        self.assertIn("'YYYY-MM-DD HH24:MI:SS'", monthly)
        self.assertIn("'YYYY-MM'", monthly)
        daily = _postgres_sql(
            "SELECT DATE(payment_time) AS day FROM payments"
        )
        self.assertIn("CAST(payment_time AS DATE)", daily)

    def test_last_insert_and_changes_helpers_are_translated(self):
        self.assertEqual(
            _postgres_sql("SELECT last_insert_rowid()"),
            "SELECT LASTVAL() AS last_insert_rowid",
        )
        self.assertEqual(
            _postgres_sql("SELECT changes()"),
            "SELECT 1 AS changes",
        )


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "PostgreSQL service not configured")
class PostgreSQLLiveIntegrationTests(unittest.TestCase):
    schema_name = None

    @classmethod
    def setUpClass(cls):
        cls.schema_name = "sp_test_" + uuid.uuid4().hex[:12]
        with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as raw:
            raw.execute(
                sql.SQL("CREATE SCHEMA {}").format(
                    sql.Identifier(cls.schema_name)
                )
            )

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(os.environ["TEST_DATABASE_URL"], autocommit=True) as raw:
            raw.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    sql.Identifier(cls.schema_name)
                )
            )

    def setUp(self):
        self.db = PostgreSQLConnection(os.environ["TEST_DATABASE_URL"])
        self.db.execute(
            sql.SQL("SET search_path TO {}").format(
                sql.Identifier(self.schema_name)
            ).as_string(self.db._connection)
        )
        schema_path = Path(__file__).resolve().parents[1] / "postgres_schema.sql"
        for statement in schema_path.read_text(encoding="utf-8").split(";"):
            if statement.strip():
                self.db.execute(statement)
        self.db.commit()

    def tearDown(self):
        self.db.rollback()
        self.db.close()

    def test_schema_tables_and_foreign_key_crud(self):
        user = self.db.execute(
            "INSERT INTO users (name, email, username, password) "
            "VALUES (?, ?, ?, ?)",
            ("Test User", "test@example.invalid", "pg_test_user", "hash"),
        )
        self.assertIsNotNone(user.lastrowid)
        user_id = user.lastrowid

        self.db.execute(
            "INSERT INTO login_history (user_id, username, email) "
            "VALUES (?, ?, ?)",
            (user_id, "pg_test_user", "test@example.invalid"),
        )
        row = self.db.execute(
            "SELECT id, username FROM login_history WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        self.assertEqual(row["username"], "pg_test_user")
        self.assertEqual(row[1], "pg_test_user")

        tables = self.db.execute(
            "SELECT COUNT(*) AS total FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        ).fetchone()
        self.assertEqual(tables["total"], 12)
        self.db.commit()

    def test_duplicate_ignore_and_otp_replace(self):
        self.db.execute(
            "INSERT INTO users (name, email, username, password) VALUES (?, ?, ?, ?)",
            ("Test User", "otp@example.invalid", "otp_user", "hash"),
        )
        user_id = self.db.execute(
            "SELECT id FROM users WHERE username = ?", ("otp_user",)
        ).fetchone()["id"]
        self.db.execute(
            "INSERT INTO password_reset_otps (user_id, otp_hash, expires_at, attempts) "
            "VALUES (?, ?, ?, ?)",
            (user_id, "first", 1000, 0),
        )
        self.db.execute(
            "INSERT OR REPLACE INTO password_reset_otps "
            "(user_id, otp_hash, expires_at, attempts) VALUES (?, ?, ?, ?)",
            (user_id, "second", 2000, 1),
        )
        otp = self.db.execute(
            "SELECT otp_hash, attempts FROM password_reset_otps WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        self.assertEqual(otp["otp_hash"], "second")
        self.assertEqual(otp["attempts"], 1)
        self.db.commit()

    def test_daily_and_monthly_payment_reports_execute(self):
        self.db.execute(
            "INSERT INTO payments "
            "(vehicle_number, amount, payment_mode, payment_status, payment_time) "
            "VALUES (?, ?, ?, ?, ?)",
            ("TN01TEST", 25.0, "Cash", "PAID", "2026-12-24 09:30:00"),
        )
        daily = self.db.execute(
            "SELECT DATE(payment_time) AS day, SUM(amount) AS revenue "
            "FROM payments WHERE payment_status = 'PAID' "
            "GROUP BY DATE(payment_time)"
        ).fetchone()
        monthly = self.db.execute(
            "SELECT STRFTIME('%Y-%m', payment_time) AS month, SUM(amount) AS revenue "
            "FROM payments WHERE payment_status = 'PAID' "
            "GROUP BY STRFTIME('%Y-%m', payment_time)"
        ).fetchone()
        self.assertEqual(str(daily["day"]), "2026-12-24")
        self.assertEqual(monthly["month"], "2026-12")
        self.assertEqual(float(monthly["revenue"]), 25.0)
        self.db.commit()

    def test_begin_immediate_uses_transaction_scoped_lock(self):
        second = PostgreSQLConnection(os.environ["TEST_DATABASE_URL"])
        try:
            second.execute(
                sql.SQL("SET search_path TO {}").format(
                    sql.Identifier(self.schema_name)
                ).as_string(second._connection)
            )
            self.db.execute("BEGIN IMMEDIATE")
            blocked = second.execute(
                "SELECT pg_try_advisory_xact_lock(731942610) AS acquired"
            ).fetchone()["acquired"]
            self.assertFalse(blocked)
            self.db.rollback()
            acquired = second.execute(
                "SELECT pg_try_advisory_xact_lock(731942610) AS acquired"
            ).fetchone()["acquired"]
            self.assertTrue(acquired)
            second.rollback()
        finally:
            second.close()


if __name__ == "__main__":
    unittest.main()
