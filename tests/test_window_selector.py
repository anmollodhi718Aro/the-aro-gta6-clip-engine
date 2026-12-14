import unittest
from datetime import datetime, timezone

from backend.app.media_sync import MediaBounds
from backend.app.models import CandidateMoment
from backend.app.window_selector import SelectionPolicy, select_review_windows


class WindowSelectorTests(unittest.TestCase):
    def make_pair(self, start, end, score, source="stream"):
        origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        candidate = CandidateMoment(
            source_id=source,
            peak_window_start=origin,
            clip_start=origin,
            clip_end=origin,
            peak_message_count=score,
            baseline_average=1.0,
            score=score,
            explanation="synthetic",
        )
        bounds = MediaBounds(start, end, start, end, False)
        return candidate, bounds

    def test_ranks_candidates_and_returns_chronological_order(self):
        a = self.make_pair(100, 120, 90)
        b = self.make_pair(10, 30, 80)
        result = select_review_windows([a[0], b[0]], [a[1], b[1]])
        self.assertEqual([item["start_seconds"] for item in result], [10, 100])
        self.assertTrue(all(item["human_review_required"] for item in result))
        self.assertTrue(all(item["render_approved"] is False for item in result))
        self.assertTrue(all(item["status"] == "needs_review" for item in result))

    def test_suppresses_overlapping_windows(self):
        a = self.make_pair(10, 30, 90)
        b = self.make_pair(20, 40, 80)
        result = select_review_windows([a[0], b[0]], [a[1], b[1]])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["candidate_score"], 90)

    def test_applies_count_and_total_duration_limits(self):
        pairs = [self.make_pair(i * 100, i * 100 + 20, 90 - i) for i in range(4)]
        result = select_review_windows(
            [p[0] for p in pairs],
            [p[1] for p in pairs],
            SelectionPolicy(max_clips=2, max_total_duration_seconds=40),
        )
        self.assertEqual(len(result), 2)

    def test_rejects_different_candidate_and_window_counts(self):
        a = self.make_pair(0, 20, 90)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            select_review_windows([a[0]], [])

    def test_rejects_invalid_policy(self):
        with self.assertRaisesRegex(ValueError, "max_clips"):
            SelectionPolicy(max_clips=0)
        with self.assertRaisesRegex(ValueError, "max_clips"):
            SelectionPolicy(max_clips=True)

    def test_rejects_non_finite_policy_values(self):
        for kwargs in (
            {"min_gap_seconds": float("nan")},
            {"min_gap_seconds": float("inf")},
            {"min_gap_seconds": "5"},
            {"max_total_duration_seconds": float("nan")},
            {"max_total_duration_seconds": float("inf")},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    SelectionPolicy(**kwargs)

    def test_rejects_non_finite_window_bounds(self):
        pair = self.make_pair(float("nan"), 20, 90)
        with self.assertRaisesRegex(ValueError, "finite"):
            select_review_windows([pair[0]], [pair[1]])

    def test_rejects_out_of_range_candidate_score(self):
        pair = self.make_pair(0, 20, 120)
        with self.assertRaisesRegex(ValueError, "outside valid bounds"):
            select_review_windows([pair[0]], [pair[1]])

    def test_long_windows_are_not_selected(self):
        a = self.make_pair(0, 181, 99)
        result = select_review_windows([a[0]], [a[1]])
        self.assertEqual(result, [])

    def test_clamped_bounds_are_preserved_for_review(self):
        candidate, _ = self.make_pair(0, 20, 90)
        bounds = MediaBounds(0, 20, -5, 20, True)
        result = select_review_windows([candidate], [bounds])
        self.assertTrue(result[0]["clipped_to_media_bounds"])
        self.assertEqual(result[0]["requested_start_seconds"], -5)


if __name__ == "__main__":
    unittest.main()
