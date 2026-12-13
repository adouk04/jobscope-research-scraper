"""
Company profile scraper — Phase 2 of the data collection pipeline.

Run AFTER the main job scraper:
    python -m scraper.company_scraper

What it does
------------
1. Reads all distinct company_urls from the jobs table that have not been
   checked yet (company_profile_checked_at is NULL).
2. Opens one Chrome driver and visits each company's ``/about`` tab — the
   main ``/company/<slug>`` page only shows jobs and followers.
3. Scrapes: Industry, No. of Employees, No. of Offices, Operating Since,
   Website. Rozee shows only the fields the employer filled in, so many
   companies have just two or three of these.
4. Updates ALL jobs that share that company_url in one SQL statement and
   stamps company_profile_checked_at, so companies with an empty profile are
   not revisited every run (transient Cloudflare/loading failures are not
   stamped and stay pending).

Caching: each unique company URL is visited exactly once regardless of how
many job rows reference it.
"""

import argparse
import logging
import os
import time

import psycopg2
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.FileHandler("company_scraper.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("jobscope.company_scraper")

# Labels on the rozee.pk company profile page → our column names
COMPANY_FIELDS = {
    "industry":         "company_industry",
    "no. of employees": "company_size",
    "no. of offices":   "company_offices",
    "operating since":  "company_since",
    "website":          "company_website",
}


def _about_url(company_url: str) -> str:
    """Profile details live on the /about tab of the company page."""
    base = company_url.split("?", 1)[0].rstrip("/")
    # Older rows stored the protocol-relative companyLink glued onto the host
    # (https://www.rozee.pk//www.rozee.pk/company/x), which 404s.
    base = base.replace("https://www.rozee.pk//www.rozee.pk/", "https://www.rozee.pk/")
    return base if base.endswith("/about") else base + "/about"


def _is_missing_profile(driver) -> bool:
    """404 page, or rozee redirected away from the company (defunct profile)."""
    title = (driver.title or "").lower()
    current = getattr(driver, "current_url", "") or ""
    return "does not exist" in title or bool(current and "/company/" not in current)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

def _get_conn():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise EnvironmentError("DATABASE_URL not set in .env")
    return psycopg2.connect(
        db_url,
        connect_timeout=int(os.environ.get("DATABASE_CONNECT_TIMEOUT", "15")),
        application_name="jobscope-company-scraper",
        options="-c statement_timeout=120000",
    )


def load_pending_companies() -> list[tuple[str, int]]:
    """
    Return [(company_url, job_count), ...] for companies that:
    - have a non-empty company_url
    - have not yet been checked (company_profile_checked_at is NULL)
    Ordered by job_count desc so high-value companies are scraped first.
    """
    conn = _get_conn()
    with conn.cursor() as cur:
        cur.execute("""
            SELECT company_url, COUNT(*) AS cnt
            FROM jobs
            WHERE company_url IS NOT NULL AND company_url != ''
              AND company_profile_checked_at IS NULL
            GROUP BY company_url
            ORDER BY cnt DESC
        """)
        rows = cur.fetchall()
    conn.close()
    return rows


def update_company_jobs(company_url: str, data: dict) -> int:
    """
    Update all jobs with this company_url.
    Only sets fields that were actually scraped (non-empty values), and
    always stamps company_profile_checked_at. Returns number of rows updated.
    """
    set_parts = ["company_profile_checked_at = NOW()"]
    params = []
    for col, val in data.items():
        if val:
            set_parts.append(f"{col} = %s")
            params.append(val)

    params.append(company_url)
    sql = f"UPDATE jobs SET {', '.join(set_parts)} WHERE company_url = %s"

    conn = _get_conn()
    with conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            count = cur.rowcount
    conn.close()
    return count


_sample_saved = False


def _save_sample_page(html: str) -> None:
    """Dump the first loaded /about page once per run so selectors can be checked."""
    global _sample_saved
    if _sample_saved:
        return
    _sample_saved = True
    try:
        os.makedirs("data/debug", exist_ok=True)
        with open("data/debug/company_about_sample.html", "w", encoding="utf-8") as f:
            f.write(html)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Profile page extraction
# ---------------------------------------------------------------------------

def _extract_company_profile(driver, url: str, max_attempts: int = 3) -> tuple[dict, str]:
    """
    Visit the rozee.pk company profile URL and extract structured fields.
    Returns ``(data, status)`` where status is ``enriched``, ``no_data``,
    ``blocked`` or ``loading_timeout``. Transient states are never written as
    a permanent N/A value.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            driver.get(_about_url(url))
            deadline = time.monotonic() + 35
            page_status = "loading_timeout"
            while time.monotonic() < deadline:
                title = (driver.title or "").lower()
                html = driver.page_source
                if any(marker in title for marker in ("moment", "checking", "attention")):
                    page_status = "blocked"
                    time.sleep(2)
                    continue
                soup = BeautifulSoup(html, "lxml")
                if soup.select_one(".panel-effect, .skeleton, [class*='skeleton'], [class*='shimmer']"):
                    page_status = "loading_timeout"
                    time.sleep(1)
                    continue
                page_status = "ready"
                break

            if page_status != "ready":
                logger.warning(
                    "Company page %s on attempt %d/%d: %s",
                    page_status, attempt, max_attempts, url,
                )
                if attempt < max_attempts:
                    time.sleep(10 * attempt)
                    continue
                return {}, page_status

            _save_sample_page(html)
            if _is_missing_profile(driver):
                return {}, "not_found"
            data = {}

            # Current /about markup: <div class="abBox"> holds alternating
            # <div class="abt">label</div><div class="bt">value</div> siblings.
            for label_div in soup.select(".abBox .abt"):
                label = label_div.get_text(" ", strip=True).lower().rstrip(":").strip()
                col = COMPANY_FIELDS.get(label)
                value_div = label_div.find_next_sibling("div", class_="bt")
                if col and value_div:
                    value = value_div.get_text(" ", strip=True)
                    if value and value.lower() not in ("n/a", "-", "select"):
                        data[col] = value

            # Older markups — try several selectors
            for row in soup.select("ul.comp-info li, div.comp-info li, .company-detail li"):
                text = row.get_text(separator="|", strip=True)
                parts = text.split("|", 1)
                if len(parts) == 2:
                    label = parts[0].strip().lower().rstrip(":")
                    value = parts[1].strip()
                    col = COMPANY_FIELDS.get(label)
                    if col and value and value.lower() not in ("n/a", "-", ""):
                        data[col] = value

            # Fallback: find each label as its own text node and take the next
            # non-empty text after it in document order, staying inside the
            # block that wraps the label. Exact-match labels so "Industry"
            # doesn't hit the footer's "Jobs By Industry", and the block check
            # stops an empty field from picking up the nav links that follow.
            for label, col in COMPANY_FIELDS.items():
                if col in data:
                    continue
                node = soup.find(
                    string=lambda s, label=label: s and s.strip().lower().rstrip(":").strip() == label
                )
                if not node or not node.parent or not node.parent.parent:
                    continue
                block = node.parent.parent
                if block.name in ("body", "html", "[document]"):
                    continue
                for nxt in node.find_all_next(string=True, limit=4):
                    val = nxt.strip()
                    if not val or val == ":":
                        continue
                    if block not in nxt.parents:
                        break
                    if val.lower().rstrip(":") in COMPANY_FIELDS or len(val) > 120:
                        break
                    if val.lower() not in ("n/a", "-", "select"):
                        data[col] = val
                    break

            return (data, "enriched") if data else ({}, "no_data")

        except Exception as exc:
            logger.warning("Failed attempt %d/%d for %s: %s", attempt, max_attempts, url, exc)
            if attempt < max_attempts:
                time.sleep(10 * attempt)
    return {}, "loading_timeout"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(max_companies: int | None = None, delay: float = 2.0, preview: bool = False):
    from scraper.sources.rozee import create_driver
    from scraper.keepawake import start as keepawake_start, stop as keepawake_stop
    import yaml

    # Load config for driver settings
    try:
        with open("config.yaml") as f:
            config = yaml.safe_load(f)
    except FileNotFoundError:
        config = {"source": {"headless": False, "show_browser": False}}

    pending = load_pending_companies()
    if max_companies is not None:
        pending = pending[:max_companies]
    if not pending:
        logger.info("No companies to enrich — all done or no company_urls recorded yet.")
        return

    total_companies = len(pending)
    total_jobs_affected = sum(cnt for _, cnt in pending)
    logger.info(
        "Found %d unique companies to scrape (covering %d job rows).",
        total_companies, total_jobs_affected,
    )
    if preview:
        return

    driver = create_driver(config)
    enriched = 0
    skipped = 0
    not_found = 0
    transient_failures = 0
    keepawake_token = keepawake_start()

    try:
        for i, (company_url, job_count) in enumerate(pending, 1):
            logger.info(
                "[%d/%d] Scraping company (%d jobs) — %s",
                i, total_companies, job_count, company_url,
            )

            data, status = _extract_company_profile(driver, company_url)

            if data:
                updated = update_company_jobs(company_url, data)
                logger.info(
                    "  -> %s | Updated %d job rows",
                    {k: v for k, v in data.items()}, updated,
                )
                enriched += 1
                transient_failures = 0
            elif status == "not_found":
                # Not stamped: a bad stored URL must not be recorded as "checked".
                not_found += 1
                transient_failures = 0
                logger.info("  -> Profile page not found; left unchecked.")
            else:
                skipped += 1
                if status == "no_data":
                    # Page loaded but the employer filled in nothing: mark it
                    # checked so later runs don't revisit it.
                    update_company_jobs(company_url, {})
                    logger.info("  -> Profile has no details; marked checked.")
                else:
                    logger.info("  -> No data stored (status=%s); eligible for a later retry.", status)
                if status in {"blocked", "loading_timeout"}:
                    transient_failures += 1
                    if transient_failures >= 3:
                        logger.error(
                            "Stopping after %d consecutive transient page failures; "
                            "remaining companies stay pending.", transient_failures,
                        )
                        break
                else:
                    transient_failures = 0

            time.sleep(delay)

    finally:
        driver.quit()
        driver = None
        keepawake_stop(keepawake_token)

    logger.info(
        "Company scrape complete — %d enriched, %d had no data, %d profiles not found.",
        enriched, skipped, not_found,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Enrich jobs from Rozee company profiles")
    parser.add_argument("--max-companies", type=int, default=None)
    parser.add_argument("--delay", type=float, default=2.0)
    parser.add_argument("--preview", action="store_true", help="Show pending totals without launching Chrome")
    args = parser.parse_args()
    run(max_companies=args.max_companies, delay=args.delay, preview=args.preview)
