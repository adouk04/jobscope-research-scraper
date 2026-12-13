import os
import unittest
from unittest.mock import MagicMock, patch

from werkzeug.security import check_password_hash, generate_password_hash

from dashboard import app as dashboard_app


def _account(role, password="a-secure-test-password"):
    return {"name": role.title(), "role": role, "password_hash": generate_password_hash(password)}


class DashboardUserManagementTests(unittest.TestCase):
    def setUp(self):
        dashboard_app.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        dashboard_app._invalidate_users_cache()
        self.client = dashboard_app.app.test_client()
        self.users = {"boss": _account("admin"), "reader": _account("viewer")}
        patcher = patch.object(dashboard_app, "_load_dashboard_users", side_effect=lambda: self.users)
        patcher.start()
        self.addCleanup(patcher.stop)
        db_patch = patch.object(dashboard_app, "_load_db_users", side_effect=lambda: self.users)
        db_patch.start()
        self.addCleanup(db_patch.stop)

    def login(self, username):
        response = self.client.post("/api/auth/login", json={
            "username": username, "password": "a-secure-test-password",
        })
        self.assertEqual(response.status_code, 200)

    def test_viewer_cannot_manage_users(self):
        self.login("reader")
        self.assertEqual(self.client.get("/api/admin/users").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/users", json={
            "username": "new", "password": "long-enough-pw",
        }).status_code, 403)

    def test_admin_lists_users_without_password_hashes(self):
        self.login("boss")
        with patch.object(dashboard_app, "_USERS_FILE", MagicMock(exists=lambda: False)):
            data = self.client.get("/api/admin/users").get_json()
        self.assertEqual([u["username"] for u in data["users"]], ["boss", "reader"])
        self.assertNotIn("password_hash", data["users"][0])

    def test_admin_creates_user_with_hashed_password(self):
        self.login("boss")
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with patch.object(dashboard_app, "_get_conn", return_value=conn):
            response = self.client.post("/api/admin/users", json={
                "username": "Professor", "name": "Prof", "role": "viewer",
                "password": "another-good-password",
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["created"])
        insert_params = cursor.execute.call_args_list[-1].args[1]
        self.assertEqual(insert_params[:3], ("professor", "Prof", "viewer"))
        self.assertTrue(check_password_hash(insert_params[3], "another-good-password"))

    def test_rejects_short_password_and_self_demotion(self):
        self.login("boss")
        short = self.client.post("/api/admin/users", json={"username": "x1", "password": "short"})
        self.assertEqual(short.status_code, 400)
        demote = self.client.post("/api/admin/users", json={"username": "boss", "role": "viewer"})
        self.assertEqual(demote.status_code, 400)
        self.assertEqual(self.client.delete("/api/admin/users/boss").status_code, 400)

    def test_removed_user_loses_session(self):
        self.login("reader")
        self.assertTrue(self.client.get("/api/auth/status").get_json()["authenticated"])
        del self.users["reader"]
        self.assertFalse(self.client.get("/api/auth/status").get_json()["authenticated"])

    def test_role_change_applies_to_existing_session(self):
        self.login("reader")
        self.users["reader"]["role"] = "admin"
        self.assertEqual(self.client.get("/api/auth/status").get_json()["user"]["role"], "admin")


class HostedModeTests(unittest.TestCase):
    def setUp(self):
        dashboard_app.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        self.client = dashboard_app.app.test_client()

    def test_hosted_blocks_scraper_controls_even_for_admins(self):
        users = {"boss": _account("admin")}
        with patch.dict(os.environ, {"DASHBOARD_HOSTED": "true"}), \
                patch.object(dashboard_app, "_load_dashboard_users", return_value=users):
            self.client.post("/api/auth/login", json={
                "username": "boss", "password": "a-secure-test-password",
            })
            self.assertTrue(self.client.get("/api/auth/status").get_json()["hosted"])
            self.assertEqual(self.client.post("/api/scrape/retry-failed").status_code, 403)

    def test_unknown_api_path_is_not_served_the_spa(self):
        with patch.object(dashboard_app, "_load_dashboard_users", return_value={}):
            self.assertEqual(self.client.get("/api/does-not-exist").status_code, 401)


if __name__ == "__main__":
    unittest.main()
