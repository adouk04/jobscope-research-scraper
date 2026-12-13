"""
Pakistan JobScope — Research Dashboard (Supabase edition)
Run: python dashboard/app.py
Then open the React frontend: cd frontend && npm run dev

Hosted: build the frontend (npm run build --prefix frontend) and run
`gunicorn dashboard.app:app`; Flask then serves frontend/dist itself.
"""

import csv
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import psycopg2
import psycopg2.extras
import yaml
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, send_file, send_from_directory, session, stream_with_context
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from . import scheduler
except ImportError:  # Support `python dashboard/app.py` as documented.
    import scheduler

load_dotenv()

# Project root (one level up from dashboard/)
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_PROGRESS_FILE = _PROJECT_ROOT / "data" / "industry_progress.json"
_ORCH_PID_FILE = _PROJECT_ROOT / "data" / ".orchestrator.pid"
_DEFAULT_STOP_FLAG = _PROJECT_ROOT / "data" / ".stop_flag"
_FRONTEND_DIST = _PROJECT_ROOT / "frontend" / "dist"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


app = Flask(__name__, static_folder=None)
if _env_flag("DASHBOARD_BEHIND_PROXY"):
    # Render/Fly/etc. terminate TLS in front of us; trust one hop so
    # request.remote_addr (login rate limiting) and https detection are real.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("DASHBOARD_SESSION_SECRET") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_env_flag("DASHBOARD_COOKIE_SECURE"),
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
)
CORS(
    app,
    resources={r"/api/*": {"origins": [
        r"https?://localhost(:\d+)?",
        r"https?://127\.0\.0\.1(:\d+)?",
    ]}},
)

_USERS_FILE = Path(os.environ.get("DASHBOARD_USERS_FILE", _PROJECT_ROOT / "data" / "dashboard_users.json"))
_LOGIN_FAILURES: dict[str, list[float]] = {}
_USERS_CACHE: dict = {"at": 0.0, "users": None}
_USERS_CACHE_SECONDS = 30
_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._@-]{1,63}$")
_MIN_PASSWORD_LENGTH = 10

_USERS_TABLE_SQL = """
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


def _hosted() -> bool:
    """True on the public web deployment, where the scraper does not run."""
    return _env_flag("DASHBOARD_HOSTED")


def _load_db_users() -> dict:
    """Accounts stored in Supabase; empty if the DB or table is unavailable."""
    if not os.environ.get("DATABASE_URL"):
        return {}
    try:
        conn = _get_conn()
    except Exception as exc:  # noqa: BLE001 - login must not crash on DB hiccups
        app.logger.warning("Could not load dashboard users from DB: %s", exc)
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.dashboard_users')")
            if cur.fetchone()[0] is None:
                return {}
            cur.execute("SELECT username, name, role, password_hash FROM public.dashboard_users")
            return {
                username: {"name": name, "role": role, "password_hash": password_hash}
                for username, name, role, password_hash in cur.fetchall()
            }
    except psycopg2.Error as exc:
        app.logger.warning("Could not load dashboard users from DB: %s", exc)
        return {}
    finally:
        conn.close()


def _load_dashboard_users() -> dict:
    """Load hashed dashboard accounts.

    DASHBOARD_USERS_JSON (if set) wins outright. Otherwise accounts from the
    private JSON file are merged with the Supabase `dashboard_users` table,
    with the table taking precedence, so local and hosted dashboards share
    the logins admins create on the Users page.
    """
    raw = os.environ.get("DASHBOARD_USERS_JSON", "").strip()
    if raw:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}

    now = time.time()
    cached = _USERS_CACHE["users"]
    if cached is not None and now - _USERS_CACHE["at"] < _USERS_CACHE_SECONDS:
        return cached

    users: dict = {}
    if _USERS_FILE.exists():
        parsed = json.loads(_USERS_FILE.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            users.update(parsed)
    users.update(_load_db_users())
    _USERS_CACHE.update(at=now, users=users)
    return users


def _invalidate_users_cache() -> None:
    _USERS_CACHE.update(at=0.0, users=None)


def _session_user() -> Optional[dict]:
    username = session.get("username")
    if not username:
        return None
    # Re-check the account so removing a user or changing their role takes
    # effect within the cache window instead of when their cookie expires.
    account = _load_dashboard_users().get(username)
    if not isinstance(account, dict):
        session.clear()
        return None
    role = account.get("role") if account.get("role") in {"viewer", "admin"} else "viewer"
    return {
        "username": username,
        "name": account.get("name") or username,
        "role": role,
    }


def _supplied_control_token() -> str:
    supplied = request.headers.get("X-Control-Token", "").strip()
    if not supplied:
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return supplied


@app.before_request
def require_dashboard_login():
    """Protect dashboard data, downloads, and control routes."""
    if request.path.startswith("/api/auth/"):
        return None
    if not (request.path.startswith("/api/") or request.path.startswith("/download/")):
        return None
    if _session_user():
        return None
    configured = os.environ.get("DASHBOARD_CONTROL_TOKEN", "").strip()
    supplied = _supplied_control_token()
    if configured and supplied and secrets.compare_digest(configured, supplied):
        return None
    return jsonify({"error": "Authentication required"}), 401


@app.route("/api/auth/status")
def api_auth_status():
    user = _session_user()
    return jsonify({
        "authenticated": user is not None,
        "user": user,
        "configured": bool(_load_dashboard_users()),
        "hosted": _hosted(),
    })


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    ip = request.remote_addr or "unknown"
    now = time.time()
    recent = [stamp for stamp in _LOGIN_FAILURES.get(ip, []) if now - stamp < 900]
    _LOGIN_FAILURES[ip] = recent
    if len(recent) >= 8:
        return jsonify({"error": "Too many failed attempts. Try again in 15 minutes."}), 429

    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip().lower()
    password = str(body.get("password", ""))
    users = _load_dashboard_users()
    account = users.get(username) if username else None
    password_hash = account.get("password_hash", "") if isinstance(account, dict) else ""
    if not password_hash or not check_password_hash(password_hash, password):
        recent.append(now)
        _LOGIN_FAILURES[ip] = recent
        time.sleep(0.35)
        return jsonify({"error": "Invalid username or password"}), 401

    role = account.get("role", "viewer")
    if role not in {"viewer", "admin"}:
        role = "viewer"
    session.clear()
    session.permanent = True
    session.update({
        "username": username,
        "name": account.get("name") or username,
        "role": role,
    })
    _LOGIN_FAILURES.pop(ip, None)
    return jsonify({"authenticated": True, "user": _session_user()})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.clear()
    return jsonify({"authenticated": False})


# ---------------------------------------------------------------------------
# Account management (admins only; accounts live in Supabase)
# ---------------------------------------------------------------------------

def _require_admin_session():
    """Account changes need a signed-in admin; control tokens are not enough."""
    user = _session_user()
    if not user or user.get("role") != "admin":
        return None, (jsonify({"error": "Administrator access required"}), 403)
    if os.environ.get("DASHBOARD_USERS_JSON", "").strip():
        return None, (jsonify({
            "error": "Accounts are fixed by DASHBOARD_USERS_JSON on this server; "
                     "remove it to manage logins here."
        }), 409)
    return user, None


def _public_user(username: str, account: dict, source: str) -> dict:
    return {
        "username": username,
        "name": account.get("name") or username,
        "role": account.get("role") if account.get("role") in {"viewer", "admin"} else "viewer",
        "source": source,
    }


@app.route("/api/admin/users", methods=["GET"])
def api_admin_users_list():
    _, denied = _require_admin_session()
    if denied:
        return denied
    db_users = _load_db_users()
    rows = [_public_user(u, a, "database") for u, a in db_users.items()]
    file_users = {}
    if _USERS_FILE.exists():
        parsed = json.loads(_USERS_FILE.read_text(encoding="utf-8"))
        file_users = parsed if isinstance(parsed, dict) else {}
    rows += [_public_user(u, a, "file") for u, a in file_users.items() if u not in db_users]
    rows.sort(key=lambda row: (row["role"] != "admin", row["username"]))
    return jsonify({"users": rows})


@app.route("/api/admin/users", methods=["POST"])
def api_admin_users_save():
    """Create an account, or update an existing one's name/role/password."""
    admin, denied = _require_admin_session()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip().lower()
    name = str(body.get("name", "")).strip()[:120]
    role = str(body.get("role", "viewer")).strip().lower()
    password = str(body.get("password", ""))

    if not _USERNAME_RE.match(username):
        return jsonify({"error": "Username must be 2-64 characters: letters, numbers, . _ @ -"}), 400
    if role not in {"viewer", "admin"}:
        return jsonify({"error": "Role must be viewer or admin"}), 400
    if username == admin["username"] and role != "admin":
        return jsonify({"error": "You cannot remove your own admin access"}), 400
    if password and len(password) < _MIN_PASSWORD_LENGTH:
        return jsonify({"error": f"Password must be at least {_MIN_PASSWORD_LENGTH} characters"}), 400

    existing = _load_db_users().get(username)
    if not password and not existing:
        return jsonify({"error": "A password is required for a new account"}), 400

    try:
        conn = _get_conn()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Database unavailable: {exc}"}), 503
    try:
        with conn, conn.cursor() as cur:
            cur.execute(_USERS_TABLE_SQL)
            if password:
                cur.execute(
                    """
                    INSERT INTO public.dashboard_users (username, name, role, password_hash)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (username) DO UPDATE
                    SET name = EXCLUDED.name, role = EXCLUDED.role,
                        password_hash = EXCLUDED.password_hash, updated_at = now()
                    """,
                    (username, name or username, role, generate_password_hash(password)),
                )
            else:
                cur.execute(
                    "UPDATE public.dashboard_users SET name = %s, role = %s, updated_at = now() "
                    "WHERE username = %s",
                    (name or username, role, username),
                )
    finally:
        conn.close()
    _invalidate_users_cache()
    return jsonify({
        "user": _public_user(username, {"name": name, "role": role}, "database"),
        "created": existing is None,
    })


@app.route("/api/admin/users/<username>", methods=["DELETE"])
def api_admin_users_delete(username):
    admin, denied = _require_admin_session()
    if denied:
        return denied
    username = username.strip().lower()
    if username == admin["username"]:
        return jsonify({"error": "You cannot delete your own account"}), 400
    try:
        conn = _get_conn()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Database unavailable: {exc}"}), 503
    try:
        with conn, conn.cursor() as cur:
            cur.execute(_USERS_TABLE_SQL)
            cur.execute("DELETE FROM public.dashboard_users WHERE username = %s", (username,))
            deleted = cur.rowcount
    finally:
        conn.close()
    _invalidate_users_cache()
    if not deleted:
        return jsonify({"error": "No database account with that username "
                                 "(accounts in data/dashboard_users.json must be removed there)"}), 404
    return jsonify({"deleted": username})

# Columns returned in table views and exports (order matters for Excel)
DISPLAY_COLUMNS = [
    # Core identifiers
    "title", "company", "company_industry", "company_size", "company_offices",
    "company_since", "company_website", "location", "category", "categories",
    # Job details
    "industry", "functional_area", "job_type", "job_shift",
    "career_level", "gender_preference", "salary",
    "experience_required", "education_required", "total_positions",
    "skills", "description", "posted_date", "apply_before",
    # Metadata
    "is_verified", "times_seen", "scraped_at", "first_seen_at", "last_seen_at", "url",
]

# Columns the frontend is allowed to sort by (prevent SQL injection)
SORTABLE_COLUMNS = {
    "title", "company", "location", "category", "industry",
    "gender_preference", "salary", "career_level", "job_type",
    "posted_date", "first_seen_at", "times_seen",
}


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _get_conn():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise EnvironmentError("DATABASE_URL not set in .env")
    return psycopg2.connect(db_url)


def _build_where(
    category: str = "",
    gender: str = "",
    industry: str = "",
    career: str = "",
    search: str = "",
    categories: list = None,   # multi-select list (custom export)
    location: str = "",
    job_type: str = "",
    verified: str = "",
    days: str = "",
) -> tuple[str, list]:
    """Return (WHERE clause string, params list) for the given filters."""
    conditions: list[str] = []
    params: list = []

    if categories:
        # Category labels collected from Rozee occasionally include a live
        # count suffix (for example "Accounting Jobs (27)"). Treat those as
        # aliases of the stable label everywhere in the dashboard.
        conditions.append("""
            EXISTS (
                SELECT 1
                FROM unnest(COALESCE(categories, ARRAY[category]::text[])) AS cat
                WHERE regexp_replace(cat, '\\s*\\(\\d+\\)\\s*$', '') = ANY(%s::text[])
            )
        """)
        params.append(categories)
    elif category:
        conditions.append("""
            EXISTS (
                SELECT 1
                FROM unnest(COALESCE(categories, ARRAY[category]::text[])) AS cat
                WHERE regexp_replace(cat, '\\s*\\(\\d+\\)\\s*$', '') = %s
            )
        """)
        params.append(category)

    if gender:
        g = gender.lower()
        if g == "female":
            conditions.append("LOWER(gender_preference) = 'female'")
        elif g == "male":
            conditions.append("LOWER(gender_preference) = 'male'")
        elif g == "no preference":
            conditions.append("gender_preference ILIKE %s")
            params.append("%no%")
        elif g == "unknown":
            conditions.append(
                "(gender_preference IS NULL OR gender_preference = '' "
                "OR (LOWER(gender_preference) NOT IN ('male','female') "
                "AND gender_preference NOT ILIKE '%no%'))"
            )

    if industry:
        conditions.append("LOWER(regexp_replace(industry, '\\s*\\(\\d+\\)\\s*$', '')) = %s")
        params.append(industry.lower())

    if career:
        conditions.append("LOWER(career_level) = %s")
        params.append(career.lower())

    if location:
        conditions.append("location ILIKE %s")
        params.append(f"%{location}%")

    if job_type:
        conditions.append("regexp_replace(LOWER(job_type), '\\s*/+\\s*', '/', 'g') = %s")
        params.append(re.sub(r"\s*/+\s*", "/", job_type.lower()))

    if verified == "true":
        conditions.append("is_verified IS TRUE")
    elif verified == "false":
        conditions.append("is_verified IS FALSE")

    if days:
        try:
            day_count = max(1, min(3650, int(days)))
            conditions.append("posted_date >= CURRENT_DATE - %s::int")
            params.append(day_count)
        except (TypeError, ValueError):
            pass

    if search:
        conditions.append(
            "(title ILIKE %s OR company ILIKE %s OR description ILIKE %s OR skills ILIKE %s)"
        )
        like = f"%{search}%"
        params.extend([like, like, like, like])

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    return where, params


def _fmt_val(val) -> str:
    """Convert a DB value to a string safe for JSON/CSV/Excel output."""
    if isinstance(val, list):
        return ", ".join(str(v) for v in val) if val else ""
    return str(val) if val is not None else ""


def _row_to_dict(row, columns: list[str]) -> dict:
    return {col: _fmt_val(val) for col, val in zip(columns, row)}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/api/categories")
def api_categories():
    """Return all categories with job counts, sorted by count desc.

    Counts are based on the `categories` array so a job appearing in both
    'Accounts' and 'Accounting' is counted in each.  Falls back to the
    `category` column for rows that pre-date the categories migration.
    """
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT normalized_cat, COUNT(DISTINCT url) AS cnt
                FROM (
                    SELECT url, regexp_replace(
                        unnest(COALESCE(NULLIF(categories, '{}'), ARRAY[category]::text[])),
                        '\\s*\\(\\d+\\)\\s*$', ''
                    ) AS normalized_cat
                    FROM jobs
                    WHERE (category IS NOT NULL AND category != '')
                       OR (categories IS NOT NULL AND array_length(categories, 1) > 0)
                ) t
                WHERE normalized_cat IS NOT NULL AND normalized_cat != ''
                GROUP BY normalized_cat
                ORDER BY cnt DESC
            """)
            rows = cur.fetchall()
            cur.execute("SELECT COUNT(*) FROM jobs")
            total = cur.fetchone()[0]
        conn.close()

        categories = [{"name": r[0], "count": r[1]} for r in rows]
        return jsonify({"total": total, "categories": categories})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/options")
def api_options():
    """Return distinct values for filter dropdowns."""
    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT regexp_replace(industry, '\\s*\\(\\d+\\)\\s*$', '') AS label
                FROM jobs
                WHERE industry IS NOT NULL AND industry != '' AND industry != 'N/A'
                ORDER BY label
            """)
            industries = [r[0] for r in cur.fetchall()]

            cur.execute("""
                SELECT DISTINCT career_level FROM jobs
                WHERE career_level IS NOT NULL AND career_level != '' AND career_level != 'N/A'
                ORDER BY career_level
            """)
            careers = [r[0] for r in cur.fetchall()]
            cur.execute("""
                SELECT DISTINCT regexp_replace(job_type, '\\s*/+\\s*', ' / ', 'g') AS label
                FROM jobs
                WHERE job_type IS NOT NULL AND job_type != '' AND job_type != 'N/A'
                ORDER BY label
            """)
            job_types = [r[0] for r in cur.fetchall()]
        conn.close()
        return jsonify({
            "industries": industries,
            "career_levels": careers,
            "job_types": job_types,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/stats")
def api_stats():
    """Gender breakdown + total for the current filter selection."""
    category = request.args.get("category", "")
    gender   = request.args.get("gender", "")
    industry = request.args.get("industry", "")
    career   = request.args.get("career", "")
    search   = request.args.get("search", "")
    location = request.args.get("location", "")
    job_type = request.args.get("job_type", "")
    verified = request.args.get("verified", "")
    days     = request.args.get("days", "")

    where, params = _build_where(
        category, gender, industry, career, search,
        location=location, job_type=job_type, verified=verified, days=days,
    )

    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT
                    COUNT(*)                                                        AS total,
                    COUNT(CASE WHEN LOWER(gender_preference) = 'female' THEN 1 END) AS female,
                    COUNT(CASE WHEN LOWER(gender_preference) = 'male'   THEN 1 END) AS male,
                    COUNT(CASE WHEN gender_preference ILIKE '%%no%%'     THEN 1 END) AS no_pref,
                    COUNT(CASE WHEN (gender_preference IS NULL OR gender_preference = ''
                                     OR (LOWER(gender_preference) NOT IN ('male','female')
                                         AND gender_preference NOT ILIKE '%%no%%')) THEN 1 END) AS unknown,
                    COUNT(DISTINCT industry)                                         AS industries
                FROM jobs {where}
            """, params)
            row = cur.fetchone()
        conn.close()
        return jsonify({
            "total":      row[0],
            "female":     row[1],
            "male":       row[2],
            "no_pref":    row[3],
            "unknown":    row[4],
            "industries": row[5],
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


def _export_categories():
    """Return (categories, all_selected) from an export/estimate request.

    The frontend sends `all=1` instead of every category name when the whole
    list is selected: 200+ names make the URL longer than gunicorn and the
    hosting proxy accept, which silently broke the count and the download.
    """
    if request.args.get("all") == "1":
        return [], True
    return request.args.getlist("categories"), False


@app.route("/api/estimate")
def api_estimate():
    """
    Return the real unique-job count for a multi-category export selection.

    Unlike summing `categories[*].count`, this de-duplicates jobs that appear
    in multiple selected categories — so the number shown before "Generate
    Excel" matches the actual row count of the file.
    """
    categories, all_selected = _export_categories()
    gender     = request.args.get("gender", "")
    career     = request.args.get("career", "")
    search     = request.args.get("search", "")

    if not categories and not all_selected:
        return jsonify({"count": 0})

    where, params = _build_where(
        categories=categories,
        gender=gender,
        career=career,
        search=search,
    )

    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM jobs {where}", params)
            count = cur.fetchone()[0]
        conn.close()
        return jsonify({"count": count})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/jobs")
def api_jobs():
    """Paginated, filtered, sortable job list."""
    category  = request.args.get("category", "")
    gender    = request.args.get("gender", "")
    industry  = request.args.get("industry", "")
    career    = request.args.get("career", "")
    search    = request.args.get("search", "")
    location  = request.args.get("location", "")
    job_type  = request.args.get("job_type", "")
    verified  = request.args.get("verified", "")
    days      = request.args.get("days", "")
    try:
        page = max(0, int(request.args.get("page", 0)))
        page_size = min(100, max(1, int(request.args.get("page_size", 25))))
    except (TypeError, ValueError):
        return jsonify({"error": "page and page_size must be integers"}), 400
    sort_col  = request.args.get("sort_col", "first_seen_at")
    sort_dir  = "ASC" if request.args.get("sort_dir", "desc") == "asc" else "DESC"

    # Whitelist sort column to prevent SQL injection
    if sort_col not in SORTABLE_COLUMNS:
        sort_col = "first_seen_at"

    where, params = _build_where(
        category, gender, industry, career, search,
        location=location, job_type=job_type, verified=verified, days=days,
    )

    try:
        conn = _get_conn()
        with conn.cursor() as cur:
            # Total count for pagination
            cur.execute(f"SELECT COUNT(*) FROM jobs {where}", params)
            total = cur.fetchone()[0]

            # Paginated data
            col_list = ", ".join(DISPLAY_COLUMNS)
            cur.execute(
                f"SELECT {col_list} FROM jobs {where} "
                f"ORDER BY {sort_col} {sort_dir} "
                f"LIMIT %s OFFSET %s",
                params + [page_size, page * page_size],
            )
            rows = cur.fetchall()
        conn.close()

        data = [_row_to_dict(r, DISPLAY_COLUMNS) for r in rows]
        return jsonify({
            "total":   total,
            "columns": DISPLAY_COLUMNS,
            "data":    data,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Downloads
# ---------------------------------------------------------------------------

_EXPORT_BATCH = 500


def _export_date() -> str:
    """Extraction date for export filenames (YYYY-MM-DD).

    The frontend sends the viewer's local date as `date` so the name matches
    their calendar; anything else falls back to today's UTC date.
    """
    supplied = request.args.get("date", "")
    try:
        return date.fromisoformat(supplied).isoformat()
    except ValueError:
        return datetime.now(timezone.utc).date().isoformat()


def _export_filename(label: str, ext: str) -> str:
    return f"jobscope_{label}_{_export_date()}.{ext}".replace(" ", "_").lower()


def _iter_export_rows(where: str, params: list):
    """Yield matching rows for export in batches from a server-side cursor.

    Exports never hold the whole dataset in memory, which matters on small
    hosted instances (Render's free tier has 512 MB).
    """
    conn = _get_conn()
    try:
        col_list = ", ".join(DISPLAY_COLUMNS)
        with conn.cursor(name="export_cursor") as cur:
            cur.itersize = _EXPORT_BATCH
            cur.execute(
                f"SELECT {col_list} FROM jobs {where} ORDER BY first_seen_at DESC",
                params,
            )
            for row in cur:
                yield row
    finally:
        conn.close()


def _csv_line(values) -> str:
    buf = io.StringIO()
    csv.writer(buf).writerow(values)
    return buf.getvalue()


def _excel_response(rows, sheet_title: str, filename: str):
    """Write rows to a temporary .xlsx on disk and send it."""
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_title[:31] or "Jobs")

    header_cells = [openpyxl.cell.WriteOnlyCell(ws, value=col) for col in DISPLAY_COLUMNS]
    for cell in header_cells:
        cell.font = Font(bold=True)
    ws.append(header_cells)

    for row in rows:
        ws.append([_fmt_val(v) for v in row])

    tmp = tempfile.TemporaryFile(suffix=".xlsx")
    wb.save(tmp)
    tmp.seek(0)
    response = send_file(
        tmp,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response.call_on_close(tmp.close)
    return response


@app.route("/download/csv")
def download_csv():
    category = request.args.get("category", "")
    gender   = request.args.get("gender", "")
    industry = request.args.get("industry", "")
    career   = request.args.get("career", "")
    search   = request.args.get("search", "")
    location = request.args.get("location", "")
    job_type = request.args.get("job_type", "")
    verified = request.args.get("verified", "")
    days     = request.args.get("days", "")

    where, params = _build_where(
        category, gender, industry, career, search,
        location=location, job_type=job_type, verified=verified, days=days,
    )
    try:
        rows = _iter_export_rows(where, params)
        first = next(rows, None)  # surface DB errors before streaming starts
    except Exception as exc:
        return str(exc), 500

    def generate():
        yield _csv_line(DISPLAY_COLUMNS)
        if first is not None:
            yield _csv_line([_fmt_val(v) for v in first])
            for row in rows:
                yield _csv_line([_fmt_val(v) for v in row])

    filename = _export_filename(category or "all", "csv")
    return Response(
        stream_with_context(generate()),
        mimetype="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/download/excel")
def download_excel():
    category = request.args.get("category", "")
    gender   = request.args.get("gender", "")
    industry = request.args.get("industry", "")
    career   = request.args.get("career", "")
    search   = request.args.get("search", "")
    location = request.args.get("location", "")
    job_type = request.args.get("job_type", "")
    verified = request.args.get("verified", "")
    days     = request.args.get("days", "")

    where, params = _build_where(
        category, gender, industry, career, search,
        location=location, job_type=job_type, verified=verified, days=days,
    )
    filename = _export_filename(category or "all", "xlsx")
    try:
        return _excel_response(_iter_export_rows(where, params), category or "All Jobs", filename)
    except Exception as exc:
        return str(exc), 500


@app.route("/download/excel/custom")
def download_excel_custom():
    """
    Build a custom Excel export from a hand-picked list of categories
    plus optional filters.

    Query params:
      categories  — repeated param, one per selected category
                    e.g. ?categories=Business+Development&categories=Finance
      gender      — optional filter
      career      — optional filter
      search      — optional full-text filter
    """
    categories, all_selected = _export_categories()
    gender     = request.args.get("gender", "")
    career     = request.args.get("career", "")
    search     = request.args.get("search", "")

    if not categories and not all_selected:
        return "No categories selected", 400

    where, params = _build_where(
        categories=categories,
        gender=gender,
        career=career,
        search=search,
    )

    # Build a readable filename from selected categories
    if all_selected:
        label = "all_categories"
    elif len(categories) == 1:
        label = categories[0].replace(" ", "_").lower()
    elif len(categories) <= 3:
        label = "+".join(c.replace(" ", "_").lower() for c in categories)
    else:
        label = f"{len(categories)}_categories"
    filename = _export_filename(label, "xlsx")

    try:
        return _excel_response(_iter_export_rows(where, params), "Jobs", filename)
    except Exception as exc:
        return str(exc), 500


# ---------------------------------------------------------------------------
# Schedule control (Windows Task Scheduler wrapper)
# ---------------------------------------------------------------------------

def _control_authorized():
    """Allow mutations only for administrators or control-token clients."""
    if _hosted():
        return jsonify({"error": "Scraper controls are only available on the scraping machine"}), 403
    user = _session_user()
    if user and user.get("role") == "admin":
        return None

    configured = os.environ.get("DASHBOARD_CONTROL_TOKEN", "").strip()
    if configured:
        supplied = _supplied_control_token()
        if supplied and secrets.compare_digest(supplied, configured):
            return None

    return jsonify({"error": "Administrator access required"}), 403

@app.route("/api/schedule", methods=["GET"])
def api_schedule_get():
    """Return the current scheduled-run config, or { exists: False } if none."""
    try:
        info = scheduler.get_schedule()
        if info is None:
            return jsonify({"exists": False})
        return jsonify(info)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/schedule", methods=["POST"])
def api_schedule_post():
    """
    Create or replace the scheduled run.

    Expected JSON body:
        {
            "day_of_week":    "Wednesday",
            "time":           "02:00",
            "weeks_interval": 2,
            "enabled":        true
        }
    """
    denied = _control_authorized()
    if denied:
        return denied
    try:
        body = request.get_json(force=True) or {}
        info = scheduler.set_schedule(
            day_of_week=body.get("day_of_week", ""),
            time_str=body.get("time", ""),
            weeks_interval=int(body.get("weeks_interval", 2)),
            enabled=bool(body.get("enabled", True)),
        )
        return jsonify(info)
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/schedule", methods=["DELETE"])
def api_schedule_delete():
    """Remove the scheduled task entirely."""
    denied = _control_authorized()
    if denied:
        return denied
    try:
        removed = scheduler.delete_schedule()
        return jsonify({"removed": removed})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/schedule/run-now", methods=["POST"])
def api_schedule_run_now():
    """Trigger the scraper immediately (independent of the schedule)."""
    denied = _control_authorized()
    if denied:
        return denied
    try:
        scheduler.run_now()
        return jsonify({"started": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Parallel scrape control (orchestrator wrapper)
# ---------------------------------------------------------------------------

def _stop_flag_path() -> Path:
    """Read the stop flag location from config.yaml, falling back to default."""
    cfg_path = _PROJECT_ROOT / "config.yaml"
    if cfg_path.exists():
        try:
            cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            override = cfg.get("parallel", {}).get("stop_flag_file")
            if override:
                p = Path(override)
                return p if p.is_absolute() else (_PROJECT_ROOT / p)
        except Exception:
            pass
    return _DEFAULT_STOP_FLAG


def _pid_alive(pid: int) -> bool:
    """
    True if a process with this PID is currently running.

    On Windows, `os.kill(pid, 0)` succeeds even for DEAD pids (it only checks
    that a handle can be opened), which made the dashboard report the
    orchestrator as "Running" forever after it exited — blocking every
    subsequent Start with a 409. Use GetExitCodeProcess == STILL_ACTIVE
    instead.
    """
    if sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _orchestrator_pid() -> Optional[int]:
    """Return the orchestrator PID if the pid file exists and the process is alive."""
    if not _ORCH_PID_FILE.exists():
        return None
    try:
        pid = int(_ORCH_PID_FILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None
    if _pid_alive(pid):
        return pid
    # Stale pid file
    try:
        _ORCH_PID_FILE.unlink()
    except OSError:
        pass
    return None


@app.route("/api/scrape/start", methods=["POST"])
def api_scrape_start():
    """
    Launch the parallel orchestrator as a background process.

    Body (all optional):
        { "workers": 3, "fresh": false }
    """
    denied = _control_authorized()
    if denied:
        return denied
    if _orchestrator_pid() is not None:
        return jsonify({"error": "Orchestrator is already running"}), 409

    body = request.get_json(silent=True) or {}
    workers = body.get("workers")
    fresh = bool(body.get("fresh", False))

    cmd = [sys.executable, "-m", "scraper.orchestrator"]
    if workers is not None:
        try:
            n = int(workers)
        except (TypeError, ValueError):
            return jsonify({"error": "workers must be an integer"}), 400
        if n < 1 or n > 8:
            return jsonify({"error": "workers must be between 1 and 8"}), 400
        cmd.extend(["--workers", str(n)])
    if fresh:
        cmd.append("--fresh")

    # Make sure no leftover stop flag aborts the new run instantly
    try:
        _stop_flag_path().unlink()
    except FileNotFoundError:
        pass

    # Detach: orchestrator must outlive the Flask request
    try:
        if sys.platform == "win32":
            DETACHED = 0x00000008  # DETACHED_PROCESS
            CREATE_NEW_PG = 0x00000200  # CREATE_NEW_PROCESS_GROUP
            proc = subprocess.Popen(
                cmd, cwd=str(_PROJECT_ROOT),
                creationflags=DETACHED | CREATE_NEW_PG,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, close_fds=True,
            )
        else:
            proc = subprocess.Popen(
                cmd, cwd=str(_PROJECT_ROOT),
                start_new_session=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, close_fds=True,
            )
    except Exception as exc:
        return jsonify({"error": f"Failed to start orchestrator: {exc}"}), 500

    _ORCH_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    _ORCH_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    return jsonify({"started": True, "pid": proc.pid, "workers": workers})


@app.route("/api/scrape/stop", methods=["POST"])
def api_scrape_stop():
    """Touch the stop flag — the orchestrator polls and shuts down workers gracefully."""
    denied = _control_authorized()
    if denied:
        return denied
    pid = _orchestrator_pid()
    if pid is None:
        return jsonify({"error": "No orchestrator is running"}), 409
    flag = _stop_flag_path()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("stop", encoding="utf-8")
    return jsonify({"stopping": True, "pid": pid})


@app.route("/api/scrape/retry-failed", methods=["POST"])
def api_scrape_retry_failed():
    """Move failed categories back to the pending queue."""
    denied = _control_authorized()
    if denied:
        return denied
    if _orchestrator_pid() is not None:
        return jsonify({"error": "Stop the active scrape before retrying failures"}), 409
    try:
        from scraper.sources.industry_crawler import requeue_failed
        count = requeue_failed(str(_PROGRESS_FILE))
        return jsonify({"requeued": count})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/scrape/status", methods=["GET"])
def api_scrape_status():
    """Return orchestrator running state + queue snapshot from the progress file."""
    pid = _orchestrator_pid()
    progress: dict = {}
    if _PROGRESS_FILE.exists():
        try:
            progress = json.loads(_PROGRESS_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            progress = {}

    in_progress_map = progress.get("in_progress", {}) or {}
    # Decorate in_progress with human-readable names
    names = progress.get("names", {}) or {}
    active = [
        {"url": url, "name": names.get(url, url), "worker_id": wid}
        for url, wid in in_progress_map.items()
    ]
    failed = [
        {"url": url, "name": names.get(url, url), "reason": reason}
        for url, reason in (progress.get("failed", {}) or {}).items()
    ]

    return jsonify({
        "running": pid is not None,
        "pid": pid,
        "stop_requested": _stop_flag_path().exists(),
        "pending":   len(progress.get("pending", []) or []),
        "completed": len(progress.get("completed", []) or []),
        "in_progress": active,
        "failed": failed,
    })


# ---------------------------------------------------------------------------
# Built frontend (hosted deployments serve the React app from Flask)
# ---------------------------------------------------------------------------

@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def frontend(path):
    if path.startswith(("api/", "download/")):
        return jsonify({"error": "Not found"}), 404
    if not (_FRONTEND_DIST / "index.html").exists():
        return ("Frontend not built. Run `npm run build --prefix frontend`, "
                "or use the Vite dev server on port 3000."), 404
    # send_from_directory rejects paths that escape the dist folder.
    if path and (_FRONTEND_DIST / path).is_file():
        return send_from_directory(_FRONTEND_DIST, path)
    return send_from_directory(_FRONTEND_DIST, "index.html")


if __name__ == "__main__":
    print("Pakistan JobScope Dashboard — http://localhost:5001")
    print("React frontend             — cd frontend && npm run dev")
    app.run(debug=True, port=5001)
