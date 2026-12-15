"""Scope-aware source permission registry for export-time rights checks.

This records operator-supplied permission evidence metadata; it does not
authenticate the grantor or determine whether permission is legally sufficient.
"""
from __future__ import annotations

import ipaddress
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ALLOWED_USES = frozenset({"analyze", "edit", "publish"})


def _ends_in_ipv4_number(label: str) -> bool:
    """Match the WHATWG URL Standard's IPv4-number suffix forms."""
    lowered = label.lower()
    if not lowered.isascii():
        return False
    # The URL Standard first recognizes all-decimal labels (including
    # malformed octal-looking values such as "09", which fail later when
    # the complete host is parsed as IPv4).
    if lowered.isdecimal():
        return True
    # Its IPv4-number parser also accepts 0x-prefixed hexadecimal forms,
    # including the empty suffix ("0x"), and leading-zero octal forms.
    if lowered.startswith("0x"):
        return all(character in "0123456789abcdef" for character in lowered[2:])
    if len(lowered) > 1 and lowered.startswith("0"):
        return all(character in "01234567" for character in lowered[1:])
    return False


def _valid_hostname(hostname: str) -> bool:
    """Accept DNS/IDNA names and IP literals without ambiguous forms."""
    # Scoped IPv6 literals are deliberately unsupported at this registry
    # boundary. A zone identifier names a host-local interface, not a
    # portable source host, and URL consumers handle encoded/raw zone
    # identifiers inconsistently, so reject percent signs before parsing.
    if "%" in hostname:
        return False
    if ":" in hostname:
        try:
            ipaddress.IPv6Address(hostname)
            return True
        except ValueError:
            return False
    try:
        ascii_hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    # A single terminal dot is the conventional fully-qualified DNS form.
    if ascii_hostname.endswith("."):
        ascii_hostname = ascii_hostname[:-1]
    if not ascii_hostname or len(ascii_hostname) > 253:
        return False
    # URL consumers can interpret shorthand, octal, hexadecimal, or invalid
    # dotted-decimal numeric hosts differently. Accept only canonical IPv4
    # literals when the final label has a URL-parser numeric form.
    if _ends_in_ipv4_number(ascii_hostname.rsplit(".", 1)[-1]):
        try:
            ipaddress.IPv4Address(ascii_hostname)
            return True
        except ValueError:
            return False
    labels = ascii_hostname.split(".")
    return all(
        label
        and len(label) <= 63
        and label[0].isalnum()
        and label[-1].isalnum()
        and all(character.isalnum() or character == "-" for character in label)
        for label in labels
    )


def _validate_source_url(source_url: str) -> str:
    """Return the stripped URL only if it is an unambiguous http(s) URL.

    The recorded source_url is evidence metadata other tools may open or
    display, so it must not smuggle credentials, whitespace/control
    characters, backslash host confusion, or a malformed/ambiguous host
    past a plain scheme-prefix check (draft PRs #373/#375/#376).
    """
    url = source_url.strip()
    if not url or any(
        character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
        for character in url
    ) or "\\" in url:
        raise ValueError("source_url must be an http(s) URL")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        # Accessing .port raises for a non-numeric or out-of-range port.
        parsed.port
        if parsed.netloc.endswith(":"):
            raise ValueError("source_url must be an http(s) URL")
    except ValueError:
        raise ValueError("source_url must be an http(s) URL") from None
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not hostname
        or not _valid_hostname(hostname)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("source_url must be an http(s) URL")
    return url


def _time(value: str | datetime) -> datetime:
    # Reject coerced/falsey values (0, False, "", lists) with ValueError
    # instead of AttributeError or silently treating them as "now"/absent
    # (draft PRs #367/#371).
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ValueError("timestamp must be ISO text or a datetime")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamps must include a timezone")
    return parsed


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _scope_strings(value: Any, field: str) -> list[str]:
    # A bare string is iterable character-by-character: platforms="youtube"
    # used to register single-letter platforms. Only real collections of
    # non-empty strings are accepted (draft PRs #356/#361).
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"{field} must be a collection of strings")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{field} must contain non-empty strings")
    return [item.strip().lower() for item in value]


class SourceRightsRegistry:
    """Persist source grants and fail closed when scope/platform is missing."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path).expanduser()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.database_path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def _initialize(self) -> None:
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS source_rights (
                    source_id TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    grantor TEXT NOT NULL,
                    evidence_ref TEXT NOT NULL,
                    allowed_uses_json TEXT NOT NULL,
                    platforms_json TEXT NOT NULL,
                    attribution TEXT NOT NULL,
                    disclosure TEXT NOT NULL,
                    valid_from TEXT NOT NULL,
                    expires_at TEXT,
                    revoked_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS source_rights_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details_json TEXT NOT NULL
                )
            """)

    def register(self, record: dict[str, Any], *, actor: str = "operator") -> None:
        if not isinstance(record, dict):
            raise ValueError("rights record must be an object")
        required = ("source_id", "source_url", "grantor", "evidence_ref",
                    "allowed_uses", "platforms", "valid_from")
        missing = [key for key in required
                   if record.get(key) is None or record.get(key) == ""]
        if missing:
            raise ValueError("missing required rights fields: " + ", ".join(missing))
        actor = _required_text(actor, "actor")
        uses = frozenset(_scope_strings(record["allowed_uses"], "allowed_uses"))
        if not uses or not uses.issubset(ALLOWED_USES):
            raise ValueError("allowed_uses must contain only analyze, edit, publish")
        platforms = sorted(set(_scope_strings(record["platforms"], "platforms")))
        if not platforms:
            raise ValueError("at least one permitted platform is required")
        for field in ("attribution", "disclosure"):
            if field in record and not isinstance(record[field], str):
                raise ValueError(f"{field} must be a string")
        source_url = _validate_source_url(
            _required_text(record["source_url"], "source_url"))
        values = (
            _required_text(record["source_id"], "source_id"), source_url,
            _required_text(record["grantor"], "grantor"),
            _required_text(record["evidence_ref"], "evidence_ref"),
            json.dumps(sorted(uses)),
            json.dumps(platforms), record.get("attribution", "").strip(),
            record.get("disclosure", "").strip(),
            _time(record["valid_from"]).isoformat(),
            # An explicit falsey expires_at ("", False, 0) is invalid, not
            # "no expiry"; only an absent/None value means open-ended.
            _time(record["expires_at"]).isoformat()
            if record.get("expires_at") is not None else None,
            None,
        )
        if values[9] and _time(values[9]) <= _time(values[8]):
            raise ValueError("expires_at must be later than valid_from")
        with self._connect() as db:
            try:
                db.execute(
                    "INSERT INTO source_rights VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
            except sqlite3.IntegrityError as exc:
                # Translate only a primary/unique-key collision. Other
                # integrity failures (trigger, NOT NULL, FK) are a different
                # database problem and keep their original exception
                # (draft PRs #356/#358).
                duplicate_codes = {
                    sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
                    sqlite3.SQLITE_CONSTRAINT_UNIQUE,
                }
                if getattr(exc, "sqlite_errorcode", None) not in duplicate_codes:
                    raise
                # Append-only: a duplicate source_id must never overwrite a
                # grant or clear revoked_at. A renewed grant gets a new
                # versioned source_id (draft PR #299, batch 56).
                raise PermissionError(
                    f"rights record already exists for source_id {values[0]!r}; "
                    "registration is append-only, use a new versioned "
                    "source_id for a new grant"
                ) from exc
            db.execute("""
                INSERT INTO source_rights_audit(source_id, action, actor, occurred_at, details_json)
                VALUES (?, 'registered', ?, ?, ?)
            """, (values[0], actor, datetime.now(timezone.utc).isoformat(),
                  json.dumps({
                      "grantor": values[2],
                      "evidence_ref": values[3],
                      "uses": sorted(uses),
                      "platforms": platforms,
                  })))

    def authorize(self, source_id: str, use: str, platform: str,
                  *, at: datetime | None = None) -> dict[str, Any]:
        """Return the grant metadata or raise PermissionError; unknown is blocked."""
        if not isinstance(use, str) or use not in ALLOWED_USES:
            raise ValueError(f"unsupported use: {use}")
        source_id = _required_text(source_id, "source_id")
        platform = _required_text(platform, "platform")
        with self._connect() as db:
            row = db.execute("SELECT * FROM source_rights WHERE source_id=?",
                             (source_id,)).fetchone()
        now = _time(datetime.now(timezone.utc) if at is None else at)
        if row is None:
            raise PermissionError(f"no recorded rights for source {source_id}")
        if row["revoked_at"] and now >= _time(row["revoked_at"]):
            raise PermissionError(f"rights revoked for source {source_id}")
        if now < _time(row["valid_from"]):
            raise PermissionError(f"rights not yet valid for source {source_id}")
        if row["expires_at"] and now >= _time(row["expires_at"]):
            raise PermissionError(f"rights expired for source {source_id}")
        if use not in json.loads(row["allowed_uses_json"]):
            raise PermissionError(f"{use} is outside the recorded permission scope")
        if platform.lower() not in json.loads(row["platforms_json"]):
            raise PermissionError(f"{platform} is outside the permitted platforms")
        return {
            "source_id": row["source_id"], "source_url": row["source_url"],
            "grantor": row["grantor"], "evidence_ref": row["evidence_ref"],
            "attribution": row["attribution"], "disclosure": row["disclosure"],
        }

    def revoke(self, source_id: str, *, actor: str,
               at: datetime | None = None) -> bool:
        source_id = _required_text(source_id, "source_id")
        actor = _required_text(actor, "actor")
        when = _time(datetime.now(timezone.utc) if at is None else at).isoformat()
        with self._connect() as db:
            cur = db.execute("UPDATE source_rights SET revoked_at=? "
                             "WHERE source_id=? AND revoked_at IS NULL",
                             (when, source_id))
            if cur.rowcount:
                db.execute("""
                    INSERT INTO source_rights_audit(source_id, action, actor, occurred_at, details_json)
                    VALUES (?, 'revoked', ?, ?, '{}')
                """, (source_id, actor, when))
            return cur.rowcount == 1

    def audit_events(self, source_id: str) -> list[dict[str, str]]:
        source_id = _required_text(source_id, "source_id")
        with self._connect() as db:
            rows = db.execute("""
                SELECT action, actor, occurred_at, details_json
                FROM source_rights_audit WHERE source_id=? ORDER BY id
            """, (source_id,)).fetchall()
        return [dict(row) for row in rows]
