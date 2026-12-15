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

    def test_rejects_duplicate_required_header_before_row_mapping(self) -> None:
        # Ported from PR #399: a duplicate required header at the start
        # must be rejected before DictReader can overwrite an earlier
        # value with the shadow column.
        path = self.write_csv(
            "source_id,source_id,start_seconds,end_seconds,"
            "duration_seconds,renderable\n"
            "authorized-demo,shadow-source,2,8,6,True\n"
        )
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

    def test_csv_path_must_be_nonempty_str_or_path(self) -> None:
        for bad in (None, 123, "", "   ", ["candidates.csv"]):
            with self.assertRaisesRegex(ValueError, "candidate CSV path"):
                load_selected_candidate(bad, 1)  # type: ignore[arg-type]

    def test_rejects_characters_after_a_closed_quoted_field(self) -> None:
        # Ported from PR #387: strict parsing must reject a malformed later
        # row even when the selected row appeared earlier.
        path = self.write_csv(
            HEADER
            + "authorized-demo,2,8,6,True\n"
            + 'malformed,2,8,6,"True"trailing\n'
        )
        with self.assertRaisesRegex(ValueError, "candidate CSV could not be read"):
            load_selected_candidate(path, 1)

    def test_rejects_nul_anywhere_in_candidate_csv(self) -> None:
        # Ported from PR #412: DictReader accepts NUL as field content, so
        # the loader rejects it in every position, selected row or not.
        cases = (
            HEADER.strip() + ",notes\nsrc-1,2,8,6,true,unsafe\x00note\n",
            HEADER.strip() + ",notes\x00\nsrc-1,2,8,6,true,ordinary note\n",
            HEADER.strip()
            + ",notes\nsrc-1,2,8,6,true,selected row\n"
            + "other,10,16,6,true,unsafe\x00trailing note\n",
            HEADER.strip()
            + ',notes\nsrc-1,2,8,6,true,"first line\nunsafe\x00second line"\n',
            HEADER + "sr\x00c-1,2,8,6,true\n",
        )
        for text in cases:
            with self.assertRaisesRegex(
                ValueError, "candidate CSV could not be read: Error: NUL character found"
            ):
                load_selected_candidate(self.write_csv(text), 1)


    def test_rejects_quote_inside_unquoted_field_anywhere(self) -> None:
        # Ported from PR #388: strict=True still accepts sr"c-1, so the
        # streaming lexical guard rejects it in selected and trailing rows.
        cases = (
            HEADER + 'sr"c-1,10,40,30,true\n',
            HEADER + GOOD + 'sr"c-2,0,5,5,true\n',
            HEADER.strip() + ',notes\nsrc-1,10,40,30,true,ab"cd\n',
        )
        for text in cases:
            with self.assertRaisesRegex(
                ValueError, "quote found inside an unquoted candidate field"
            ):
                load_selected_candidate(self.write_csv(text), 1)

    def test_valid_quoted_escaped_and_multiline_fields_still_pass(self) -> None:
        path = self.write_csv(
            HEADER.strip()
            + ',notes\n"src-1",10,40,30,true,"say ""hi""\nsecond line"\n'
        )
        self.assertEqual(load_selected_candidate(path, 1)["source_id"], "src-1")

    def test_rejects_unclosed_quote_in_later_row_after_selected_row(self) -> None:
        # Ported from PR #389: an unterminated quoted field in a later row
        # must invalidate the complete CSV even when row 1 was selected.
        header = HEADER.strip() + ",notes\r\n"
        path = self.write_csv(
            header
            + 'authorized-demo,2,8,6,True,"valid note"\r\n'
            + 'later-candidate,9,15,6,True,"unfinished note\r\n'
        )
        with self.assertRaisesRegex(ValueError, "candidate CSV could not be read"):
            load_selected_candidate(path, 1)

    def test_accepts_embedded_crlf_inside_a_quoted_optional_field(self) -> None:
        # Ported from PR #389: CRLF inside a valid quoted field is content,
        # not a row boundary.
        header = HEADER.strip() + ",notes\r\n"
        path = self.write_csv(
            header + 'authorized-demo,2,8,6,True,"first line\r\nsecond line"\r\n'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["duration_seconds"], 6.0)

    def test_accepts_cr_only_records_and_embedded_cr_in_quoted_field(self) -> None:
        # Ported from PR #390: CR-only record separators and a CR embedded
        # inside a valid quoted optional field must still parse.
        header = HEADER.strip() + ",notes\r"
        path = self.write_csv(
            header + 'authorized-demo,2,8,6,True,"first line\rsecond line"\r'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["start_seconds"], 2.0)
        self.assertEqual(candidate["end_seconds"], 8.0)
        self.assertEqual(candidate["duration_seconds"], 6.0)

    def test_accepts_escaped_quote_before_embedded_lf_and_crlf(self) -> None:
        # Ported from PR #392: a doubled quote inside a quoted optional
        # field, followed by embedded LF then CRLF, is valid content.
        header = HEADER.strip() + ",notes\r\n"
        path = self.write_csv(
            header
            + 'authorized-demo,2,8,6,True,"quoted ""moment""\n'
            + "continues here\r\n"
            + 'and ends safely"\r\n'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["start_seconds"], 2.0)
        self.assertEqual(candidate["end_seconds"], 8.0)
        self.assertEqual(candidate["duration_seconds"], 6.0)

    def test_rejects_malformed_quotes_in_header_cells(self) -> None:
        # Ported from PR #393: the lexical guard also covers the header
        # row, both a quote inside an unquoted header cell and trailing
        # text after a closing quote in a quoted header cell.
        for header in (
            'source_id",start_seconds,end_seconds,duration_seconds,renderable\n',
            '"source_id"trailing,start_seconds,end_seconds,duration_seconds,renderable\n',
        ):
            with self.assertRaisesRegex(
                ValueError, "candidate CSV could not be read"
            ):
                load_selected_candidate(
                    self.write_csv(header + "authorized-demo,2,8,6,True\n"), 1
                )


    def test_accepts_valid_quoted_required_header_cells(self) -> None:
        # Ported from PR #394: correctly quoted required header cells
        # decode to the same column names and remain accepted.
        path = self.write_csv(
            '"source_id","start_seconds","end_seconds","duration_seconds","renderable"\n'
            '"authorized-demo",2,8,6,True\n'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["start_seconds"], 2.0)
        self.assertEqual(candidate["end_seconds"], 8.0)
        self.assertEqual(candidate["duration_seconds"], 6.0)

    def test_rejects_duplicate_optional_headers_after_unquoting(self) -> None:
        # Ported from PR #395: a quoted and an unquoted optional header
        # decode to the same name, so duplicate detection must reject
        # them before DictReader can overwrite one metadata value.
        path = self.write_csv(
            HEADER.strip() + ',"notes",notes\n'
            "authorized-demo,2,8,6,True,first note,second note\n"
        )
        with self.assertRaisesRegex(ValueError, "blank or duplicate"):
            load_selected_candidate(path, 1)

    def test_accepts_escaped_quote_and_comma_in_optional_header_cell(self) -> None:
        # Ported from PR #396: a valid optional header cell containing a
        # doubled-quote escape and an embedded comma, plus a data value
        # with a comma and escaped quotes, remains accepted.
        path = self.write_csv(
            '"source_id","start_seconds","end_seconds","duration_seconds","renderable","notes""label,extra"\n'
            '"authorized-demo",2,8,6,True,"a value with, comma and ""escaped quotes"""\n'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["start_seconds"], 2.0)
        self.assertEqual(candidate["end_seconds"], 8.0)
        self.assertEqual(candidate["duration_seconds"], 6.0)

    def test_accepts_blank_line_inside_quoted_optional_field(self) -> None:
        # Ported from PR #404: a quoted optional notes field containing
        # CRLF line endings and an empty physical line between
        # paragraphs is one valid record, not a blank CSV row.
        path = self.write_csv(
            "source_id,start_seconds,end_seconds,duration_seconds,renderable,notes\r\n"
            'authorized-demo,2,8,6,True,"first paragraph\r\n'
            "\r\n"
            'second paragraph"\r\n'
        )
        candidate = load_selected_candidate(path, 1)
        self.assertEqual(candidate["source_id"], "authorized-demo")
        self.assertEqual(candidate["start_seconds"], 2.0)
        self.assertEqual(candidate["end_seconds"], 8.0)
        self.assertEqual(candidate["duration_seconds"], 6.0)


    def test_nul_in_csv_path_rejected(self) -> None:
        for bad in ("bad\x00name.csv", Path("bad\x00name.csv")):
            with self.assertRaisesRegex(ValueError, "must not contain NUL"):
                load_selected_candidate(bad, 1)  # type: ignore[arg-type]

    def test_expanduser_runtime_error_contained(self) -> None:
        from unittest import mock

        with mock.patch.object(
            Path, "expanduser", side_effect=RuntimeError("home unknown")
        ):
            with self.assertRaisesRegex(ValueError, "could not be read"):
                load_selected_candidate("~/candidates.csv", 1)

    def test_path_open_type_and_runtime_errors_are_controlled(self) -> None:
        # Ported from PR #419: path conversion/open boundary errors must
        # surface as a controlled ValueError, not leak TypeError/RuntimeError.
        from unittest import mock

        path = self.write_csv(
            "source_id,start_seconds,end_seconds,duration_seconds,renderable\n"
            "authorized-demo,2,8,6,True\n"
        )
        for error in (
            RuntimeError("candidate path conversion failed"),
            TypeError("candidate path conversion returned an invalid value"),
        ):
            with self.subTest(error_type=type(error).__name__):
                with mock.patch.object(Path, "open", side_effect=error):
                    with self.assertRaisesRegex(
                        ValueError,
                        f"candidate CSV could not be read: {type(error).__name__}:",
                    ):
                        load_selected_candidate(path, 1)

    def test_error_with_broken_string_conversion_is_controlled(self) -> None:
        # Ported from PR #430: formatting the original error must not raise
        # a secondary failure when its __str__ is broken.
        from unittest import mock

        class BrokenMessageRuntimeError(RuntimeError):
            def __str__(self):
                raise RuntimeError("secondary exception formatting failure")

        path = self.write_csv(
            "source_id,start_seconds,end_seconds,duration_seconds,renderable\n"
            "authorized-demo,2,8,6,True\n"
        )
        with mock.patch.object(Path, "open", side_effect=BrokenMessageRuntimeError()):
            with self.assertRaisesRegex(
                ValueError,
                "candidate CSV could not be read: BrokenMessageRuntimeError: <unavailable>",
            ):
                load_selected_candidate(path, 1)


if __name__ == "__main__":
    unittest.main()
