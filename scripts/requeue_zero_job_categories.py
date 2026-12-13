"""Requeue categories logged as zero-job results during a selected run date."""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from scraper.sources.industry_crawler import load_progress, requeue_completed_urls


ZERO_RESULT = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2}) .*fetch_category done: "
    r"(?P<name>.+?) — 0 jobs collected"
)


def zero_job_names(run_date: str, log_dir: Path) -> set[str]:
    names: set[str] = set()
    for path in log_dir.glob("scraper_w*.log"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            match = ZERO_RESULT.match(line)
            if match and match.group("date") == run_date:
                names.add(match.group("name").strip())
    return names


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", required=True, help="Run date in YYYY-MM-DD format")
    parser.add_argument("--progress", default="data/industry_progress.json")
    parser.add_argument("--log-dir", default=".")
    parser.add_argument("--apply", action="store_true", help="Apply instead of preview")
    args = parser.parse_args()

    names = zero_job_names(args.date, Path(args.log_dir))
    progress = load_progress(args.progress)
    urls = [url for url in progress.get("completed", [])
            if progress.get("names", {}).get(url, url) in names]

    print(f"Found {len(names)} zero-job names and {len(urls)} matching completed URLs.")
    if not args.apply:
        print("Preview only; pass --apply to requeue them.")
        return
    moved = requeue_completed_urls(urls, args.progress)
    print(f"Requeued {moved} categories.")


if __name__ == "__main__":
    main()
