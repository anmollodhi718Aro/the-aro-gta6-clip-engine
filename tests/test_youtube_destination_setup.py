"""Tests for the local OAuth destination-profile bootstrap."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.app.youtube_upload import (
    _persist_oauth_token, _secure_windows_token_path,
    load_destination_profile, resolve_destination_identity,
)
from scripts.setup_youtube_destination import _atomic_private_json, _ensure_private_directory, setup_destination


class YouTubeDestinationSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        if os.name == "nt":
            _secure_windows_token_path(self.root, is_directory=True)
        self.client = self.root / "client-secret.json"
        self.client.write_text('{"installed": {"client_id": "test-client"}}', encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def _mocks(self, channel_ids=("UC1234567890abcdef",)):
        credentials = SimpleNamespace(
            scopes=["openid", "https://www.googleapis.com/auth/youtube.readonly",
                    "https://www.googleapis.com/auth/youtube.upload"],
            has_scopes=lambda scopes: True,
            to_json=lambda: '{"token": "local-test-only"}',
        )
        youtube = Mock()
        youtube.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": channel_id} for channel_id in channel_ids]
        }
        google_api = Mock(return_value=youtube)
        return credentials, youtube, google_api

    @unittest.skipUnless(os.name == "posix", "POSIX directory mode bits are unavailable")
    def test_existing_secret_directories_are_restricted_to_current_user(self):
        secrets_dir = self.root / ".secrets"
        token_dir = secrets_dir / "tokens"
        token_dir.mkdir(parents=True)
        os.chmod(secrets_dir, 0o755)
        os.chmod(token_dir, 0o755)
        _ensure_private_directory(secrets_dir, ".secrets")
        _ensure_private_directory(token_dir, "OAuth token directory")
        self.assertEqual(stat.S_IMODE(secrets_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(token_dir.stat().st_mode), 0o700)

    def test_creates_profile_from_verified_google_identity_and_channel(self):
        credentials, youtube, google_api = self._mocks()
        with (
            patch("backend.app.youtube_upload._authorize_google", return_value=credentials),
            patch("backend.app.youtube_upload._oauth_client_id", return_value="test-client"),
            patch("backend.app.youtube_owner_approval._verify_google_id_token", return_value={
                "sub": "verified-google-subject",
                "iss": "https://accounts.google.com",
                "azp": "test-client",
            }),
            patch.dict("sys.modules", {
                "googleapiclient": SimpleNamespace(discovery=SimpleNamespace(build=google_api)),
                "googleapiclient.discovery": SimpleNamespace(build=google_api),
            }),
        ):
            result = setup_destination(
                repository_root=self.root, client_secrets=self.client,
                profile_name="aroanmol7",
            )
        config = json.loads(Path(result["config_path"]).read_text(encoding="utf-8"))
        self.assertEqual(config["profiles"]["aroanmol7"], {
            "google_subject": "verified-google-subject",
            "channel_id": "UC1234567890abcdef",
        })
        self.assertEqual(result["channel_id"], "UC1234567890abcdef")
        youtube.channels.return_value.list.assert_called_once_with(part="id", mine=True)

    def test_created_profile_is_consumed_by_private_uploader_destination_resolver(self):
        credentials, _, google_api = self._mocks()
        with (
            patch("backend.app.youtube_upload._authorize_google", return_value=credentials),
            patch("backend.app.youtube_upload._oauth_client_id", return_value="test-client"),
            patch("backend.app.youtube_owner_approval._verify_google_id_token", return_value={
                "sub": "verified-google-subject",
                "iss": "https://accounts.google.com",
                "azp": "test-client",
            }),
            patch.dict("sys.modules", {
                "googleapiclient": SimpleNamespace(discovery=SimpleNamespace(build=google_api)),
                "googleapiclient.discovery": SimpleNamespace(build=google_api),
            }),
        ):
            result = setup_destination(
                repository_root=self.root, client_secrets=self.client,
                profile_name="aroanmol7",
            )

        config_path = Path(result["config_path"])
        loaded = load_destination_profile(
            config_path, "aroanmol7",
        )
        subject, channel_id, token_path = resolve_destination_identity(
            config_path=config_path, profile_name="aroanmol7",
            token_override=None,
        )

        self.assertEqual(subject, "verified-google-subject")
        self.assertEqual(channel_id, "UC1234567890abcdef")
        self.assertEqual(token_path, loaded["token_path"])
        self.assertEqual(token_path, self.root / ".secrets" / "tokens" / "aroanmol7.json")

    def test_requires_explicit_channel_when_account_has_multiple_channels(self):
        credentials, _, google_api = self._mocks(("UC1234567890abcdef", "UCabcdef1234567890"))
        with (
            patch("backend.app.youtube_upload._authorize_google", return_value=credentials),
            patch("backend.app.youtube_upload._oauth_client_id", return_value="test-client"),
            patch("backend.app.youtube_owner_approval._verify_google_id_token", return_value={
                "sub": "verified-google-subject", "iss": "accounts.google.com",
            }),
            patch.dict("sys.modules", {
                "googleapiclient": SimpleNamespace(discovery=SimpleNamespace(build=google_api)),
                "googleapiclient.discovery": SimpleNamespace(build=google_api),
            }),
        ):
            with self.assertRaisesRegex(PermissionError, "multiple channels"):
                setup_destination(
                    repository_root=self.root, client_secrets=self.client,
                    profile_name="aroanmol7",
                )

    def test_explicit_channel_selection_is_bound_to_authenticated_channel_list(self):
        credentials, youtube, google_api = self._mocks(("UC1234567890abcdef", "UCabcdef1234567890"))
        with (
            patch("backend.app.youtube_upload._authorize_google", return_value=credentials),
            patch("backend.app.youtube_upload._oauth_client_id", return_value="test-client"),
            patch("backend.app.youtube_owner_approval._verify_google_id_token", return_value={
                "sub": "verified-google-subject", "iss": "accounts.google.com",
            }),
            patch.dict("sys.modules", {
                "googleapiclient": SimpleNamespace(discovery=SimpleNamespace(build=google_api)),
                "googleapiclient.discovery": SimpleNamespace(build=google_api),
            }),
        ):
            result = setup_destination(
                repository_root=self.root, client_secrets=self.client,
                profile_name="aroanmol7", selected_channel_id="UCabcdef1234567890",
            )
        self.assertEqual(result["channel_id"], "UCabcdef1234567890")
        self.assertEqual(youtube.channels.return_value.list.call_count, 1)

    def test_rejects_unverified_google_issuer_before_channel_discovery(self):
        credentials, youtube, google_api = self._mocks()
        with (
            patch("backend.app.youtube_upload._authorize_google", return_value=credentials),
            patch("backend.app.youtube_upload._oauth_client_id", return_value="test-client"),
            patch("backend.app.youtube_owner_approval._verify_google_id_token", return_value={
                "sub": "verified-google-subject", "iss": "attacker.example",
            }),
            patch.dict("sys.modules", {
                "googleapiclient": SimpleNamespace(discovery=SimpleNamespace(build=google_api)),
                "googleapiclient.discovery": SimpleNamespace(build=google_api),
            }),
        ):
            with self.assertRaisesRegex(PermissionError, "valid subject, issuer"):
                setup_destination(
                    repository_root=self.root, client_secrets=self.client,
                    profile_name="aroanmol7",
                )
        youtube.channels.return_value.list.assert_not_called()
        self.assertFalse((self.root / ".secrets" / "destination_profiles.json").exists())

    def test_private_json_writer_refuses_to_overwrite_existing_profile_map(self):
        path = self.root / ".secrets" / "destination_profiles.json"
        path.parent.mkdir()
        path.write_text('{"profiles": {}}', encoding="utf-8")
        with self.assertRaises(FileExistsError):
            _atomic_private_json(path, {"profiles": {"other": {}}})
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"profiles": {}})

    def test_non_regular_existing_token_path_is_rejected_before_oauth(self):
        token_dir = self.root / ".secrets" / "tokens"
        token_dir.mkdir(parents=True)
        (token_dir / "aroanmol7.json").mkdir()
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(PermissionError, "regular file"):
                setup_destination(
                    repository_root=self.root, client_secrets=self.client,
                    profile_name="aroanmol7",
                )
        authorize.assert_not_called()

    def test_invalid_oauth_client_config_is_rejected_before_authorization(self):
        self.client.write_text('{"installed": {}}', encoding="utf-8")
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(PermissionError, "client ID is missing"):
                setup_destination(
                    repository_root=self.root, client_secrets=self.client,
                    profile_name="aroanmol7",
                )
        authorize.assert_not_called()

    def test_invalid_profile_name_is_rejected_before_oauth(self):
        with patch("backend.app.youtube_upload._authorize_google") as authorize:
            with self.assertRaisesRegex(ValueError, "profile name"):
                setup_destination(
                    repository_root=self.root, client_secrets=self.client,
                    profile_name="../outside",
                )
        authorize.assert_not_called()

    def test_windows_token_acl_helper_sets_and_verifies_restricted_acl(self):
        completed = SimpleNamespace(returncode=0, stdout="ARO_TOKEN_ACL_VERIFIED\n", stderr="")
        with patch("backend.app.youtube_upload.subprocess.run", return_value=completed) as run:
            _secure_windows_token_path(self.root, is_directory=True, platform_name="nt")
        args, kwargs = run.call_args
        self.assertEqual(args[0][:3], ["powershell.exe", "-NoProfile", "-NonInteractive"])
        self.assertEqual(kwargs["env"]["ARO_TOKEN_ACL_DIRECTORY"], "1")
        self.assertEqual(kwargs["env"]["ARO_TOKEN_ACL_PATH"], str(self.root.resolve()))
        # Path travels via env only; it is never interpolated into the script.
        self.assertNotIn(str(self.root), args[0][-1])

    def test_windows_token_acl_helper_fails_closed(self):
        token_file = self.root / "token.json"
        token_file.write_text("{}", encoding="utf-8")
        for completed in (
            SimpleNamespace(returncode=1, stdout="", stderr="denied"),
            SimpleNamespace(returncode=0, stdout="unexpected", stderr=""),
        ):
            with patch("backend.app.youtube_upload.subprocess.run", return_value=completed):
                with self.assertRaises(PermissionError):
                    _secure_windows_token_path(token_file, is_directory=False, platform_name="nt")
        with patch(
            "backend.app.youtube_upload.subprocess.run", side_effect=OSError("no powershell")
        ):
            with self.assertRaisesRegex(PermissionError, "could not be verified"):
                _secure_windows_token_path(self.root, is_directory=True, platform_name="nt")

    def test_windows_token_acl_helper_reports_sanitized_powershell_failure(self):
        token_file = self.root / "token.json"
        token_file.write_text("{}", encoding="utf-8")
        stderr = (
            "Access denied; Authorization: Bearer super-secret-value "
            "client_secret=private-value access_token=access-value; " + ("diagnostic " * 100)
        )
        completed = SimpleNamespace(returncode=5, stdout="", stderr=stderr)
        with patch("backend.app.youtube_upload.subprocess.run", return_value=completed):
            with self.assertRaises(PermissionError) as caught:
                _secure_windows_token_path(
                    token_file, is_directory=False, platform_name="nt"
                )
        message = str(caught.exception)
        self.assertIn("exit code 5", message)
        self.assertIn("stderr excerpt:", message)
        self.assertIn("[REDACTED]", message)
        self.assertNotIn("super-secret-value", message)
        self.assertNotIn("private-value", message)
        self.assertNotIn("access-value", message)
        excerpt = message.split("stderr excerpt: ", 1)[1].rstrip(")")
        self.assertLessEqual(len(excerpt), 500)

    def test_windows_token_acl_helper_distinguishes_readback_failure(self):
        token_file = self.root / "token.json"
        token_file.write_text("{}", encoding="utf-8")
        completed = SimpleNamespace(
            returncode=0, stdout="unexpected-output-with-sensitive-detail", stderr=""
        )
        with patch("backend.app.youtube_upload.subprocess.run", return_value=completed):
            with self.assertRaises(PermissionError) as caught:
                _secure_windows_token_path(
                    token_file, is_directory=False, platform_name="nt"
                )
        message = str(caught.exception)
        self.assertIn("read-back verification failed", message)
        self.assertIn("stdout marker state: marker_missing", message)
        self.assertNotIn("unexpected-output", message)
        self.assertNotIn("sensitive-detail", message)

    def test_windows_token_acl_helper_is_noop_off_windows(self):
        with patch("backend.app.youtube_upload.subprocess.run") as run:
            _secure_windows_token_path(self.root, is_directory=True, platform_name="posix")
        run.assert_not_called()

    def test_persist_oauth_token_secures_directory_then_file(self):
        token = self.root / "tokens" / "profile.json"
        with patch("backend.app.youtube_upload._secure_windows_token_path") as secure:
            _persist_oauth_token(token, '{"token": "local-test-only"}')
        self.assertEqual(
            [(call.args[0].name, call.kwargs["is_directory"]) for call in secure.call_args_list],
            [("tokens", True), ("profile.json", False)],
        )
        self.assertEqual(json.loads(token.read_text(encoding="utf-8")), {"token": "local-test-only"})


if __name__ == "__main__":
    unittest.main()
