import tempfile
import unittest
from pathlib import Path

from scraper.sources.industry_crawler import (
    claim_next_category,
    init_progress,
    is_gender_channel,
    load_progress,
    mark_complete,
    mark_failed,
    requeue_completed_urls,
    requeue_failed,
)


class TargetedRequeueTests(unittest.TestCase):
    def test_requeues_only_requested_completed_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "progress.json")
            progress = init_progress([
                {"name": "Finance", "url": "https://example.test/finance"},
                {"name": "Audit", "url": "https://example.test/audit"},
            ], path)
            mark_complete(progress, "https://example.test/finance", path)
            mark_complete(progress, "https://example.test/audit", path)

            moved = requeue_completed_urls(["https://example.test/finance"], path)
            current = load_progress(path)

            self.assertEqual(moved, 1)
            self.assertEqual(current["pending"], ["https://example.test/finance"])
            self.assertEqual(current["completed"], ["https://example.test/audit"])


class GenderChannelTests(unittest.TestCase):
    FEMALE = "https://www.rozee.pk/search/female-jobs-in-pakistan"

    def test_detects_gender_channel_pages(self):
        self.assertTrue(is_gender_channel(self.FEMALE))
        self.assertTrue(is_gender_channel("https://www.rozee.pk/search/male-jobs-in-pakistan"))
        self.assertFalse(is_gender_channel("https://www.rozee.pk/search/accounting-jobs-in-pakistan"))

    def test_gender_channel_is_never_claimed_or_requeued(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "progress.json")
            init_progress([
                {"name": "Female", "url": self.FEMALE},
                {"name": "Audit", "url": "https://example.test/audit"},
            ], path)
            claimed = claim_next_category(1, path)
            self.assertEqual(claimed["url"], "https://example.test/audit")

            mark_failed(self.FEMALE, "loading_timeout", path=path)
            requeue_failed(path)
            self.assertNotIn(self.FEMALE, load_progress(path)["pending"])


if __name__ == "__main__":
    unittest.main()
