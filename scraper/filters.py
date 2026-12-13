"""
Rule-based pre-filter — fast check before any AI call.
Keeps only jobs that pass basic quality gates from config.yaml.
"""

import re


def is_relevant(job: dict, config: dict) -> bool:
    """Return True if the job passes all configured filters."""
    filters = config.get("filters", {})

    title = job.get("title", "") or ""
    description = job.get("description", "") or job.get("summary", "") or ""
    text = (title + " " + description).lower()

    # Block if any blocked keyword appears
    for kw in filters.get("blocked_keywords", []):
        if kw.lower() in text:
            return False

    # Require minimum description length
    min_len = filters.get("min_description_length", 0)
    if min_len and len(description.strip()) < min_len and len(title.strip()) < min_len:
        return False

    # Require at least one required keyword (if configured)
    required = filters.get("required_keywords", [])
    if required and not any(kw.lower() in text for kw in required):
        return False

    return True
