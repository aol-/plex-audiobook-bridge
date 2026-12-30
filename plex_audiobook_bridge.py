#!/usr/bin/env python3
"""
Plex Audiobook Bridge (GPL-3.0-or-later)
========================================
Self-hosted web UI and automation daemon bridging Flarum audiobook communities,
Usenet NZB resolution, SABnzbd, and Plex Media Server audiobook libraries.

Pipeline:
  1. Invite-Only Plex OAuth 2.0 PIN gate verified against the local Plex Media Server
     owner & invited shared users (`plex.tv` v2 pins + server membership check).
  2. Authenticated `Flarum forum` Flarum session manager (auto-refreshes CSRF & cookies
     and re-authenticates via `/login` if session expires).
  3. Discovery & Search across 112k+ `Flarum forum` releases with live cross-checking
     against `PLEX_AUDIOBOOKS_DIR` to highlight titles already in Plex.
  4. Automated Unlock & NZB Engine:
     - Unlocks `Flarum forum` post #1 Thanks gate (`PATCH /api/posts/<id>` `isLiked: true`)
     - Parses hidden Usenet `Search:` string and optional archive `Password:`
     - 3-tier NZB resolution:
         Tier 1: NZBIndex JSON API (`/api/search` -> `/download/<id>.nzb`)
         Tier 2: Binsearch (`/search` -> `/nzb`)
         Tier 3: Direct parallel SSL NNTP Date-Binary-Search `XOVER` NZB 1.1 synthesizer
                 across `alt.binaries.mp3.abooks` & sibling audiobook groups
  5. Submits NZB + embedded `<meta type="password">` to SABnzbd (`cat=audio`), tracks
     live download/unpack progress, fallback-extracts nested RAR/7z archives if needed,
     organizes audio tracks + `cover.jpg` into `PLEX_AUDIOBOOKS_DIR/<Author>/<Book>/`,
     and triggers an immediate Plex Audiobook library scan.
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime as dt
import email.utils
import hashlib
import hmac
import html as html_mod
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from collections import OrderedDict
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

VERSION = "1.4.0"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


def load_dotenv_file(path: Path) -> None:
    if not path.exists():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception as exc:
        print(f"[ENV WARN] Failed loading {path}: {exc}", file=sys.stderr)


BASE_DIR = Path(__file__).resolve().parent
load_dotenv_file(BASE_DIR / ".env")

DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
JOBS_FILE = DATA_DIR / "jobs.json"
ABOOK_COOKIE_FILE = DATA_DIR / "forum_cookies.json"
FIRST_ED_CACHE_FILE = DATA_DIR / "first_edition_covers.json"
SECRET_FILE = DATA_DIR / "session_secret"
CLIENT_ID_FILE = DATA_DIR / "plex_client_id"

def _env_int(name: str, default: int, min_val: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= min_val else default
    except ValueError:
        return default


def _env_float(name: str, default: float, min_val: float = 0.5) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        if not math.isfinite(val) or val < min_val:
            return default
        return val
    except ValueError:
        return default


PORT = _env_int("PORT", 8903, min_val=1)
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")

ABOOK_BASE_URL = (os.environ.get("FORUM_BASE_URL") or os.environ.get("ABOOK_BASE_URL") or "").rstrip("/")
ABOOK_USERNAME = (os.environ.get("FORUM_USERNAME") or os.environ.get("ABOOK_USERNAME") or "").strip()
ABOOK_PASSWORD = (os.environ.get("FORUM_PASSWORD") or os.environ.get("ABOOK_PASSWORD") or "").strip()
ABOOK_INITIAL_REMEMBER = (os.environ.get("FORUM_REMEMBER_COOKIE") or os.environ.get("ABOOK_REMEMBER_COOKIE") or "").strip()
ABOOK_INITIAL_SESSION = (os.environ.get("FORUM_SESSION_COOKIE") or os.environ.get("ABOOK_SESSION_COOKIE") or "").strip()

SABNZBD_URL = os.environ.get("SABNZBD_URL", "http://127.0.0.1:8080").rstrip("/")
SABNZBD_INI_PATH = Path(os.environ.get("SABNZBD_INI_PATH", "/config/sabnzbd.ini"))
SABNZBD_CATEGORY = os.environ.get("SABNZBD_CATEGORY", "audio").strip() or "audio"
SABNZBD_PRIORITY = os.environ.get("SABNZBD_PRIORITY", "1").strip() or "1"

PROWLARR_URL = os.environ.get("PROWLARR_URL", "http://127.0.0.1:9696").rstrip("/")
PROWLARR_API_KEY = os.environ.get("PROWLARR_API_KEY", "").strip()
PROWLARR_CONFIG_PATH = Path(os.environ.get("PROWLARR_CONFIG_PATH", "/config/prowlarr/config.xml"))

PLEX_URL = os.environ.get("PLEX_URL", "http://127.0.0.1:32400").rstrip("/")
PLEX_PREFS_PATH = Path(
    os.environ.get(
        "PLEX_PREFS_PATH",
        "/config/Plex/Library/Application Support/Plex Media Server/Preferences.xml",
    )
)
PLEX_AUDIOBOOK_SECTION_ID = os.environ.get("PLEX_AUDIOBOOK_SECTION_ID", "7").strip() or "7"
PLEX_AUDIOBOOKS_DIR = Path(os.environ.get("PLEX_AUDIOBOOKS_DIR", "/media/plex/audiobooks"))
PLEX_CONTAINER_AUDIOBOOKS_PREFIX = os.environ.get(
    "PLEX_CONTAINER_AUDIOBOOKS_PREFIX", "/Media/audiobooks"
).rstrip("/")

SAB_PATH_MAPPINGS = [
    (os.environ.get("SAB_CONTAINER_MEDIA_PREFIX", "/Media/"), os.environ.get("SAB_HOST_MEDIA_DIR", "/media/plex").rstrip("/") + "/"),
    (os.environ.get("SAB_CONTAINER_DOWNLOADS_PREFIX", "/Downloads/"), os.environ.get("SAB_HOST_DOWNLOADS_DIR", "/downloads").rstrip("/") + "/"),
]

DEFAULT_NNTP_GROUPS = [
    "alt.binaries.mp3.abooks",
    "alt.binaries.mp3.audiobooks",
    "alt.binaries.audiobooks",
    "alt.binaries.sounds.mp3.audiobooks",
    "alt.binaries.sound.audiobooks",
]


def _parse_nntp_groups(raw: str) -> list[str]:
    groups = [g.strip() for g in (raw or "").split(",") if g.strip()]
    return groups or list(DEFAULT_NNTP_GROUPS)


NNTP_GROUPS = _parse_nntp_groups(os.environ.get("NNTP_GROUPS", ""))
HTTP_TIMEOUT_SECONDS = _env_float("HTTP_TIMEOUT_SECONDS", 12.0, min_val=2.0)
NZB_TIER_TIMEOUT_SECONDS = _env_float("NZB_TIER_TIMEOUT_SECONDS", 25.0, min_val=3.0)
NZB_TOTAL_TIMEOUT_SECONDS = _env_float("NZB_TOTAL_TIMEOUT_SECONDS", 90.0, min_val=5.0)

AUDIO_EXTS = {".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wav"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
META_EXTS = {".cue", ".nfo", ".opf", ".txt"}
ARCHIVE_EXTS = {".rar", ".7z", ".zip"}

SESSION_COOKIE_NAME = "plex_abooks_sess"
SESSION_TTL_SECONDS = 30 * 86400
PLEX_PRODUCT_NAME = os.environ.get("APP_TITLE", "Plex Audiobook Bridge")

BOOK_POSTS_SLUGS = {
    "action-adventure-43",
    "drama-44",
    "fantasy-paranormal-urban-fantasy-4",
    "crime-mystery-thriller-9",
    "horror-8",
    "science-fiction-7",
    "steampunk-dystopian-post-apocalyptic-42",
    "general-fiction-13",
    "historical-fiction-11",
    "kids-children-12",
    "humor-comedy-19",
    "pseudosciencemetaphysicalconspiracyunexplained-64",
    "non-fiction-14",
    "classics-10",
    "romance-20",
    "chick-lit-49",
    "erotic-15",
    "foreign-22",
    "westerns-23",
    "other-stuff-47",
    "seriescollections-50",
    "hidden-graveyard-51",
}

EXCLUDED_TAG_SLUGS = {
    "requests-21",
    "filled-requests-39",
    "expired-requests",
    "technical-help",
    "announcements",
    "introductions",
    "chit-chat",
}

LEAD_TAGS_RE = re.compile(r"^(?:\s*[✓✔])?(?:\s*\[[^\]]{1,24}\])+\s*")
TRAILING_BRACE_RE = re.compile(r"\s*\{([^{}]{2,60})\}\s*$")
SUBJECT_RE = re.compile(
    r"^([^\[\]]+?)\s+-\s+"
    r"(?:\[?([^\[\]]+?)[ ,#]*(?:Book\s+|Vol\.?\s*)?(\d+(?:[.\-]\d+)?)\]?\s*-\s*)?"
    r"(.+?)\s*(?:[(\[](\d{4})(?:\/\d{4})?[)\]])?\s*$",
    re.IGNORECASE,
)


def _load_or_create_secret() -> bytes:
    env_sec = os.environ.get("SESSION_HMAC_SECRET", "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    if SECRET_FILE.exists():
        return SECRET_FILE.read_bytes().strip()
    raw = secrets.token_hex(32).encode("utf-8")
    SECRET_FILE.write_bytes(raw)
    os.chmod(SECRET_FILE, 0o600)
    return raw


def _load_or_create_client_id() -> str:
    env_cid = os.environ.get("PLEX_CLIENT_ID", "").strip()
    if env_cid:
        return env_cid
    if CLIENT_ID_FILE.exists():
        return CLIENT_ID_FILE.read_text(encoding="utf-8").strip()
    cid = f"plex-audiobook-bridge-{uuid.uuid4()}"
    CLIENT_ID_FILE.write_text(cid, encoding="utf-8")
    return cid


SESSION_SECRET = _load_or_create_secret()
PLEX_CLIENT_ID = _load_or_create_client_id()


# ---------------------------------------------------------------------------
# Local SABnzbd & Plex Configuration Discovery
# ---------------------------------------------------------------------------

def get_sab_and_nntp_config() -> dict[str, Any]:
    api_key = os.environ.get("SABNZBD_API_KEY", "").strip()
    nntp_host = os.environ.get("NNTP_HOST", "").strip()
    nntp_port = int(os.environ.get("NNTP_PORT", "563") or "563")
    nntp_user = os.environ.get("NNTP_USERNAME", "").strip()
    nntp_pass = os.environ.get("NNTP_PASSWORD", "").strip()
    nntp_ssl = os.environ.get("NNTP_SSL", "1").strip() not in ("0", "false", "False")

    if SABNZBD_INI_PATH.exists():
        try:
            text = SABNZBD_INI_PATH.read_text(encoding="utf-8", errors="ignore")
            current_server = ""
            servers: list[dict[str, str]] = []
            cur_srv: dict[str, str] = {}
            in_servers = False
            for raw in text.splitlines():
                s = raw.strip()
                if s.startswith("[") and not s.startswith("[[") and s.endswith("]"):
                    if cur_srv and cur_srv.get("host"):
                        servers.append(cur_srv)
                        cur_srv = {}
                    in_servers = s.lower() == "[servers]"
                    continue
                if s.startswith("[[") and s.endswith("]]"):
                    if cur_srv and cur_srv.get("host"):
                        servers.append(cur_srv)
                    current_server = s[2:-2].strip()
                    cur_srv = {"_section": current_server} if in_servers else {}
                    continue
                if "=" in s:
                    k, v = [x.strip().strip('"') for x in s.split("=", 1)]
                    if not api_key and k == "api_key" and not in_servers:
                        api_key = v
                    elif in_servers and cur_srv is not None:
                        cur_srv.setdefault(k, v)
            if cur_srv and cur_srv.get("host"):
                servers.append(cur_srv)

            if not nntp_host and servers:
                # Prefer highest-priority enabled NNTP server
                enabled = [sv for sv in servers if sv.get("enable", "1") == "1"]
                chosen = next(
                    (sv for sv in enabled if sv.get("priority", "0") == "0"),
                    enabled[0] if enabled else servers[0],
                )
                nntp_host = chosen.get("host", "")
                nntp_port = int(chosen.get("port", "563") or "563")
                nntp_user = chosen.get("username", "")
                nntp_pass = chosen.get("password", "")
                nntp_ssl = chosen.get("ssl", "1") == "1"
        except Exception as exc:
            print(f"[CFG WARN] Failed reading sabnzbd.ini: {exc}", file=sys.stderr)

    return {
        "sab_api_key": api_key,
        "nntp_host": nntp_host,
        "nntp_port": nntp_port,
        "nntp_user": nntp_user,
        "nntp_pass": nntp_pass,
        "nntp_ssl": nntp_ssl,
    }


def get_plex_server_config() -> dict[str, str]:
    token = os.environ.get("PLEX_SERVER_TOKEN", "").strip()
    machine_id = os.environ.get("PLEX_MACHINE_ID", "").strip()
    owner_username = os.environ.get("PLEX_OWNER_USERNAME", "").strip()

    if (not token or not machine_id) and PLEX_PREFS_PATH.exists():
        try:
            root = ET.fromstring(PLEX_PREFS_PATH.read_text(encoding="utf-8", errors="ignore"))
            token = token or root.attrib.get("PlexOnlineToken", "").strip()
            machine_id = machine_id or root.attrib.get("ProcessedMachineIdentifier", "").strip()
            owner_username = owner_username or root.attrib.get("PlexOnlineUsername", "").strip()
        except Exception as exc:
            print(f"[CFG WARN] Failed reading Plex Preferences.xml: {exc}", file=sys.stderr)

    return {
        "token": token,
        "machine_id": machine_id,
        "owner_username": owner_username,
    }


def get_prowlarr_config() -> dict[str, str]:
    url = PROWLARR_URL
    api_key = PROWLARR_API_KEY
    if not api_key and PROWLARR_CONFIG_PATH.exists():
        try:
            root = ET.fromstring(PROWLARR_CONFIG_PATH.read_text(encoding="utf-8", errors="ignore"))
            api_key = (root.findtext("ApiKey") or "").strip()
            port = (root.findtext("Port") or "").strip()
            url_base = (root.findtext("UrlBase") or "").strip("/")
            if port and not os.environ.get("PROWLARR_URL"):
                url = f"http://127.0.0.1:{port}" + (f"/{url_base}" if url_base else "")
        except Exception as exc:
            print(f"[CFG WARN] Failed reading Prowlarr config.xml: {exc}", file=sys.stderr)
    return {"url": url.rstrip("/"), "api_key": api_key}


# ---------------------------------------------------------------------------
# Signed Session Cookie & Invite-Only Plex OAuth Verifier
# ---------------------------------------------------------------------------

def sign_session(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET, b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if int(data.get("exp", 0)) < int(time.time()):
            return None
        return data
    except Exception:
        return None


_PLEX_PINS_LOCK = threading.Lock()
_PLEX_PINS: dict[str, dict[str, Any]] = {}
_PLEX_ACL_CACHE: dict[str, Any] = {"ts": 0.0, "owner_id": "", "owner_user": "", "ids": set(), "users": set(), "emails": set()}
_PLEX_ACL_LOCK = threading.Lock()


def _plex_headers(token: str = "") -> dict[str, str]:
    h = {
        "Accept": "application/json",
        "X-Plex-Product": PLEX_PRODUCT_NAME,
        "X-Plex-Version": VERSION,
        "X-Plex-Client-Identifier": PLEX_CLIENT_ID,
        "X-Plex-Platform": "Web",
        "User-Agent": f"Plex-Audiobook-Bridge/{VERSION}",
    }
    if token:
        h["X-Plex-Token"] = token
    return h


def create_plex_pin() -> dict[str, Any]:
    data = urllib.parse.urlencode({"strong": "true"}).encode("utf-8")
    req = urllib.request.Request(
        "https://plex.tv/api/v2/pins",
        data=data,
        headers=_plex_headers(),
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        pin = json.loads(resp.read().decode("utf-8"))
    pin_id = str(pin["id"])
    code = str(pin["code"])
    with _PLEX_PINS_LOCK:
        now = time.time()
        expired = [k for k, v in _PLEX_PINS.items() if now - v["created"] > 900]
        for k in expired:
            _PLEX_PINS.pop(k, None)
        _PLEX_PINS[pin_id] = {"code": code, "created": now}

    qs = urllib.parse.urlencode(
        {
            "clientID": PLEX_CLIENT_ID,
            "code": code,
            "context[device][product]": PLEX_PRODUCT_NAME,
        }
    )
    return {
        "pinId": pin_id,
        "authUrl": f"https://app.plex.tv/auth#?{qs}",
    }


def _refresh_plex_acl(force: bool = False) -> dict[str, Any]:
    with _PLEX_ACL_LOCK:
        if not force and time.time() - _PLEX_ACL_CACHE["ts"] < 120 and _PLEX_ACL_CACHE["ts"] > 0:
            return _PLEX_ACL_CACHE

        cfg = get_plex_server_config()
        srv_tok = cfg["token"]
        mid = cfg["machine_id"]
        owner_user = cfg["owner_username"].lower()
        owner_id = ""
        ids: set[str] = set()
        users: set[str] = set()
        emails: set[str] = set()
        if owner_user:
            users.add(owner_user)

        if srv_tok:
            try:
                req = urllib.request.Request("https://plex.tv/api/v2/user", headers=_plex_headers(srv_tok))
                with urllib.request.urlopen(req, timeout=10) as resp:
                    u = json.loads(resp.read().decode("utf-8"))
                owner_id = str(u.get("id") or "")
                if owner_id:
                    ids.add(owner_id)
                for key in ("username", "title"):
                    val = str(u.get(key) or "").strip().lower()
                    if val:
                        users.add(val)
                em = str(u.get("email") or "").strip().lower()
                if em:
                    emails.add(em)
            except Exception as exc:
                print(f"[PLEX ACL WARN] Owner lookup: {exc}", file=sys.stderr)

        if srv_tok and mid:
            try:
                req = urllib.request.Request(
                    f"https://plex.tv/api/servers/{mid}/shared_servers",
                    headers={"X-Plex-Token": srv_tok, "User-Agent": "Plex-Audiobook-Bridge/1.2"},
                )
                with urllib.request.urlopen(req, timeout=12) as resp:
                    sroot = ET.fromstring(resp.read().decode("utf-8", errors="ignore"))
                for ss in sroot.findall("SharedServer"):
                    uid = (ss.attrib.get("userID") or "").strip()
                    uname = (ss.attrib.get("username") or "").strip().lower()
                    em = (ss.attrib.get("email") or "").strip().lower()
                    if uid:
                        ids.add(uid)
                    if uname:
                        users.add(uname)
                    if em:
                        emails.add(em)
            except Exception as exc:
                print(f"[PLEX ACL WARN] shared_servers lookup: {exc}", file=sys.stderr)

        _PLEX_ACL_CACHE.update(
            {
                "ts": time.time(),
                "owner_id": owner_id,
                "owner_user": owner_user,
                "ids": ids,
                "users": users,
                "emails": emails,
            }
        )
        return _PLEX_ACL_CACHE


def verify_plex_pin_and_authorize(pin_id: str) -> dict[str, Any]:
    with _PLEX_PINS_LOCK:
        meta = _PLEX_PINS.get(str(pin_id))
    query = f"?code={urllib.parse.quote(meta['code'])}" if meta else ""
    req = urllib.request.Request(
        f"https://plex.tv/api/v2/pins/{urllib.parse.quote(str(pin_id))}{query}",
        headers=_plex_headers(),
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        pin_data = json.loads(resp.read().decode("utf-8"))

    user_token = (pin_data.get("authToken") or "").strip()
    if not user_token:
        return {"authenticated": False, "pending": True}

    # Fetch signed-in user profile
    ureq = urllib.request.Request("https://plex.tv/api/v2/user", headers=_plex_headers(user_token))
    with urllib.request.urlopen(ureq, timeout=12) as uresp:
        uinfo = json.loads(uresp.read().decode("utf-8"))

    uid = str(uinfo.get("id") or "").strip()
    username = str(uinfo.get("username") or uinfo.get("title") or "").strip()
    email = str(uinfo.get("email") or "").strip()
    thumb = str(uinfo.get("thumb") or "").strip()

    cfg = get_plex_server_config()
    mid = cfg["machine_id"]
    acl = _refresh_plex_acl(force=False)

    def _in_acl(a: dict[str, Any]) -> bool:
        return (
            (bool(uid) and uid in a["ids"])
            or (bool(username) and username.lower() in a["users"])
            or (bool(email) and email.lower() in a["emails"])
        )

    allowed = _in_acl(acl)
    if not allowed:
        acl = _refresh_plex_acl(force=True)
        allowed = _in_acl(acl)

    # Fallback check: verify if user's own Plex resources include this server's machineIdentifier
    if not allowed and mid:
        try:
            rreq = urllib.request.Request(
                "https://plex.tv/api/v2/resources?includeHttps=1",
                headers=_plex_headers(user_token),
            )
            with urllib.request.urlopen(rreq, timeout=12) as rresp:
                resources = json.loads(rresp.read().decode("utf-8"))
            if isinstance(resources, list):
                allowed = any(str(r.get("clientIdentifier") or "") == mid for r in resources)
        except Exception:
            pass

    with _PLEX_PINS_LOCK:
        _PLEX_PINS.pop(str(pin_id), None)

    if not allowed:
        return {
            "authenticated": False,
            "pending": False,
            "denied": True,
            "error": "Access restricted to invited Plex server members.",
        }

    is_owner = (bool(uid) and uid == acl.get("owner_id")) or (
        bool(username) and username.lower() == acl.get("owner_user")
    )
    sess = {
        "uid": uid,
        "username": username or email or "plex-member",
        "thumb": thumb,
        "isOwner": bool(is_owner),
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    return {"authenticated": True, "user": sess, "cookie": sign_session(sess)}


# ---------------------------------------------------------------------------
# Plex Audiobook Library Inventory Cache (PLEX_AUDIOBOOKS_DIR)
# ---------------------------------------------------------------------------

class LibraryIndex:
    _FOLDER_SERIES_RE = re.compile(
        r"^(.+?)\s+(\d+(?:\.\d+)?)\s+-\s+(.+?)(?:\s*\((\d{4})\))?$"
    )
    _FOLDER_YEAR_RE = re.compile(r"^(.+?)\s*\((\d{4})\)\s*$")

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._ts = 0.0
        self._books: list[dict[str, str]] = []
        self._norm_titles: set[str] = set()
        self._norm_series_slots: set[str] = set()
        self._author_map: dict[str, str] = {}
        self._metadata_cache: OrderedDict[str, tuple[tuple[tuple[str, int, int], ...], dict[str, Any]]] = OrderedDict()
        self._metadata_cache_max = 512

    @staticmethod
    def _norm(text: str) -> str:
        s = re.sub(r"\(\d{4}\)", " ", str(text or "").lower())
        s = re.sub(r"[^a-z0-9]+", " ", s).strip()
        return s

    @classmethod
    def parse_folder(cls, folder_name: str) -> dict[str, str]:
        cleaned_folder = re.sub(
            r"\s*[\(\[\{]\s*(?:read|narrated|performed)\s+by\s+[^\)\]\}{]{2,64}\s*[\)\]\}]\s*",
            " ",
            folder_name.strip(),
            flags=re.I,
        )
        cleaned_folder = re.sub(r"\s+", " ", cleaned_folder).strip()
        ms = cls._FOLDER_SERIES_RE.match(cleaned_folder)
        if ms:
            raw_num = ms.group(2)
            num_clean = str(int(raw_num)) if raw_num.isdigit() else raw_num
            return {
                "series": ms.group(1).strip(),
                "seriesNum": num_clean,
                "title": ms.group(3).strip(),
                "year": (ms.group(4) or "").strip(),
            }
        my = cls._FOLDER_YEAR_RE.match(cleaned_folder)
        if my:
            return {
                "series": "",
                "seriesNum": "",
                "title": my.group(1).strip(),
                "year": my.group(2).strip(),
            }
        return {"series": "", "seriesNum": "", "title": cleaned_folder, "year": ""}

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            if not force and time.time() - self._ts < 45 and self._ts > 0:
                return
            books: list[dict[str, str]] = []
            norm_titles: set[str] = set()
            norm_series_slots: set[str] = set()
            author_map: dict[str, str] = {}
            try:
                root_exists = self.root.exists()
            except OSError as exc:
                print(f"[LIB WARN] Mount unavailable ({self.root}): {exc}", file=sys.stderr)
                self._ts = time.time() - 35.0
                return
            if root_exists:
                try:
                    for author_dir in sorted(self.root.iterdir()):
                        if not author_dir.is_dir() or author_dir.name.startswith("."):
                            continue
                        author_name = author_dir.name
                        author_map[author_name.lower()] = author_name
                        na = self._norm(author_name)
                        for book_dir in sorted(author_dir.iterdir()):
                            if not book_dir.is_dir() or book_dir.name.startswith("."):
                                continue
                            bname = book_dir.name
                            pf = self.parse_folder(bname)
                            books.append(
                                {
                                    "author": author_name,
                                    "folder": bname,
                                    "title": pf["title"],
                                    "series": pf["series"],
                                    "seriesNum": pf["seriesNum"],
                                    "year": pf["year"],
                                }
                            )
                            nt = self._norm(bname)
                            if nt:
                                norm_titles.add(nt)
                                norm_titles.add(f"{na}::{nt}")
                            if pf["title"]:
                                pt = self._norm(pf["title"])
                                if pt:
                                    norm_titles.add(f"{na}::{pt}")
                            if pf["series"] and pf["seriesNum"]:
                                sk = normalize_series_key(pf["series"])
                                if sk:
                                    norm_series_slots.add(f"{na}::{sk}::{pf['seriesNum']}")
                except Exception as exc:
                    print(f"[LIB WARN] Scan failed: {exc}", file=sys.stderr)
                    if self._books:
                        self._ts = time.time() - 35.0
                        return
            self._books = books
            self._norm_titles = norm_titles
            self._norm_series_slots = norm_series_slots
            self._author_map = author_map
            self._ts = time.time()

    def stats(self) -> dict[str, int]:
        self.refresh(False)
        return {"authors": len(self._author_map), "books": len(self._books)}

    def list_books(self) -> list[dict[str, str]]:
        self.refresh(False)
        return [dict(b) for b in self._books]

    def resolve_author_dir_name(self, author: str) -> str:
        self.refresh(False)
        cleaned = sanitize_path_component(author or "Unknown Author")
        return self._author_map.get(cleaned.lower(), cleaned)

    @staticmethod
    def _audio_dir_fingerprint(book_dir: Path) -> tuple[tuple[str, int, int], ...]:
        fp: list[tuple[str, int, int]] = []
        for af in _find_files_by_ext(book_dir, AUDIO_EXTS):
            try:
                st = af.stat()
                rel = af.relative_to(book_dir).as_posix()
                fp.append((rel, int(st.st_size), int(st.st_mtime_ns)))
            except OSError:
                continue
        return tuple(fp)

    def get_book_metadata(self, author: str, folder: str) -> dict[str, Any]:
        safe_author = sanitize_path_component(author)
        safe_folder = sanitize_path_component(folder)
        book_dir = (self.root / safe_author / safe_folder).resolve()
        try:
            book_dir.relative_to(self.root.resolve())
        except ValueError:
            return {}
        if not book_dir.is_dir():
            return {}
        fingerprint = self._audio_dir_fingerprint(book_dir)
        ckey = str(book_dir)
        with self._lock:
            cached = self._metadata_cache.get(ckey)
            if cached is not None and cached[0] == fingerprint:
                self._metadata_cache.move_to_end(ckey)
                return dict(cached[1])
        meta = inspect_book_dir_metadata(book_dir)
        with self._lock:
            self._metadata_cache[ckey] = (fingerprint, dict(meta))
            self._metadata_cache.move_to_end(ckey)
            while len(self._metadata_cache) > self._metadata_cache_max:
                self._metadata_cache.popitem(last=False)
        return meta

    def has_book(
        self,
        author: str,
        title: str,
        series: str = "",
        series_num: str = "",
    ) -> bool:
        self.refresh(False)
        na = self._norm(author) if author else ""
        if na and series and series_num:
            sk = normalize_series_key(series)
            snum = str(int(series_num)) if str(series_num).isdigit() else str(series_num).strip()
            if sk and snum and f"{na}::{sk}::{snum}" in self._norm_series_slots:
                return True
        if not title:
            return False
        nt = self._norm(title)
        if not nt or len(nt) < 3:
            return False
        if na and f"{na}::{nt}" in self._norm_titles:
            return True
        if not na and nt in self._norm_titles:
            return True
        return False


LIBRARY_INDEX = LibraryIndex(PLEX_AUDIOBOOKS_DIR)


# ---------------------------------------------------------------------------
# Subject & Post HTML Parser (compatible with Flarum forum Flarum 2 format)
# ---------------------------------------------------------------------------

def sanitize_path_component(raw: str) -> str:
    s = html_mod.unescape(str(raw or "")).strip()
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:150] or "Untitled"


_SERIES_SUFFIX_WORDS_RE = re.compile(
    r"\b(?:series|trilogy|saga|cycle|sequence|chronicles|quartet|duology|books?)\s*$",
    re.I,
)
_COLLECTION_TITLE_RE = re.compile(
    r"\b(?:books?|vols?|volumes?|parts?)\s*\d+\s*(?:to|[-–—])\s*\d+\b"
    r"|\b(?:omnibus|complete\s+series|complete\s+trilogy|box\s*set|collection)\b",
    re.I,
)
_TRAILING_BRACKET_NARRATOR_RE = re.compile(
    r"(\(\d{4}(?:/\d{4})?\))\s*\[([^\[\]\d][^\[\]]{2,48})\]\s*$"
)
_INLINE_READ_BY_RE = re.compile(
    r"\s*[\(\[\{]\s*(?:read|narrated|performed)\s+by\s+([^\)\]\}{]{2,64})\s*[\)\]\}]\s*",
    re.I,
)
_TRAILING_SERIES_IN_TITLE_RE = re.compile(
    r"^(.+?)\s+-\s+([A-Za-z][A-Za-z0-9 '\-&]{1,42}?)\s+(?:Book\s+|Vol\.?\s*|#)?(\d+(?:\.\d+)?)\s*$",
    re.I,
)


def normalize_author_key(name: str) -> str:
    s = html_mod.unescape(str(name or "")).lower()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def author_matches(candidate_author: str, target_author: str) -> bool:
    tk = normalize_author_key(target_author)
    if not tk or not candidate_author:
        return False
    tk_compact = tk.replace(" ", "")
    # Reject malformed chat-thread pseudo-authors (> 7 tokens without comma/& separators)
    raw = str(candidate_author).strip()
    segments = re.split(r"\s*(?:,|&|/|\band\b|\bwith\b)\s*", raw, flags=re.I)
    for seg in segments:
        sk = normalize_author_key(seg)
        if not sk or len(sk.split()) > 6:
            continue
        if sk == tk or sk.replace(" ", "") == tk_compact:
            return True
    ck = normalize_author_key(raw)
    return len(ck.split()) <= 6 and (ck == tk or ck.replace(" ", "") == tk_compact)


def normalize_series_key(name: str) -> str:
    s = html_mod.unescape(str(name or "")).lower().strip()
    s = re.sub(r"^(?:the|a|an)\s+", "", s)
    s = _SERIES_SUFFIX_WORDS_RE.sub("", s).strip()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def series_matches(candidate_series: str, target_series: str) -> bool:
    cs = normalize_series_key(candidate_series)
    ts = normalize_series_key(target_series)
    if not cs or not ts:
        return False
    return cs == ts


def is_collection_release(title: str, raw_title: str = "", series_num: str = "") -> bool:
    if "-" in str(series_num or "") and re.match(r"^\d+-\d+$", str(series_num)):
        return True
    combined = f"{title} {raw_title}"
    return bool(_COLLECTION_TITLE_RE.search(combined))


def parse_series_num_float(num_str: str) -> float:
    s = str(num_str or "").strip()
    if not s:
        return 9999.0
    m = re.match(r"^(\d+(?:\.\d+)?)", s)
    return float(m.group(1)) if m else 9999.0


def parse_abook_subject(raw_title: str) -> dict[str, Any]:
    s = html_mod.unescape(str(raw_title or "")).replace("\ufeff", "").strip()
    lead: list[str] = []
    lm = LEAD_TAGS_RE.match(s)
    if lm:
        lead = [m.strip() for m in re.findall(r"\[([^\]]+)\]", lm.group(0))]
        s = s[lm.end():].strip()

    # Strip legacy SMF "SPOTTED - " or "Spot : " prefix after [SPOT]
    s = re.sub(r"^(?:spotted|spot)\s*[-:]+\s*", "", s, flags=re.I).strip()

    brace_narrator = ""
    bm = TRAILING_BRACE_RE.search(s)
    if bm:
        brace_narrator = bm.group(1).strip()
        s = s[:bm.start()].rstrip(" -–—\t")

    rbm = _INLINE_READ_BY_RE.search(s)
    if rbm:
        if not brace_narrator:
            brace_narrator = rbm.group(1).strip()
        s = (s[:rbm.start()] + " " + s[rbm.end():]).strip()
        s = re.sub(r"\s+", " ", s)

    # Handle "... (2000) [Peter Kenny]" trailing narrator brackets
    bnm = _TRAILING_BRACKET_NARRATOR_RE.search(s)
    if bnm:
        cand_nar = bnm.group(2).strip()
        if not re.search(r"\b(?:mp3|m4b|flac|aac|kbps|vbr|unabridged|abridged)\b", cand_nar, re.I):
            if not brace_narrator:
                brace_narrator = cand_nar
            s = s[:bnm.start()] + bnm.group(1)

    s = s.rstrip(" -–—\t")
    m = SUBJECT_RE.match(s)
    if not m:
        year_m = re.search(r"[(\[](\d{4})(?:/\d{4})?[)\]]\s*$", s)
        yr = year_m.group(1) if year_m else ""
        clean_t = s[:year_m.start()].rstrip(" -–—\t") if year_m else s
        if " - " in clean_t:
            a_part, t_part = clean_t.split(" - ", 1)
            t_part = t_part.strip()
            ser_name, ser_num = "", ""
            # Check trailing "- Series Num" (e.g. "Inversions (1998/2013) - Culture 6")
            tsm = _TRAILING_SERIES_IN_TITLE_RE.match(t_part)
            if tsm:
                t_inner = tsm.group(1).strip()
                ym2 = re.search(r"[(\[](\d{4})(?:/\d{4})?[)\]]\s*$", t_inner)
                if ym2 and not yr:
                    yr = ym2.group(1)
                    t_inner = t_inner[:ym2.start()].strip()
                t_part = t_inner
                ser_name = tsm.group(2).strip()
                raw_n = tsm.group(3).strip()
                ser_num = str(int(raw_n)) if raw_n.isdigit() else raw_n
            return {
                "lead": lead,
                "author": a_part.strip(),
                "series": ser_name,
                "seriesNum": ser_num,
                "title": t_part,
                "year": yr,
                "narrator": brace_narrator,
            }
        return {
            "lead": lead,
            "author": "",
            "series": "",
            "seriesNum": "",
            "title": clean_t,
            "year": yr,
            "narrator": brace_narrator,
        }

    num_raw = (m.group(3) or "").strip()
    num_norm = str(int(num_raw)) if num_raw.isdigit() else num_raw
    title_clean = (m.group(4) or "").rstrip(" -–—\t").strip()
    series_clean = (m.group(2) or "").strip()
    year_clean = (m.group(5) or "").strip()

    if not series_clean:
        tsm = _TRAILING_SERIES_IN_TITLE_RE.match(title_clean)
        if tsm:
            t_inner = tsm.group(1).strip()
            ym2 = re.search(r"[(\[](\d{4})(?:/\d{4})?[)\]]\s*$", t_inner)
            if ym2 and not year_clean:
                year_clean = ym2.group(1)
                t_inner = t_inner[:ym2.start()].strip()
            title_clean = t_inner
            series_clean = tsm.group(2).strip()
            raw_n = tsm.group(3).strip()
            num_norm = str(int(raw_n)) if raw_n.isdigit() else raw_n

    return {
        "lead": lead,
        "author": (m.group(1) or "").strip(),
        "series": series_clean,
        "seriesNum": num_norm,
        "title": title_clean,
        "year": year_clean,
        "narrator": brace_narrator,
    }


def strip_tags_to_lines(fragment: str) -> str:
    txt = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    txt = re.sub(r"</(?:p|div|tr|li|pre|h\d)>", "\n", txt, flags=re.I)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = html_mod.unescape(txt).replace("\u200b", "")
    return txt


def parse_post_metadata(title: str, content_html: str) -> dict[str, Any]:
    parsed = parse_abook_subject(title)
    cover_url = ""
    has_locked_gate = "abook-gate-locked" in (content_html or "")
    has_open_gate = "abook-gate-open" in (content_html or "")

    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', content_html or "", flags=re.I):
        src = html_mod.unescape(m.group(1).strip())
        if not src.startswith(("http://", "https://")):
            continue
        if re.search(r"smileys?|emoji|gravatar|avatar", src, re.I):
            continue
        cover_url = src
        break

    # Remove hidden/open gate box before extracting public description/specs
    clean_html = re.sub(
        r'<div[^>]+class="[^"]*bbcode-hide-content[^"]*"[^>]*>.*$',
        "",
        content_html or "",
        flags=re.I | re.S,
    )
    plain = strip_tags_to_lines(clean_html)
    fields: dict[str, str] = {}
    field_patterns = [
        (re.compile(r"^(?:Title)\s*:\s*(.+)$", re.I), "Title"),
        (re.compile(r"^(?:Author|Written\s*By)\s*:\s*(.+)$", re.I), "Author"),
        (re.compile(r"^(?:Read\s*By|Narrator|Narrated\s*By)\s*:\s*(.+)$", re.I), "Narrator"),
        (re.compile(r"^(?:Series)\s*:\s*(.+)$", re.I), "Series"),
        (re.compile(r"^(?:Copyright(?:\s*Year)?|Year|Date|Release\s*Date)\s*:\s*(.+)$", re.I), "Year"),
        (re.compile(r"^(?:Audiobook\s*Publisher|Publisher)\s*:\s*(.+)$", re.I), "Publisher"),
        (re.compile(r"^(?:Total\s*Duration|Duration|Length|Playing\s*Time|Runtime)\s*:\s*(.+)$", re.I), "Duration"),
        (re.compile(r"^(?:File\s*Type|Format|Media\s*Format|Encoding|Encoded\s*At|Bitrate)\s*:\s*(.+)$", re.I), "Format"),
        (re.compile(r"^(?:Total\s*Size|File\s*Size|Size)\s*:\s*(.+)$", re.I), "Size"),
        (re.compile(r"^(?:Number\s*of\s*Chapters|Chapters)\s*:\s*(.+)$", re.I), "Chapters"),
    ]

    desc_lines: list[str] = []
    in_desc = False
    for raw_line in plain.splitlines():
        line = raw_line.strip()
        if not line:
            if in_desc and desc_lines and desc_lines[-1] != "":
                desc_lines.append("")
            continue
        if re.match(r"^=+$", line):
            continue
        if re.match(r"^(?:Book\s*Description|Description|Synopsis|Summary)\b", line, re.I):
            in_desc = True
            continue
        if re.match(r"^(?:General\s*Information|File\s*Information)\b", line, re.I):
            in_desc = False
            continue

        matched_kv = False
        if len(line) <= 150:
            for pat, label in field_patterns:
                mm = pat.match(line)
                if mm:
                    val = mm.group(1).strip()
                    if (
                        val
                        and val.lower() not in ("n/a", "none", "-", "?", "??", "unknown", "tbd")
                        and not val.startswith("http")
                    ):
                        fields.setdefault(label, val)
                    matched_kv = True
                    break
        if not matched_kv and in_desc:
            if not re.search(r"No errors on upload|show up on indexers|PM me directly", line, re.I):
                desc_lines.append(line)

    author = parsed["author"] or fields.get("Author", "")
    book_title = parsed["title"] or fields.get("Title", "") or title
    year = parsed["year"]
    if not year and fields.get("Year"):
        ym = re.search(r"\b(19\d{2}|20\d{2})\b", fields["Year"])
        if ym:
            year = ym.group(1)
        elif re.match(r"^\d{2}-\d{2}-(\d{2})$", fields["Year"]):
            yy = int(fields["Year"].split("-")[-1])
            year = f"20{yy:02d}" if yy <= 40 else f"19{yy:02d}"

    narrator = fields.get("Narrator") or parsed.get("narrator", "")
    series = parsed["series"]
    series_num = parsed["seriesNum"]
    if not series and fields.get("Series") and fields["Series"].lower() not in ("n/a", "none"):
        raw_ser = fields["Series"].strip()
        sm = re.match(
            r"^(.+?)(?:[\s,#]+(?:Book\s+|Vol\.?\s*|#)(\d+(?:\.\d+)?)|\s+#?(\d+(?:\.\d+)?))\s*$",
            raw_ser,
            re.I,
        )
        if sm:
            series = sm.group(1).strip(" ,-")
            if not series_num:
                rn = (sm.group(2) or sm.group(3) or "").strip()
                series_num = str(int(rn)) if rn.isdigit() else rn
        else:
            series = raw_ser

    description = "\n".join(desc_lines).strip()
    if not description:
        # Fallback: paragraphs longer than 80 chars that aren't key-value lines
        paras = [
            ln.strip()
            for ln in plain.splitlines()
            if len(ln.strip()) > 85 and ":" not in ln.strip()[:22]
        ]
        description = "\n\n".join(paras[:4])

    return {
        "author": author,
        "title": book_title,
        "series": series,
        "seriesNum": series_num,
        "year": year,
        "narrator": narrator,
        "publisher": fields.get("Publisher", ""),
        "duration": fields.get("Duration", ""),
        "format": fields.get("Format", ""),
        "size": fields.get("Size", ""),
        "chapters": fields.get("Chapters", ""),
        "leadTags": parsed["lead"],
        "isCollection": is_collection_release(book_title, title, series_num),
        "cover": cover_url,
        "description": description[:1600],
        "hasLockedGate": has_locked_gate,
        "hasOpenGate": has_open_gate,
        "inPlex": LIBRARY_INDEX.has_book(author, book_title, series, series_num),
    }


def extract_unlocked_credentials(content_html: str) -> dict[str, str]:
    """Extract Usenet search string and optional archive password from unlocked gate HTML."""
    if not content_html:
        return {"search_string": "", "password": ""}

    # Focus on .abook-gate-body if present
    m_gate = re.search(
        r'<div[^>]+class="[^"]*abook-gate-body[^"]*"[^>]*>(.*?)</div>\s*</div>',
        content_html,
        flags=re.I | re.S,
    )
    scope = m_gate.group(1) if m_gate else content_html

    # Tokenize into sequentially ordered blocks (<p> labels and <pre><code> values)
    tokens: list[tuple[str, str]] = []
    for m in re.finditer(r"<(pre|p|div)[^>]*>(.*?)</\1>", scope, flags=re.I | re.S):
        tag = m.group(1).lower()
        val = html_mod.unescape(re.sub(r"<[^>]+>", "", m.group(2))).replace("\u200b", "").strip()
        if val:
            tokens.append((tag, val))

    search_str = ""
    password = ""
    pending_kind = ""

    for tag, val in tokens:
        low = val.lower().rstrip(":").strip()
        if tag != "pre" and low in ("search", "search string", "usenet search", "code", "nzb", "header"):
            pending_kind = "search"
            continue
        if tag != "pre" and low in ("password", "pass", "pw", "archive password", "rar password"):
            pending_kind = "password"
            continue

        # Inline "Search: xxx" or "Password: yyy"
        for line in val.splitlines():
            ln = line.strip()
            ms = re.match(r"^(?:Search(?:\s*string)?|Code)\s*:\s*(.+)$", ln, re.I)
            if ms and not search_str:
                search_str = ms.group(1).strip()
                continue
            mp = re.match(r"^(?:Password|Pass|PW)\s*:\s*(.+)$", ln, re.I)
            if mp and not password:
                password = mp.group(1).strip()
                continue

        if tag == "pre":
            if pending_kind == "search" and not search_str:
                search_str = val.splitlines()[0].strip()
                pending_kind = ""
            elif pending_kind == "password" and not password:
                password = val.splitlines()[0].strip()
                pending_kind = ""
            elif not search_str:
                search_str = val.splitlines()[0].strip()

    # Fallback: raw <pre><code> extraction
    if not search_str:
        pres = [
            html_mod.unescape(re.sub(r"<[^>]+>", "", pm.group(1))).strip()
            for pm in re.finditer(r"<pre[^>]*>(.*?)</pre>", scope, flags=re.I | re.S)
        ]
        pres = [p for p in pres if p]
        if pres:
            search_str = pres[0].splitlines()[0].strip()
            if len(pres) >= 2 and not password and re.search(r"password|pass\s*:", scope, re.I):
                password = pres[1].splitlines()[0].strip()

    return {"search_string": search_str, "password": password}


# ---------------------------------------------------------------------------
# Authenticated Flarum forum Flarum Client
# ---------------------------------------------------------------------------

class AbookClient:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.cookies: dict[str, str] = {}
        self.csrf_token: str = ""
        self.user_id: int = 0
        self._load_cookies()

    def _load_cookies(self) -> None:
        if ABOOK_COOKIE_FILE.exists():
            try:
                data = json.loads(ABOOK_COOKIE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self.cookies.update({k: str(v) for k, v in data.items() if v})
            except Exception:
                pass
        if ABOOK_INITIAL_REMEMBER and not self.cookies.get("flarum_remember"):
            self.cookies["flarum_remember"] = ABOOK_INITIAL_REMEMBER
        if ABOOK_INITIAL_SESSION and not self.cookies.get("flarum_session"):
            self.cookies["flarum_session"] = ABOOK_INITIAL_SESSION

    def _save_cookies(self) -> None:
        try:
            ABOOK_COOKIE_FILE.write_text(json.dumps(self.cookies, indent=2), encoding="utf-8")
            os.chmod(ABOOK_COOKIE_FILE, 0o600)
        except Exception as exc:
            print(f"[ABOOK WARN] Saving cookies failed: {exc}", file=sys.stderr)

    def _ingest_response_headers(self, headers: Any) -> None:
        csrf = headers.get("X-CSRF-Token") or headers.get("x-csrf-token")
        if csrf:
            self.csrf_token = csrf.strip()
        set_cookies = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else []
        changed = False
        for sc in set_cookies or []:
            c = SimpleCookie()
            try:
                c.load(sc)
                for k, morsel in c.items():
                    if morsel.value and morsel.value != "deleted":
                        self.cookies[k] = morsel.value
                        changed = True
            except Exception:
                pass
        if changed:
            self._save_cookies()

    def _cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items() if v)

    def ensure_authenticated(self, force_login: bool = False) -> None:
        with self._lock:
            if not force_login and self.user_id > 0 and self.csrf_token:
                return

            req = urllib.request.Request(
                f"{ABOOK_BASE_URL}/",
                headers={
                    "Cookie": self._cookie_header(),
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                self._ingest_response_headers(resp.headers)
                html = resp.read().decode("utf-8", errors="ignore")

            m = re.search(
                r'<script id="flarum-json-payload" type="application/json">(.*?)</script>',
                html,
                re.S,
            )
            if m:
                try:
                    payload = json.loads(m.group(1))
                    sess = payload.get("session") or {}
                    self.user_id = int(sess.get("userId") or 0)
                    if sess.get("csrfToken"):
                        self.csrf_token = str(sess["csrfToken"])
                except Exception:
                    pass

            if self.user_id > 0 and not force_login:
                return

            if not ABOOK_USERNAME or not ABOOK_PASSWORD:
                raise RuntimeError("Flarum forum session expired and ABOOK_USERNAME/ABOOK_PASSWORD not configured.")

            body = json.dumps(
                {
                    "identification": ABOOK_USERNAME,
                    "password": ABOOK_PASSWORD,
                    "remember": True,
                }
            ).encode("utf-8")
            lreq = urllib.request.Request(
                f"{ABOOK_BASE_URL}/login",
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Cookie": self._cookie_header(),
                    "X-CSRF-Token": self.csrf_token,
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                },
                method="POST",
            )
            with urllib.request.urlopen(lreq, timeout=15) as lresp:
                self._ingest_response_headers(lresp.headers)
                ldata = json.loads(lresp.read().decode("utf-8", errors="ignore") or "{}")
                self.user_id = int(ldata.get("userId") or self.user_id or 1)
            self._save_cookies()

    def api_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        self.ensure_authenticated(force_login=False)
        url = path if path.startswith("http") else f"{ABOOK_BASE_URL}{path}"
        data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Accept": "application/vnd.api+json, application/json",
            "Cookie": self._cookie_header(),
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        }
        if self.csrf_token:
            headers["X-CSRF-Token"] = self.csrf_token
        if data_bytes is not None:
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=18) as resp:
                self._ingest_response_headers(resp.headers)
                return json.loads(resp.read().decode("utf-8", errors="ignore") or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403) and retry_auth:
                with self._lock:
                    self.user_id = 0
                    self.ensure_authenticated(force_login=(exc.code in (401, 403)))
                return self.api_request(method, path, payload, retry_auth=False)
            err_body = exc.read().decode("utf-8", errors="ignore")[:300]
            raise RuntimeError(f"Flarum forum HTTP {exc.code}: {err_body}") from exc

    def discover(self) -> dict[str, Any]:
        top_raw = self.api_request("GET", "/api/abook/top-releases?limit=24&period=30d")
        rec_raw = self.api_request("GET", "/api/abook/recent-releases?limit=24")

        def _fmt_card(item: dict[str, Any]) -> dict[str, Any]:
            parsed = parse_abook_subject(item.get("title") or "")
            author = parsed["author"]
            btitle = parsed["title"] or item.get("title", "")
            return {
                "id": str(item.get("id") or ""),
                "slug": str(item.get("slug") or ""),
                "rawTitle": str(item.get("title") or ""),
                "author": author,
                "title": btitle,
                "series": parsed["series"],
                "seriesNum": parsed["seriesNum"],
                "year": parsed["year"],
                "narrator": parsed["narrator"],
                "cover": proxy_cover_url(str(item.get("cover") or "")),
                "thanks": int(item.get("thanks") or 0),
                "createdAt": str(item.get("createdAt") or ""),
                "board": (item.get("board") or {}).get("short") or (item.get("board") or {}).get("name") or "",
                "inPlex": LIBRARY_INDEX.has_book(author, btitle, parsed["series"], parsed["seriesNum"]),
            }

        return {
            "top": enrich_books_with_first_edition([_fmt_card(x) for x in (top_raw.get("items") or [])]),
            "recent": enrich_books_with_first_edition([_fmt_card(x) for x in (rec_raw.get("items") or [])]),
            "library": LIBRARY_INDEX.stats(),
        }

    def _parse_discussions_document(self, doc: dict[str, Any]) -> list[dict[str, Any]]:
        posts_by_id: dict[str, dict[str, Any]] = {}
        tags_by_id: dict[str, dict[str, Any]] = {}
        for inc in doc.get("included") or []:
            itype = inc.get("type")
            iid = str(inc.get("id") or "")
            if itype == "posts":
                posts_by_id[iid] = inc
            elif itype == "tags":
                tags_by_id[iid] = inc

        results: list[dict[str, Any]] = []
        for d in doc.get("data") or []:
            did = str(d.get("id") or "")
            attrs = d.get("attributes") or {}
            raw_title = str(attrs.get("title") or "")
            rels = d.get("relationships") or {}

            tag_ids = [str(t.get("id")) for t in ((rels.get("tags") or {}).get("data") or [])]
            tag_objs = [tags_by_id[tid] for tid in tag_ids if tid in tags_by_id]
            tag_slugs = {str((t.get("attributes") or {}).get("slug") or "") for t in tag_objs}

            if tag_slugs & EXCLUDED_TAG_SLUGS:
                continue
            if attrs.get("abookRequestStatus"):
                continue

            fp_id = str(((rels.get("firstPost") or {}).get("data") or {}).get("id") or "")
            fp = posts_by_id.get(fp_id) or {}
            fp_attrs = fp.get("attributes") or {}
            content_html = str(fp_attrs.get("contentHtml") or "")

            in_book_board = bool(tag_slugs & BOOK_POSTS_SLUGS)
            meta = parse_post_metadata(raw_title, content_html)
            lead_upper = {t.upper() for t in meta["leadTags"]}
            if lead_upper & {"REQ", "REQUEST", "FILLED"}:
                continue

            is_release = (
                in_book_board
                or meta["hasLockedGate"]
                or meta["hasOpenGate"]
                or bool(meta["format"] or meta["duration"] or meta["narrator"])
            )
            if not is_release:
                continue

            primary_board = ""
            for t in tag_objs:
                tname = str((t.get("attributes") or {}).get("name") or "")
                if tname:
                    primary_board = tname
                    break

            results.append(
                {
                    "id": did,
                    "slug": str(attrs.get("slug") or did),
                    "rawTitle": raw_title,
                    "createdAt": str(
                        attrs.get("createdAt")
                        or attrs.get("startTime")
                        or fp_attrs.get("createdAt")
                        or ""
                    ),
                    "board": primary_board,
                    "thanks": int(fp_attrs.get("likesCount") or 0),
                    "author": meta["author"],
                    "title": meta["title"],
                    "series": meta["series"],
                    "seriesNum": meta["seriesNum"],
                    "year": meta["year"],
                    "narrator": meta["narrator"],
                    "publisher": meta["publisher"],
                    "duration": meta["duration"],
                    "format": meta["format"],
                    "size": meta["size"],
                    "chapters": meta["chapters"],
                    "leadTags": meta["leadTags"],
                    "isCollection": meta["isCollection"],
                    "cover": proxy_cover_url(meta["cover"]),
                    "rawCover": meta["cover"],
                    "description": meta["description"],
                    "unlocked": meta["hasOpenGate"],
                    "inPlex": meta["inPlex"],
                }
            )
        return results

    def _search_pages(self, query: str, max_pages: int = 3, page_size: int = 50) -> dict[str, dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        q = query.strip()
        if not q:
            return by_id
        for page_idx in range(max_pages):
            params = {
                "filter[q]": q,
                "include": "firstPost,tags",
                "page[limit]": str(page_size),
                "page[offset]": str(page_idx * page_size),
            }
            doc = self.api_request("GET", "/api/discussions?" + urllib.parse.urlencode(params))
            raw_data = doc.get("data") or []
            for item in self._parse_discussions_document(doc):
                by_id[item["id"]] = item
            if len(raw_data) < page_size:
                break
        return by_id

    def _merge_related_releases(
        self,
        by_id: dict[str, dict[str, Any]],
        seed_id: str,
        want_kind: str = "",
    ) -> set[str]:
        """Merge Flarum forum /related-releases items and return discussion IDs tagged with want_kind."""
        matched_kind_ids: set[str] = set()
        sid = str(seed_id or "").strip()
        if not sid.isdigit():
            return matched_kind_ids
        if sid not in by_id:
            try:
                seed_detail = self.get_discussion_detail(sid)
                seed_detail.pop("contentHtml", None)
                by_id[sid] = seed_detail
            except Exception:
                pass
        try:
            rel = self.api_request("GET", f"/api/abook/discussions/{sid}/related-releases")
            for grp in rel.get("groups") or []:
                gkind = str(grp.get("kind") or "")
                gname = str(grp.get("name") or "")
                for it in grp.get("items") or []:
                    iid = str(it.get("id") or "").strip()
                    if not iid:
                        continue
                    if want_kind and gkind == want_kind:
                        matched_kind_ids.add(iid)
                    if iid in by_id:
                        existing = by_id[iid]
                        if gkind == "series" and gname and not existing.get("series"):
                            existing["series"] = gname
                        if it.get("seriesNumber") and not existing.get("seriesNum"):
                            sn = str(it["seriesNumber"]).strip()
                            existing["seriesNum"] = str(int(sn)) if sn.isdigit() else sn
                        continue
                    raw_t = str(it.get("title") or "")
                    parsed_t = parse_abook_subject(
                        f"{it.get('author') or ''} - {raw_t}".strip(" -")
                    )
                    auth = str(it.get("author") or parsed_t["author"] or "")
                    btitle = parsed_t["title"] or raw_t
                    snum_raw = str(it.get("seriesNumber") or parsed_t["seriesNum"] or "").strip()
                    snum = str(int(snum_raw)) if snum_raw.isdigit() else snum_raw
                    ser = gname if gkind == "series" else parsed_t["series"]
                    cov = str(it.get("cover") or "")
                    by_id[iid] = {
                        "id": iid,
                        "slug": str(it.get("slug") or iid),
                        "rawTitle": f"{auth} - {raw_t}".strip(" -"),
                        "createdAt": "",
                        "board": "",
                        "thanks": 0,
                        "author": auth,
                        "title": btitle,
                        "series": ser,
                        "seriesNum": snum,
                        "year": parsed_t["year"],
                        "narrator": parsed_t["narrator"],
                        "publisher": "",
                        "duration": "",
                        "format": "",
                        "size": "",
                        "leadTags": [],
                        "isCollection": is_collection_release(btitle, raw_t, snum),
                        "cover": proxy_cover_url(cov),
                        "rawCover": cov,
                        "description": "",
                        "unlocked": False,
                        "inPlex": LIBRARY_INDEX.has_book(auth, btitle, ser, snum),
                    }
        except Exception as exc:
            print(f"[ABOOK WARN] related-releases({sid}): {exc}", file=sys.stderr)
        return matched_kind_ids

    @staticmethod
    def _edition_format_flags(item: dict[str, Any]) -> tuple[bool, bool, bool]:
        blob = " ".join(
            [
                str(item.get("format") or ""),
                str(item.get("rawTitle") or ""),
                str(item.get("title") or ""),
                " ".join(str(t) for t in (item.get("leadTags") or [])),
            ]
        ).lower()
        is_m4b = bool(re.search(r"\bm4b\b|\bchaptered\b", blob))
        has_std_audio = bool(re.search(r"\b(?:mp3|m4a|flac|opus|aac)\b", blob))
        is_abridged = bool(re.search(r"\babridged\b", blob)) and not bool(re.search(r"\bunabridged\b", blob))
        return is_m4b, has_std_audio, is_abridged

    @classmethod
    def _edition_score(cls, item: dict[str, Any]) -> float:
        leads = {str(t).upper() for t in (item.get("leadTags") or [])}
        is_spot = "SPOT" in leads
        is_m4b, has_std_audio, is_abridged = cls._edition_format_flags(item)
        score = 0.0 if is_spot else 10000.0
        score += min(max(0, int(item.get("thanks") or 0)), 4000) * 5.0
        if item.get("cover"):
            score += 600.0
        if is_m4b:
            score += 450.0
        elif has_std_audio:
            score += 120.0
        if item.get("narrator"):
            score += 250.0
        if item.get("format"):
            score += 120.0
        if item.get("duration") or item.get("durationSeconds"):
            score += 120.0
        if item.get("chapters") or item.get("chapterCount"):
            score += 100.0
        if item.get("size"):
            score += 50.0
        blob = f"{item.get('rawTitle') or ''} {item.get('title') or ''}".lower()
        if "unabridged" in blob:
            score += 150.0
        if is_abridged:
            score -= 2500.0
        try:
            score += int(item.get("id") or 0) / 100000.0
        except (TypeError, ValueError):
            pass
        return score

    @classmethod
    def _edition_rank_key(cls, item: dict[str, Any]) -> tuple[float, int, int, int, int, str]:
        """Deterministic multi-key sort tuple with stable tie-breakers for edition ranking."""
        is_m4b, _, is_abridged = cls._edition_format_flags(item)
        try:
            num_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            num_id = 0
        thanks = max(0, int(item.get("thanks") or 0))
        norm_title = _norm_compare_title(str(item.get("title") or item.get("rawTitle") or ""))
        return (
            round(cls._edition_score(item), 6),
            1 if is_m4b else 0,
            0 if is_abridged else 1,
            thanks,
            num_id,
            norm_title,
        )

    @classmethod
    def _group_editions(
        cls,
        items: list[dict[str, Any]],
        prefer_series_slot: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        collections: list[dict[str, Any]] = []

        for it in items:
            if it.get("isCollection"):
                collections.append(it)
                continue
            skey = normalize_series_key(it.get("series") or "")
            snum = str(it.get("seriesNum") or "").strip()
            tkey = re.sub(
                r"\b(?:\d{4}\s*version|unabridged|abridged|repost)\b",
                "",
                str(it.get("title") or "").lower(),
                flags=re.I,
            )
            tkey = re.sub(r"[^a-z0-9]+", " ", tkey).strip()
            if prefer_series_slot and snum:
                slot = f"num::{snum}"
            elif skey and snum:
                slot = f"ser::{skey}::{snum}"
            else:
                slot = f"title::{tkey or it.get('id')}"
            buckets.setdefault(slot, []).append(it)

        grouped: list[dict[str, Any]] = []
        for editions in buckets.values():
            ranked = sorted(editions, key=cls._edition_rank_key, reverse=True)
            primary = dict(ranked[0])
            any_in_plex = any(bool(e.get("inPlex")) for e in ranked)
            primary["inPlex"] = any_in_plex
            # Backfill missing year/series/cover from alternate editions if primary lacked one
            for alt in ranked[1:]:
                for field in ("year", "cover", "rawCover", "series", "seriesNum", "author", "chapters", "duration"):
                    if not primary.get(field) and alt.get(field):
                        primary[field] = alt[field]
            primary["alternates"] = [
                {
                    "id": e["id"],
                    "title": e["title"],
                    "rawTitle": e["rawTitle"],
                    "year": e.get("year", ""),
                    "narrator": e.get("narrator", ""),
                    "format": e.get("format", ""),
                    "size": e.get("size", ""),
                    "duration": e.get("duration", ""),
                    "chapters": e.get("chapters", ""),
                    "thanks": e.get("thanks", 0),
                    "cover": e.get("cover", ""),
                    "inPlex": e.get("inPlex", False),
                }
                for e in ranked[1:]
            ]
            grouped.append(primary)

        collections.sort(key=cls._edition_rank_key, reverse=True)
        return grouped, collections

    def get_series_catalogue(
        self,
        series_name: str,
        author_name: str = "",
        seed_id: str = "",
    ) -> dict[str, Any]:
        sname = series_name.strip()
        aname = author_name.strip()
        if not sname:
            raise RuntimeError("Missing series name.")

        by_id: dict[str, dict[str, Any]] = {}
        if aname:
            by_id.update(self._search_pages(f"{aname} {sname}", max_pages=2))
            by_id.update(self._search_pages(aname, max_pages=2))
        else:
            by_id.update(self._search_pages(sname, max_pages=3))

        rel_series_ids = self._merge_related_releases(by_id, seed_id, want_kind="series")
        short_ambiguous_name = len(normalize_series_key(sname)) <= 9

        matched: list[dict[str, Any]] = []
        for iid, it in by_id.items():
            in_rel = iid in rel_series_ids
            ser_ok = in_rel or series_matches(it.get("series") or "", sname)
            if not ser_ok:
                continue
            if aname and short_ambiguous_name and it.get("author") and not in_rel:
                if not author_matches(it["author"], aname):
                    continue
            if not it.get("series"):
                it["series"] = sname
            it["inPlex"] = LIBRARY_INDEX.has_book(
                it.get("author", ""),
                it.get("title", ""),
                it.get("series", ""),
                it.get("seriesNum", ""),
            )
            matched.append(it)

        grouped, collections = self._group_editions(matched, prefer_series_slot=True)
        grouped.sort(
            key=lambda b: (
                parse_series_num_float(b.get("seriesNum") or ""),
                b.get("year") or "9999",
                str(b.get("title") or "").lower(),
            )
        )

        canon_author = aname
        if not canon_author and grouped:
            canon_author = grouped[0].get("author") or ""
        in_plex_cnt = sum(1 for b in grouped if b.get("inPlex"))
        return {
            "series": sname,
            "author": canon_author,
            "books": enrich_books_with_first_edition(grouped),
            "collections": enrich_books_with_first_edition(collections),
            "totalBooks": len(grouped),
            "inPlexCount": in_plex_cnt,
            "missingCount": max(0, len(grouped) - in_plex_cnt),
        }

    def get_author_catalogue(self, author_name: str, seed_id: str = "") -> dict[str, Any]:
        aname = author_name.strip()
        if not aname:
            raise RuntimeError("Missing author name.")

        by_id = self._search_pages(aname, max_pages=3)
        self._merge_related_releases(by_id, seed_id)

        matched: list[dict[str, Any]] = []
        for it in by_id.values():
            if not author_matches(it.get("author") or "", aname):
                continue
            it["inPlex"] = LIBRARY_INDEX.has_book(
                it.get("author", ""),
                it.get("title", ""),
                it.get("series", ""),
                it.get("seriesNum", ""),
            )
            matched.append(it)

        grouped, collections = self._group_editions(matched, prefer_series_slot=False)

        # Build distinct Series summary chips for this author
        series_buckets: dict[str, dict[str, Any]] = {}
        for b in grouped:
            raw_s = (b.get("series") or "").strip()
            sk = normalize_series_key(raw_s)
            if not sk:
                continue
            entry = series_buckets.setdefault(
                sk,
                {
                    "name": re.sub(r"\s+Series$", "", raw_s, flags=re.I).strip() or raw_s,
                    "count": 0,
                    "inPlexCount": 0,
                    "sampleId": b["id"],
                },
            )
            # Prefer shorter clean canonical display name (e.g. "Culture" over "Culture Series")
            cand_disp = re.sub(r"\s+Series$", "", raw_s, flags=re.I).strip() or raw_s
            if len(cand_disp) < len(entry["name"]):
                entry["name"] = cand_disp
            entry["count"] += 1
            if b.get("inPlex"):
                entry["inPlexCount"] += 1

        series_list = sorted(
            series_buckets.values(),
            key=lambda x: (-x["count"], x["name"].lower()),
        )

        grouped.sort(
            key=lambda b: (
                0 if normalize_series_key(b.get("series") or "") else 1,
                normalize_series_key(b.get("series") or ""),
                parse_series_num_float(b.get("seriesNum") or ""),
                b.get("year") or "9999",
                str(b.get("title") or "").lower(),
            )
        )

        in_plex_cnt = sum(1 for b in grouped if b.get("inPlex"))
        return {
            "author": aname,
            "seriesList": series_list,
            "books": enrich_books_with_first_edition(grouped),
            "collections": enrich_books_with_first_edition(collections),
            "totalBooks": len(grouped),
            "inPlexCount": in_plex_cnt,
            "missingCount": max(0, len(grouped) - in_plex_cnt),
        }

    def search(self, query: str, sort: str = "") -> list[dict[str, Any]]:
        q = query.strip()
        if not q:
            return []

        # Direct Flarum forum URL or discussion ID shortcut
        m_url = re.search(r"/d/(\d+)", q, re.I)
        if m_url or q.isdigit():
            did = m_url.group(1) if m_url else q
            detail = self.get_discussion_detail(did)
            detail.pop("contentHtml", None)
            return enrich_books_with_first_edition([detail], blocking=True) if detail else []

        params: dict[str, str] = {
            "filter[q]": q,
            "include": "firstPost,tags,user",
            "page[limit]": "32",
        }
        if sort in ("-createdAt", "-commentCount", "createdAt"):
            params["sort"] = sort

        doc = self.api_request("GET", "/api/discussions?" + urllib.parse.urlencode(params))
        return enrich_books_with_first_edition(self._parse_discussions_document(doc))

    def get_discussion_detail(self, discussion_id: str) -> dict[str, Any]:
        doc = self.api_request("GET", f"/api/discussions/{urllib.parse.quote(str(discussion_id))}")
        d = doc.get("data") or {}
        attrs = d.get("attributes") or {}
        raw_title = str(attrs.get("title") or "")
        first_post: dict[str, Any] = {}
        tags: list[str] = []
        for inc in doc.get("included") or []:
            if inc.get("type") == "posts" and (inc.get("attributes") or {}).get("number") == 1:
                first_post = inc
            elif inc.get("type") == "tags":
                tname = str((inc.get("attributes") or {}).get("name") or "")
                if tname:
                    tags.append(tname)

        fp_attrs = first_post.get("attributes") or {}
        content_html = str(fp_attrs.get("contentHtml") or "")
        meta = parse_post_metadata(raw_title, content_html)
        return {
            "id": str(d.get("id") or discussion_id),
            "slug": str(attrs.get("slug") or discussion_id),
            "rawTitle": raw_title,
            "createdAt": str(
                attrs.get("createdAt")
                or attrs.get("startTime")
                or fp_attrs.get("createdAt")
                or ""
            ),
            "board": tags[0] if tags else "",
            "firstPostId": str(first_post.get("id") or ""),
            "thanks": int(fp_attrs.get("likesCount") or 0),
            "contentHtml": content_html,
            "rawCover": meta["cover"],
            "cover": proxy_cover_url(meta["cover"]),
            **{k: v for k, v in meta.items() if k != "cover"},
        }

    def unlock_discussion(self, discussion_id: str) -> dict[str, Any]:
        detail = self.get_discussion_detail(discussion_id)
        fp_id = detail.get("firstPostId") or ""
        if not fp_id:
            raise RuntimeError(f"Discussion {discussion_id} has no first post.")

        creds = extract_unlocked_credentials(detail["contentHtml"])
        if not detail.get("hasOpenGate") or not creds["search_string"]:
            # Execute the "Say thanks" unlock action on Post #1
            self.api_request(
                "PATCH",
                f"/api/posts/{urllib.parse.quote(fp_id)}",
                payload={
                    "data": {
                        "type": "posts",
                        "id": str(fp_id),
                        "attributes": {"isLiked": True},
                    }
                },
            )
            detail = self.get_discussion_detail(discussion_id)
            creds = extract_unlocked_credentials(detail["contentHtml"])

        if not creds["search_string"]:
            raise RuntimeError(
                "Post unlocked on Flarum forum, but no Usenet search string was found in the release post."
            )

        detail["search_string"] = creds["search_string"]
        detail["archive_password"] = creds["password"]
        return detail


ABOOK = AbookClient()


def proxy_cover_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    if raw_url.startswith("http://"):
        return f"/api/cover?u={urllib.parse.quote(raw_url, safe='')}"
    return raw_url


# ---------------------------------------------------------------------------
# 2-Tier First-Edition Book Cover Resolver (Wikipedia Infobox + Open Library)
# ---------------------------------------------------------------------------

COVER_LOOKUP_UA = "PlexAudiobookFirstEditionResolver/1.2 (https://openlibrary.org)"
_EDITION_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*(?:\d{4}\s*version|unabridged|abridged|repost|retail|graphic\s*audio|\d{4}(?:/\d{4})?)\s*[\)\]]\s*",
    re.I,
)
_WIKI_DISAMBIG_RE = re.compile(
    r"\s*\((?:[^)]*\b(?:novel|book|novella|short\s+story|collection|anthology|series)\b[^)]*)\)\s*$",
    re.I,
)
_WIKI_INFOBOX_BOOK_RE = re.compile(
    r"\{\{\s*Infobox\s+(?:book|short\s+story|anthology|light\s+novel)\b",
    re.I,
)
_BAD_WIKI_IMAGE_RE = re.compile(
    r"(?:no_cover|nocover|book_template|question_book|placeholder|blank|replace_this|red_pog|\.svg(?:$|\?))",
    re.I,
)


def clean_book_lookup_title(raw_title: str) -> str:
    t = html_mod.unescape(str(raw_title or "")).strip()
    t = TRAILING_BRACE_RE.sub("", t).strip()
    t = _EDITION_NOISE_RE.sub(" ", t).strip(" -–—:")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _norm_compare_title(raw: str) -> str:
    s = html_mod.unescape(str(raw or "")).lower()
    s = re.sub(r"^(?:the|a|an)\s+", "", s.strip())
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def _titles_equivalent(candidate: str, target: str) -> bool:
    nc = _norm_compare_title(candidate)
    nt = _norm_compare_title(target)
    if not nc or not nt:
        return False
    if nc == nt:
        return True
    # Strip trailing parenthetical series labels e.g. "Chimaera (Well of Echoes)"
    if "(" in candidate:
        nc_paren = _norm_compare_title(re.sub(r"\s*\([^)]+\)\s*$", "", candidate))
        if nc_paren and len(nc_paren) >= 4 and nc_paren == nt:
            return True
    # Match main title before subtitle colon (e.g. "The Dying Citizen: How...")
    if ":" in target:
        nt_short = _norm_compare_title(target.split(":", 1)[0])
        if nt_short and len(nt_short) >= 4 and nc == nt_short:
            return True
    if ":" in candidate:
        nc_short = _norm_compare_title(candidate.split(":", 1)[0])
        if nc_short and len(nc_short) >= 4 and nc_short == nt:
            return True
    # Handle hyphenated franchise prefixes (e.g. "Star Trek - Picard - Firewall")
    if " - " in target:
        tail = _norm_compare_title(target.rsplit(" - ", 1)[-1])
        head_removed = _norm_compare_title(target.replace(" - ", " "))
        if nc == head_removed or (len(tail) >= 6 and tail in nc):
            return True
    # Tolerate minor internal article difference (e.g. "Way Between Worlds" vs "Way Between the Worlds")
    nc_no_the = [w for w in nc.split() if w != "the"]
    nt_no_the = [w for w in nt.split() if w != "the"]
    if len(nt_no_the) >= 3 and nc_no_the == nt_no_the:
        return True
    return False


def _author_surname_tokens(author: str) -> list[str]:
    primary = re.split(r"\s*(?:,|&|/|\band\b|\bwith\b)\s*", str(author or ""), flags=re.I)[0]
    toks = [t for t in normalize_author_key(primary).split() if len(t) >= 2]
    if not toks:
        return []
    # Include last token (surname) and first token if >= 3 chars (for East Asian order e.g. Cixin Liu / Liu Cixin)
    out = [toks[-1]]
    if len(toks[0]) >= 3 and toks[0] not in out:
        out.append(toks[0])
    return out


def _lookup_wikipedia_first_edition(
    author: str,
    clean_title: str,
    series: str = "",
) -> tuple[str, str]:
    surnames = _author_surname_tokens(author)
    queries: list[str] = []
    if surnames:
        queries.append(f'"{clean_title}" {surnames[0]}')
    if series:
        queries.append(f'"{clean_title}" "{series}"')
    if not queries:
        queries.append(f'"{clean_title}" novel')

    candidate_titles: list[str] = []
    for srq in queries:
        su = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
            {
                "action": "query",
                "list": "search",
                "srsearch": srq,
                "srlimit": "4",
                "format": "json",
            }
        )
        req = urllib.request.Request(su, headers={"User-Agent": COVER_LOOKUP_UA})
        with urllib.request.urlopen(req, timeout=8) as resp:
            sdata = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for h in (sdata.get("query") or {}).get("search") or []:
            pt = str(h.get("title") or "").strip()
            if pt and pt not in candidate_titles:
                candidate_titles.append(pt)
        if len(candidate_titles) >= 6:
            break

    if not candidate_titles:
        return "", ""

    pu = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
        {
            "action": "query",
            "titles": "|".join(candidate_titles[:6]),
            "prop": "pageimages|revisions",
            "piprop": "original|thumbnail",
            "pithumbsize": "600",
            "pilicense": "any",
            "rvprop": "content",
            "rvsection": "0",
            "rvslots": "main",
            "redirects": "1",
            "format": "json",
        }
    )
    preq = urllib.request.Request(pu, headers={"User-Agent": COVER_LOOKUP_UA})
    with urllib.request.urlopen(preq, timeout=9) as presp:
        pdata = json.loads(presp.read().decode("utf-8", errors="ignore"))

    pages_by_title = {
        str(p.get("title") or ""): p
        for p in ((pdata.get("query") or {}).get("pages") or {}).values()
    }
    ordered_pages = [pages_by_title[t] for t in candidate_titles if t in pages_by_title]
    for p in pages_by_title.values():
        if p not in ordered_pages:
            ordered_pages.append(p)

    ser_norm = normalize_series_key(series)
    for page in ordered_pages:
        revs = page.get("revisions") or []
        wikitext = (
            ((revs[0].get("slots") or {}).get("main") or {}).get("*")
            if revs
            else ""
        ) or ""
        if not _WIKI_INFOBOX_BOOK_RE.search(wikitext):
            continue

        raw_ptitle = str(page.get("title") or "")
        stripped_ptitle = _WIKI_DISAMBIG_RE.sub("", raw_ptitle).strip()
        ibox_name_m = re.search(r"\|\s*name\s*=\s*([^\n|{}]+)", wikitext, re.I)
        ibox_name = ibox_name_m.group(1).strip(" '\"") if ibox_name_m else ""

        if not (
            _titles_equivalent(stripped_ptitle, clean_title)
            or (ibox_name and _titles_equivalent(ibox_name, clean_title))
        ):
            continue

        wt_norm = normalize_author_key(wikitext[:2800])
        author_ok = not surnames or any(sn in wt_norm.split() for sn in surnames)
        series_ok = bool(ser_norm and len(ser_norm) >= 5 and ser_norm in wt_norm)
        if not (author_ok or series_ok):
            continue

        img_src = (
            (page.get("original") or {}).get("source")
            or (page.get("thumbnail") or {}).get("source")
            or ""
        ).strip()
        if not img_src or _BAD_WIKI_IMAGE_RE.search(img_src):
            continue
        img_src = img_src.split("?", 1)[0]
        return img_src, "Wikipedia (1st Ed.)"

    return "", ""


def _lookup_openlibrary_first_edition(
    author: str,
    clean_title: str,
    series: str = "",
) -> tuple[str, str]:
    surnames = _author_surname_tokens(author)
    ser_norm = normalize_series_key(series)

    search_attempts: list[dict[str, str]] = []
    if surnames:
        search_attempts.append({"title": clean_title, "author": surnames[0], "limit": "5"})
    if " - " in clean_title and surnames:
        search_attempts.append(
            {"title": clean_title.rsplit(" - ", 1)[-1].strip(), "author": surnames[0], "limit": "5"}
        )
    if ser_norm:
        search_attempts.append({"title": clean_title, "limit": "8"})
    elif not search_attempts:
        search_attempts.append({"title": clean_title, "limit": "5"})

    matched_doc: dict[str, Any] | None = None
    for params in search_attempts:
        qparams = {
            **params,
            "fields": "key,title,author_name,first_publish_year,cover_i,subject",
        }
        url = "https://openlibrary.org/search.json?" + urllib.parse.urlencode(qparams)
        req = urllib.request.Request(url, headers={"User-Agent": COVER_LOOKUP_UA})
        with urllib.request.urlopen(req, timeout=9) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))

        fallback_doc: dict[str, Any] | None = None
        for d in data.get("docs") or []:
            dt_title = str(d.get("title") or "")
            if re.match(r"^(?:summary|study\s+guide|analysis)\s+of\b", dt_title, re.I):
                continue
            if not _titles_equivalent(dt_title, clean_title):
                continue
            doc_authors = " ".join(normalize_author_key(a) for a in (d.get("author_name") or []))
            auth_ok = not surnames or any(sn in doc_authors.split() for sn in surnames)
            subj_blob = normalize_series_key(" ".join(str(x) for x in (d.get("subject") or [])[:25]))
            ser_ok = bool(ser_norm and len(ser_norm) >= 5 and ser_norm in subj_blob)
            if auth_ok or ("author" not in params and ser_ok):
                if d.get("cover_i"):
                    matched_doc = d
                    break
                if fallback_doc is None:
                    fallback_doc = d
        if not matched_doc and fallback_doc is not None:
            matched_doc = fallback_doc
        if matched_doc:
            break

    if not matched_doc or not matched_doc.get("key"):
        return "", ""

    wkey = str(matched_doc["key"])
    first_pub = int(matched_doc.get("first_publish_year") or 0)
    min_valid_yr = max(1800, first_pub - 1) if first_pub else 1800

    ed_url = f"https://openlibrary.org{wkey}/editions.json?limit=80"
    ereq = urllib.request.Request(ed_url, headers={"User-Agent": COVER_LOOKUP_UA})
    candidates: list[tuple[int, int, int, int]] = []
    try:
        with urllib.request.urlopen(ereq, timeout=9) as eresp:
            edata = json.loads(eresp.read().decode("utf-8", errors="ignore"))
        for ent in edata.get("entries") or []:
            covs = [c for c in (ent.get("covers") or []) if isinstance(c, int) and c > 0]
            if not covs:
                continue
            fmt = str(ent.get("physical_format") or "").lower()
            if re.search(r"audio|cd|mp3|cassette", fmt):
                continue
            langs = [str((l or {}).get("key") or "") for l in (ent.get("languages") or [])]
            non_eng = 1 if (langs and not any(l.endswith("/eng") for l in langs)) else 0
            pdate = str(ent.get("publish_date") or "")
            ym = re.search(r"\b(18\d{2}|19\d{2}|20\d{2})\b", pdate)
            eyr = int(ym.group(1)) if ym else 9998
            if eyr < min_valid_yr:
                eyr = 9998
            fmt_rank = 0 if "hardcover" in fmt or "hardback" in fmt else (1 if "paperback" in fmt else 2)
            candidates.append((non_eng, eyr, fmt_rank, covs[0]))
    except Exception:
        pass

    if candidates:
        candidates.sort()
        _, best_yr, _, best_cid = candidates[0]
        lbl = f"Open Library ({best_yr} Ed.)" if best_yr < 9000 else "Open Library (Print Ed.)"
        return f"https://covers.openlibrary.org/b/id/{best_cid}-L.jpg?default=false", lbl

    fallback_cid = matched_doc.get("cover_i")
    if isinstance(fallback_cid, int) and fallback_cid > 0:
        lbl = f"Open Library ({first_pub} Ed.)" if first_pub else "Open Library"
        return f"https://covers.openlibrary.org/b/id/{fallback_cid}-L.jpg?default=false", lbl

    return "", ""


class FirstEditionCoverResolver:
    NEG_TTL = 7 * 86400

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cache: dict[str, dict[str, Any]] = {}
        self._inflight: set[str] = set()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
        self._load()

    def _load(self) -> None:
        if FIRST_ED_CACHE_FILE.exists():
            try:
                raw = json.loads(FIRST_ED_CACHE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._cache = raw
            except Exception:
                pass

    def _save(self) -> None:
        with self._lock:
            tmp = FIRST_ED_CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._cache, indent=2), encoding="utf-8")
            tmp.replace(FIRST_ED_CACHE_FILE)

    @staticmethod
    def make_key(author: str, title: str) -> str:
        ct = clean_book_lookup_title(title)
        return f"{normalize_author_key(author)}::{_norm_compare_title(ct)}"

    def get_cached(self, author: str, title: str) -> dict[str, str] | None:
        k = self.make_key(author, title)
        if k.endswith("::"):
            return {"url": "", "source": ""}
        with self._lock:
            ent = self._cache.get(k)
            if not ent:
                return None
            if not ent.get("url") and time.time() - float(ent.get("ts") or 0) > self.NEG_TTL:
                return None
            return {"url": str(ent.get("url") or ""), "source": str(ent.get("source") or "")}

    def resolve(self, author: str, title: str, series: str = "") -> dict[str, str]:
        cached = self.get_cached(author, title)
        if cached is not None:
            return cached

        ct = clean_book_lookup_title(title)
        k = self.make_key(author, title)
        if not ct or len(ct) < 2:
            return {"url": "", "source": ""}

        url, source = "", ""
        try:
            url, source = _lookup_wikipedia_first_edition(author, ct, series=series)
        except Exception:
            pass

        if not url:
            try:
                url, source = _lookup_openlibrary_first_edition(author, ct, series=series)
            except Exception:
                pass

        with self._lock:
            self._cache[k] = {"url": url, "source": source, "ts": time.time()}
            self._save()
        return {"url": url, "source": source}

    def warm_async(self, books: list[dict[str, Any]]) -> None:
        for b in books:
            author = str(b.get("author") or "").strip()
            title = str(b.get("title") or "").strip()
            series = str(b.get("series") or "").strip()
            if not title or b.get("isCollection"):
                continue
            if self.get_cached(author, title) is not None:
                continue
            k = self.make_key(author, title)
            with self._lock:
                if k in self._inflight:
                    continue
                self._inflight.add(k)

            def _task(a: str = author, t: str = title, s: str = series, key: str = k) -> None:
                try:
                    self.resolve(a, t, series=s)
                finally:
                    with self._lock:
                        self._inflight.discard(key)

            self._pool.submit(_task)

    def fetch_cover_bytes(self, author: str, title: str, series: str = "") -> tuple[bytes, str]:
        res = self.resolve(author, title, series=series)
        url = res.get("url") or ""
        if not url:
            return b"", ""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": COVER_LOOKUP_UA})
            with urllib.request.urlopen(req, timeout=12) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                data = resp.read(10 * 1024 * 1024)
            if ctype.startswith("image/") and len(data) > 2048:
                return data, res.get("source") or "First Edition"
        except Exception:
            pass
        return b"", ""


FIRST_ED_COVERS = FirstEditionCoverResolver()


def enrich_books_with_first_edition(
    items: list[dict[str, Any]],
    blocking: bool = False,
) -> list[dict[str, Any]]:
    uncached: list[dict[str, Any]] = []
    for it in items:
        orig_cov = str(it.get("audiobookCover") or it.get("cover") or "")
        it["audiobookCover"] = orig_cov
        if it.get("isCollection"):
            it.setdefault("firstEditionCover", "")
            it.setdefault("firstEditionSource", "")
            continue
        author = str(it.get("author") or "")
        title = str(it.get("title") or "")
        series = str(it.get("series") or "")
        cached = (
            FIRST_ED_COVERS.resolve(author, title, series=series)
            if blocking
            else FIRST_ED_COVERS.get_cached(author, title)
        )
        if cached is not None:
            fe_url = proxy_cover_url(cached["url"]) if cached["url"] else ""
            it["firstEditionCover"] = fe_url
            it["firstEditionSource"] = cached["source"] if fe_url else ""
            it["firstEditionPending"] = False
            if fe_url:
                it["cover"] = fe_url
        else:
            it["firstEditionCover"] = ""
            it["firstEditionSource"] = ""
            it["firstEditionPending"] = True
            uncached.append(it)

    if uncached and not blocking:
        FIRST_ED_COVERS.warm_async(uncached)
    return items


# ---------------------------------------------------------------------------
# 3-Tier Usenet Search String -> NZB Resolver
# ---------------------------------------------------------------------------

def _is_valid_nzb_bytes(data: bytes) -> bool:
    if not data or len(data) < 120:
        return False
    try:
        root = ET.fromstring(data)
        return root.tag.lower().endswith("nzb") and any(
            el.tag.lower().endswith("file") for el in root.iter()
        )
    except Exception:
        return False


def inject_nzb_password(nzb_bytes: bytes, password: str) -> bytes:
    if not password:
        return nzb_bytes
    try:
        ET.register_namespace("", "http://www.newzbin.com/DTD/2003/nzb")
        root = ET.fromstring(nzb_bytes)
        ns_match = re.match(r"^\{([^}]+)\}", root.tag)
        ns = f"{{{ns_match.group(1)}}}" if ns_match else ""
        head = root.find(f"{ns}head")
        if head is None:
            head = ET.Element(f"{ns}head")
            root.insert(0, head)
        for existing in list(head.findall(f"{ns}meta")):
            if existing.attrib.get("type", "").lower() == "password":
                head.remove(existing)
        meta = ET.SubElement(head, f"{ns}meta", {"type": "password"})
        meta.text = password
        out = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        return out
    except Exception:
        return nzb_bytes


_SITE_PREFIX_TOKEN_RE = re.compile(
    r"^(?:pw[:\s]+)?(?:www\.)?[a-z0-9\-]+\.(?:ws|link|to|club|org|net|com|info)\s*[-~:|/]+\s*(.+)$",
    re.I,
)
_NZB_SUBJECT_PW_RE = re.compile(
    r"\bPW[:\s]+[\"']?([A-Za-z0-9._\-]{4,40})[\"']?(?=\s+[~:\-\[\"'()]|\s|$)",
    re.I,
)


def _is_unique_usenet_token(tok: str) -> bool:
    t = tok.strip()
    if len(t) < 7 or " " in t:
        return False
    if re.search(r"\d", t):
        return True
    if re.search(r"[-_]", t) and len(t) >= 8:
        return True
    if re.search(r"[a-z]", t) and re.search(r"[A-Z]", t) and len(t) >= 8:
        return True
    return len(t) >= 14


def _candidate_queries(raw_search: str) -> list[str]:
    queries: list[str] = []

    def _push(val: str) -> None:
        v = val.strip()
        if v and v not in queries:
            queries.append(v)

    raw_clean = raw_search.strip()
    cleaned = re.sub(r"^\([^)]+\)\s*", "", raw_clean).strip(" ,\"'")

    m_pref = _SITE_PREFIX_TOKEN_RE.match(cleaned)
    if m_pref:
        tail = m_pref.group(1).strip(" ,\"'[]()")
        if _is_unique_usenet_token(tail):
            _push(tail)

    for sep in ("~", " - "):
        if sep in cleaned:
            rhs = cleaned.rsplit(sep, 1)[-1].strip(" ,\"'[]()")
            if _is_unique_usenet_token(rhs):
                _push(rhs)

    for q in re.findall(r'"([^"]{6,})"', raw_clean):
        _push(q.strip(" ,"))

    if "~" in cleaned:
        no_tilde = re.sub(r"\s*~\s*", " ", cleaned).strip()
        _push(no_tilde)

    _push(cleaned)
    _push(raw_clean)
    return queries


def _nntp_token_sets(raw_search: str) -> list[list[str]]:
    cleaned = re.sub(r"^\([^)]+\)\s*", "", raw_search.strip()).lower()
    toks = [t for t in re.split(r'[\s~"\'`\[\]()]+', cleaned) if len(t) >= 2]
    out: list[list[str]] = []
    if len(toks) >= 2 and sum(len(t) for t in toks) >= 10:
        out.append(toks)
    return out


def _nntp_subject_matches(subj_low: str, needles: list[str], token_sets: list[list[str]]) -> bool:
    if any(nd in subj_low for nd in needles):
        return True
    for tset in token_sets:
        if all(tok in subj_low for tok in tset):
            return True
    return False


def infer_nzb_subject_password(nzb_bytes: bytes) -> str:
    """Infer legacy archive password embedded in Usenet subjects (e.g. `PW forum.ws ~ "Token.rar"`)."""
    if not nzb_bytes:
        return ""
    try:
        root = ET.fromstring(nzb_bytes)
        for el in root.iter():
            if el.tag.lower().endswith("file"):
                subj = el.attrib.get("subject") or ""
                m = _NZB_SUBJECT_PW_RE.search(subj)
                if m:
                    cand = m.group(1).strip(" .\"'")
                    if cand and cand.lower() not in ("none", "no", "yenc", "par2", "rar", "mp3", "m4b"):
                        return cand
    except Exception:
        pass
    return ""


def _remaining_timeout(default_timeout: float, deadline: float | None) -> float:
    if deadline is None:
        return max(1.0, float(default_timeout))
    rem = deadline - time.monotonic()
    if rem <= 0.05:
        raise TimeoutError("NZB resolution timeout budget exhausted")
    return max(0.5, min(float(default_timeout), rem))


def _urlopen_with_retry(
    req_or_url: Any,
    *,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    retries: int = 2,
    backoff: float = 0.4,
    deadline: float | None = None,
    sleep_fn: Any = time.sleep,
) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(max(0, int(retries)) + 1):
        eff_timeout = _remaining_timeout(timeout, deadline)
        try:
            with urllib.request.urlopen(req_or_url, timeout=eff_timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                last_exc = exc
                delay = min(10.0, max(0.0, backoff * (2 ** attempt)))
                ra = getattr(exc, "headers", None).get("Retry-After") if getattr(exc, "headers", None) else None
                if ra:
                    try:
                        delay = min(10.0, max(0.0, float(str(ra).strip())))
                    except ValueError:
                        pass
                try:
                    exc.close()
                except Exception:
                    pass
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= delay + 0.2:
                        raise TimeoutError("NZB resolution timeout budget exhausted during retry backoff") from exc
                if delay > 0:
                    sleep_fn(delay)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
            if attempt < retries:
                last_exc = exc
                delay = min(10.0, max(0.0, backoff * (2 ** attempt)))
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= delay + 0.2:
                        raise TimeoutError("NZB resolution timeout budget exhausted during retry backoff") from exc
                if delay > 0:
                    sleep_fn(delay)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _rank_nzbindex_items(items: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    q_low = (query or "").strip().lower()
    valid = [it for it in items if isinstance(it, dict) and it.get("id") and int(it.get("size") or 0) > 32768]

    def _key(it: dict[str, Any]) -> tuple[int, int, int, str]:
        name_low = str(it.get("name") or "").lower()
        exact = 1 if (q_low and q_low in name_low) else 0
        m4b = 1 if ("m4b" in name_low or "audiobook" in name_low) else 0
        size = int(it.get("size") or 0)
        return (exact, m4b, size, str(it.get("id") or ""))

    return sorted(valid, key=_key, reverse=True)


def _resolve_via_nzbindex(search_string: str, *, deadline: float | None = None) -> tuple[bytes | None, str]:
    for q in _candidate_queries(search_string):
        url = "https://nzbindex.com/api/search?" + urllib.parse.urlencode(
            {"q": q, "sort": "sizedesc", "max": "25"}
        )
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        raw = _urlopen_with_retry(req, timeout=HTTP_TIMEOUT_SECONDS, retries=2, deadline=deadline)
        payload = json.loads(raw.decode("utf-8", errors="ignore"))
        items = ((payload.get("data") or {}).get("content")) or []
        ranked = _rank_nzbindex_items(items, q)
        if not ranked:
            continue
        q_low = q.lower()
        matching_ids = [
            str(it["id"])
            for it in ranked
            if q_low in str(it.get("name") or "").lower()
        ] or [str(ranked[0]["id"])]
        matching_ids = matching_ids[:10]

        if len(matching_ids) == 1:
            dl_url = f"https://nzbindex.com/download/{urllib.parse.quote(matching_ids[0])}.nzb"
        else:
            dl_url = f"https://nzbindex.com/download?ids={urllib.parse.quote(','.join(matching_ids))}"

        dreq = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
        nzb_bytes = _urlopen_with_retry(dreq, timeout=max(HTTP_TIMEOUT_SECONDS, 18.0), retries=1, deadline=deadline)
        if _is_valid_nzb_bytes(nzb_bytes):
            return nzb_bytes, "NZBIndex"
    return None, ""


def _resolve_via_binsearch(search_string: str, *, deadline: float | None = None) -> tuple[bytes | None, str]:
    for q in _candidate_queries(search_string):
        url = "https://binsearch.info/search?" + urllib.parse.urlencode({"q": q})
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        html = _urlopen_with_retry(req, timeout=HTTP_TIMEOUT_SECONDS, retries=2, deadline=deadline).decode("utf-8", errors="ignore")
        ids = re.findall(r'<input[^>]*type="checkbox"[^>]*name="([^"]+)"', html)
        if not ids:
            continue
        params = [(cid, "on") for cid in ids[:10]]
        dl_url = "https://binsearch.info/nzb?" + urllib.parse.urlencode(params)
        dreq = urllib.request.Request(dl_url, headers={"User-Agent": "Mozilla/5.0"})
        nzb_bytes = _urlopen_with_retry(dreq, timeout=max(HTTP_TIMEOUT_SECONDS, 18.0), retries=1, deadline=deadline)
        if _is_valid_nzb_bytes(nzb_bytes):
            return nzb_bytes, "Binsearch"
    return None, ""


class MiniNNTP:
    """Zero-dependency SSL NNTP client for high-speed date binary search & XOVER scanning."""

    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        use_ssl: bool = True,
        timeout: float = 18.0,
    ) -> None:
        eff_timeout = max(0.5, float(timeout))
        raw = socket.create_connection((host, port), timeout=eff_timeout)
        try:
            if use_ssl:
                ctx = ssl.create_default_context()
                self.sock: socket.socket = ctx.wrap_socket(raw, server_hostname=host)
            else:
                self.sock = raw
            self.sock.settimeout(eff_timeout)
            self.f = self.sock.makefile("rb")
            banner = self.readline()
            if not banner.startswith(("200", "201")):
                raise RuntimeError(f"NNTP banner error: {banner}")
            if user:
                r1 = self.cmd(f"AUTHINFO USER {user}")
                if r1.startswith("381"):
                    r2 = self.cmd(f"AUTHINFO PASS {password}")
                    if not r2.startswith("281"):
                        raise RuntimeError("NNTP authentication failed.")
        except Exception:
            try:
                raw.close()
            except Exception:
                pass
            raise

    def readline_raw(self) -> bytes:
        return self.f.readline()

    def readline(self) -> str:
        return self.readline_raw().decode("latin1", errors="replace").rstrip("\r\n")

    def cmd(self, line: str) -> str:
        self.sock.sendall((line + "\r\n").encode("latin1"))
        return self.readline()

    def group(self, name: str) -> tuple[int, int, int]:
        r = self.cmd(f"GROUP {name}")
        if not r.startswith("211"):
            raise RuntimeError(f"GROUP {name} failed: {r}")
        parts = r.split()
        return int(parts[1]), int(parts[2]), int(parts[3])

    def xover(self, lo: int, hi: int) -> list[list[str]]:
        if hi < lo:
            return []
        r = self.cmd(f"XOVER {lo}-{hi}")
        if not r.startswith("224"):
            return []
        rows: list[list[str]] = []
        while True:
            raw = self.readline_raw()
            if not raw:
                break
            line = raw.decode("latin1", errors="replace").rstrip("\r\n")
            if line == ".":
                break
            if line.startswith(".."):
                line = line[1:]
            cols = line.split("\t")
            if len(cols) >= 7:
                rows.append(cols)
        return rows

    def close(self) -> None:
        try:
            self.cmd("QUIT")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


def _parse_nntp_ts(date_hdr: str) -> float | None:
    if not date_hdr:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(date_hdr)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.timestamp()
    except Exception:
        return None


def _bsearch_article_by_ts(client: MiniNNTP, first: int, last: int, target_ts: float) -> int:
    lo, hi = first, last
    steps = 0
    while lo < hi and steps < 32:
        mid = (lo + hi) // 2
        steps += 1
        ts = None
        for radius in (20, 250, 2500, 15000):
            rows = client.xover(max(first, mid - radius), min(last, mid + radius))
            for r in rows:
                ts = _parse_nntp_ts(r[3])
                if ts is not None:
                    break
            if ts is not None:
                break
        if ts is None:
            lo = min(hi, mid + 15001)
            continue
        if ts < target_ts:
            lo = mid + 1
        else:
            hi = mid
    return max(first, min(last, lo))


_YENC_SEG_RE = re.compile(r"\((\d{1,5})/(\d{1,5})\)\s*(?:\d+\s*)?$")


def _xml_attr(val: str) -> str:
    return xml_escape(str(val), {'"': "&quot;", "'": "&apos;"})


def _synthesize_nzb_from_xover(group: str, hits: list[list[str]], password: str = "") -> bytes:
    files_map: dict[str, dict[str, Any]] = {}
    for cols in hits:
        subj = cols[1].strip()
        poster = cols[2].strip() or "poster@usenet"
        ts = int(_parse_nntp_ts(cols[3]) or time.time())
        msgid = cols[4].strip().lstrip("<").rstrip(">")
        try:
            nbytes = int(cols[6].strip() or "0")
        except ValueError:
            nbytes = 500000
        if not msgid:
            continue

        seg_num = 1
        file_key = subj
        m_seg = _YENC_SEG_RE.search(subj)
        if m_seg:
            seg_num = max(1, int(m_seg.group(1)))
            total_segs = m_seg.group(2)
            file_key = subj[:m_seg.start()].strip() + f" (1/{total_segs})"

        entry = files_map.setdefault(
            file_key,
            {"subject": file_key, "poster": poster, "date": ts, "segments": {}},
        )
        if ts > entry["date"]:
            entry["date"] = ts
        entry["segments"][seg_num] = (nbytes, msgid)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE nzb PUBLIC "-//newzBin//DTD NZB 1.1//EN" "http://www.newzbin.com/DTD/2003/nzb/nzb-1.1.dtd">',
        '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">',
        "  <head>",
    ]
    if password:
        lines.append(f'    <meta type="password">{xml_escape(password)}</meta>')
    lines.append("  </head>")

    for fk in sorted(files_map.keys()):
        fobj = files_map[fk]
        if not fobj["segments"]:
            continue
        lines.append(
            f'  <file poster="{_xml_attr(fobj["poster"])}" '
            f'date="{fobj["date"]}" subject="{_xml_attr(fobj["subject"])}">'
        )
        lines.append(f"    <groups><group>{xml_escape(group)}</group></groups>")
        lines.append("    <segments>")
        for snum in sorted(fobj["segments"].keys()):
            nb, mid = fobj["segments"][snum]
            lines.append(f'      <segment bytes="{nb}" number="{snum}">{xml_escape(mid)}</segment>')
        lines.append("    </segments>")
        lines.append("  </file>")

    lines.append("</nzb>")
    return "\n".join(lines).encode("utf-8")


def _resolve_via_direct_nntp(
    search_string: str,
    created_at_iso: str,
    password: str = "",
    *,
    deadline: float | None = None,
) -> tuple[bytes | None, str]:
    cfg = get_sab_and_nntp_config()
    host = cfg["nntp_host"]
    port = cfg["nntp_port"]
    user = cfg["nntp_user"]
    pw = cfg["nntp_pass"]
    use_ssl = cfg["nntp_ssl"]
    if not host or not user:
        return None, ""

    try:
        if created_at_iso:
            dt_obj = dt.datetime.fromisoformat(created_at_iso.replace("Z", "+00:00"))
            if dt_obj.tzinfo is None:
                dt_obj = dt_obj.replace(tzinfo=dt.timezone.utc)
            base_ts = dt_obj.timestamp()
        else:
            base_ts = time.time()
    except Exception:
        base_ts = time.time()

    needles = [q.lower() for q in _candidate_queries(search_string)]
    token_sets = _nntp_token_sets(search_string)

    for grp in NNTP_GROUPS:
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("Direct NNTP timeout budget exhausted")
        ctrl: MiniNNTP | None = None
        try:
            ctrl = MiniNNTP(host, port, user, pw, use_ssl=use_ssl, timeout=_remaining_timeout(18.0, deadline))
            _, first, last = ctrl.group(grp)
            center = _bsearch_article_by_ts(ctrl, first, last, base_ts)
            ctrl.close()
            ctrl = None

            windows: list[list[tuple[int, int]]] = [
                [(max(first, center - 35000), min(last, center + 35000))]
            ]
            if grp in ("alt.binaries.mp3.abooks", "alt.binaries.mp3.audiobooks"):
                wings: list[tuple[int, int]] = []
                if center - 35001 >= first:
                    wings.append((max(first, center - 360000), center - 35001))
                if center + 35001 <= last:
                    wings.append((center + 35001, min(last, center + 120000)))
                if wings:
                    windows.append(wings)

            for span_list in windows:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("Direct NNTP timeout budget exhausted")
                worker_slices: list[tuple[int, int]] = []
                for s_lo, s_hi in span_list:
                    if s_hi < s_lo:
                        continue
                    total = s_hi - s_lo + 1
                    n_workers = min(6, max(1, (total + 7999) // 8000))
                    step = (total + n_workers - 1) // n_workers
                    for pos in range(s_lo, s_hi + 1, step):
                        worker_slices.append((pos, min(s_hi, pos + step - 1)))

                if not worker_slices:
                    continue

                def _scan_slice(rng: tuple[int, int]) -> list[list[str]]:
                    if deadline is not None and time.monotonic() >= deadline:
                        return []
                    w = MiniNNTP(host, port, user, pw, use_ssl=use_ssl, timeout=_remaining_timeout(18.0, deadline))
                    try:
                        w.group(grp)
                        out: list[list[str]] = []
                        for sub_lo in range(rng[0], rng[1] + 1, 10000):
                            if deadline is not None and time.monotonic() >= deadline:
                                break
                            sub_hi = min(rng[1], sub_lo + 9999)
                            for r in w.xover(sub_lo, sub_hi):
                                if _nntp_subject_matches(r[1].lower(), needles, token_sets):
                                    out.append(r)
                        return out
                    finally:
                        w.close()

                hits: list[list[str]] = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(worker_slices))) as pool:
                    for part_hits in pool.map(_scan_slice, worker_slices):
                        hits.extend(part_hits)

                if hits:
                    nzb_bytes = _synthesize_nzb_from_xover(grp, hits, password=password)
                    if _is_valid_nzb_bytes(nzb_bytes):
                        return nzb_bytes, f"Direct NNTP ({grp})"
        except TimeoutError:
            raise
        except Exception as exc:
            print(f"[NNTP WARN] {grp}: {exc}", file=sys.stderr)
        finally:
            if ctrl:
                ctrl.close()

    return None, ""


def _score_prowlarr_hit(hit: dict[str, Any], author: str, title: str) -> tuple[float, int, int, str]:
    """Score Tier 4 Prowlarr audiobook hits with deterministic tie-breakers."""
    raw_t = str(hit.get("title") or "")
    low_t = raw_t.lower()
    htitle_norm = normalize_author_key(raw_t)
    htokens = set(htitle_norm.split())
    surnames = _author_surname_tokens(author)
    ctitle = clean_book_lookup_title(title)
    t_words = [w for w in _norm_compare_title(ctitle).split() if len(w) >= 3]

    score = 0.0
    if re.search(r"\bm4b\b|\bchaptered\b", low_t):
        score += 120.0
    elif re.search(r"\b(?:mp3|m4a|flac|opus)\b", low_t):
        score += 40.0
    if "unabridged" in low_t:
        score += 45.0
    elif "abridged" in low_t:
        score -= 80.0
    if re.search(r"\bsample\b", low_t):
        score -= 100.0
    if surnames and any(sn in htokens for sn in surnames):
        score += 60.0
    if t_words:
        matched_words = sum(1 for tw in t_words if tw in htokens)
        score += (matched_words / len(t_words)) * 100.0
    grabs = max(0, int(hit.get("grabs") or 0))
    score += min(grabs, 500) * 1.5
    size = max(0, int(hit.get("size") or 0))
    if 50 * 1024 * 1024 <= size <= 4 * 1024 * 1024 * 1024:
        score += 40.0
    elif size > 4 * 1024 * 1024 * 1024:
        score += 15.0
    return (round(score, 4), grabs, size, raw_t.lower())


def _rank_prowlarr_hits(hits: list[dict[str, Any]], author: str, title: str) -> list[dict[str, Any]]:
    ebook_noise_re = re.compile(r"\b(?:epub|mobi|azw3?|pdf|ebook|cbr|cbz)\b", re.I)
    ctitle = clean_book_lookup_title(title)
    surnames = _author_surname_tokens(author)
    t_words = [w for w in _norm_compare_title(ctitle).split() if len(w) >= 3]
    eligible: list[dict[str, Any]] = []
    for h in hits:
        if not isinstance(h, dict):
            continue
        if str(h.get("protocol") or "").lower() != "usenet":
            continue
        if int(h.get("size") or 0) < 12 * 1024 * 1024:
            continue
        raw_t = str(h.get("title") or "")
        if ebook_noise_re.search(raw_t):
            continue
        htitle_norm = normalize_author_key(raw_t)
        htokens = htitle_norm.split()
        if surnames and not any(sn in htokens for sn in surnames):
            continue
        if t_words and not all(tw in htokens for tw in t_words):
            continue
        eligible.append(h)
    return sorted(eligible, key=lambda h: _score_prowlarr_hit(h, author, title), reverse=True)


def _resolve_via_prowlarr(
    search_string: str,
    author: str = "",
    title: str = "",
    *,
    deadline: float | None = None,
) -> tuple[bytes | None, str]:
    """Tier 4: Search local Prowlarr Newznab indexers by Usenet token, then by Audiobook metadata (cat 3030)."""
    pcfg = get_prowlarr_config()
    purl = pcfg["url"]
    pkey = pcfg["api_key"]
    if not purl or not pkey:
        return None, ""

    def _query_prowlarr(q: str, cats: list[int] | None = None) -> list[dict[str, Any]]:
        params: list[tuple[str, str]] = [("query", q), ("type", "search")]
        for c in cats or []:
            params.append(("categories", str(c)))
        req = urllib.request.Request(
            f"{purl}/api/v1/search?" + urllib.parse.urlencode(params),
            headers={"X-Api-Key": pkey, "Accept": "application/json"},
        )
        raw = _urlopen_with_retry(req, timeout=max(HTTP_TIMEOUT_SECONDS, 18.0), retries=1, deadline=deadline)
        data = json.loads(raw.decode("utf-8", errors="ignore"))
        return data if isinstance(data, list) else []

    def _download_prowlarr_hit(hit: dict[str, Any], label_suffix: str = "") -> tuple[bytes | None, str]:
        dl = str(hit.get("downloadUrl") or "").strip()
        if not dl:
            return None, ""
        req = urllib.request.Request(dl, headers={"X-Api-Key": pkey, "User-Agent": "Mozilla/5.0"})
        nzb_bytes = _urlopen_with_retry(req, timeout=max(HTTP_TIMEOUT_SECONDS, 20.0), retries=1, deadline=deadline)
        if _is_valid_nzb_bytes(nzb_bytes):
            idx_name = str(hit.get("indexer") or "Newznab")
            return nzb_bytes, f"Prowlarr/{idx_name}{label_suffix}"
        return None, ""

    for q in _candidate_queries(search_string)[:3]:
        if len(q) < 7:
            continue
        token_hits = [
            h
            for h in _query_prowlarr(q)
            if isinstance(h, dict)
            and str(h.get("protocol") or "").lower() == "usenet"
            and int(h.get("size") or 0) >= 5 * 1024 * 1024
        ]
        token_hits.sort(
            key=lambda h: (
                1 if "m4b" in str(h.get("title") or "").lower() else 0,
                int(h.get("grabs") or 0),
                int(h.get("size") or 0),
                str(h.get("title") or "").lower(),
            ),
            reverse=True,
        )
        for hit in token_hits:
            nzb, src = _download_prowlarr_hit(hit)
            if nzb:
                return nzb, src

    ctitle = clean_book_lookup_title(title)
    surnames = _author_surname_tokens(author)
    if ctitle and len(ctitle) >= 3 and surnames:
        hits = _query_prowlarr(f"{author} {ctitle}".strip(), cats=[3030])
        for hit in _rank_prowlarr_hits(hits, author, title):
            nzb, src = _download_prowlarr_hit(hit, " [Audiobook Match]")
            if nzb:
                return nzb, src

    return None, ""


def resolve_search_string_to_nzb(
    search_string: str,
    created_at_iso: str,
    password: str = "",
    author: str = "",
    title: str = "",
    *,
    total_timeout: float | None = None,
    tier_timeout: float | None = None,
) -> tuple[bytes, str, str]:
    overall_budget = max(1.0, float(NZB_TOTAL_TIMEOUT_SECONDS if total_timeout is None else total_timeout))
    per_tier_budget = max(1.0, float(NZB_TIER_TIMEOUT_SECONDS if tier_timeout is None else tier_timeout))
    overall_deadline = time.monotonic() + overall_budget
    errors: list[str] = []

    def _tier_deadline() -> float:
        return min(overall_deadline, time.monotonic() + per_tier_budget)

    tiers = [
        ("NZBIndex", lambda dl: _resolve_via_nzbindex(search_string, deadline=dl)),
        ("Binsearch", lambda dl: _resolve_via_binsearch(search_string, deadline=dl)),
        ("Direct NNTP", lambda dl: _resolve_via_direct_nntp(search_string, created_at_iso, password, deadline=dl)),
        ("Prowlarr", lambda dl: _resolve_via_prowlarr(search_string, author=author, title=title, deadline=dl)),
    ]
    for name, fn in tiers:
        if time.monotonic() >= overall_deadline:
            errors.append(f"{name}: skipped (overall timeout budget exhausted)")
            continue
        tdl = _tier_deadline()
        try:
            nzb_bytes, source = fn(tdl)
            if nzb_bytes and _is_valid_nzb_bytes(nzb_bytes):
                eff_pw = password or infer_nzb_subject_password(nzb_bytes)
                return inject_nzb_password(nzb_bytes, eff_pw), source, eff_pw
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    err_tail = f" ({'; '.join(errors)})" if errors else ""
    raise RuntimeError(
        f"Could not locate Usenet articles for search token '{search_string}' across NZBIndex, Binsearch, Direct NNTP, or Prowlarr{err_tail}."
    )


# ---------------------------------------------------------------------------
# SABnzbd Integration & Post-Download Plex Audiobook Organizer
# ---------------------------------------------------------------------------

def submit_nzb_to_sabnzbd(nzb_bytes: bytes, nzb_filename: str, password: str = "") -> str:
    cfg = get_sab_and_nntp_config()
    api_key = cfg["sab_api_key"]
    if not api_key:
        raise RuntimeError("SABnzbd API key not configured.")

    boundary = f"----PlexAudiobookBoundary{secrets.token_hex(12)}"
    safe_name = re.sub(r'["\r\n]+', "", nzb_filename)
    if not safe_name.lower().endswith(".nzb"):
        safe_name += ".nzb"

    parts: list[bytes] = []

    def _add_field(name: str, val: str) -> None:
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        parts.append(f"{val}\r\n".encode("utf-8"))

    _add_field("mode", "addfile")
    _add_field("output", "json")
    _add_field("apikey", api_key)
    _add_field("cat", SABNZBD_CATEGORY)
    _add_field("priority", SABNZBD_PRIORITY)
    _add_field("nzbname", safe_name)
    if password:
        _add_field("password", password)

    parts.append(f"--{boundary}\r\n".encode("utf-8"))
    parts.append(
        f'Content-Disposition: form-data; name="name"; filename="{safe_name}"\r\n'.encode("utf-8")
    )
    parts.append(b"Content-Type: application/x-nzb\r\n\r\n")
    parts.append(nzb_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        f"{SABNZBD_URL}/api",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode("utf-8"))

    nzo_ids = res.get("nzo_ids") or []
    if not res.get("status") or not nzo_ids:
        raise RuntimeError(f"SABnzbd rejected NZB submission: {res}")
    return str(nzo_ids[0])


def sab_api_get(mode: str, extra: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = get_sab_and_nntp_config()
    params = {"mode": mode, "output": "json", "apikey": cfg["sab_api_key"]}
    if extra:
        params.update(extra)
    url = f"{SABNZBD_URL}/api?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=12) as resp:
        return json.loads(resp.read().decode("utf-8"))


def map_sab_path_to_host(sab_path: str) -> Path:
    p = str(sab_path or "").strip()
    for prefix, host_prefix in SAB_PATH_MAPPINGS:
        if p.startswith(prefix):
            return Path(host_prefix + p[len(prefix):])
        if p == prefix.rstrip("/"):
            return Path(host_prefix.rstrip("/"))
    return Path(p)


def format_series_collection_title(series_name: str) -> str:
    base = re.sub(r"\s+series\s*$", "", str(series_name or "").strip(), flags=re.I).strip()
    return f"{base} Series" if base else ""


def format_duration_seconds(seconds: float | None) -> str:
    if seconds is None or seconds <= 0:
        return ""
    total = int(round(float(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins:02d}m"
    if mins > 0:
        return f"{mins}m {secs:02d}s"
    return f"{secs}s"


def _iter_mp4_boxes(fh: Any, start: int, end: int, max_boxes: int = 256):
    pos = start
    seen = 0
    while pos + 8 <= end and seen < max_boxes:
        seen += 1
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, btype = struct.unpack(">I4s", hdr)
        hdr_len = 8
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            hdr_len = 16
        elif size == 0:
            size = end - pos
        if size < hdr_len or pos + size > end:
            break
        yield btype, pos + hdr_len, pos + size
        pos += size


def _parse_m4b_atoms(audio_path: Path) -> dict[str, Any]:
    """Pure-Python ISO BMFF/M4B parser extracting mvhd duration and Nero chpl chapter markers."""
    out: dict[str, Any] = {"durationSeconds": 0.0, "chapters": [], "chapterCount": 0}
    if not audio_path or not audio_path.is_file():
        return out
    try:
        file_size = audio_path.stat().st_size
        if file_size < 16:
            return out
        duration_sec = 0.0
        raw_chapters: list[tuple[float, str]] = []
        with audio_path.open("rb") as fh:
            for btype, dstart, dend in _iter_mp4_boxes(fh, 0, file_size):
                if btype != b"moov":
                    continue
                for ctype, cstart, cend in _iter_mp4_boxes(fh, dstart, dend):
                    if ctype == b"mvhd" and cend - cstart >= 20:
                        fh.seek(cstart)
                        ver = fh.read(1)[0]
                        fh.read(3)  # flags
                        if ver == 0 and cend - cstart >= 20:
                            _, _, timescale, dur = struct.unpack(">IIII", fh.read(16))
                            if timescale > 0 and dur > 0:
                                duration_sec = round(dur / float(timescale), 3)
                        elif ver == 1 and cend - cstart >= 32:
                            _, _, timescale, dur = struct.unpack(">QQIQ", fh.read(28))
                            if timescale > 0 and dur > 0:
                                duration_sec = round(dur / float(timescale), 3)
                    elif ctype == b"udta":
                        for utype, ustart, uend in _iter_mp4_boxes(fh, cstart, cend):
                            if utype == b"chpl" and uend - ustart >= 9:
                                fh.seek(ustart)
                                payload = fh.read(min(256 * 1024, uend - ustart))
                                ver = payload[0]
                                if ver == 1 and len(payload) >= 9:
                                    count = struct.unpack(">I", payload[5:9])[0]
                                    off = 9
                                elif len(payload) >= 5:
                                    count = payload[4]
                                    off = 5
                                else:
                                    count = 0
                                    off = len(payload)
                                for _ in range(min(count, 500)):
                                    if off + 9 > len(payload):
                                        break
                                    start_100ns = struct.unpack(">Q", payload[off : off + 8])[0]
                                    tlen = payload[off + 8]
                                    off += 9
                                    if off + tlen > len(payload):
                                        break
                                    ctitle = payload[off : off + tlen].decode("utf-8", errors="replace").strip()
                                    off += tlen
                                    raw_chapters.append((round(start_100ns / 10_000_000.0, 3), ctitle))
        raw_chapters.sort(key=lambda item: item[0])
        chapters: list[dict[str, Any]] = []
        for idx, (start_s, ctitle) in enumerate(raw_chapters):
            if idx + 1 < len(raw_chapters):
                end_s = max(start_s, raw_chapters[idx + 1][0])
            elif duration_sec > start_s:
                end_s = duration_sec
            else:
                end_s = start_s
            chapters.append(
                {
                    "index": idx + 1,
                    "title": ctitle or f"Chapter {idx + 1}",
                    "startSeconds": round(start_s, 3),
                    "endSeconds": round(end_s, 3),
                    "durationSeconds": round(max(0.0, end_s - start_s), 3),
                }
            )
        out["durationSeconds"] = duration_sec
        out["chapters"] = chapters
        out["chapterCount"] = len(chapters)
    except Exception:
        return out
    return out


def inspect_audio_metadata(audio_path: Path, timeout: float = 15.0) -> dict[str, Any]:
    """Extract embedded tags, duration, codec/bitrate, and M4B chapters via ffprobe with pure-Python M4B atom fallback."""
    empty: dict[str, Any] = {
        "tags": {},
        "durationSeconds": 0.0,
        "durationFormatted": "",
        "bitrateKbps": 0,
        "codec": "",
        "formatName": audio_path.suffix.lstrip(".").lower() if audio_path else "",
        "sizeBytes": 0,
        "chapterCount": 0,
        "chapters": [],
        "hasChapters": False,
        "source": "",
    }
    if not audio_path or not audio_path.is_file():
        return empty
    try:
        empty["sizeBytes"] = int(audio_path.stat().st_size)
    except OSError:
        pass

    ffprobe_bin = shutil.which("ffprobe")
    sources: list[str] = []
    if ffprobe_bin:
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_format",
                    "-show_chapters",
                    "-show_streams",
                    str(audio_path),
                ],
                capture_output=True,
                text=True,
                timeout=max(2.0, float(timeout)),
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                probe = json.loads(proc.stdout)
                fmt = probe.get("format") or {}
                raw_tags = fmt.get("tags") or {}
                low_map = {str(k).lower(): str(v).strip() for k, v in raw_tags.items() if v is not None}
                empty["tags"] = {
                    "series": low_map.get("series") or "",
                    "part": low_map.get("part") or low_map.get("series-part") or "",
                    "album_artist": low_map.get("album_artist") or low_map.get("albumartist") or "",
                    "artist": low_map.get("artist") or "",
                    "album": low_map.get("album") or "",
                    "sort_album": low_map.get("sort_album") or "",
                    "asin": low_map.get("audible_asin") or "",
                }
                if fmt.get("duration"):
                    try:
                        empty["durationSeconds"] = round(max(0.0, float(fmt["duration"])), 3)
                    except (TypeError, ValueError):
                        pass
                if fmt.get("bit_rate"):
                    try:
                        empty["bitrateKbps"] = int(round(float(fmt["bit_rate"]) / 1000.0))
                    except (TypeError, ValueError):
                        pass
                for stream in probe.get("streams") or []:
                    if isinstance(stream, dict) and stream.get("codec_type") == "audio":
                        empty["codec"] = str(stream.get("codec_name") or "")
                        break
                parsed_chapters: list[dict[str, Any]] = []
                for idx, ch in enumerate(probe.get("chapters") or [], start=1):
                    if not isinstance(ch, dict):
                        continue
                    try:
                        st = round(max(0.0, float(ch.get("start_time") or 0.0)), 3)
                        en = round(max(st, float(ch.get("end_time") or st)), 3)
                    except (TypeError, ValueError):
                        st, en = 0.0, 0.0
                    ctags = ch.get("tags") if isinstance(ch.get("tags"), dict) else {}
                    ctitle = str(ctags.get("title") or ctags.get("TITLE") or f"Chapter {idx}").strip()
                    parsed_chapters.append(
                        {
                            "index": idx,
                            "title": ctitle or f"Chapter {idx}",
                            "startSeconds": st,
                            "endSeconds": en,
                            "durationSeconds": round(max(0.0, en - st), 3),
                        }
                    )
                if parsed_chapters:
                    empty["chapters"] = parsed_chapters
                    empty["chapterCount"] = len(parsed_chapters)
                sources.append("ffprobe")
        except Exception:
            pass

    ext = audio_path.suffix.lower()
    if ext in (".m4b", ".m4a", ".mp4") and (empty["durationSeconds"] <= 0 or empty["chapterCount"] == 0):
        atom_meta = _parse_m4b_atoms(audio_path)
        used_atoms = False
        if empty["durationSeconds"] <= 0 and atom_meta["durationSeconds"] > 0:
            empty["durationSeconds"] = atom_meta["durationSeconds"]
            used_atoms = True
        if empty["chapterCount"] == 0 and atom_meta["chapterCount"] > 0:
            empty["chapters"] = atom_meta["chapters"]
            empty["chapterCount"] = atom_meta["chapterCount"]
            used_atoms = True
        if used_atoms:
            sources.append("m4b_atoms")

    empty["durationFormatted"] = format_duration_seconds(empty["durationSeconds"])
    empty["hasChapters"] = empty["chapterCount"] > 0
    empty["source"] = "+".join(sources)
    return empty


def _natural_sort_key(path: Path) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", path.as_posix().lower())
    return tuple(int(p) if p.isdigit() else p for p in parts)


def inspect_book_dir_metadata(book_dir: Path, timeout: float = 15.0) -> dict[str, Any]:
    """Aggregate duration, format, bitrate, and M4B chapters across all audio files in a book directory."""
    audio_files = sorted(_find_files_by_ext(book_dir, AUDIO_EXTS), key=_natural_sort_key)
    if not audio_files:
        return {
            "trackCount": 0,
            "durationSeconds": 0.0,
            "durationFormatted": "",
            "chapterCount": 0,
            "chapters": [],
            "hasChapters": False,
            "audioFormat": "",
            "bitrateKbps": 0,
            "totalSizeBytes": 0,
        }
    total_dur = 0.0
    total_bytes = 0
    chapters: list[dict[str, Any]] = []
    formats: list[str] = []
    bitrates: list[int] = []
    for af in audio_files:
        meta = inspect_audio_metadata(af, timeout=timeout)
        dur = float(meta["durationSeconds"] or 0.0)
        total_bytes += int(meta["sizeBytes"] or 0)
        if meta["formatName"]:
            formats.append(meta["formatName"].upper())
        if meta["bitrateKbps"]:
            bitrates.append(int(meta["bitrateKbps"]))
        for ch in meta["chapters"]:
            chapters.append(
                {
                    "index": len(chapters) + 1,
                    "title": ch["title"],
                    "startSeconds": round(total_dur + float(ch["startSeconds"]), 3),
                    "endSeconds": round(total_dur + float(ch["endSeconds"]), 3),
                    "durationSeconds": ch["durationSeconds"],
                }
            )
        total_dur += dur

    primary_fmt = "M4B" if "M4B" in formats else (formats[0] if formats else "")
    avg_kbps = int(round(sum(bitrates) / len(bitrates))) if bitrates else 0
    return {
        "trackCount": len(audio_files),
        "durationSeconds": round(total_dur, 3),
        "durationFormatted": format_duration_seconds(total_dur),
        "chapterCount": len(chapters),
        "chapters": chapters[:250],
        "hasChapters": len(chapters) > 0,
        "audioFormat": primary_fmt,
        "bitrateKbps": avg_kbps,
        "totalSizeBytes": total_bytes,
    }


def inspect_embedded_audio_tags(audio_path: Path) -> dict[str, str]:
    meta = inspect_audio_metadata(audio_path)
    tags = dict(meta.get("tags") or {})
    if not tags and meta.get("durationSeconds", 0) <= 0 and meta.get("chapterCount", 0) == 0:
        return {}
    out: dict[str, str] = {
        "series": str(tags.get("series") or ""),
        "part": str(tags.get("part") or ""),
        "album_artist": str(tags.get("album_artist") or ""),
        "artist": str(tags.get("artist") or ""),
        "album": str(tags.get("album") or ""),
        "sort_album": str(tags.get("sort_album") or ""),
        "asin": str(tags.get("asin") or ""),
    }
    if meta.get("durationFormatted"):
        out["duration"] = str(meta["durationFormatted"])
    if meta.get("chapterCount"):
        out["chapters"] = str(meta["chapterCount"])
    return out


def resolve_canonical_import_metadata(
    job: dict[str, Any],
    sample_audio: Path | None = None,
) -> dict[str, str]:
    raw_author = str(job.get("author") or "").strip()
    primary_author = re.split(r"\s*(?:,|&|\band\b|\bwith\b)\s*", raw_author, flags=re.I)[0].strip()
    LIBRARY_INDEX.refresh(False)
    if primary_author and primary_author.lower() in LIBRARY_INDEX._author_map:
        author_dir = LIBRARY_INDEX.resolve_author_dir_name(primary_author)
    elif primary_author and "," in raw_author:
        author_dir = LIBRARY_INDEX.resolve_author_dir_name(primary_author)
    else:
        author_dir = LIBRARY_INDEX.resolve_author_dir_name(raw_author or "Unknown Author")

    clean_title = clean_book_lookup_title(str(job.get("title") or job.get("rawTitle") or "Audiobook"))
    clean_title = _INLINE_READ_BY_RE.sub(" ", clean_title).strip()
    clean_title = sanitize_path_component(clean_title or "Audiobook")

    emb = inspect_embedded_audio_tags(sample_audio) if sample_audio else {}
    job_series = re.sub(r"\s+series\s*$", "", str(job.get("series") or "").strip(), flags=re.I).strip()
    emb_series = re.sub(r"\s+series\s*$", "", str(emb.get("series") or "").strip(), flags=re.I).strip()
    snum = str(job.get("seriesNum") or emb.get("part") or "").strip()
    if snum.isdigit():
        snum = str(int(snum))

    existing_series_by_key: dict[str, str] = {}
    for b in LIBRARY_INDEX.list_books():
        if normalize_author_key(b.get("author", "")) == normalize_author_key(author_dir) and b.get("series"):
            bs = re.sub(r"\s+series\s*$", "", b["series"].strip(), flags=re.I).strip()
            sk = normalize_series_key(bs)
            if sk:
                existing_series_by_key.setdefault(sk, bs)

    chosen_series = job_series
    if emb_series and normalize_series_key(emb_series) in existing_series_by_key:
        chosen_series = existing_series_by_key[normalize_series_key(emb_series)]
    elif job_series and normalize_series_key(job_series) in existing_series_by_key:
        chosen_series = existing_series_by_key[normalize_series_key(job_series)]
    elif not chosen_series and emb_series:
        chosen_series = emb_series

    chosen_series = sanitize_path_component(chosen_series) if chosen_series else ""
    year = str(job.get("year") or "").strip()

    if chosen_series and snum:
        snum_fmt = f"{int(snum):02d}" if snum.isdigit() else sanitize_path_component(snum)
        folder = f"{chosen_series} {snum_fmt} - {clean_title}"
    else:
        folder = clean_title
    if year and f"({year})" not in folder:
        folder = f"{folder} ({year})"

    return {
        "author": author_dir,
        "title": clean_title,
        "series": chosen_series,
        "seriesNum": snum,
        "year": year,
        "folder": sanitize_path_component(folder),
    }


def format_target_book_folder(job: dict[str, Any]) -> tuple[str, str]:
    meta = resolve_canonical_import_metadata(job, sample_audio=None)
    return meta["author"], meta["folder"]


def normalize_audio_tags_lossless(
    dest_dir: Path,
    author: str,
    series: str,
    series_num: str,
    title: str,
) -> None:
    """Losslessly unify album_artist and series album tags via ffmpeg stream copy so Plex groups series under one author."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return
    audio_files = _find_files_by_ext(dest_dir, {".m4b", ".m4a", ".mp3", ".flac"})
    if not audio_files:
        return

    snum_fmt = f"{int(series_num):02d}" if str(series_num).isdigit() else str(series_num).strip()
    desired_album = f"{series} {snum_fmt} - {title}".strip() if (series and snum_fmt) else title
    grouping = f"{series}, Book {int(series_num) if str(series_num).isdigit() else series_num}" if (series and series_num) else ""

    for af in audio_files:
        tags = inspect_embedded_audio_tags(af)
        cur_aa = tags.get("album_artist") or tags.get("artist") or ""
        cur_alb = tags.get("album") or ""
        needs_aa = cur_aa.strip() != author.strip()
        needs_alb = bool(series and snum_fmt and series.lower() not in cur_alb.lower())
        if not (needs_aa or needs_alb):
            continue

        ext = af.suffix.lower()
        tmp_out = af.with_name(f".tagtmp_{secrets.token_hex(4)}{ext}")
        cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(af)]
        if ext in (".m4b", ".m4a"):
            cmd.extend(["-map", "0:a", "-map", "0:v?", "-map_metadata", "0", "-map_chapters", "0", "-c", "copy", "-disposition:v:0", "attached_pic"])
        else:
            cmd.extend(["-map", "0", "-map_metadata", "0", "-c", "copy"])
        cmd.extend(["-metadata", f"album_artist={author}", "-metadata", f"artist={author}"])
        if desired_album:
            cmd.extend(["-metadata", f"album={desired_album}", "-metadata", f"sort_album={desired_album}"])
        if grouping:
            cmd.extend(["-metadata", f"grouping={grouping}"])
        cmd.append(str(tmp_out))

        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
            if res.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 32768:
                tmp_out.replace(af)
            elif tmp_out.exists():
                tmp_out.unlink(missing_ok=True)
        except Exception as exc:
            print(f"[TAG NORM WARN] {af.name}: {exc}", file=sys.stderr)
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)


def _find_files_by_ext(root: Path, exts: set[str]) -> list[Path]:
    out: list[Path] = []
    if not root.exists():
        return out
    if root.is_file():
        return [root] if root.suffix.lower() in exts else []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in exts:
            out.append(p)
    return out


def _fallback_extract_archives(src_dir: Path, password: str) -> None:
    archives = _find_files_by_ext(src_dir, ARCHIVE_EXTS)
    if not archives:
        return
    primary: list[Path] = []
    for a in archives:
        low = a.name.lower()
        m_part = re.search(r"\.part0*(\d+)\.rar$", low)
        if m_part and int(m_part.group(1)) != 1:
            continue
        primary.append(a)

    extract_dir = src_dir / "_extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    forum_host = (urllib.parse.urlparse(ABOOK_BASE_URL).hostname or "").strip().lower()
    extra_pws = [p.strip() for p in os.environ.get("FALLBACK_ARCHIVE_PASSWORDS", "").split(",") if p.strip()]
    pw_candidates: list[str] = []
    for cand in [password, forum_host, *extra_pws, ""]:
        c = str(cand or "").strip()
        if c not in pw_candidates:
            pw_candidates.append(c)

    for pw in pw_candidates:
        for arch in primary:
            ext = arch.suffix.lower()
            if ext == ".rar" and shutil.which("unrar"):
                pw_arg = f"-p{pw}" if pw else "-p-"
                subprocess.run(
                    ["unrar", "x", "-o+", "-y", pw_arg, str(arch), str(extract_dir) + "/"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=600,
                    check=False,
                )
            else:
                seven = shutil.which("7zz") or shutil.which("7z")
                if seven:
                    cmd = [seven, "x", "-aoa", "-y"]
                    if pw:
                        cmd.append(f"-p{pw}")
                    cmd.extend([f"-o{extract_dir}", str(arch)])
                    subprocess.run(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=600,
                        check=False,
                    )
        if _find_files_by_ext(extract_dir, AUDIO_EXTS):
            return


def trigger_plex_audiobook_scan(dest_dir: Path) -> None:
    cfg = get_plex_server_config()
    tok = cfg["token"]
    if not tok:
        return
    rel = dest_dir.relative_to(PLEX_AUDIOBOOKS_DIR)
    plex_path = f"{PLEX_CONTAINER_AUDIOBOOKS_PREFIX}/{rel.as_posix()}"
    for url in [
        f"{PLEX_URL}/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/refresh?path={urllib.parse.quote(plex_path)}&X-Plex-Token={urllib.parse.quote(tok)}",
        f"{PLEX_URL}/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/refresh?X-Plex-Token={urllib.parse.quote(tok)}",
    ]:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                resp.read()
        except Exception as exc:
            print(f"[PLEX SCAN WARN] {exc}", file=sys.stderr)


def push_plex_poster_for_folder(dest_dir: Path, cover_bytes: bytes) -> bool:
    """Locate the Plex album matching dest_dir and upload cover_bytes as its active poster."""
    if not cover_bytes or len(cover_bytes) < 1024:
        return False
    cfg = get_plex_server_config()
    tok = cfg["token"]
    if not tok:
        return False
    try:
        rel = dest_dir.relative_to(PLEX_AUDIOBOOKS_DIR).as_posix()
        target_container_dir = f"{PLEX_CONTAINER_AUDIOBOOKS_PREFIX}/{rel}"
        hdr = {"Accept": "application/json", "X-Plex-Token": tok}
        sreq = urllib.request.Request(
            f"{PLEX_URL}/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/all?type=9",
            headers=hdr,
        )
        with urllib.request.urlopen(sreq, timeout=12) as resp:
            albums = (json.loads(resp.read().decode("utf-8")).get("MediaContainer") or {}).get("Metadata") or []

        # Check matching artist/album candidates first for fast lookup
        author_low = dest_dir.parent.name.lower()
        ordered_albums = sorted(
            albums,
            key=lambda a: 0 if str(a.get("parentTitle") or "").lower() == author_low else 1,
        )
        for alb in ordered_albums:
            rk = str(alb.get("ratingKey") or "")
            if not rk:
                continue
            creq = urllib.request.Request(f"{PLEX_URL}/library/metadata/{rk}/children", headers=hdr)
            with urllib.request.urlopen(creq, timeout=10) as cresp:
                tracks = (json.loads(cresp.read().decode("utf-8")).get("MediaContainer") or {}).get("Metadata") or []
            if not tracks:
                continue
            part_file = (
                (((tracks[0].get("Media") or [{}])[0].get("Part") or [{}])[0]).get("file") or ""
            )
            if part_file and os.path.dirname(part_file) == target_container_dir:
                ctype = "image/png" if cover_bytes[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
                preq = urllib.request.Request(
                    f"{PLEX_URL}/library/metadata/{rk}/posters",
                    data=cover_bytes,
                    headers={"X-Plex-Token": tok, "Content-Type": ctype, "Accept": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(preq, timeout=15) as presp:
                    presp.read()
                return True
    except Exception as exc:
        print(f"[PLEX POSTER WARN] {dest_dir}: {exc}", file=sys.stderr)
    return False


_PLEX_SERIES_SYNC_LOCK = threading.Lock()


def sync_plex_series_metadata(target_series_key: str = "") -> dict[str, int]:
    """Group multi-book series in Plex Audiobooks via Collections, clickable Style links, reading-order titleSort, and ordered Series Playlists."""
    cfg = get_plex_server_config()
    tok = cfg["token"]
    mid = cfg["machine_id"]
    if not tok:
        return {"albumsUpdated": 0, "collectionsUpdated": 0, "playlistsSynced": 0}

    with _PLEX_SERIES_SYNC_LOCK:
        hdr = {"Accept": "application/json", "X-Plex-Token": tok}

        def _plex_json(method: str, path: str) -> dict[str, Any]:
            req = urllib.request.Request(f"{PLEX_URL}{path}", headers=hdr, method=method)
            with urllib.request.urlopen(req, timeout=18) as resp:
                body = resp.read().decode("utf-8", errors="ignore")
                return json.loads(body) if body.strip() else {}

        try:
            _plex_json("PUT", f"/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/prefs?enableTrackOffsets=1")
        except Exception:
            pass

        albums = (
            _plex_json("GET", f"/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/all?type=9")
            .get("MediaContainer", {})
            .get("Metadata")
            or []
        )

        series_groups: dict[str, list[dict[str, Any]]] = {}
        display_names: dict[str, str] = {}

        for alb in albums:
            rk = str(alb.get("ratingKey") or "")
            if not rk:
                continue
            full_list = (
                _plex_json("GET", f"/library/metadata/{rk}")
                .get("MediaContainer", {})
                .get("Metadata")
                or []
            )
            full = full_list[0] if full_list else alb
            tracks = (
                _plex_json("GET", f"/library/metadata/{rk}/children")
                .get("MediaContainer", {})
                .get("Metadata")
                or []
            )
            part_file = (
                (((tracks[0].get("Media") or [{}])[0].get("Part") or [{}])[0]).get("file") or ""
                if tracks
                else ""
            )
            folder_name = Path(part_file).parent.name if part_file else ""
            pf = LibraryIndex.parse_folder(folder_name) if folder_name else {"series": "", "seriesNum": "", "title": "", "year": ""}
            if not pf["series"]:
                pf_alt = LibraryIndex.parse_folder(str(full.get("titleSort") or full.get("title") or ""))
                if pf_alt["series"]:
                    pf = pf_alt

            raw_series = re.sub(r"\s+series\s*$", "", pf["series"].strip(), flags=re.I).strip()
            if not raw_series:
                existing_colls = full.get("Collection") or []
                if existing_colls:
                    raw_series = re.sub(
                        r"\s+series\s*$",
                        "",
                        str(existing_colls[0].get("tag") or "").strip(),
                        flags=re.I,
                    ).strip()

            skey = normalize_series_key(raw_series)
            if not skey:
                continue
            if target_series_key and skey != target_series_key:
                continue

            if skey not in display_names or (len(raw_series) < len(display_names[skey]) and len(raw_series) >= 3):
                display_names[skey] = raw_series

            clean_btitle = pf["title"] or str(full.get("title") or "").strip()
            snum = pf["seriesNum"]
            series_groups.setdefault(skey, []).append(
                {
                    "rk": rk,
                    "author": str(full.get("parentTitle") or ""),
                    "title": clean_btitle,
                    "albumTitle": str(full.get("title") or ""),
                    "seriesNum": snum,
                    "existingColls": [str(c.get("tag") or "") for c in (full.get("Collection") or []) if c.get("tag")],
                    "existingStyles": [str(s.get("tag") or "") for s in (full.get("Style") or []) if s.get("tag")],
                }
            )

        albums_updated = 0
        for skey, entries in series_groups.items():
            canon_base = display_names[skey]
            coll_title = format_series_collection_title(canon_base)
            if not coll_title:
                continue
            entries.sort(
                key=lambda e: (
                    parse_series_num_float(e["seriesNum"]),
                    e["title"].lower(),
                )
            )
            for idx, ent in enumerate(entries, start=1):
                snum = ent["seriesNum"]
                if snum and snum.isdigit():
                    num_padded = f"{int(snum):02d}"
                elif snum:
                    num_padded = snum
                else:
                    num_padded = f"{idx:02d}"
                sort_val = f"{canon_base} {num_padded} - {ent['title']}".strip(" -")

                merged_colls = [coll_title] + [c for c in ent["existingColls"] if c.lower() != coll_title.lower()]
                merged_styles = [coll_title] + [s for s in ent["existingStyles"] if s.lower() != coll_title.lower()]
                qdict: dict[str, str] = {
                    "type": "9",
                    "id": ent["rk"],
                    "titleSort.value": sort_val,
                    "titleSort.locked": "1",
                    "collection.locked": "1",
                    "style.locked": "1",
                }
                for ci, ctag in enumerate(merged_colls[:4]):
                    qdict[f"collection[{ci}].tag.tag"] = ctag
                for si, stag in enumerate(merged_styles[:4]):
                    qdict[f"style[{si}].tag.tag"] = stag

                _plex_json("PUT", f"/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/all?" + urllib.parse.urlencode(qdict))
                albums_updated += 1

        collections_updated = 0
        colls = (
            _plex_json("GET", f"/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/collections")
            .get("MediaContainer", {})
            .get("Metadata")
            or []
        )
        coll_by_skey = {
            normalize_series_key(re.sub(r"\s+series\s*$", "", str(c.get("title") or ""), flags=re.I)): c
            for c in colls
        }
        for skey, entries in series_groups.items():
            cobj = coll_by_skey.get(skey)
            if not cobj or not cobj.get("ratingKey"):
                continue
            crk = str(cobj["ratingKey"])
            order_steps = [
                f"#{e['seriesNum'] or i} {e['title']}"
                for i, e in enumerate(entries, start=1)
            ]
            summary_txt = f"Series Reading Order ({len(entries)} Audiobook{'s' if len(entries) != 1 else ''}): " + " -> ".join(order_steps)
            cq = urllib.parse.urlencode(
                {
                    "type": "18",
                    "id": crk,
                    "summary.value": summary_txt[:1800],
                    "summary.locked": "1",
                }
            )
            try:
                _plex_json("PUT", f"/library/metadata/{crk}/prefs?collectionMode=2&collectionSort=1")
                _plex_json("PUT", f"/library/sections/{PLEX_AUDIOBOOK_SECTION_ID}/all?{cq}")
                collections_updated += 1
            except Exception as exc:
                print(f"[PLEX COLL WARN] {cobj.get('title')}: {exc}", file=sys.stderr)

        playlists_synced = 0
        if mid:
            existing_pls = (
                _plex_json("GET", "/playlists?playlistType=audio")
                .get("MediaContainer", {})
                .get("Metadata")
                or []
            )
            pl_by_title = {
                str(pl.get("title") or "").strip().lower(): str(pl.get("ratingKey") or "")
                for pl in existing_pls
                if not pl.get("smart")
            }
            for skey, entries in series_groups.items():
                if len(entries) < 2:
                    continue
                pl_title = format_series_collection_title(display_names[skey])
                if not pl_title:
                    continue
                rks_csv = ",".join(e["rk"] for e in entries)
                uri = f"server://{mid}/com.plexapp.plugins.library/library/metadata/{rks_csv}"
                pl_rk = pl_by_title.get(pl_title.lower(), "")
                try:
                    if pl_rk:
                        _plex_json("DELETE", f"/playlists/{pl_rk}/items")
                        _plex_json("PUT", f"/playlists/{pl_rk}/items?" + urllib.parse.urlencode({"uri": uri}))
                    else:
                        _plex_json(
                            "POST",
                            "/playlists?"
                            + urllib.parse.urlencode(
                                {
                                    "type": "audio",
                                    "title": pl_title,
                                    "smart": "0",
                                    "uri": uri,
                                }
                            ),
                        )
                    playlists_synced += 1
                except Exception as exc:
                    print(f"[PLEX PLAYLIST WARN] {pl_title}: {exc}", file=sys.stderr)

        return {
            "albumsUpdated": albums_updated,
            "collectionsUpdated": collections_updated,
            "playlistsSynced": playlists_synced,
        }


def _async_post_scan_plex_sync(dest_dir: Path, cover_bytes: bytes, series_name: str = "") -> None:
    def _worker() -> None:
        poster_done = not bool(cover_bytes)
        skey = normalize_series_key(series_name)
        for delay in (4.0, 7.0, 12.0):
            time.sleep(delay)
            if not poster_done:
                poster_done = push_plex_poster_for_folder(dest_dir, cover_bytes)
            try:
                res = sync_plex_series_metadata(target_series_key=skey)
                if poster_done and (not skey or res.get("albumsUpdated", 0) > 0):
                    return
            except Exception as exc:
                print(f"[PLEX SERIES SYNC WARN] {exc}", file=sys.stderr)

    threading.Thread(target=_worker, daemon=True).start()


def import_completed_download_to_plex(job: dict[str, Any], host_storage: Path) -> str:
    if not host_storage.exists():
        raise RuntimeError(f"SABnzbd completed path not found on host: {host_storage}")

    audio_files = _find_files_by_ext(host_storage, AUDIO_EXTS)
    if not audio_files:
        _fallback_extract_archives(host_storage, str(job.get("archivePassword") or ""))
        audio_files = _find_files_by_ext(host_storage, AUDIO_EXTS)

    if not audio_files:
        raise RuntimeError("Download completed, but no audio files (.m4b/.mp3/.flac) were found after extraction.")

    canon = resolve_canonical_import_metadata(job, sample_audio=audio_files[0])
    author_dir_name = canon["author"]
    book_dir_name = canon["folder"]
    dest_dir = PLEX_AUDIOBOOKS_DIR / author_dir_name / book_dir_name
    dest_dir.mkdir(parents=True, exist_ok=True)

    audio_parents = {p.parent for p in audio_files}
    base_root = Path(os.path.commonpath([str(p) for p in audio_files]))
    if base_root.is_file():
        base_root = base_root.parent

    moved_count = 0
    for af in audio_files:
        rel = af.relative_to(base_root) if len(audio_parents) > 1 else Path(af.name)
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(af), str(target))
        moved_count += 1

    normalize_audio_tags_lossless(
        dest_dir,
        author=author_dir_name,
        series=canon["series"],
        series_num=canon["seriesNum"],
        title=canon["title"],
    )

    book_meta = inspect_book_dir_metadata(dest_dir)
    if book_meta.get("durationSeconds"):
        job["durationSeconds"] = book_meta["durationSeconds"]
        job["durationFormatted"] = book_meta["durationFormatted"]
    if book_meta.get("chapterCount"):
        job["chapterCount"] = book_meta["chapterCount"]
    if book_meta.get("audioFormat"):
        job["audioFormat"] = book_meta["audioFormat"]
    job["trackCount"] = book_meta.get("trackCount", moved_count)

    for extra in _find_files_by_ext(host_storage, IMAGE_EXTS | META_EXTS):
        target = dest_dir / extra.name
        if not target.exists():
            try:
                shutil.move(str(extra), str(target))
            except Exception:
                pass

    cover_target = dest_dir / "cover.jpg"
    abook_cover_target = dest_dir / "audiobook_cover.jpg"
    existing_imgs = [
        p for p in _find_files_by_ext(dest_dir, IMAGE_EXTS) if p.name != "audiobook_cover.jpg"
    ]
    if existing_imgs and not abook_cover_target.exists():
        best_img = max(existing_imgs, key=lambda p: p.stat().st_size)
        try:
            shutil.copy2(str(best_img), str(abook_cover_target))
        except Exception:
            pass
    elif job.get("rawCover") and not abook_cover_target.exists():
        try:
            creq = urllib.request.Request(str(job["rawCover"]), headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(creq, timeout=12) as cresp:
                ctype = (cresp.headers.get("Content-Type") or "").lower()
                cdata = cresp.read(8 * 1024 * 1024)
            if ctype.startswith("image/") and len(cdata) > 512:
                abook_cover_target.write_bytes(cdata)
        except Exception:
            pass

    first_ed_bytes, _ = FIRST_ED_COVERS.fetch_cover_bytes(
        author_dir_name,
        canon["title"],
        series=canon["series"],
    )
    active_poster_bytes = b""
    if first_ed_bytes:
        cover_target.write_bytes(first_ed_bytes)
        active_poster_bytes = first_ed_bytes
    elif not cover_target.exists() and abook_cover_target.exists():
        shutil.copy2(str(abook_cover_target), str(cover_target))
        active_poster_bytes = abook_cover_target.read_bytes()
    elif cover_target.exists():
        active_poster_bytes = cover_target.read_bytes()

    try:
        for root, dirs, files in os.walk(dest_dir):
            os.chmod(root, 0o775)
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o775)
            for f in files:
                os.chmod(os.path.join(root, f), 0o664)
    except Exception:
        pass

    try:
        if host_storage.is_dir() and PLEX_AUDIOBOOKS_DIR not in host_storage.parents:
            shutil.rmtree(host_storage, ignore_errors=True)
    except Exception:
        pass

    LIBRARY_INDEX.refresh(force=True)
    trigger_plex_audiobook_scan(dest_dir)
    if active_poster_bytes or canon["series"]:
        _async_post_scan_plex_sync(dest_dir, active_poster_bytes, series_name=canon["series"])
    return f"{author_dir_name}/{book_dir_name} ({moved_count} track{'s' if moved_count != 1 else ''})"


# ---------------------------------------------------------------------------
# Persistent Job Queue & Background Pipeline Worker
# ---------------------------------------------------------------------------

class JobManager:
    ACTIVE_STATES = ("queued", "unlocking", "resolving_nzb", "downloading", "importing")

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self._work_queue: queue.Queue[str] = queue.Queue()
        self._load()
        self._worker = threading.Thread(target=self._unlock_worker_loop, daemon=True)
        self._worker.start()

    def _load(self) -> None:
        if JOBS_FILE.exists():
            try:
                raw = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for j in raw:
                        if isinstance(j, dict) and j.get("jobId"):
                            self.jobs[str(j["jobId"])] = j
            except Exception:
                pass

    def _save(self) -> None:
        with self._lock:
            ordered = sorted(
                self.jobs.values(),
                key=lambda x: float(x.get("createdTs") or 0),
                reverse=True,
            )[:120]
            tmp = JOBS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(ordered, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(JOBS_FILE)

    def public_view(self, job: dict[str, Any]) -> dict[str, Any]:
        # Strip internal archivePassword from public API responses
        return {k: v for k, v in job.items() if k not in ("archivePassword", "searchString")}

    def list_public(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(
                self.jobs.values(),
                key=lambda x: float(x.get("createdTs") or 0),
                reverse=True,
            )[:40]
            return [self.public_view(j) for j in ordered]

    def update(self, job_id: str, **fields: Any) -> None:
        with self._lock:
            if job_id not in self.jobs:
                return
            self.jobs[job_id].update(fields)
            self.jobs[job_id]["updatedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
            self._save()

    def enqueue(
        self,
        discussion_id: str,
        requested_by: str,
        meta_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        did = str(discussion_id).strip()
        hint = meta_hint or {}
        with self._lock:
            for existing in self.jobs.values():
                if str(existing.get("discussionId")) == did and existing.get("state") in self.ACTIVE_STATES:
                    return self.public_view(existing)

            job_id = f"job-{int(time.time() * 1000)}-{secrets.token_hex(3)}"
            now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
            job = {
                "jobId": job_id,
                "discussionId": did,
                "requestedBy": requested_by,
                "createdTs": time.time(),
                "createdAt": now_iso,
                "updatedAt": now_iso,
                "state": "queued",
                "stageLabel": "Queued for Flarum forum unlock…",
                "progress": 4,
                "title": str(hint.get("title") or f"Release #{did}"),
                "author": str(hint.get("author") or ""),
                "series": str(hint.get("series") or ""),
                "seriesNum": str(hint.get("seriesNum") or ""),
                "year": str(hint.get("year") or ""),
                "cover": str(hint.get("cover") or ""),
                "rawCover": "",
                "nzbSource": "",
                "sabNzoId": "",
                "speed": "",
                "eta": "",
                "sizeText": "",
                "plexPath": "",
                "error": "",
            }
            self.jobs[job_id] = job
            self._save()

        self._work_queue.put(job_id)
        return self.public_view(job)

    def enqueue_batch(
        self,
        items: list[dict[str, Any]],
        requested_by: str,
    ) -> list[dict[str, Any]]:
        enqueued: list[dict[str, Any]] = []
        for item in items[:50]:
            did = str(item.get("discussionId") or item.get("id") or "").strip()
            if not did.isdigit():
                continue
            enqueued.append(self.enqueue(did, requested_by=requested_by, meta_hint=item))
        return enqueued

    def _unlock_worker_loop(self) -> None:
        last_unlock_ts = 0.0
        while True:
            job_id = self._work_queue.get()
            try:
                elapsed = time.time() - last_unlock_ts
                if elapsed < 1.6:
                    time.sleep(1.6 - elapsed)
                self.update(
                    job_id,
                    state="unlocking",
                    stageLabel="Unlocking release on Flarum forum…",
                    progress=8,
                )
                self._run_unlock_and_submit(job_id)
                last_unlock_ts = time.time()
            except Exception as exc:
                self.update(job_id, state="failed", stageLabel="Worker error", error=str(exc))
            finally:
                self._work_queue.task_done()

    def retry_job(self, job_id: str, requested_by: str) -> dict[str, Any]:
        with self._lock:
            existing = self.jobs.get(job_id)
            if not existing:
                raise RuntimeError(f"Job '{job_id}' not found.")
            if existing.get("state") in self.ACTIVE_STATES:
                return self.public_view(existing)
            now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
            existing.update(
                {
                    "requestedBy": requested_by or existing.get("requestedBy", "plex"),
                    "updatedAt": now_iso,
                    "state": "queued",
                    "stageLabel": "Re-queued for Usenet resolution…",
                    "progress": 4,
                    "error": "",
                    "sabNzoId": "",
                    "speed": "",
                    "eta": "",
                }
            )
            self._save()
        self._work_queue.put(job_id)
        return self.public_view(existing)

    def _try_alternate_editions(
        self,
        orig_did: str,
        unlocked: dict[str, Any],
        *,
        total_timeout: float | None = None,
    ) -> tuple[dict[str, Any], bytes, str, str] | None:
        btitle = clean_book_lookup_title(str(unlocked.get("title") or ""))
        author = str(unlocked.get("author") or "").strip()
        if not btitle or len(btitle) < 3:
            return None
        try:
            candidates = ABOOK.search(f"{author} {btitle}".strip())
        except Exception:
            return None
        eligible: list[dict[str, Any]] = []
        for cand in candidates:
            cid = str(cand.get("id") or "").strip()
            if not cid or cid == str(orig_did) or cand.get("isCollection"):
                continue
            if author and cand.get("author") and not author_matches(cand["author"], author):
                continue
            ct = clean_book_lookup_title(str(cand.get("title") or ""))
            if not _titles_equivalent(ct, btitle):
                continue
            eligible.append(cand)
        eligible.sort(key=AbookClient._edition_rank_key, reverse=True)

        budget = max(5.0, float(NZB_TOTAL_TIMEOUT_SECONDS if total_timeout is None else total_timeout))
        deadline = time.monotonic() + budget
        tried = 0
        for cand in eligible:
            rem = deadline - time.monotonic()
            if rem <= 1.0:
                break
            cid = str(cand.get("id") or "").strip()
            tried += 1
            try:
                alt_unlocked = ABOOK.unlock_discussion(cid)
                nzb_bytes, src, eff_pw = resolve_search_string_to_nzb(
                    alt_unlocked["search_string"],
                    alt_unlocked.get("createdAt") or "",
                    password=alt_unlocked["archive_password"],
                    author=alt_unlocked.get("author") or author,
                    title=alt_unlocked.get("title") or btitle,
                    total_timeout=rem,
                )
                return alt_unlocked, nzb_bytes, f"{src} [Alt #{cid}]", eff_pw
            except Exception:
                if tried >= 3:
                    break
        return None

    def _run_unlock_and_submit(self, job_id: str) -> None:
        try:
            with self._lock:
                did = str(self.jobs[job_id]["discussionId"])

            unlocked = ABOOK.unlock_discussion(did)
            self.update(
                job_id,
                title=unlocked.get("title") or unlocked.get("rawTitle") or f"Release #{did}",
                rawTitle=unlocked.get("rawTitle") or "",
                author=unlocked.get("author") or "",
                series=unlocked.get("series") or "",
                seriesNum=unlocked.get("seriesNum") or "",
                year=unlocked.get("year") or "",
                cover=unlocked.get("cover") or "",
                rawCover=unlocked.get("rawCover") or "",
                sizeText=unlocked.get("size") or "",
                searchString=unlocked["search_string"],
                archivePassword=unlocked["archive_password"],
                state="resolving_nzb",
                stageLabel="Thanked & unlocked! Building Usenet NZB…",
                progress=18,
            )

            try:
                nzb_bytes, nzb_source, eff_pw = resolve_search_string_to_nzb(
                    unlocked["search_string"],
                    unlocked.get("createdAt") or "",
                    password=unlocked["archive_password"],
                    author=str(unlocked.get("author") or ""),
                    title=str(unlocked.get("title") or ""),
                )
            except Exception as primary_exc:
                self.update(
                    job_id,
                    stageLabel="Primary Usenet post unavailable; checking alternate editions…",
                    progress=21,
                )
                alt_res = self._try_alternate_editions(did, unlocked)
                if not alt_res:
                    raise primary_exc
                unlocked, nzb_bytes, nzb_source, eff_pw = alt_res
                did = str(unlocked.get("id") or did)

            if eff_pw and eff_pw != unlocked.get("archive_password"):
                unlocked["archive_password"] = eff_pw
                self.update(job_id, archivePassword=eff_pw)

            clean_nzb_title = sanitize_path_component(
                f"{unlocked.get('author', '')} - {unlocked.get('title', '')}".strip(" -")
                or f"abook-{did}"
            )
            nzo_id = submit_nzb_to_sabnzbd(
                nzb_bytes,
                f"{clean_nzb_title}.nzb",
                password=eff_pw,
            )
            self.update(
                job_id,
                discussionId=did,
                nzbSource=nzb_source,
                sabNzoId=nzo_id,
                state="downloading",
                stageLabel=f"Queued in SABnzbd via {nzb_source}",
                progress=25,
            )
        except Exception as exc:
            self.update(
                job_id,
                state="failed",
                stageLabel="Pipeline failed",
                error=str(exc),
            )

    def poll_sabnzbd_loop(self) -> None:
        while True:
            time.sleep(3.0)
            try:
                with self._lock:
                    active = [
                        dict(j)
                        for j in self.jobs.values()
                        if j.get("state") == "downloading" and j.get("sabNzoId")
                    ]
                if not active:
                    continue

                q_data = sab_api_get("queue")
                h_data = sab_api_get("history", {"limit": "60"})
                q_slots = {
                    str(s.get("nzo_id")): s
                    for s in ((q_data.get("queue") or {}).get("slots") or [])
                }
                h_slots = {
                    str(s.get("nzo_id")): s
                    for s in ((h_data.get("history") or {}).get("slots") or [])
                }
                global_speed = str((q_data.get("queue") or {}).get("speed") or "").strip()

                for j in active:
                    jid = j["jobId"]
                    nzo = str(j["sabNzoId"])
                    if nzo in q_slots:
                        s = q_slots[nzo]
                        pct_raw = float(s.get("percentage") or 0)
                        mapped_pct = min(92, max(25, int(25 + pct_raw * 0.67)))
                        status = str(s.get("status") or "Downloading")
                        eta = str(s.get("timeleft") or "")
                        mb_left = s.get("mbleft")
                        mb_tot = s.get("mb")
                        spd = f"{global_speed}/s" if global_speed and not global_speed.endswith("/s") else global_speed
                        detail_lbl = f"SABnzbd {status}: {int(pct_raw)}%"
                        if mb_tot:
                            detail_lbl += f" ({mb_tot} MB)"
                        self.update(
                            jid,
                            progress=mapped_pct,
                            stageLabel=detail_lbl,
                            speed=spd,
                            eta=eta if eta and eta != "0:00:00" else "",
                            sizeText=f"{mb_tot} MB" if mb_tot else j.get("sizeText", ""),
                        )
                    elif nzo in h_slots:
                        hs = h_slots[nzo]
                        hstatus = str(hs.get("status") or "")
                        if hstatus in ("Queued", "QuickCheck", "Verifying", "Repairing", "Extracting", "Moving", "Running"):
                            self.update(
                                jid,
                                progress=94,
                                stageLabel=f"SABnzbd post-processing ({hstatus})…",
                                speed="",
                                eta="",
                            )
                        elif hstatus == "Completed":
                            self.update(
                                jid,
                                state="importing",
                                progress=96,
                                stageLabel="Organizing tracks into Plex Audiobook Library…",
                                speed="",
                                eta="",
                            )
                            storage = map_sab_path_to_host(str(hs.get("storage") or ""))
                            try:
                                plex_rel = import_completed_download_to_plex(j, storage)
                                self.update(
                                    jid,
                                    state="completed",
                                    progress=100,
                                    plexPath=plex_rel,
                                    durationSeconds=j.get("durationSeconds", 0.0),
                                    durationFormatted=j.get("durationFormatted", ""),
                                    chapterCount=j.get("chapterCount", 0),
                                    audioFormat=j.get("audioFormat", ""),
                                    trackCount=j.get("trackCount", 0),
                                    stageLabel=f"Added to Plex Audiobooks: {plex_rel}",
                                )
                            except Exception as imp_exc:
                                self.update(
                                    jid,
                                    state="failed",
                                    stageLabel="Import to Plex failed",
                                    error=str(imp_exc),
                                )
                        elif hstatus == "Failed":
                            fail_msg = str(hs.get("fail_message") or "SABnzbd reported download/unpack failure.")
                            self.update(
                                jid,
                                state="failed",
                                stageLabel="SABnzbd download failed",
                                error=fail_msg,
                                speed="",
                                eta="",
                            )
            except Exception as exc:
                print(f"[SAB POLL WARN] {exc}", file=sys.stderr)


JOBS = JobManager()


# ---------------------------------------------------------------------------
# Safe Public Cover Proxy (avoids HTTP mixed-content warnings on HTTPS UI)
# ---------------------------------------------------------------------------

def _is_public_hostname(hostname: str) -> bool:
    if not hostname:
        return False
    try:
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
            ):
                return False
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# HTTP API Server
# ---------------------------------------------------------------------------

class BooksAPIHandler(BaseHTTPRequestHandler):
    server_version = f"PlexAudiobookBridge/{VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:
        sys.stderr.write(f"[{self.log_date_time_string()}] {fmt % args}\n")

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 256 * 1024:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _current_user(self) -> dict[str, Any] | None:
        raw_cookie = self.headers.get("Cookie") or ""
        if not raw_cookie:
            return None
        c = SimpleCookie()
        try:
            c.load(raw_cookie)
        except Exception:
            return None
        morsel = c.get(SESSION_COOKIE_NAME)
        if not morsel:
            return None
        return verify_session_token(morsel.value)

    def _require_user(self) -> dict[str, Any] | None:
        u = self._current_user()
        if not u:
            self._send_json(401, {"error": "Plex authentication required.", "authenticated": False})
            return None
        return u

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            ui_file = BASE_DIR / "static" / "index.html"
            if ui_file.exists():
                raw_html = ui_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_html)))
                self.end_headers()
                self.wfile.write(raw_html)
                return

        if path == "/api/health":
            self._send_json(200, {"ok": True, "service": "plex-audiobook-bridge", "version": VERSION})
            return

        if path == "/api/auth/status":
            u = self._current_user()
            if not u:
                self._send_json(200, {"authenticated": False})
            else:
                self._send_json(
                    200,
                    {
                        "authenticated": True,
                        "user": u,
                        "library": LIBRARY_INDEX.stats(),
                    },
                )
            return

        if path == "/api/cover":
            raw_u = (qs.get("u") or [""])[0].strip()
            up = urllib.parse.urlparse(raw_u)
            if up.scheme not in ("http", "https") or not _is_public_hostname(up.hostname or ""):
                self._send_json(400, {"error": "Invalid cover URL."})
                return
            try:
                req = urllib.request.Request(raw_u, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    ctype = resp.headers.get("Content-Type") or "image/jpeg"
                    if not ctype.lower().startswith("image/"):
                        self._send_json(400, {"error": "Not an image."})
                        return
                    img = resp.read(6 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(img)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(img)
            except Exception:
                self.send_response(404)
                self.end_headers()
            return

        user = self._require_user()
        if not user:
            return

        try:
            if path == "/api/discover":
                data = ABOOK.discover()
                data["jobs"] = enrich_books_with_first_edition(JOBS.list_public())
                self._send_json(200, data)
            elif path == "/api/search":
                q = (qs.get("q") or [""])[0]
                sort = (qs.get("sort") or [""])[0]
                items = ABOOK.search(q, sort=sort)
                self._send_json(200, {"items": items, "query": q})
            elif path == "/api/author":
                name = (qs.get("name") or [""])[0]
                seed = (qs.get("seed") or [""])[0]
                data = ABOOK.get_author_catalogue(name, seed_id=seed)
                self._send_json(200, data)
            elif path == "/api/series":
                name = (qs.get("name") or [""])[0]
                author = (qs.get("author") or [""])[0]
                seed = (qs.get("seed") or [""])[0]
                data = ABOOK.get_series_catalogue(name, author_name=author, seed_id=seed)
                self._send_json(200, data)
            elif path.startswith("/api/book/"):
                did = path.split("/api/book/", 1)[1].strip("/")
                detail = ABOOK.get_discussion_detail(did)
                detail.pop("contentHtml", None)
                enrich_books_with_first_edition([detail], blocking=True)
                self._send_json(200, {"book": detail})
            elif path == "/api/jobs":
                self._send_json(
                    200,
                    {
                        "jobs": enrich_books_with_first_edition(JOBS.list_public()),
                        "library": LIBRARY_INDEX.stats(),
                    },
                )
            elif path == "/api/library":
                self._send_json(
                    200,
                    {
                        "stats": LIBRARY_INDEX.stats(),
                        "books": enrich_books_with_first_edition(LIBRARY_INDEX.list_books()),
                    },
                )
            elif path == "/api/library/metadata":
                author_q = (qs.get("author") or [""])[0].strip()
                folder_q = (qs.get("folder") or [""])[0].strip()
                if not author_q or not folder_q:
                    self._send_json(400, {"error": "Provide author and folder query parameters."})
                    return
                meta = LIBRARY_INDEX.get_book_metadata(author_q, folder_q)
                if not meta:
                    self._send_json(404, {"error": "Audiobook folder not found."})
                    return
                self._send_json(200, {"author": author_q, "folder": folder_q, "metadata": meta})
            else:
                self._send_json(404, {"error": "Endpoint not found."})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path == "/api/auth/plex/pin":
                pin = create_plex_pin()
                self._send_json(200, pin)
                return

            if path == "/api/auth/plex/verify":
                body = self._read_json_body()
                pin_id = str(body.get("pinId") or "").strip()
                if not pin_id:
                    self._send_json(400, {"error": "Missing pinId."})
                    return
                res = verify_plex_pin_and_authorize(pin_id)
                if res.get("denied"):
                    self._send_json(403, res)
                    return
                if res.get("authenticated") and res.get("cookie"):
                    cookie_val = (
                        f"{SESSION_COOKIE_NAME}={res['cookie']}; Path=/; "
                        f"Max-Age={SESSION_TTL_SECONDS}; HttpOnly; Secure; SameSite=Lax"
                    )
                    self._send_json(
                        200,
                        {"authenticated": True, "user": res["user"]},
                        extra_headers={"Set-Cookie": cookie_val},
                    )
                    return
                self._send_json(200, res)
                return

            if path == "/api/auth/logout":
                clear_cookie = (
                    f"{SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Lax"
                )
                self._send_json(200, {"ok": True}, extra_headers={"Set-Cookie": clear_cookie})
                return

            user = self._require_user()
            if not user:
                return

            if path == "/api/covers/resolve":
                body = self._read_json_body()
                req_items = body.get("items")
                if not isinstance(req_items, list):
                    self._send_json(400, {"error": "Provide items array."})
                    return

                def _resolve_one(entry: dict[str, Any]) -> tuple[str, dict[str, str]]:
                    cid = str(entry.get("key") or entry.get("id") or "")
                    res = FIRST_ED_COVERS.resolve(
                        str(entry.get("author") or ""),
                        str(entry.get("title") or ""),
                        series=str(entry.get("series") or ""),
                    )
                    return cid, {
                        "url": proxy_cover_url(res["url"]) if res["url"] else "",
                        "source": res["source"] if res["url"] else "",
                    }

                valid_entries = [x for x in req_items[:32] if isinstance(x, dict)]
                out_map: dict[str, dict[str, str]] = {}
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    for cid, rinfo in pool.map(_resolve_one, valid_entries):
                        if cid:
                            out_map[cid] = rinfo
                self._send_json(200, {"covers": out_map})
                return

            if path == "/api/download":
                body = self._read_json_body()
                raw_target = str(body.get("discussionId") or body.get("url") or "").strip()
                m_url = re.search(r"/d/(\d+)", raw_target, re.I)
                did = m_url.group(1) if m_url else re.sub(r"^(\d+).*$", r"\1", raw_target)
                if not did.isdigit():
                    self._send_json(400, {"error": "Provide a valid Flarum forum release ID or URL."})
                    return
                job = JOBS.enqueue(
                    did,
                    requested_by=str(user.get("username") or "plex"),
                    meta_hint=body.get("meta") if isinstance(body.get("meta"), dict) else body,
                )
                self._send_json(200, {"job": job})
                return

            if path == "/api/download/batch":
                body = self._read_json_body()
                raw_items = body.get("items")
                if not isinstance(raw_items, list) or not raw_items:
                    self._send_json(400, {"error": "Provide a non-empty items array."})
                    return
                jobs = JOBS.enqueue_batch(
                    [x for x in raw_items if isinstance(x, dict)],
                    requested_by=str(user.get("username") or "plex"),
                )
                self._send_json(200, {"jobs": jobs, "count": len(jobs)})
                return

            if path == "/api/jobs/retry":
                body = self._read_json_body()
                jid = str(body.get("jobId") or "").strip()
                if not jid:
                    self._send_json(400, {"error": "Missing jobId."})
                    return
                job = JOBS.retry_job(jid, requested_by=str(user.get("username") or "plex"))
                self._send_json(200, {"job": job})
                return

            if path == "/api/plex/sync-series":
                stats = sync_plex_series_metadata()
                self._send_json(200, {"ok": True, **stats})
                return

            self._send_json(404, {"error": "Endpoint not found."})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(
        description="Plex Audiobook Bridge — Invite-only Plex OAuth + Flarum Usenet unlock -> SABnzbd -> Plex Audiobooks daemon."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--host", default=BIND_HOST, help="Bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=PORT, help="HTTP port (default: %(default)s)")
    args = parser.parse_args()

    LIBRARY_INDEX.refresh(force=True)
    poller = threading.Thread(target=JOBS.poll_sabnzbd_loop, daemon=True)
    poller.start()
    srv = ThreadingHTTPServer((args.host, args.port), BooksAPIHandler)
    print(f"[plex-audiobook-bridge] Listening on http://{args.host}:{args.port}", file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
