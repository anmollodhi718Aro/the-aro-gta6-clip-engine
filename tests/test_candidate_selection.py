"""Tests for candidate_selection.load_selected_candidate (ported from PR #386)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.app.candidate_selection import load_selected_candidate

HEADER = "source_id,start_seconds,end_seconds,duration_seconds,renderable\n"
GOOD = "src-1,10,40,30,true\n"


class LoadSelectedCandidateTests(unittest.TestCase):
    def write_csv(self, text: str, encoding: str = "utf-8") -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".csv", encoding=encoding, newline="", delete=False
        )
        handle.write(text)
        handle.close()
        self.addCleanup(Path(handle.name).unlink, missing_ok=True)
        return Path(handle.name)

    def test_valid_row_returns_typed_candidate(self) -> None:
        path = self.write_csv(HEADER + GOOD + "src-2,0,5,5,true\n")
        self.assertEqual(
            load_selected_candidate(path, 2),
            {
                "row_number": 2,
                "source_id": "src-2",
                "start_seconds": 0.0,
                "end_seconds": 5.0,
                "duration_seconds": 5.0,
            },
        )

    def test_utf8_bom_header_accepted(self) -> None:
        path = self.write_csv(HEADER + GOOD, encoding="utf-8-sig")
        self.assertEqual(load_selected_candidate(path, 1)["source_id"], "src-1")

    def test_row_number_must_be_positive_int_not_bool(self) -> None:
        path = self.write_csv(HEADER + GOOD)
        for bad in (0, -1, True, 1.5, "1"):
            with self.assertRaises(ValueError):
                load_selected_candidate(path, bad)  # type: ignore[arg-type]

    def test_missing_row_rejected(self) -> None:
        path = self.write_csv(HEADER + GOOD)
        with self.assertRaisesRegex(ValueError, "does not exist"):
            load_selected_candidate(path, 2)

    def test_non_renderable_row_rejected(self) -> None:
        path = self.write_csv(HEADER + "src-1,10,40,30,false\n")
        with self.assertRaisesRegex(ValueError, "not marked renderable"):
            load_selected_candidate(path, 1)

    def test_missing_required_column_rejected(self) -> None:
        path = self.write_csv("source_id,start_seconds\nsrc-1,10\n")
        with self.assertRaisesRegex(ValueError, "missing required"):
            load_selected_candidate(path, 1)

    def test_duplicate_header_rejected(self) -> None:
        path = self.write_csv(HEADER.strip() + ",source_id\n" + GOOD.strip() + ",x\n")
        with self.assertRaisesRegex(ValueError, "blank or duplicate"):
            load_selected_candidate(path, 1)

    def test_extra_cells_rejected_even_after_selected_row(self) -> None:
        path = self.write_csv(HEADER + GOOD + "src-2,0,5,5,true,extra\n")
        with self.assertRaisesRegex(ValueError, "more values"):
            load_selected_candidate(path, 1)

    def test_short_row_rejected(self) -> None:
        path = self.write_csv(HEADER + "src-1,10,40\n")
        with self.assertRaisesRegex(ValueError, "missing required values"):
            load_selected_candidate(path, 1)

    def test_blank_source_id_rejected(self) -> None:
        path = self.write_csv(HEADER + " ,10,40,30,true\n")
        with self.assertRaisesRegex(ValueError, "no source_id"):
            load_selected_candidate(path, 1)

    def test_non_finite_and_out_of_limit_bounds_rejected(self) -> None:
        for row in (
            "src-1,nan,40,30,true\n",
            "src-1,40,10,30,true\n",
            "src-1,-5,40,45,true\n",
            "src-1,0,181,181,true\n",
        ):
            with self.assertRaises(ValueError):
                load_selected_candidate(self.write_csv(HEADER + row), 1)

    def test_duration_mismatch_rejected(self) -> None:
        path = self.write_csv(HEADER + "src-1,10,40,20,true\n")
        with self.assertRaisesRegex(ValueError, "duration does not match"):
            load_selected_candidate(path, 1)

    def test_missing_file_is_value_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "could not be read"):
            load_selected_candidate("/nonexistent/candidates.csv", 1)


if __name__ == "__main__":
    unittest.main()
