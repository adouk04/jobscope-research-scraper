"""Create or update a password-hashed JobScope dashboard account.

By default the account is saved to the Supabase `dashboard_users` table (when
DATABASE_URL is set), so it works on the hosted dashboard and every local
copy. Pass --users-file to write the private local JSON file instead.
"""

import argparse
import getpass
import json
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from werkzeug.security import generate_password_hash


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_USERS_FILE = PROJECT_ROOT / "data" / "dashboard_users.json"
MIN_PASSWORD_LENGTH = 10

USERS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS public.dashboard_users (
        username TEXT PRIMARY KEY,
        name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'viewer' CHECK (role IN ('viewer', 'admin')),
        password_hash TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    -- Keep password hashes out of Supabase's public REST API.
    ALTER TABLE public.dashboard_users ENABLE ROW LEVEL SECURITY;
"""


def save_to_database(db_url: str, username: str, account: dict) -> None:
    import psycopg2

    conn = psycopg2.connect(db_url)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(USERS_TABLE_SQL)
            cur.execute(
                """
                INSERT INTO public.dashboard_users (username, name, role, password_hash)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (username) DO UPDATE
                SET name = EXCLUDED.name, role = EXCLUDED.role,
                    password_hash = EXCLUDED.password_hash, updated_at = now()
                """,
                (username, account["name"], account["role"], account["password_hash"]),
            )
    finally:
        conn.close()


def save_to_file(path: Path, username: str, account: dict) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    users = {}
    if path.exists():
        users = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(users, dict):
            raise ValueError(f"Expected an object in {path}")

    users[username] = account

    fd, temp_name = tempfile.mkstemp(prefix="dashboard_users_", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(users, handle, indent=2)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def main() -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument("--name", default="")
    parser.add_argument("--role", choices=("viewer", "admin"), default="viewer")
    parser.add_argument(
        "--users-file", type=Path, default=None,
        help=f"Save to this JSON file instead of Supabase (e.g. {DEFAULT_USERS_FILE})",
    )
    args = parser.parse_args()

    username = args.username.strip().lower()
    if not username or any(char.isspace() for char in username):
        parser.error("username must be non-empty and contain no spaces")

    db_url = os.environ.get("DATABASE_URL", "").strip()
    users_file = args.users_file or (None if db_url else DEFAULT_USERS_FILE)

    password = getpass.getpass("Password: ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        parser.error("passwords do not match")
    if len(password) < MIN_PASSWORD_LENGTH:
        parser.error(f"password must be at least {MIN_PASSWORD_LENGTH} characters")

    account = {
        "name": args.name.strip() or username,
        "role": args.role,
        "password_hash": generate_password_hash(password),
    }

    if users_file:
        save_to_file(users_file, username, account)
        print(f"Saved {args.role} account '{username}' to {users_file.resolve()}")
    else:
        save_to_database(db_url, username, account)
        print(f"Saved {args.role} account '{username}' to the Supabase dashboard_users table")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
