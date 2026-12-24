import unittest

from database import _postgres_sql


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

    def test_monthly_sqlite_strftime_is_translated(self):
        translated = _postgres_sql(
            "SELECT STRFTIME('%Y-%m', payment_time) AS month FROM payments"
        )
        self.assertIn("TO_CHAR(TO_TIMESTAMP(payment_time", translated)
        self.assertIn("'YYYY-MM-DD HH24:MI:SS'", translated)
        self.assertIn("'YYYY-MM'", translated)

    def test_last_insert_and_changes_helpers_are_translated(self):
        self.assertEqual(
            _postgres_sql("SELECT last_insert_rowid()"),
            "SELECT LASTVAL() AS last_insert_rowid",
        )
        self.assertEqual(
            _postgres_sql("SELECT changes()"),
            "SELECT 1 AS changes",
        )


if __name__ == "__main__":
    unittest.main()
