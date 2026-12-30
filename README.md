# Plex Audiobook Bridge (`v1.4.0`)

Zero-dependency Python 3 web service and Usenet automation pipeline that lets invited Plex Media Server users search Flarum-based audiobook communities, unlock Thanks-gated Usenet search tokens, synthesize or fetch password-tagged NZBs, download via SABnzbd, and automatically organize tracks + cover art into a Plex Audiobooks library.

## Key Features

- **Invite-Only Plex OAuth 2.0 Gate** — Authenticates users via official Plex PIN popup handshake (`plex.tv/api/v2/pins`) and verifies membership against your Plex server's `ProcessedMachineIdentifier` and `shared_servers` ACL (matching Overseerr / Seerr invite-only semantics).
- **Clickable Author Bibliographies & Full-Series Batch Downloads** — Click any author name or `Series #` badge (across search results, active downloads, or your existing Plex Vault) to browse all works by that author or view an entire series in reading order (`#1..#N`) with deterministic M4B/unabridged-aware best-edition ranking, alternate narrator switchers, and 1-click **Download Missing in Series** rate-safe batch queueing.
- **M4B Chapter & Duration Metadata Enrichment** — Extracts embedded duration, codec, bitrate, and chapter markers via `ffprobe` with a pure-Python ISO BMFF (`moov`/`mvhd` + Nero `chpl`) fallback parser, enriches imported job records and cached Plex Vault metadata (`GET /api/library/metadata`), and preserves chapter tables during lossless `ffmpeg -c copy` tag normalization.
- **2-Tier First-Edition Print Artwork Engine & Live Plex Poster Sync** — Resolves original first-edition hardcover dust jackets via English Wikipedia `{{Infobox book}}` (`pilicense=any`) and Open Library print `editions.json` (sorted by earliest publication year and hardcover format), includes a persistent `COVERS: 1ST EDITION` / `COVERS: AUDIOBOOK` HUD toggle, per-book modal switcher, and viewport-aware mouse-over enlarged cover loupe, writes `cover.jpg` (preserving `audiobook_cover.jpg`), and pushes active posters directly to Plex via `POST /library/metadata/<ratingKey>/posters`.
- **Self-Healing Flarum Session & Auto-Unlock** — Maintains CSRF + session cookies, re-authenticates automatically on session expiry, unlocks post #1 `[LIKE]` Thanks gates (`PATCH /api/posts/<id>`), and extracts hidden Usenet search tokens and optional archive passwords.
- **5-Tier NZB Resolution, Scoring & Timeout Resilience**:
  1. **NZBIndex JSON API** (`/api/search` -> `/download/<id>.nzb`) with automatic prefix/operator token extraction, deterministic M4B/size tie-breakers, and retry/backoff
  2. **Binsearch** (`/search` -> `/nzb`) with transient error retry and deadline-bounded timeouts
  3. **Direct Parallel SSL NNTP `XOVER` Synthesizer** — DMCA-gap-hardened `O(log N)` date binary search across configured `NNTP_GROUPS` with 6 persistent SSL worker sockets, multi-day `[SPOT]` lookback (`-360k..+120k`), deadline guards, quote-agnostic multi-token matching, and automatic `PW <password>` subject password inference
  4. **Prowlarr / Newznab Indexer Fallback** — Searches configured Usenet indexers by raw token and curated Audiobook category (`3030`) with weighted M4B/unabridged/grabs/size scoring and deterministic tie-breakers
  5. **Automatic Alternate Edition Failover** — Ranks eligible alternate releases deterministically (preferring M4B, unabridged, high thanks) and transparently fails over within the configured timeout budget (`NZB_TIER_TIMEOUT_SECONDS` / `NZB_TOTAL_TIMEOUT_SECONDS`)
- **Seamless Plex Series Grouping, Album-Page Links & Ordered Series Playlists** — Unifies `album_artist` / `album` tags losslessly via `ffmpeg -c copy` (preventing translator/co-author tags from splitting series across multiple Plex artists), assigns Plex **Series Collections** (`collectionMode=2`, reading-order `titleSort`), adds clickable **`Styles`** series links directly on each audiobook's detail page, enables `enableTrackOffsets` bookmark persistence, and maintains ordered **Plex Audio Series Playlists** for continuous start-to-finish series playback.
- **High-Priority Password-Aware SABnzbd & Nested Archive Unpacker** — Submits interactive downloads at high SABnzbd priority, embeds `<head><meta type="password">` into NZB 1.1 XML, runs multi-password fallback `unrar` / `7zz` extraction when needed, normalizes `<Author>/<Series NN - Title (Year)>/` folder hierarchies with `cover.jpg`, and triggers targeted Plex library refreshes.

## Quick Start

```bash
cp .env.example .env
# Edit .env with your FORUM_BASE_URL, SABNZBD_URL, and PLEX_AUDIOBOOKS_DIR
python3 plex_audiobook_bridge.py --help
python3 plex_audiobook_bridge.py
```

### Run Unit Tests

```bash
python3 -m unittest test_plex_audiobook_bridge.py -v
```

### User Systemd Service

```bash
mkdir -p ~/.config/systemd/user
cp systemd/plex-audiobook-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now plex-audiobook-bridge.service
```

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
