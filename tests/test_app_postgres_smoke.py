import os
import unittest


@unittest.skipUnless(os.environ.get("TEST_DATABASE_URL"), "PostgreSQL service not configured")
class FlaskPostgreSQLSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Importing app runs its normal database initialization against the
        # disposable PostgreSQL service configured by GitHub Actions.
        os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]
        os.environ.setdefault("FLASK_SECRET_KEY", "ci-only-not-a-real-secret")
        import app as flask_app_module

        cls.module = flask_app_module
        cls.client = flask_app_module.app.test_client()

    def test_login_page_responds_after_postgres_startup(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)

    def test_admin_login_page_responds_after_postgres_startup(self):
        response = self.client.get("/admin-login")
        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
