# Plex Audiobook Bridge

Zero-dependency Python 3 web service and Usenet automation pipeline that lets invited Plex Media Server users search Flarum-based audiobook communities, unlock Thanks-gated Usenet search tokens, synthesize or fetch password-tagged NZBs, download via SABnzbd, and automatically organize tracks + cover art into a Plex Audiobooks library.

## Key Features

- **Invite-Only Plex OAuth 2.0 Gate** — Authenticates users via official Plex PIN popup handshake (`plex.tv/api/v2/pins`) and verifies membership against your Plex server's `ProcessedMachineIdentifier` and `shared_servers` ACL (matching Overseerr / Seerr invite-only semantics).
- **Clickable Author Bibliographies & Full-Series Batch Downloads** — Click any author name or `Series #` badge (across search results, active downloads, or your existing Plex Vault) to browse all works by that author or view an entire series in reading order (`#1..#N`) with automatic best-edition selection, alternate narrator switchers, and 1-click **Download Missing in Series** rate-safe batch queueing.
- **2-Tier First-Edition Print Artwork Engine & Live Plex Poster Sync** — Resolves original first-edition hardcover dust jackets via English Wikipedia `{{Infobox book}}` (`pilicense=any`) and Open Library print `editions.json` (sorted by earliest publication year and hardcover format), includes a persistent `COVERS: 1ST EDITION` / `COVERS: AUDIOBOOK` HUD toggle, per-book modal switcher, and viewport-aware mouse-over enlarged cover loupe, writes `cover.jpg` (preserving `audiobook_cover.jpg`), and pushes active posters directly to Plex via `POST /library/metadata/<ratingKey>/posters`.
- **Self-Healing Flarum Session & Auto-Unlock** — Maintains CSRF + session cookies, re-authenticates automatically on session expiry, unlocks post #1 `[LIKE]` Thanks gates (`PATCH /api/posts/<id>`), and extracts hidden Usenet search tokens and optional archive passwords.
- **3-Tier NZB Resolution Engine**:
  1. **NZBIndex JSON API** (`/api/search` -> `/download/<id>.nzb`)
  2. **Binsearch** (`/search` -> `/nzb`)
  3. **Direct Parallel SSL NNTP `XOVER` Synthesizer** — Binary-searches 150M+ Usenet group headers by post timestamp in `O(log N)` probes and scans surrounding headers across 6 persistent SSL worker sockets to generate standards-compliant NZB 1.1 XML directly from your NNTP provider, even for multi-year-old releases outside public indexer retention.
- **Password-Aware SABnzbd & Nested Archive Unpacker** — Embeds `<head><meta type="password">` directly into NZB 1.1 XML, polls live SABnzbd queue/history progress, runs fallback `unrar` / `7zz` extraction when needed, normalizes `<Author>/<Series NN - Title (Year)>/` folder hierarchies with `cover.jpg`, and triggers targeted Plex library refreshes.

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
