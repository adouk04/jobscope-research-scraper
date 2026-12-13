"""
Parallel scraping orchestrator.

Spawns N worker subprocesses (`python -m scraper.main --industry-mode --worker-id K`)
that pull categories from the shared progress file. Monitors them, restarts
crashed workers up to a per-category limit, and supports graceful shutdown
via a stop-flag file or POST /api/scrape/stop.

Usage:
    python -m scraper.orchestrator                # uses config.yaml parallel.workers
    python -m scraper.orchestrator --workers 2    # override
    python -m scraper.orchestrator --fresh        # discover categories + reset progress
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

load_dotenv()

from scraper.sources import rozee
from scraper.sources.industry_crawler import (
    get_industry_urls,
    init_progress,
    load_progress,
    mark_failed,
    release_category,
    requeue_failed,
    reset_stale_in_progress,
)

logger = logging.getLogger("jobscope.orchestrator")

INDUSTRY_PROGRESS_FILE = "data/industry_progress.json"
DEFAULT_STOP_FLAG = "data/.stop_flag"
DEFAULT_MAX_CRASHES = 3
DEFAULT_WORKERS = 3


def _setup_logging() -> None:
    log_file = "orchestrator.log"
    fmt = "%(asctime)s | %(levelname)s | %(name)s | [orch] %(message)s"
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    root.setLevel(logging.INFO)
    root.addHandler(logging.FileHandler(log_file, encoding="utf-8"))
    root.addHandler(logging.StreamHandler(sys.stdout))
    for h in root.handlers:
        h.setFormatter(logging.Formatter(fmt))


def _load_config(path: str = "config.yaml") -> dict:
    p = Path(path)
    if not p.exists():
        sys.exit(f"Config file not found: {p.resolve()}")
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def _ensure_categories_discovered(config: dict, fresh: bool) -> int:
    """
    Make sure the progress file has a category queue. If `fresh` or no
    progress exists, run get_industry_urls once with a temporary driver.
    Returns the total category count.
    """
    progress = load_progress(INDUSTRY_PROGRESS_FILE)
    has_queue = bool(
        progress.get("pending")
        or progress.get("completed")
        or progress.get("in_progress")
    )

    if has_queue and not fresh:
        total = (
            len(progress.get("pending", []))
            + len(progress.get("completed", []))
            + len(progress.get("in_progress", {}))
        )
        logger.info("Using existing progress file (%d categories total)", total)
        return total

    logger.info("Discovering industry categories…")
    driver = rozee.create_driver(config)
    try:
        industries = get_industry_urls(driver)
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    if not industries:
        sys.exit("No industries discovered. Check debug_industry.html.")

    init_progress(industries, INDUSTRY_PROGRESS_FILE)
    logger.info("Initialized progress with %d categories", len(industries))
    return len(industries)


def _spawn_worker(worker_id: int, config_path: str) -> subprocess.Popen:
    """Spawn a single worker subprocess and return the Popen handle."""
    cmd = [
        sys.executable, "-m", "scraper.main",
        "--industry-mode",
        "--worker-id", str(worker_id),
        "--config", config_path,
    ]
    logger.info("Spawning worker %d: %s", worker_id, " ".join(cmd))
    return subprocess.Popen(cmd)


def _stop_flag_present(path: str) -> bool:
    return Path(path).exists()


def _clear_stop_flag(path: str) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def _kill_tree(proc: subprocess.Popen) -> None:
    """
    Kill a worker process AND all its descendants (chromedriver.exe, chrome.exe).

    Plain Popen.terminate() only kills the direct child (python.exe), leaving
    Chrome and chromedriver as orphans that keep their windows open and waste
    resources. On Windows we use `taskkill /F /T` to walk the tree; on POSIX
    we kill the process group.
    """
    if proc.poll() is not None:
        return  # already exited
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=10, check=False,
            )
        else:
            os.killpg(os.getpgid(proc.pid), 15)  # SIGTERM the group
    except Exception as exc:
        logger.warning("kill_tree failed for pid %s: %s — falling back to terminate()", proc.pid, exc)
        try:
            proc.terminate()
        except Exception:
            pass


def _what_was_worker_doing(worker_id: int) -> Optional[str]:
    """
    Best-effort: peek at progress.in_progress to see what a crashed worker
    was claiming, so we can attribute the crash to that category.
    """
    p = load_progress(INDUSTRY_PROGRESS_FILE)
    for url, owner in p.get("in_progress", {}).items():
        if owner == worker_id:
            return url
    return None


def _prepatch_chromedriver() -> None:
    """
    Download and patch the chromedriver binary once in the orchestrator process
    before any workers start. This prevents the startup race where 3 workers
    simultaneously try to rename the same exe file (FileExistsError / WinError 32).
    """
    try:
        import undetected_chromedriver as uc
        patcher = uc.Patcher()
        patcher.auto()
        logger.info("chromedriver pre-patched at %s", patcher.executable_path)
    except Exception as exc:
        logger.warning("chromedriver pre-patch failed (%s) — workers will patch themselves", exc)


def run(workers: int, fresh: bool, config_path: str,
        max_crashes: int, stop_flag: str,
        startup_jitter: tuple[float, float]) -> int:
    """
    Main orchestrator loop. Returns process exit code (0 = clean, non-zero = problems).
    """
    config = _load_config(config_path)
    _ensure_categories_discovered(config, fresh)

    # Pre-patch chromedriver once so workers don't race to rename the exe
    _prepatch_chromedriver()

    # Wipe any stale claims left over from a previous hard kill
    cleared = reset_stale_in_progress(INDUSTRY_PROGRESS_FILE)
    if cleared:
        logger.warning("Cleared %d stale in_progress claims from previous run", cleared)

    # Give previously failed categories (CF blocks, crash limits) one fresh
    # chance per orchestrator run. Without this, `failed` was a black hole —
    # nothing in the codebase ever called requeue_failed().
    requeued = requeue_failed(INDUSTRY_PROGRESS_FILE)
    if requeued:
        logger.info("Requeued %d previously failed categories for retry", requeued)

    # Make sure no leftover stop flag from a prior session aborts us instantly
    _clear_stop_flag(stop_flag)

    # Spawn initial workers with random startup jitter so 3 Chromes don't
    # hit Cloudflare simultaneously
    procs: dict[int, subprocess.Popen] = {}

    for wid in range(1, workers + 1):
        if wid > 1:
            jitter = random.uniform(startup_jitter[0], startup_jitter[1])
            logger.info("Sleeping %.1fs before spawning worker %d", jitter, wid)
            time.sleep(jitter)
        procs[wid] = _spawn_worker(wid, config_path)

    category_crash_counts: dict[str, int] = defaultdict(int)
    # Rapid-crash guard: a worker that keeps dying within seconds of spawning
    # (Chrome broken, DB down, bad config) must not be respawned forever —
    # that loop opens a fresh Chrome every few seconds until the machine dies.
    spawn_times: dict[int, float] = {wid: time.monotonic() for wid in procs}
    rapid_crash_counts: dict[int, int] = defaultdict(int)
    RAPID_CRASH_WINDOW = 90.0   # seconds — exits faster than this count as "rapid"
    MAX_RAPID_CRASHES = 3       # consecutive rapid crashes before giving up on a worker
    stopping = False
    exit_code = 0

    try:
        while procs:
            # Stop signal? Terminate all and drain.
            if not stopping and _stop_flag_present(stop_flag):
                logger.warning("Stop flag detected at %s — killing all worker process trees.", stop_flag)
                stopping = True
                for wid, p in procs.items():
                    logger.info("Killing worker %d (pid=%s) and its Chrome processes…", wid, p.pid)
                    _kill_tree(p)

            # Poll children
            for wid in list(procs.keys()):
                p = procs[wid]
                rc = p.poll()
                if rc is None:
                    continue  # still running

                # Worker exited. Was it clean or a crash?
                if rc == 0:
                    logger.info("Worker %d exited cleanly.", wid)
                    del procs[wid]
                    continue

                # Non-zero exit — count as a crash
                crashing_url = _what_was_worker_doing(wid)
                if crashing_url:
                    category_crash_counts[crashing_url] += 1
                    n = category_crash_counts[crashing_url]
                    if n >= max_crashes:
                        logger.error(
                            "Worker %d crashed (rc=%s); category %s has %d crashes — marking failed.",
                            wid, rc, crashing_url, n,
                        )
                        mark_failed(crashing_url,
                                    f"{n} consecutive worker crashes",
                                    INDUSTRY_PROGRESS_FILE)
                    else:
                        logger.warning(
                            "Worker %d crashed (rc=%s) on %s — crash %d/%d, will respawn.",
                            wid, rc, crashing_url, n, max_crashes,
                        )
                        # The dead worker still holds the claim (workers keep
                        # it on unrecoverable exits precisely so we can do this
                        # attribution). Release it so the respawned worker —
                        # or any other — can claim the category again.
                        release_category(crashing_url, None, INDUSTRY_PROGRESS_FILE)
                else:
                    logger.warning("Worker %d crashed (rc=%s) — no category claim, will respawn.", wid, rc)

                del procs[wid]

                if stopping:
                    continue  # don't respawn during shutdown

                # Rapid-crash tracking: crashed shortly after spawn?
                lifetime = time.monotonic() - spawn_times.get(wid, 0.0)
                if lifetime < RAPID_CRASH_WINDOW:
                    rapid_crash_counts[wid] += 1
                else:
                    rapid_crash_counts[wid] = 0
                if rapid_crash_counts[wid] >= MAX_RAPID_CRASHES:
                    logger.error(
                        "Worker %d crashed %d times within %.0fs of spawning — "
                        "NOT respawning (environment problem: Chrome, DB, or config). "
                        "Fix the cause and restart the orchestrator.",
                        wid, rapid_crash_counts[wid], RAPID_CRASH_WINDOW,
                    )
                    continue

                # Respawn under the same worker ID
                jitter = random.uniform(startup_jitter[0], startup_jitter[1])
                if jitter:
                    time.sleep(jitter)
                procs[wid] = _spawn_worker(wid, config_path)
                spawn_times[wid] = time.monotonic()

            time.sleep(1)  # polling interval

    except KeyboardInterrupt:
        logger.warning("Ctrl+C received — killing worker process trees.")
        stopping = True
        for wid, p in procs.items():
            logger.info("Killing worker %d (pid=%s)…", wid, p.pid)
            _kill_tree(p)
        # Brief drain so we log clean exits
        deadline = time.monotonic() + 5
        for wid, p in list(procs.items()):
            remaining = max(0.0, deadline - time.monotonic())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
        exit_code = 130

    finally:
        # Always clear the stop flag so the next run starts clean
        _clear_stop_flag(stop_flag)

    final = load_progress(INDUSTRY_PROGRESS_FILE)
    logger.info(
        "Orchestrator done. Final: %d completed, %d pending, %d failed, %d still in_progress.",
        len(final.get("completed", [])),
        len(final.get("pending", [])),
        len(final.get("failed", {})),
        len(final.get("in_progress", {})),
    )
    if final.get("failed"):
        for url, reason in final["failed"].items():
            name = final.get("names", {}).get(url, url)
            logger.warning("  failed: %s — %s", name, reason)

    unfinished = (
        len(final.get("pending", []))
        + len(final.get("failed", {}))
        + len(final.get("in_progress", {}))
    )
    if exit_code == 0 and unfinished:
        logger.error("Run ended with %d unfinished categories; returning failure status.", unfinished)
        exit_code = 1

    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description="JobScope parallel orchestrator")
    parser.add_argument("--workers", type=int, default=None, help="Override config parallel.workers")
    parser.add_argument("--fresh", action="store_true",
                        help="Re-discover categories and reset progress (DESTRUCTIVE)")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    _setup_logging()

    config = _load_config(args.config)
    pcfg = config.get("parallel", {})
    workers = args.workers if args.workers is not None else pcfg.get("workers", DEFAULT_WORKERS)
    if workers < 1 or workers > 8:
        sys.exit(f"workers={workers} out of range (1–8). Edit config.yaml parallel.workers.")
    max_crashes = pcfg.get("max_category_crashes", DEFAULT_MAX_CRASHES)
    stop_flag = pcfg.get("stop_flag_file", DEFAULT_STOP_FLAG)
    jitter_cfg = pcfg.get("worker_startup_jitter", [0, 5])
    jitter = (float(jitter_cfg[0]), float(jitter_cfg[1]))

    Path(stop_flag).parent.mkdir(parents=True, exist_ok=True)

    rc = run(
        workers=workers,
        fresh=args.fresh,
        config_path=args.config,
        max_crashes=max_crashes,
        stop_flag=stop_flag,
        startup_jitter=jitter,
    )
    sys.exit(rc)


if __name__ == "__main__":
    main()
