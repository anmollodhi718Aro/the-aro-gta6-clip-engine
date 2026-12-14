"""Strict model validation regressions (ported from draft PR #412)."""

import unittest
from datetime import datetime, timedelta, timezone

from backend.app.models import ChatEvent, PermissionRecord, parse_datetime

START = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


def make_permission(**overrides):
    values = {
        "source_id": "src-1",
        "granted_by": "creator",
        "scopes": frozenset({"analyze_chat"}),
        "granted_at": START,
    }
    values.update(overrides)
    return PermissionRecord(**values)


class ParseDatetimeTests(unittest.TestCase):
    def test_accepts_aware_datetime_and_iso_z_string(self):
        self.assertEqual(parse_datetime(START), START)
        self.assertEqual(parse_datetime("2026-11-18T12:00:00Z"), START)

    def test_rejects_non_string_non_datetime(self):
        for bad in (None, 123, 12.5, [], {}, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_datetime(bad)

    def test_rejects_malformed_iso_string(self):
        with self.assertRaisesRegex(ValueError, "valid ISO 8601"):
            parse_datetime("not-a-date")

    def test_rejects_naive_timestamp(self):
        with self.assertRaisesRegex(ValueError, "timezone"):
            parse_datetime("2026-11-18T12:00:00")


class PermissionRecordTests(unittest.TestCase):
    def test_rejects_non_string_or_blank_identifiers(self):
        for field in ("source_id", "granted_by"):
            for bad in (None, 7, "", "   "):
                with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                    make_permission(**{field: bad})

    def test_scopes_must_be_frozenset_of_non_empty_strings(self):
        for bad in (["analyze_chat"], {"analyze_chat"}, "analyze_chat",
                    frozenset({""}), frozenset({"  "}), frozenset({1}), None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                make_permission(scopes=bad)

    def test_allows_fails_closed_for_malformed_scope_query(self):
        permission = make_permission()
        for bad in (None, 1, ["analyze_chat"], "", "   "):
            with self.subTest(bad=bad):
                self.assertFalse(permission.allows(bad, START))

    def test_allows_half_open_interval(self):
        permission = make_permission(
            expires_at=START + timedelta(hours=2),
            revoked_at=START + timedelta(hours=1),
        )
        self.assertFalse(permission.allows("analyze_chat", START - timedelta(microseconds=1)))
        self.assertTrue(permission.allows("analyze_chat", START))
        self.assertTrue(permission.allows(
            "analyze_chat", START + timedelta(hours=1) - timedelta(microseconds=1)))
        self.assertFalse(permission.allows("analyze_chat", START + timedelta(hours=1)))

    def test_from_dict_round_trip(self):
        permission = PermissionRecord.from_dict({
            "source_id": "src-1", "granted_by": "creator",
            "scopes": ["analyze_chat"], "granted_at": "2026-11-18T12:00:00Z",
        })
        self.assertTrue(permission.allows("analyze_chat", START))

    def test_from_dict_rejects_coercible_malformed_types(self):
        base = {"source_id": "src-1", "granted_by": "creator",
                "scopes": ["analyze_chat"], "granted_at": "2026-11-18T12:00:00Z"}
        for bad in (None, [], {**base, "source_id": 7}, {**base, "granted_by": None},
                    {**base, "scopes": "analyze_chat"}, {**base, "scopes": [1]},
                    {**base, "scopes": [""]}, {**base, "granted_at": None},
                    {**base, "expires_at": 0}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                PermissionRecord.from_dict(bad)


class ChatEventTests(unittest.TestCase):
    def test_rejects_non_string_or_blank_identifiers_and_text(self):
        for overrides in ({"event_id": 1}, {"event_id": " "}, {"source_id": None},
                          {"source_id": ""}, {"text": 5}, {"text": None}):
            values = {"event_id": "e1", "source_id": "src-1",
                      "timestamp": START, "text": "hi"}
            values.update(overrides)
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                ChatEvent(**values)

    def test_from_dict_round_trip_and_strict_types(self):
        event = ChatEvent.from_dict({
            "event_id": "e1", "source_id": "src-1",
            "timestamp": "2026-11-18T12:00:00Z", "text": "hi",
        })
        self.assertEqual(event.timestamp, START)
        base = {"event_id": "e1", "source_id": "src-1",
                "timestamp": "2026-11-18T12:00:00Z", "text": "hi"}
        for bad in (None, "x", {**base, "event_id": 9}, {**base, "text": 3},
                    {**base, "timestamp": None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ChatEvent.from_dict(bad)


if __name__ == "__main__":
    unittest.main()
