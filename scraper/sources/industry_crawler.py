"""
Industry URL harvester + run-progress tracker.

Visits https://www.rozee.pk/jobs-by-industry with an already-open Selenium
driver, extracts every category link, and manages a JSON progress file so
multi-category scraping can resume after interruption.

Progress file format (data/industry_progress.json):
{
    "pending":     ["https://rozee.pk/jobs/it", ...],
    "completed":   ["https://rozee.pk/jobs/banking", ...],
    "in_progress": {"https://rozee.pk/jobs/hr": 2},   // url -> worker_id currently scraping it
    "failed":      {"https://rozee.pk/jobs/x": "3 consecutive crashes"},
    "names":       {"https://rozee.pk/jobs/it": "Information Technology", ...},
    "offsets":     {"https://rozee.pk/jobs/it": 340}   // last completed offset per category
}

Concurrency model
-----------------
All mutating operations (save_progress, mark_complete, save_offset,
claim_next_category, release_category) acquire an exclusive lock on a
sidecar lock file (`<path>.lock`) before reading and writing. This is
safe for N parallel worker processes on the same machine. Reads outside
the lock can return slightly stale data; that's acceptable because every
state-changing decision happens under the lock.
"""

import contextlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

# Cross-platform exclusive file locking
if sys.platform == "win32":
    import msvcrt
else:
    import fcntl  # type: ignore

logger = logging.getLogger("jobscope.industry_crawler")

INDUSTRY_PAGE = "https://www.rozee.pk/jobs-by-industry"
DEFAULT_PROGRESS_FILE = "data/industry_progress.json"


# ---------------------------------------------------------------------------
# URL harvesting
# ---------------------------------------------------------------------------

# Gender "job channel" pages (e.g. /search/female-jobs-in-pakistan) are linked
# from the industry page but are not industries. Scraping them stamps "Female"
# as the category of thousands of jobs, so they are never queued.
_GENDER_CHANNEL_RE = re.compile(
    r"/search/(fe)?male-jobs|/search/(wo)?men-jobs|/search/ladies-jobs", re.I
)


def is_gender_channel(url: str) -> bool:
    return bool(_GENDER_CHANNEL_RE.search(url or ""))


def get_industry_urls(driver) -> list[dict]:
    """
    Navigate to the jobs-by-industry page and extract all category links.

    Returns a list of dicts:
        [{"name": "Business Development", "url": "https://..."}, ...]
    """
    logger.info("Navigating to %s", INDUSTRY_PAGE)
    driver.get(INDUSTRY_PAGE)

    # Dismiss notification popup if present (rozee.pk frequently shows one)
    try:
        WebDriverWait(driver, 5).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "button"))
        )
        for btn in driver.find_elements(By.CSS_SELECTOR, "button"):
            if btn.text.strip().lower() in ("block", "decline", "no thanks", "close"):
                btn.click()
                logger.info("Dismissed notification popup")
                break
    except Exception:
        pass  # no popup, carry on

    # Wait for Cloudflare challenge to clear before proceeding
    logger.info("Waiting for Cloudflare check to clear…")
    for i in range(20):
        time.sleep(3)
        title = driver.title.lower()
        if "moment" not in title and "checking" not in title and "attention" not in title:
            logger.info("Cloudflare cleared — page title: %s", driver.title)
            break
        if i == 3:
            logger.info("If a checkbox appears in the browser, click it once.")
    time.sleep(2)  # let JS finish rendering after CF clears

    # Scroll to bottom so lazy-loaded category links are rendered
    logger.info("Scrolling page to load all category links…")
    last_height = driver.execute_script("return document.body.scrollHeight")
    for _ in range(10):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1)
        new_height = driver.execute_script("return document.body.scrollHeight")
        if new_height == last_height:
            break
        last_height = new_height
    time.sleep(1)

    industries: list[dict] = []
    seen_urls: set = set()

    # Grab every anchor on the page and filter in Python.
    # Rozee uses various URL formats: /jobs-in-pakistan/<slug>,
    # /jobs/<slug>, /job/jsearch/industry/<slug> — so we cast a wide
    # net and exclude known non-category patterns.
    all_anchors = driver.find_elements(By.TAG_NAME, "a")

    # Patterns that indicate a non-category link
    # NOTE: do NOT add a bare "jobs-in-" pattern here — real category URLs are
    # formatted /search/<role>-jobs-in-pakistan and would all be wrongly killed.
    # City hub pages (/jobs-in-karachi) are filtered separately below by path.
    SKIP_PATTERNS = [
        "jsearch", "fpn", "login", "signup", "sign-up", "register",
        "post-a-job", "quickpost", "freelancer", "employer", "mobile-app",
        "jobs-by-industry",   # the current page itself
        "javascript:", "mailto:", "#",
        "hiring.rozee.pk",    # employer-side subdomain (post a job, etc.)
        "jobs-by-city",       # navigation hub, not a listing
        "jobs-by-functional", # navigation hub
    ]

    for a in all_anchors:
        href = (a.get_attribute("href") or "").strip().rstrip("/")
        text = a.text.strip()

        # Must have a URL and readable label
        if not href or not text:
            continue

        # Must be on rozee.pk
        if "rozee.pk" not in href:
            continue

        # Must look like a job-category URL (contains 'job' in path)
        path = href.split("rozee.pk", 1)[-1].lower()
        if "job" not in path:
            continue

        # Skip navigation / utility links
        if any(skip in href.lower() for skip in SKIP_PATTERNS):
            continue

        # Skip city hub pages like /jobs-in-karachi (path starts with "jobs-in-"
        # right after the domain). Real categories live under /search/ or
        # /industry/ so this never touches them. The country page
        # (/jobs-in-pakistan, if any) is also a hub, so skipping is correct.
        path_root = path.lstrip("/")
        if path_root.startswith("jobs-in-"):
            continue

        if is_gender_channel(href):
            continue

        # Skip very short or very long labels (nav items / full sentences)
        if len(text) < 3 or len(text) > 80:
            continue

        # Skip links that are obviously job counts "(22)" etc.
        if text.startswith("(") and text.endswith(")"):
            continue

        # Skip URLs like /industry/-jobs (blank slug)
        slug = href.rsplit("/", 1)[-1]
        if slug.startswith("-") or slug in ("jobs", "-jobs", ""):
            continue

        if href not in seen_urls:
            seen_urls.add(href)
            # Clean the label: the anchor text is often "Accounting / Taxation
            # Jobs\n(27)" — strip the trailing "(N)" job count and any newlines,
            # then drop the " Jobs in Pakistan" suffix.
            name = re.sub(r"\s*\(\d+\)\s*$", "", text)          # remove trailing "(27)"
            name = re.sub(r"\s+", " ", name).strip()             # collapse newlines/spaces
            name = name.replace(" Jobs in Pakistan", "").replace(" jobs in Pakistan", "").strip()
            industries.append({"name": name, "url": href})

    if not industries:
        logger.warning(
            "No industry links found on %s — saving debug_industry.html",
            INDUSTRY_PAGE,
        )
        with open("debug_industry.html", "w", encoding="utf-8") as f:
            f.write(driver.page_source)
    else:
        logger.info("Found %d industry categories", len(industries))

    return industries


# ---------------------------------------------------------------------------
# Cross-process locking
# ---------------------------------------------------------------------------

_EMPTY_PROGRESS = {
    "pending": [],
    "completed": [],
    "in_progress": {},
    "failed": {},
    "names": {},
    "offsets": {},
}


def _lock_path(path: str) -> Path:
    return Path(path).with_suffix(Path(path).suffix + ".lock")


@contextlib.contextmanager
def _progress_lock(path: str, timeout: float = 30.0):
    """
    Acquire an exclusive lock on the progress file's sidecar `.lock` file.

    Spins up to `timeout` seconds waiting for the lock. Designed for
    short critical sections (read-modify-write of a small JSON file),
    so contention should be minimal even with 3-4 workers.
    """
    lock_file = _lock_path(path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)

    # Open in append mode so the file is created if missing, without truncating
    fh = open(lock_file, "a+")
    deadline = time.monotonic() + timeout
    acquired = False
    try:
        while True:
            try:
                if sys.platform == "win32":
                    # Lock 1 byte at offset 0; non-blocking
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Could not acquire progress lock within {timeout}s: {lock_file}"
                    )
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def _read_progress_unlocked(path: str) -> dict:
    """Internal — read JSON without locking. Caller must hold the lock."""
    p = Path(path)
    if not p.exists():
        return dict(_EMPTY_PROGRESS, in_progress={}, failed={}, names={}, offsets={},
                    pending=[], completed=[])
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read progress file (%s) — starting fresh", exc)
        return dict(_EMPTY_PROGRESS, in_progress={}, failed={}, names={}, offsets={},
                    pending=[], completed=[])
    # Backfill new fields for older progress files
    data.setdefault("pending", [])
    data.setdefault("completed", [])
    data.setdefault("in_progress", {})
    data.setdefault("failed", {})
    data.setdefault("names", {})
    data.setdefault("offsets", {})
    return data


def _write_progress_unlocked(progress: dict, path: str) -> None:
    """Internal — atomic write without locking. Caller must hold the lock."""
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(progress, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, dest)


# ---------------------------------------------------------------------------
# Progress tracking — public API
# ---------------------------------------------------------------------------

def load_progress(path: str = DEFAULT_PROGRESS_FILE) -> dict:
    """Load existing progress, or return an empty progress dict."""
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
    logger.info(
        "Loaded industry progress: %d pending, %d completed, %d in-progress, %d failed",
        len(data["pending"]), len(data["completed"]),
        len(data["in_progress"]), len(data["failed"]),
    )
    return data


def save_progress(progress: dict, path: str = DEFAULT_PROGRESS_FILE) -> None:
    """Atomically write progress to disk under the file lock."""
    with _progress_lock(path):
        _write_progress_unlocked(progress, path)


def init_progress(industries: list[dict], path: str = DEFAULT_PROGRESS_FILE) -> dict:
    """
    Build a fresh progress dict from a list of {name, url} dicts and save it.
    Only call this when starting a brand-new run (not resuming).
    """
    progress = {
        "pending": [i["url"] for i in industries],
        "completed": [],
        "in_progress": {},
        "failed": {},
        "names": {i["url"]: i["name"] for i in industries},
        "offsets": {},
    }
    save_progress(progress, path)
    logger.info("Initialized progress with %d categories", len(industries))
    return progress


def mark_complete(progress: dict, url: str, path: str = DEFAULT_PROGRESS_FILE) -> None:
    """
    Move a URL from pending/in_progress to completed and clear its saved offset.

    Re-reads the file under lock so concurrent worker updates aren't lost.
    The passed-in `progress` dict is updated in place to match the new state.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        if url in data["pending"]:
            data["pending"].remove(url)
        data["in_progress"].pop(url, None)
        data["failed"].pop(url, None)
        if url not in data["completed"]:
            data["completed"].append(url)
        data["offsets"].pop(url, None)
        _write_progress_unlocked(data, path)

    progress.clear()
    progress.update(data)
    name = data["names"].get(url, url)
    logger.info("Category complete: %s (%d remaining)", name, len(data["pending"]))


def save_offset(progress: dict, url: str, offset: int,
                path: str = DEFAULT_PROGRESS_FILE) -> None:
    """Persist the last successfully completed page offset for a category."""
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        data["offsets"][url] = offset
        _write_progress_unlocked(data, path)
    progress.setdefault("offsets", {})[url] = offset


def get_resume_offset(progress: dict, url: str) -> int:
    """Return the offset to resume from (0 if never started or already complete)."""
    return progress.get("offsets", {}).get(url, 0)


def get_category_name(progress: dict, url: str) -> str:
    """Return the human-readable name for a category URL."""
    return progress.get("names", {}).get(url, url)


# ---------------------------------------------------------------------------
# Multi-worker queue API
# ---------------------------------------------------------------------------

def claim_next_category(worker_id: int,
                        path: str = DEFAULT_PROGRESS_FILE) -> Optional[dict]:
    """
    Atomically claim the next pending category for the given worker.

    Returns a dict {url, name, resume_offset} or None if the queue is empty
    (no pending categories that aren't already in_progress).

    Failed categories are NOT auto-retried by claim — the orchestrator can
    explicitly requeue them with `requeue_failed()` if desired.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        # Find first pending URL that nobody else holds
        held = set(data["in_progress"].keys())
        for url in data["pending"]:
            if url in held or is_gender_channel(url):
                continue
            data["in_progress"][url] = worker_id
            _write_progress_unlocked(data, path)
            name = data["names"].get(url, url)
            offset = data["offsets"].get(url, 0)
            logger.info("Worker %d claimed: %s (offset=%d)", worker_id, name, offset)
            return {"url": url, "name": name, "resume_offset": offset}
    return None


def release_category(url: str, worker_id: Optional[int] = None,
                     path: str = DEFAULT_PROGRESS_FILE) -> None:
    """
    Release an in-progress claim WITHOUT marking the category complete.

    Used when a worker crashes or is told to stop mid-category — the
    category goes back into the pending pool so another worker (or a
    later run) can resume it. The saved offset is preserved.

    If `worker_id` is given, only releases the claim if it's owned by
    that worker (defensive against stale releases).

    The released URL is moved to the END of the pending list so the same
    worker doesn't immediately re-claim the category it just gave up on —
    other categories get a turn first.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        owner = data["in_progress"].get(url)
        if owner is None:
            return
        if worker_id is not None and owner != worker_id:
            logger.warning(
                "release_category(%s) by worker %d skipped — owned by worker %d",
                url, worker_id, owner,
            )
            return
        del data["in_progress"][url]
        if url in data["pending"]:
            data["pending"].remove(url)
            data["pending"].append(url)
        _write_progress_unlocked(data, path)
    name = data["names"].get(url, url)
    logger.info("Released claim on %s (worker %s)", name, worker_id)


def mark_failed(url: str, reason: str,
                path: str = DEFAULT_PROGRESS_FILE) -> None:
    """
    Mark a category as failed (poison) — orchestrator gives up on it.

    Removes from pending and in_progress, records the reason in `failed`.
    The category will not be retried unless explicitly requeued.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        if url in data["pending"]:
            data["pending"].remove(url)
        data["in_progress"].pop(url, None)
        data["failed"][url] = reason
        _write_progress_unlocked(data, path)
    name = data["names"].get(url, url)
    logger.warning("Marked failed: %s — %s", name, reason)


def requeue_failed(path: str = DEFAULT_PROGRESS_FILE) -> int:
    """
    Move all failed categories back to pending (clearing their failure reasons).
    Returns the number of categories re-queued.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        urls = [u for u in data["failed"] if not is_gender_channel(u)]
        for url in urls:
            if url not in data["pending"] and url not in data["completed"]:
                data["pending"].append(url)
        data["failed"] = {}
        _write_progress_unlocked(data, path)
    if urls:
        logger.info("Requeued %d failed categories", len(urls))
    return len(urls)


def requeue_completed_urls(urls: list[str], path: str = DEFAULT_PROGRESS_FILE) -> int:
    """Move selected completed categories back to pending for a targeted retry."""
    requested = set(urls)
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        moved = []
        for url in list(data["completed"]):
            if url not in requested:
                continue
            data["completed"].remove(url)
            data["in_progress"].pop(url, None)
            data["failed"].pop(url, None)
            data["offsets"].pop(url, None)
            if url not in data["pending"]:
                data["pending"].append(url)
            moved.append(url)
        _write_progress_unlocked(data, path)
    if moved:
        logger.info("Requeued %d completed categories for targeted retry", len(moved))
    return len(moved)


def reset_stale_in_progress(path: str = DEFAULT_PROGRESS_FILE) -> int:
    """
    Clear the `in_progress` map at orchestrator startup.

    If a previous run was killed hard (power loss, force-quit), some URLs
    may be stuck in `in_progress` with no live worker holding them. The
    orchestrator should call this once before spawning workers so those
    categories become claimable again.

    Returns the number of stale claims cleared.
    """
    with _progress_lock(path):
        data = _read_progress_unlocked(path)
        n = len(data["in_progress"])
        data["in_progress"] = {}
        _write_progress_unlocked(data, path)
    if n:
        logger.info("Cleared %d stale in_progress claims", n)
    return n
