"""
Check that this machine can run the scraper, and say exactly what to fix.

Usage (from anywhere):
    python scripts/check_setup.py
    python scripts/check_setup.py --browser   # also launch Chrome once

Exits 0 when every required check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import importlib
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

# module name -> pip package name
REQUIRED_MODULES = {
    "requests": "requests",
    "bs4": "beautifulsoup4",
    "lxml": "lxml",
    "selenium": "selenium",
    "setuptools": "setuptools",
    "undetected_chromedriver": "undetected-chromedriver",
    "openpyxl": "openpyxl",
    "yaml": "pyyaml",
    "dotenv": "python-dotenv",
    "flask": "flask",
    "flask_cors": "flask-cors",
    "psycopg2": "psycopg2-binary",
}

failures = 0


def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")


def warn(msg: str, fix: str = "") -> None:
    print(f"  [WARN] {msg}")
    if fix:
        print(f"         -> {fix}")


def fail(msg: str, fix: str = "") -> None:
    global failures
    failures += 1
    print(f"  [FAIL] {msg}")
    if fix:
        print(f"         -> {fix}")


def check_python() -> None:
    v = sys.version_info
    label = f"Python {v.major}.{v.minor}.{v.micro} ({sys.executable})"
    if (v.major, v.minor) < (3, 11):
        fail(label, "Install Python 3.11, 3.12 or 3.13 and re-run the setup script.")
    elif (v.major, v.minor) > (3, 13):
        warn(label + " is newer than tested (3.11-3.13).")
    else:
        ok(label)
    if sys.prefix == sys.base_prefix:
        warn("Not running inside a virtual environment.",
             "Run the setup script, then use venv\\Scripts\\python (Windows) or venv/bin/python (Mac/Linux).")


def check_packages() -> bool:
    missing = []
    for module, package in REQUIRED_MODULES.items():
        try:
            if module == "undetected_chromedriver":
                importlib.import_module("setuptools")  # distutils shim first
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - report any import problem
            missing.append(f"{package} ({exc.__class__.__name__}: {exc})")
    if missing:
        fail("Missing or broken packages: " + "; ".join(missing),
             "pip install -r requirements.txt")
        return False
    ok("All Python packages import")
    return True


def check_files() -> None:
    if Path("config.yaml").is_file():
        ok("config.yaml found")
    else:
        fail("config.yaml is missing", "Restore it with: git checkout -- config.yaml")

    if Path(".env").is_file():
        ok(".env found")
    else:
        fail(".env is missing from " + str(ROOT),
             "Copy .env.example to .env in the project folder and fill in DATABASE_URL.")


def check_database(packages_ok: bool) -> None:
    if packages_ok:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")

    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        fail("DATABASE_URL is not set", "Add DATABASE_URL=postgresql://... to .env")
        return
    if "YOUR_PASSWORD" in db_url or "your-project-id" in db_url or "USER:PASSWORD@HOST" in db_url:
        fail("DATABASE_URL still has the placeholder from .env.example",
             "Paste the real connection string from Supabase -> Connect.")
        return

    parsed = urlparse(db_url)
    host = parsed.hostname or ""
    port = parsed.port or 5432
    is_direct = host.startswith("db.") and host.endswith(".supabase.co")

    try:
        families = {info[0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        hint = ("Check the project ref in DATABASE_URL. If it is right: Supabase's direct "
                "host (db.<ref>.supabase.co) is IPv6-only and many networks are IPv4-only, "
                "so use the Session pooler string instead (Supabase -> Connect -> Session pooler)."
                if is_direct else "Check the host in DATABASE_URL and your internet connection.")
        fail(f"Cannot resolve database host {host}: {exc}", hint)
        return

    if not packages_ok:
        return
    import psycopg2
    try:
        conn = psycopg2.connect(db_url, connect_timeout=15)
    except Exception as exc:  # noqa: BLE001
        text = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
        if "password authentication failed" in text:
            hint = "The password in DATABASE_URL is wrong (it may have been rotated). Copy a fresh one from Supabase."
        elif is_direct and socket.AF_INET not in families:
            hint = ("This host is IPv6-only and this network can't reach it. Use the Session "
                    "pooler connection string from Supabase -> Connect instead.")
        else:
            hint = "Check that the Supabase project isn't paused and the connection string is current."
        fail(f"Database connection failed: {text}", hint)
        return

    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.jobs')")
            if cur.fetchone()[0] is None:
                fail("Connected, but the jobs table doesn't exist",
                     "Run migrations/001_jobs_schema.sql in the Supabase SQL editor.")
            else:
                cur.execute("SELECT count(*) FROM jobs")
                ok(f"Database reachable ({cur.fetchone()[0]:,} jobs)")
    finally:
        conn.close()


def _chrome_version(path: str) -> str | None:
    if sys.platform == "win32":
        # chrome.exe --version prints nothing on Windows; the install folder
        # holds a subfolder named after the version (e.g. 141.0.7390.55).
        versions = [p.name for p in Path(path).parent.iterdir()
                    if p.is_dir() and p.name[:1].isdigit()]
        return max(versions, default=None)
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20)
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def check_chrome(packages_ok: bool) -> str | None:
    if not packages_ok:
        return None
    import setuptools  # noqa: F401
    import undetected_chromedriver as uc

    path = uc.find_chrome_executable()
    if not path:
        fail("Google Chrome is not installed (or not where Chrome normally installs)",
             "Install Google Chrome from https://www.google.com/chrome/ and re-run this check.")
        return None
    version = _chrome_version(path)
    ok(f"Chrome found: {path}" + (f" ({version})" if version else ""))
    return path


def check_browser_launch() -> None:
    import yaml
    from scraper.sources import rozee

    config = yaml.safe_load(Path("config.yaml").read_text()) or {}
    print("  Launching Chrome (this downloads chromedriver the first time)...")
    try:
        driver = rozee.create_driver(config)
    except Exception as exc:  # noqa: BLE001
        if "urlopen" in str(exc):
            hint = ("chromedriver couldn't be downloaded. Check the internet connection, VPN "
                    "or firewall (it comes from googlechromelabs.github.io).")
        else:
            hint = ("Update Chrome, or set source.chrome_version_main in config.yaml to "
                    "Chrome's major version.")
        fail(f"Chrome could not start: {exc}", hint)
        return
    try:
        driver.get("https://www.rozee.pk/jobs-by-industry")
        ok(f"Chrome started and opened rozee.pk (title: {driver.title!r})")
    except Exception as exc:  # noqa: BLE001
        warn(f"Chrome started but couldn't load rozee.pk: {exc}")
    finally:
        driver.quit()


def check_progress(packages_ok: bool) -> None:
    if not packages_ok:
        return
    from scraper.sources.industry_crawler import DEFAULT_PROGRESS_FILE, load_progress

    if not Path(DEFAULT_PROGRESS_FILE).is_file():
        ok("No category progress yet; the first run will discover categories")
        return
    p = load_progress(DEFAULT_PROGRESS_FILE)
    pending = len(p.get("pending", []))
    done = len(p.get("completed", []))
    failed = len(p.get("failed", {}))
    print(f"  [INFO] Category queue: {pending} pending, {done} completed, {failed} failed")
    if pending == 0 and done:
        retry = f" except retrying the {failed} failed one(s)" if failed else ""
        warn(f"All categories are already marked completed, so the orchestrator has nothing to do{retry}.",
             "To scrape everything again for new ads, run: python reset_progress.py")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--browser", action="store_true",
                        help="Also launch Chrome once and open rozee.pk")
    args = parser.parse_args()

    print(f"Checking scraper setup in {ROOT}\n")
    check_python()
    packages_ok = check_packages()
    check_files()
    check_database(packages_ok)
    chrome = check_chrome(packages_ok)
    if args.browser and chrome:
        check_browser_launch()
    check_progress(packages_ok)

    print()
    if failures:
        print(f"{failures} problem(s) found. Fix the items marked FAIL and run this again.")
        sys.exit(1)
    print("All set. Start scraping with: python -m scraper.orchestrator")


if __name__ == "__main__":
    main()
