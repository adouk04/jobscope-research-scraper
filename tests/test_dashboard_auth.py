import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from dashboard import app as dashboard_app


class DashboardAuthenticationTests(unittest.TestCase):
    def setUp(self):
        dashboard_app.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        self.client = dashboard_app.app.test_client()
        self.users = {
            "professor": {
                "name": "Professor",
                "role": "viewer",
                "password_hash": generate_password_hash("a-secure-test-password"),
            }
        }

    def test_data_requires_login_and_viewer_cannot_control_scraper(self):
        self.assertEqual(self.client.get("/api/categories").status_code, 401)
        with patch.object(dashboard_app, "_load_dashboard_users", return_value=self.users):
            bad = self.client.post("/api/auth/login", json={
                "username": "professor", "password": "wrong",
            })
            self.assertEqual(bad.status_code, 401)

            good = self.client.post("/api/auth/login", json={
                "username": "professor", "password": "a-secure-test-password",
            })
            self.assertEqual(good.status_code, 200)
            self.assertEqual(good.get_json()["user"]["role"], "viewer")

            denied = self.client.post("/api/scrape/retry-failed")
            self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()
