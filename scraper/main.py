"""
Pakistan JobScope — Research Scraper Orchestrator
Collect → Filter → Store (Supabase)

Usage:
    python -m scraper.main                          # single-URL mode (config start_url)
    python -m scraper.main --industry-mode          # scrape all industries (single worker)
    python -m scraper.main --industry-mode --resume # resume an interrupted industry run
    python -m scraper.main --max-jobs 500           # override config max_jobs

Parallel mode (run by the orchestrator, not directly):
    python -m scraper.main --industry-mode --worker-id 1
    python -m scraper.main --industry-mode --worker-id 2
    ...
Each worker pulls the next pending category from the shared progress file
and exits when the queue is empty.
"""

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

load_dotenv()

from scraper.filters import is_relevant
from scraper.keepawake import start as keepawake_start, stop as keepawake_stop
from scraper.sources import rozee
from scraper.sources.industry_crawler import (
    claim_next_category,
    get_category_name,
    get_industry_urls,
    get_resume_offset,
    init_progress,
    load_progress,
    mark_complete,
    mark_failed,
    release_category,
    save_offset,
)
from storage.supabase_sync import load_seen_urls, upsert_jobs, batch_update_categories

logger = logging.getLogger("jobscope.main")


def _setup_logging(worker_id: Optional[int]) -> None:
    """
    Configure root logger.

    Single-worker / orchestrator: writes to `scraper_agent.log`.
    Worker: writes to `scraper_w<N>.log` and prefixes every line with [w<N>]
    so even if logs get merged downstream they're attributable.
    """
    log_file = f"scraper_w{worker_id}.log" if worker_id is not None else "scraper_agent.log"
    prefix = f"[w{worker_id}] " if worker_id is not None else ""
    fmt = f"%(asctime)s | %(levelname)s | %(name)s | {prefix}%(message)s"

    root = logging.getLogger()
    # Drop any handlers configured on import (e.g. an earlier basicConfig call)
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.INFO)
    root.addHandler(logging.FileHandler(log_file, encoding="utf-8"))
    root.addHandler(logging.StreamHandler(sys.stdout))
    for h in root.handlers:
        h.setFormatter(logging.Formatter(fmt))

INDUSTRY_PROGRESS_FILE = "data/industry_progress.json"


def load_config(path: str = "config.yaml") -> dict:
    p = Path(path)
    if not p.exists():
        sys.exit(f"Config file not found: {p.resolve()}\nCopy config.yaml and edit it.")
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def process_and_store(
    raw_jobs: list[dict],
    config: dict,
    batch_size: int = 10,
    return_urls: bool = False,
):
    """
    Filter → upsert to Supabase.
    Returns ``(inserted, updated)`` or, when ``return_urls`` is true,
    ``(inserted, updated, durable_urls)``.
    """
    filtered = [j for j in raw_jobs if is_relevant(j, config)]
    dropped = len(raw_jobs) - len(filtered)
    if dropped:
        logger.info("Filtered out %d jobs", dropped)

    if not filtered:
        logger.info("No jobs passed filter for this batch.")
        return (0, 0, set()) if return_urls else (0, 0)

    inserted, updated = upsert_jobs(filtered, batch_size=batch_size)
    if return_urls:
        return inserted, updated, {job.get("url") for job in filtered if job.get("url")}
    return inserted, updated


# ---------------------------------------------------------------------------
# Industry mode
# ---------------------------------------------------------------------------

def run_industry_mode(config: dict, resume: bool) -> None:
    src = config.get("source", {})
    industry_page: str = src.get("industry_page", "https://www.rozee.pk/jobs-by-industry")
    batch_size: int = config.get("supabase", {}).get("batch_size", 10)

    # Load seen URLs from DB once — used as in-session dedup set
    seen_urls: set = load_seen_urls()

    # Load or build industry progress
    progress = load_progress(INDUSTRY_PROGRESS_FILE)
    has_existing_progress = bool(progress.get("pending") or progress.get("completed"))

    driver = rozee.create_driver(config)
    try:
        if not has_existing_progress or not resume:
            logger.info("Discovering industry categories from %s…", industry_page)
            industries = get_industry_urls(driver)
            if not industries:
                logger.error("No industry categories found. Check debug_industry.html.")
                return
            progress = init_progress(industries, INDUSTRY_PROGRESS_FILE)
            logger.info("Found %d categories to scrape.", len(progress["pending"]))
        else:
            logger.info(
                "Resuming: %d pending, %d already completed.",
                len(progress["pending"]),
                len(progress["completed"]),
            )

        total_inserted = 0
        total_updated = 0

        for category_url in list(progress["pending"]):
            category_name = get_category_name(progress, category_url)
            logger.info("=== Starting category: %s ===", category_name)

            cat_inserted = 0
            cat_updated = 0

            def _store(batch: list[dict], _cat=category_name) -> set[str]:
                """Called every batch_size jobs — filter, enrich, upsert immediately."""
                nonlocal cat_inserted, cat_updated, total_inserted, total_updated
                ins, upd, durable_urls = process_and_store(
                    batch, config, batch_size, return_urls=True
                )
                cat_inserted += ins
                cat_updated += upd
                total_inserted += ins
                total_updated += upd
                logger.info(
                    "  [%s] flushed %d jobs → %d inserted, %d updated",
                    _cat, len(batch), ins, upd,
                )
                return durable_urls

            def _update_cats(updates: list[tuple], _cat=category_name) -> None:
                """Called for duplicate URLs — appends new category to their DB record."""
                batch_update_categories(updates)
                logger.info(
                    "  [%s] category-tagged %d already-seen URLs",
                    _cat, len(updates),
                )

            resume_offset = get_resume_offset(progress, category_url)
            if resume_offset:
                logger.info("  Resuming %s from offset %d", category_name, resume_offset)

            def _save_offset(offset: int) -> None:
                save_offset(progress, category_url, offset, INDUSTRY_PROGRESS_FILE)

            try:
                result = rozee.fetch_category(
                    driver=driver,
                    config=config,
                    start_url=category_url,
                    category=category_name,
                    seen_urls=seen_urls,
                    start_offset=resume_offset,
                    progress_callback=lambda n: logger.info("  …%d jobs collected", n) if n % 50 == 0 else None,
                    store_callback=_store,
                    category_update_callback=_update_cats,
                    offset_callback=_save_offset,
                )
            except Exception as exc:
                logger.error(
                    "Category '%s' failed: %s — attempting driver recovery.",
                    category_name, exc,
                )
                # Try to revive the driver — quit the dead one and spin up a fresh one
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = None
                logger.info("Restarting browser…")
                try:
                    driver = rozee.create_driver(config)
                    logger.info("Browser restarted successfully.")
                except Exception as drv_exc:
                    logger.error("Could not restart browser: %s — stopping.", drv_exc)
                    break
                # Skip this category but keep going
                logger.warning("Skipping category '%s' after driver failure.", category_name)
                continue

            if result["completed"]:
                logger.info(
                    "Category '%s' complete — %d inserted, %d updated (session total: %d ins / %d upd)",
                    category_name, cat_inserted, cat_updated, total_inserted, total_updated,
                )
                mark_complete(progress, category_url, INDUSTRY_PROGRESS_FILE)
            else:
                logger.warning(
                    "Category '%s' stopped early at offset %d — will resume next run.",
                    category_name, result["last_offset"],
                )

        logger.info(
            "Industry mode complete — %d categories scraped, "
            "%d jobs inserted, %d jobs updated.",
            len(progress["completed"]),
            total_inserted,
            total_updated,
        )

    except Exception as exc:
        logger.exception("Fatal error in industry mode: %s", exc)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        logger.info("Browser closed.")


# ---------------------------------------------------------------------------
# Worker mode (parallel — claim from shared queue)
# ---------------------------------------------------------------------------

def run_worker_mode(config: dict, worker_id: int) -> None:
    """
    Worker process for parallel industry scraping.

    Loops:  claim_next_category → fetch → mark_complete (or release on crash)
    until the queue is empty, then exits.

    Crash policy: on uncaught exception during a category, the worker
    releases the claim (so another worker / a future run can resume it
    from the saved offset) and tries to grab the next category. If the
    Chrome driver itself dies, we rebuild it. If we can't rebuild, we
    exit so the orchestrator can decide whether to restart us.
    """
    batch_size: int = config.get("supabase", {}).get("batch_size", 10)

    try:
        seen_urls: set = load_seen_urls(strict=True)
    except Exception as exc:
        # Scraping with an empty dedup set re-fetches the entire DB's worth of
        # jobs and every store flush would fail anyway — better to exit and let
        # the orchestrator decide (it stops respawning after repeated rapid
        # crashes, so a down DB doesn't spawn Chrome in a loop).
        logger.error("Worker %d: cannot reach Supabase (%s) — exiting.", worker_id, exc)
        sys.exit(3)

    progress = load_progress(INDUSTRY_PROGRESS_FILE)

    if not progress.get("pending") and not progress.get("in_progress"):
        logger.warning("Worker %d: queue is empty at startup — exiting.", worker_id)
        return

    driver = rozee.create_driver(config)
    total_inserted = 0
    total_updated = 0
    categories_done = 0
    # In-session release counter per category: a category this worker keeps
    # claiming and releasing (CF churn, persistent nav failures) gets marked
    # failed after MAX_SESSION_RELEASES instead of looping forever.
    release_counts: dict[str, int] = {}
    MAX_SESSION_RELEASES = 3

    def _release_or_fail(url: str, name: str, why: str) -> None:
        release_counts[url] = release_counts.get(url, 0) + 1
        if release_counts[url] >= MAX_SESSION_RELEASES:
            logger.warning(
                "Worker %d: '%s' released %d times this session — marking failed (%s).",
                worker_id, name, release_counts[url], why,
            )
            mark_failed(url, f"{release_counts[url]} early stops in one session: {why}",
                        INDUSTRY_PROGRESS_FILE)
        else:
            release_category(url, worker_id, INDUSTRY_PROGRESS_FILE)

    try:
        while True:
            claim = claim_next_category(worker_id, INDUSTRY_PROGRESS_FILE)
            if claim is None:
                logger.info(
                    "Worker %d: queue empty — exiting (this worker did %d categories, "
                    "%d inserted, %d updated).",
                    worker_id, categories_done, total_inserted, total_updated,
                )
                break

            category_url = claim["url"]
            category_name = claim["name"]
            resume_offset = claim["resume_offset"]
            logger.info("=== Worker %d starting: %s ===", worker_id, category_name)
            if resume_offset:
                logger.info("  Resuming from offset %d", resume_offset)

            cat_inserted = 0
            cat_updated = 0

            def _store(batch: list[dict], _cat=category_name) -> set[str]:
                nonlocal cat_inserted, cat_updated, total_inserted, total_updated
                ins, upd, durable_urls = process_and_store(
                    batch, config, batch_size, return_urls=True
                )
                cat_inserted += ins
                cat_updated += upd
                total_inserted += ins
                total_updated += upd
                logger.info(
                    "  [%s] flushed %d jobs → %d inserted, %d updated",
                    _cat, len(batch), ins, upd,
                )
                return durable_urls

            def _update_cats(updates: list[tuple], _cat=category_name) -> None:
                batch_update_categories(updates)
                logger.info(
                    "  [%s] category-tagged %d already-seen URLs",
                    _cat, len(updates),
                )

            def _save_offset(offset: int, _url=category_url) -> None:
                save_offset(progress, _url, offset, INDUSTRY_PROGRESS_FILE)

            try:
                result = rozee.fetch_category(
                    driver=driver,
                    config=config,
                    start_url=category_url,
                    category=category_name,
                    seen_urls=seen_urls,
                    start_offset=resume_offset,
                    progress_callback=lambda n: logger.info("  …%d jobs collected", n) if n % 50 == 0 else None,
                    store_callback=_store,
                    category_update_callback=_update_cats,
                    offset_callback=_save_offset,
                )
            except Exception as exc:
                logger.exception(
                    "Worker %d: category '%s' crashed: %s — rebuilding driver.",
                    worker_id, category_name, exc,
                )
                # Rebuild the driver FIRST. If that fails, exit non-zero
                # WITHOUT releasing the claim — the orchestrator uses the
                # still-held claim to attribute the crash to this category
                # (and releases or fails it itself). Releasing before exit
                # made crash attribution silently never fire.
                try:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    driver = rozee.create_driver(config)
                    logger.info("Worker %d: browser rebuilt after crash.", worker_id)
                except Exception as drv_exc:
                    logger.error(
                        "Worker %d: could not rebuild browser (%s) — exiting non-zero "
                        "with claim held for crash attribution.",
                        worker_id, drv_exc,
                    )
                    sys.exit(2)
                _release_or_fail(category_url, category_name, f"crash: {exc}")
                continue

            reason = result.get("reason", "")
            if result["completed"]:
                logger.info(
                    "Worker %d completed '%s' — %d inserted, %d updated",
                    worker_id, category_name, cat_inserted, cat_updated,
                )
                mark_complete(progress, category_url, INDUSTRY_PROGRESS_FILE)
                categories_done += 1
            elif reason == "cf_blocked":
                # Definitive block signal from fetch_category (never a guess
                # based on offset==0 — a CF block mid-category is also caught).
                logger.warning(
                    "Worker %d: '%s' blocked (%s) at offset %d — marking failed; "
                    "requeued automatically on the next orchestrator run.",
                    worker_id, category_name, reason, result["last_offset"],
                )
                mark_failed(category_url, f"{reason} at offset {result['last_offset']}",
                            INDUSTRY_PROGRESS_FILE)
            else:
                logger.warning(
                    "Worker %d: '%s' stopped early at offset %d (%s) — releasing for retry.",
                    worker_id, category_name, result["last_offset"], reason or "unknown",
                )
                _release_or_fail(category_url, category_name, reason or "early stop")

    finally:
        try:
            driver.quit()
        except Exception:
            pass
        logger.info("Worker %d: browser closed.", worker_id)


# ---------------------------------------------------------------------------
# Single-URL mode (legacy)
# ---------------------------------------------------------------------------

def run_single_mode(config: dict, resume: bool) -> None:
    batch_size: int = config.get("supabase", {}).get("batch_size", 10)

    seen_urls: set = load_seen_urls() if resume else set()
    if resume:
        logger.info("Resuming — %d URLs already seen in DB", len(seen_urls))

    logger.info("Starting single-URL collection…")
    raw_jobs = rozee.fetch(config, seen_urls)
    logger.info("Collected %d raw jobs", len(raw_jobs))

    ins, upd = process_and_store(raw_jobs, config, batch_size)
    logger.info("Done — %d inserted, %d updated", ins, upd)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Pakistan JobScope research scraper")
    parser.add_argument("--industry-mode", action="store_true",
                        help="Scrape all industries from jobs-by-industry page")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from last checkpoint (industry progress or DB seen URLs)")
    parser.add_argument("--max-jobs", type=int, default=None, help="Override config max_jobs")
    parser.add_argument("--worker-id", type=int, default=None,
                        help="Run as a parallel worker (claims categories from the shared "
                             "queue). Requires --industry-mode. Spawned by orchestrator.py.")
    parser.add_argument("--config", default="config.yaml", help="Path to config file")
    args = parser.parse_args()

    if args.worker_id is not None and not args.industry_mode:
        parser.error("--worker-id requires --industry-mode")

    _setup_logging(args.worker_id)

    # Stamp the env var so other modules (e.g. rozee.py debug HTML naming)
    # can include the worker ID in their output filenames without plumbing.
    if args.worker_id is not None:
        os.environ["JOBSCOPE_WORKER_ID"] = str(args.worker_id)

    config = load_config(args.config)

    if args.max_jobs is not None:
        config.setdefault("source", {})["max_jobs"] = args.max_jobs

    keepawake_token = keepawake_start()
    try:
        if args.worker_id is not None:
            run_worker_mode(config, worker_id=args.worker_id)
        elif args.industry_mode:
            run_industry_mode(config, resume=args.resume)
        else:
            run_single_mode(config, resume=args.resume)
    finally:
        keepawake_stop(keepawake_token)


if __name__ == "__main__":
    main()
