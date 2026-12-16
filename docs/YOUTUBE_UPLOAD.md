# YouTube OAuth Upload Adapter

This optional adapter stages one locally supplied, authorized video through
the official YouTube Data API v3. It uses a loopback desktop OAuth flow. It
does not download livestreams, extract other creators' video bytes, or
automatically publish content.

**Current live-upload boundary: PRIVATE only.** The CLI accepts only
`--privacy private`; unlisted and public requests are rejected before any
Google import, OAuth flow, or API call. Making a staged video unlisted or
public afterwards is a separate, deliberate owner action in YouTube Studio,
never an upload mode of this tool. A request is not treated as successful
unless YouTube's response contains a video ID and explicitly confirms
`status.privacyStatus == "private"`; anything else is UNVERIFIED and must be
inspected in YouTube Studio before any further step.

Approval and upload are two separate invocations. `--approve-clip`
authenticates the channel owner and records approval for one exact clip; it
never uploads. `--upload` re-verifies identity, approval, and live rights
grants immediately before `videos.insert`. The boolean flags
`--owner-approved` and `--confirm-rights` are operator acknowledgements
only; they are never identity authentication.

## 1. Set up Google OAuth locally

1. Create or select a Google Cloud project controlled by, or authorized for,
   the destination channel owner.
2. Enable **YouTube Data API v3** for that project.
3. Configure the OAuth consent screen and add test users if the app is in
   testing mode.
4. Create an OAuth client with application type **Desktop app**.
5. Save the downloaded client JSON locally, for example at
   `.secrets/client_secret.json`, and pass it with `--client-secrets`
   (the CLI default is `client_secret.json` in the working directory).
6. Never commit the client JSON, OAuth tokens, destination profile file, or
   approval records. Keep them in local, Git-ignored storage such as
   `.secrets/`.

Install the optional uploader dependencies:

```bash
pip install -e ".[youtube-upload]"
```

The OAuth flow requests exactly these scopes:

- `openid`
- `https://www.googleapis.com/auth/youtube.readonly`
- `https://www.googleapis.com/auth/youtube.upload`

The read-only scope resolves the authenticated channel through
`channels.list(mine=true)`; the configured channel ID must match that
result. Existing token files without the required scopes must be
re-authorized. On first use the flow opens a loopback browser sign-in at
127.0.0.1. Tokens persist atomically (same-directory temporary file plus
replacement) with owner-only permissions where supported, and symlinked
token paths or token directories are rejected.

## 2. Configure the destination identity

For multiple destinations, create `.secrets/youtube_destination_profiles.json`.
It contains identity mappings only, never OAuth tokens or client secrets:

```json
{
  "profiles": {
    "channel_one": {
      "google_subject": "VERIFIED_GOOGLE_OIDC_SUBJECT",
      "channel_id": "UC_EXACT_VERIFIED_CHANNEL_ID"
    },
    "channel_two": {
      "google_subject": "SECOND_VERIFIED_GOOGLE_OIDC_SUBJECT",
      "channel_id": "UC_SECOND_EXACT_CHANNEL_ID"
    }
  }
}
```

Replace placeholders only after each destination owner has authenticated
through that destination's own OAuth session and the exact channel ID has
been confirmed through `channels.list(mine=true)`. Never infer a channel ID
from a public handle.

Profile rules enforced by the loader:

- The profile file must live directly inside a `.secrets/` directory; a
  symlinked `.secrets` directory is rejected, and the file is read through
  the same checked descriptor it was validated on.
- Profile names are 1–64 letters, numbers, underscores, or hyphens, and must
  be unique without regard to case.
- Every profile maps to a distinct YouTube channel ID.
- Each profile has its own token path, `.secrets/tokens/<profile>.json`,
  which cannot be redirected outside `.secrets/` by a symlink.
- `--token` cannot override a selected profile's token path, and the
  approval record must live in a profile-named directory, so one channel's
  token or approval can never be reused for another destination.

For a single destination without profiles, set
`ARO_YOUTUBE_OWNER_GOOGLE_SUBJECT` and `ARO_YOUTUBE_CHANNEL_ID` in local
environment configuration instead, and omit the two `--destination-*`
arguments. Do not paste OAuth secrets, ID tokens, refresh tokens, or private
configuration into chat, issues, or Git.

## 3. Prepare and validate a rights report

Use a structured content pack and the same local rights database used by
THE ARO Studio:

```bash
python -m backend.app.content_preflight output/gta6_short.json \
  --rights-db aro_studio_data/source_rights.sqlite3 \
  --platform youtube \
  --output output/preflight_report.json
```

The report must be `ready_for_human_review`, target YouTube, contain no
blocking errors, and carry the exact `clip_id` and `source_id` used in the
approval and upload commands. The primary source and every source-bound
asset in the report need a current YouTube `publish` grant in the SQLite
registry; registration is append-only, so a later record cannot silently
overwrite a grant or clear a revocation. Registry metadata is not legal
verification: a human must still inspect the underlying permission evidence
and all included game, music, visual, guest, and other third-party rights.
Credit and a disclaimer do not replace permission.

## 4. Dry-run upload metadata (default)

```bash
python -m backend.app.youtube_upload /path/to/authorized-clip.mp4 \
  --rights-report output/preflight_report.json \
  --title "THE ARO clip" \
  --description "Original THE ARO commentary and analysis." \
  --tags "GTA6,GTAVI,THEARO" \
  --privacy private \
  --not-made-for-kids
```

Without `--upload`, the command validates the local file and metadata only
and uploads nothing. A dry-run is not owner approval. The CLI requires
exactly one audience declaration: `--made-for-kids` or
`--not-made-for-kids`. Do not guess the correct declaration.

The video must be an existing local regular file, not a symlink. Its size is
bounded by `--max-upload-bytes`, enforced by a stat preflight and again
incrementally while reading, so a growing source cannot bypass the ceiling.
An actual `--upload` requires an explicit device-selected
`--max-upload-bytes` value appropriate for the available memory budget;
there is no silent default for uploading. Dry-run and approval-only
commands use the conservative 256 MiB default when no limit is given.

## 5. Record authenticated PRIVATE approval for one exact clip

Authenticate as the correct destination owner and record approval in a
separate, non-uploading invocation:

```bash
python -m backend.app.youtube_upload /path/to/authorized-clip.mp4 \
  --rights-report output/preflight_report.json \
  --title "THE ARO clip" \
  --not-made-for-kids \
  --privacy private \
  --destination-config .secrets/youtube_destination_profiles.json \
  --destination-profile channel_one \
  --client-secrets .secrets/client_secret.json \
  --clip-id CLIP_ID --source-id SOURCE_ID \
  --rights-db aro_studio_data/source_rights.sqlite3 \
  --approval-record .secrets/approvals/channel_one/CLIP_ID.json \
  --approve-clip
```

The approval flow:

1. Authenticates through the loopback OAuth flow.
2. Verifies the signed Google ID token against the OAuth client ID and an
   accepted Google issuer, and requires its stable `sub` to match the
   configured destination owner.
3. Resolves the destination channel through the same OAuth session's
   `channels.list(mine=true)` result and requires an exact channel-ID match.
4. Checks the current YouTube `publish` grant for the clip source and each
   source-bound rights-report asset.
5. Asks the owner to type `APPROVE PRIVATE <clip_id>` exactly.

The durable approval record cannot overwrite an existing record at the same
path. It expires 24 hours after review by default and binds the Google
subject, destination channel, clip ID, source ID, PRIVATE visibility,
review time, expiry, and the SHA-256 of the exact local video bytes. It does
not upload anything.

## 6. Perform the separately requested PRIVATE upload

Only after reviewing the exact finished file, all source permissions,
attribution/disclosures, title, description, and audience declaration, run a
separate upload invocation with the same profile and approval record:

```bash
python -m backend.app.youtube_upload /path/to/authorized-clip.mp4 \
  --rights-report output/preflight_report.json \
  --title "THE ARO clip" \
  --not-made-for-kids \
  --privacy private \
  --destination-config .secrets/youtube_destination_profiles.json \
  --destination-profile channel_one \
  --client-secrets .secrets/client_secret.json \
  --clip-id CLIP_ID --source-id SOURCE_ID \
  --rights-db aro_studio_data/source_rights.sqlite3 \
  --approval-record .secrets/approvals/channel_one/CLIP_ID.json \
  --upload --owner-approved --confirm-rights
```

Before `videos.insert`, the uploader re-verifies the authenticated owner,
the approval record (read through a no-follow descriptor with identity
checks, so a swapped path cannot substitute another record), and the live
SQLite publish grants — twice, the second time immediately before the API
request. The exact bytes read once into memory are the bytes hashed against
the approval and handed to the upload stream, so mutating the source path
after the final checks cannot change what YouTube receives. Success requires
the API response to confirm PRIVATE visibility, as described at the top.

## Limits

- PRIVATE staging only. There is no unlisted/public upload mode, scheduling,
  or automatic posting; each upload is a deliberate CLI action, and any
  later visibility change is a separate owner action.
- The source file must already exist locally, be a regular file (not a
  symlink), be within the `--max-upload-bytes` ceiling, and be authorized
  for this use.
- The adapter never downloads or extracts YouTube or Kick livestream video.
- A YouTube API key is not a substitute for the OAuth upload scope.
- OAuth client secrets, tokens, profile files, and approval records must
  remain local and out of Git.
- The owner must supply the correct made-for-kids declaration.
- Unit tests use mocked OAuth/YouTube clients and never perform a network
  upload. Owner-side Google Cloud setup and an authorized PRIVATE
  end-to-end acceptance upload remain outstanding; no real upload has been
  performed or accepted through this adapter yet.
