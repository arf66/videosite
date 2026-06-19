"""
CivesStream – video streaming platform built with FastAPI + NiceGUI + SQLite
"""

import asyncio
import hashlib
import io
import os
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import aiofiles
import cv2
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from nicegui import app as nicegui_app, ui

# ── paths ─────────────────────────────────────────────────────────────────────
BASE = Path(__file__).parent
UPLOAD_DIR = BASE / "static" / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# ── configuration ──────────────────────────────────────────────────────────────
# Default expiry for shareable video links, in seconds.
# Change this value to adjust how long generated links remain valid.
#   3600    =  1 hour
#   86400   =  1 day
#   604800  =  1 week
#  2592000  =  30 days
SHARE_LINK_TTL_SECONDS: int = 2592000  # default: 30 days

# ── database (SQLite via built‑in sqlite3) ────────────────────────────────────
import sqlite3

DB_PATH = BASE / "civesstream.db"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                username  TEXT    UNIQUE NOT NULL,
                password  TEXT    NOT NULL,
                role      TEXT    NOT NULL DEFAULT 'user'
            )""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS videos (
                id          TEXT    PRIMARY KEY,
                title       TEXT    NOT NULL,
                description TEXT,
                filename    TEXT    NOT NULL,
                thumbnail   TEXT,
                uploaded_by TEXT,
                created_at  TEXT    NOT NULL,
                is_public   INTEGER NOT NULL DEFAULT 0
            )""")
        # Migrate existing tables that lack is_public
        try:
            db.execute("ALTER TABLE videos ADD COLUMN is_public INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass  # column already exists
        db.execute("""
            CREATE TABLE IF NOT EXISTS views (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id   TEXT    NOT NULL,
                user       TEXT,
                started_at TEXT    NOT NULL,
                duration   REAL    DEFAULT 0,
                ip_address TEXT,
                country    TEXT
            )""")
        # Migrate existing tables
        for col in [("ip_address", "TEXT"), ("country", "TEXT")]:
            try:
                db.execute(f"ALTER TABLE views ADD COLUMN {col[0]} {col[1]}")
            except Exception:
                pass
        db.execute("""
            CREATE TABLE IF NOT EXISTS ratings (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                video_id TEXT NOT NULL,
                username TEXT NOT NULL,
                stars    INTEGER NOT NULL,
                UNIQUE(video_id, username)
            )""")

        # ── Migrations: safely add columns/tables added after initial deploy ──
        migrations = [
            "ALTER TABLE videos ADD COLUMN is_public   INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE views  ADD COLUMN ip_address  TEXT",
            "ALTER TABLE views  ADD COLUMN country     TEXT",
            "ALTER TABLE users  ADD COLUMN role        TEXT NOT NULL DEFAULT 'user'",
            "ALTER TABLE groups ADD COLUMN group_token TEXT",
        ]
        for sql in migrations:
            try:
                db.execute(sql)
            except Exception:
                pass  # column already exists

        # Tables added after initial deploy — CREATE IF NOT EXISTS is safe
        db.execute("""
            CREATE TABLE IF NOT EXISTS share_tokens (
                token      TEXT PRIMARY KEY,
                video_id   TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_by TEXT NOT NULL
            )""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS groups (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT    UNIQUE NOT NULL,
                color      TEXT    NOT NULL DEFAULT '#0130A4',
                created_at TEXT    NOT NULL,
                group_token TEXT
            )""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS video_groups (
                video_id   TEXT    NOT NULL,
                group_id   INTEGER NOT NULL,
                PRIMARY KEY (video_id, group_id)
            )""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS user_groups (
                username   TEXT    NOT NULL,
                group_id   INTEGER NOT NULL,
                PRIMARY KEY (username, group_id)
            )""")

        # default admin
        pw = hashlib.sha256("1234".encode()).hexdigest()
        db.execute(
            "INSERT OR IGNORE INTO users(username,password,role) VALUES(?,?,?)",
            ("admin", pw, "admin"),
        )
        db.commit()


init_db()

# ── helpers ───────────────────────────────────────────────────────────────────

def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()


def change_password(username: str, new_pw: str) -> bool:
    try:
        with get_db() as db:
            db.execute("UPDATE users SET password=? WHERE username=?",
                       (hash_pw(new_pw), username))
            db.commit()
        return True
    except Exception:
        return False


def check_login(username: str, password: str):
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM users WHERE username=? AND password=?",
            (username, hash_pw(password)),
        ).fetchone()
    return dict(row) if row else None


def create_share_token(video_id: str, created_by: str, ttl: int = None) -> str:
    """Create a single-use shareable token for a video. Returns the token string."""
    if ttl is None:
        ttl = SHARE_LINK_TTL_SECONDS
    token = str(uuid.uuid4()).replace("-", "")
    now = datetime.utcnow()
    expires = now + timedelta(seconds=ttl)
    with get_db() as db:
        db.execute(
            "INSERT INTO share_tokens(token,video_id,created_at,expires_at,created_by) VALUES(?,?,?,?,?)",
            (token, video_id, now.isoformat(), expires.isoformat(), created_by),
        )
        db.commit()
    return token


def validate_share_token(token: str):
    """Return the video_id if the token is valid and not expired, else None."""
    with get_db() as db:
        row = db.execute(
            "SELECT video_id, expires_at FROM share_tokens WHERE token=?", (token,)
        ).fetchone()
    if not row:
        return None
    if datetime.utcnow() > datetime.fromisoformat(row["expires_at"]):
        return None
    return row["video_id"]


def get_video_tokens(video_id: str):
    """Return all active (non-expired) share tokens for a video."""
    now = datetime.utcnow().isoformat()
    with get_db() as db:
        rows = db.execute(
            """SELECT token, created_at, expires_at, created_by
               FROM share_tokens WHERE video_id=? AND expires_at > ?
               ORDER BY created_at DESC""",
            (video_id, now),
        ).fetchall()
    return [dict(r) for r in rows]


def revoke_share_token(token: str):
    with get_db() as db:
        db.execute("DELETE FROM share_tokens WHERE token=?", (token,))
        db.commit()


def get_videos(public_only: bool = False, username: str = None,
               role: str = "user", is_guest_user: bool = False):
    with get_db() as db:
        rows = db.execute("SELECT * FROM videos ORDER BY created_at DESC").fetchall()
    all_videos = [dict(r) for r in rows]
    if public_only:
        return [v for v in all_videos if v.get("is_public")]
    if role == "admin" or username is None:
        return all_videos
    return [v for v in all_videos
            if user_can_see_video(username, v, role, is_guest_user)]


def get_video(vid_id: str):
    with get_db() as db:
        row = db.execute("SELECT * FROM videos WHERE id=?", (vid_id,)).fetchone()
    return dict(row) if row else None


def delete_video(vid_id: str):
    v = get_video(vid_id)
    if v:
        for f in [v["filename"], v.get("thumbnail", "")]:
            if f:
                p = UPLOAD_DIR / f
                if p.exists():
                    p.unlink()
        with get_db() as db:
            db.execute("DELETE FROM videos WHERE id=?", (vid_id,))
            db.execute("DELETE FROM views WHERE video_id=?", (vid_id,))
            db.execute("DELETE FROM ratings WHERE video_id=?", (vid_id,))
            db.commit()


def toggle_video_public(video_id: str):
    """Flip the is_public flag of a video."""
    with get_db() as db:
        db.execute("UPDATE videos SET is_public = 1 - is_public WHERE id=?", (video_id,))
        db.commit()


def get_groups():
    with get_db() as db:
        rows = db.execute("SELECT * FROM groups ORDER BY name").fetchall()
    return [dict(r) for r in rows]


def ensure_group_token(group_id: int) -> str:
    """Return the permanent group token, creating one if it doesn't exist yet."""
    with get_db() as db:
        row = db.execute(
            "SELECT group_token FROM groups WHERE id=?", (group_id,)
        ).fetchone()
    if row and row["group_token"]:
        return row["group_token"]
    # Create a new token
    token = str(uuid.uuid4()).replace("-", "")
    with get_db() as db:
        db.execute("UPDATE groups SET group_token=? WHERE id=?", (token, group_id))
        db.commit()
    return token


def get_group_by_token(token: str):
    """Return the group dict for a given token, or None."""
    with get_db() as db:
        row = db.execute(
            "SELECT * FROM groups WHERE group_token=?", (token,)
        ).fetchone()
    return dict(row) if row else None


def get_group_videos(group_id: int):
    """Return all restricted videos that belong to this group."""
    with get_db() as db:
        rows = db.execute(
            """SELECT v.* FROM videos v
               JOIN video_groups vg ON vg.video_id=v.id
               WHERE vg.group_id=? AND v.is_public=0
               ORDER BY v.created_at DESC""",
            (group_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def create_group(name: str, color: str) -> bool:
    try:
        with get_db() as db:
            db.execute(
                "INSERT INTO groups(name,color,created_at) VALUES(?,?,?)",
                (name.strip(), color, datetime.utcnow().isoformat()),
            )
            db.commit()
        return True
    except Exception:
        return False


def delete_group(group_id: int):
    with get_db() as db:
        db.execute("DELETE FROM groups WHERE id=?", (group_id,))
        db.commit()


# ── video-group helpers ───────────────────────────────────────────────────────

def get_video_groups(video_id: str):
    with get_db() as db:
        rows = db.execute(
            """SELECT g.id, g.name, g.color FROM groups g
               JOIN video_groups vg ON vg.group_id=g.id
               WHERE vg.video_id=? ORDER BY g.name""", (video_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def set_video_groups(video_id: str, group_ids: list):
    with get_db() as db:
        db.execute("DELETE FROM video_groups WHERE video_id=?", (video_id,))
        for gid in group_ids:
            db.execute("INSERT OR IGNORE INTO video_groups(video_id,group_id) VALUES(?,?)",
                       (video_id, gid))
        db.commit()


# ── user-group helpers ────────────────────────────────────────────────────────

def get_user_groups(username: str):
    with get_db() as db:
        rows = db.execute(
            """SELECT g.id, g.name, g.color FROM groups g
               JOIN user_groups ug ON ug.group_id=g.id
               WHERE ug.username=? ORDER BY g.name""", (username,)
        ).fetchall()
    return [dict(r) for r in rows]


def set_user_groups(username: str, group_ids: list):
    with get_db() as db:
        db.execute("DELETE FROM user_groups WHERE username=?", (username,))
        for gid in group_ids:
            db.execute("INSERT OR IGNORE INTO user_groups(username,group_id) VALUES(?,?)",
                       (username, gid))
        db.commit()


def user_can_see_video(username: str, video: dict, role: str, is_guest_user: bool) -> bool:
    """Return True if the user is allowed to see this video."""
    # Only admins see everything — authors are subject to group checks like regular users
    if role == "admin":
        return True
    # Public videos: visible to everyone except guests (who see only public)
    if video.get("is_public"):
        return True
    # Restricted + no groups assigned → only admins/authors (handled above)
    video_group_ids = {r["id"] for r in get_video_groups(video["id"])}
    if not video_group_ids:
        # Restricted with no group = only admin/author can see
        return False
    # Guest never sees restricted
    if is_guest_user:
        return False
    # Regular user: must share at least one group
    user_group_ids = {r["id"] for r in get_user_groups(username)}
    return bool(video_group_ids & user_group_ids)


def record_view(video_id: str, username: str, ip_address: str = "", country: str = ""):
    with get_db() as db:
        db.execute(
            "INSERT INTO views(video_id,user,started_at,ip_address,country) VALUES(?,?,?,?,?)",
            (video_id, username, datetime.utcnow().isoformat(), ip_address, country),
        )
        db.commit()


async def geolocate_ip(ip: str) -> str:
    """Return country name for an IP using ip-api.com (free, no key, 45 req/min).
    Falls back to ipapi.co if ip-api.com fails. Returns "" on any error.
    """
    if not ip or ip in ("127.0.0.1", "::1", "testclient"):
        return "Local"
    # Private / RFC-1918 ranges — no point querying
    import ipaddress
    try:
        addr = ipaddress.ip_address(ip)
        if addr.is_private or addr.is_loopback or addr.is_link_local:
            return "Local"
    except ValueError:
        pass

    import httpx, json as _json
    # Primary: ip-api.com — JSON response with status field, reliable free tier
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            r = await client.get(
                f"http://ip-api.com/json/{ip}",
                params={"fields": "status,country"},
                headers={"User-Agent": "CivesStream/1.0"},
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("status") == "success" and data.get("country"):
                    return data["country"]
    except Exception:
        pass

    # Fallback: ipapi.co — plain text endpoint
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            r = await client.get(f"https://ipapi.co/{ip}/country_name/")
            if r.status_code == 200:
                val = r.text.strip()
                # Reject known error/rate-limit strings
                if val and len(val) < 60 and val not in (
                    "Undefined", "undefined", "None", "null",
                    "Reserved", "Private", ""
                ) and not val.startswith("{"):
                    return val
    except Exception:
        pass

    return ""


def update_view_duration(video_id: str, username: str, duration: float):
    with get_db() as db:
        db.execute(
            """UPDATE views SET duration=?
               WHERE id=(SELECT id FROM views WHERE video_id=? AND user=?
                         ORDER BY started_at DESC LIMIT 1)""",
            (duration, video_id, username),
        )
        db.commit()


def get_stats(from_dt: str, to_dt: str):
    with get_db() as db:
        rows = db.execute(
            """SELECT v.title, vw.video_id, COUNT(vw.id) as viewers,
                      COALESCE(SUM(vw.duration),0) as total_secs
               FROM views vw
               JOIN videos v ON v.id=vw.video_id
               WHERE vw.started_at BETWEEN ? AND ?
               GROUP BY vw.video_id
               ORDER BY viewers DESC""",
            (from_dt, to_dt),
        ).fetchall()
    return [dict(r) for r in rows]


def get_country_stats(from_dt: str, to_dt: str):
    """Views grouped by country for the given time range."""
    with get_db() as db:
        rows = db.execute(
            """SELECT COALESCE(NULLIF(country,''),'Unknown') as country,
                      COUNT(*) as views
               FROM views
               WHERE started_at BETWEEN ? AND ?
               GROUP BY country
               ORDER BY views DESC""",
            (from_dt, to_dt),
        ).fetchall()
    return [dict(r) for r in rows]


def get_video_viewers(video_id: str, from_dt: str, to_dt: str):
    """Return per-user view details for a specific video in the given time range."""
    with get_db() as db:
        rows = db.execute(
            """SELECT user, MAX(started_at) as last_viewed, COUNT(*) as view_count,
                      COALESCE(SUM(duration),0) as total_secs
               FROM views
               WHERE video_id=? AND started_at BETWEEN ? AND ?
               GROUP BY user
               ORDER BY last_viewed DESC""",
            (video_id, from_dt, to_dt),
        ).fetchall()
    return [dict(r) for r in rows]


def get_or_create_rating(video_id: str, username: str):
    with get_db() as db:
        row = db.execute(
            "SELECT stars FROM ratings WHERE video_id=? AND username=?",
            (video_id, username),
        ).fetchone()
    return row["stars"] if row else 0


def set_rating(video_id: str, username: str, stars: int):
    with get_db() as db:
        db.execute(
            """INSERT INTO ratings(video_id,username,stars) VALUES(?,?,?)
               ON CONFLICT(video_id,username) DO UPDATE SET stars=excluded.stars""",
            (video_id, username, stars),
        )
        db.commit()


def avg_rating(video_id: str):
    with get_db() as db:
        row = db.execute(
            "SELECT AVG(stars) as avg, COUNT(*) as cnt FROM ratings WHERE video_id=?",
            (video_id,),
        ).fetchone()
    return (round(row["avg"] or 0, 1), row["cnt"])


def extract_thumbnail(video_path: Path, thumb_path: Path):
    cap = cv2.VideoCapture(str(video_path))
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.set(cv2.CAP_PROP_POS_FRAMES, min(total // 4, 30))
    ret, frame = cap.read()
    cap.release()
    if ret:
        h, w = frame.shape[:2]
        # crop to 16:9
        target_w = w
        target_h = int(w * 9 / 16)
        if target_h > h:
            target_h = h
            target_w = int(h * 16 / 9)
        y0 = (h - target_h) // 2
        x0 = (w - target_w) // 2
        crop = frame[y0:y0+target_h, x0:x0+target_w]
        resized = cv2.resize(crop, (300, 169))
        cv2.imwrite(str(thumb_path), resized)
        return True
    return False


# ── FastAPI setup ─────────────────────────────────────────────────────────────
fast_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
fast_app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@fast_app.get("/stream/{filename}")
async def stream_video(filename: str, request: Request):
    path = UPLOAD_DIR / filename
    if not path.exists():
        return Response(status_code=404)
    file_size = path.stat().st_size
    range_header = request.headers.get("range")
    if range_header:
        start, end = range_header.replace("bytes=", "").split("-")
        start = int(start)
        end = int(end) if end else file_size - 1
        chunk = end - start + 1

        async def gen():
            async with aiofiles.open(path, "rb") as f:
                await f.seek(start)
                remaining = chunk
                while remaining:
                    data = await f.read(min(65536, remaining))
                    if not data:
                        break
                    remaining -= len(data)
                    yield data

        return StreamingResponse(
            gen(),
            status_code=206,
            media_type="video/mp4",
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Accept-Ranges": "bytes",
                "Content-Length": str(chunk),
            },
        )
    else:
        return FileResponse(path, media_type="video/mp4",
                            headers={"Accept-Ranges": "bytes",
                                     "Content-Length": str(file_size)})


# ── session state helpers ──────────────────────────────────────────────────────
def get_user() -> Optional[dict]:
    return nicegui_app.storage.user.get("user")


def set_user(u):
    nicegui_app.storage.user["user"] = u


def is_admin() -> bool:
    u = get_user()
    return u is not None and u.get("role") == "admin"


def is_guest() -> bool:
    u = get_user()
    return u is not None and u.get("is_guest", False)


def is_author() -> bool:
    u = get_user()
    return u is not None and u.get("role") in ("admin", "author")


def can_upload() -> bool:
    """Admins and authors can upload videos."""
    u = get_user()
    return u is not None and u.get("role") in ("admin", "author")


# ── CSS / design tokens ────────────────────────────────────────────────────────
GLOBAL_CSS = """
@import url('https://fonts.googleapis.com/css2?family=Syne:wght@400;600;700;800&family=DM+Sans:wght@300;400;500&display=swap');

:root {
    --navy: #0130A4;
    --orange: #FF8532;
    --green: #10781F;
    --dark: #010101;
    --off-white: #F9F9F9;
    --card-bg: #0d1a3a;
    --surface: #0a1628;
}

body, .nicegui-content {
    background-color: var(--dark) !important;
    background-image: url('/static/bg.png') !important;
    background-size: cover !important;
    background-position: center top !important;
    background-attachment: fixed !important;
    font-family: 'DM Sans', sans-serif !important;
    color: var(--off-white) !important;
    min-height: 100vh;
}

/* Dark overlay so text stays readable over the crowd image */
body::before {
    content: '';
    position: fixed;
    inset: 0;
    background: rgba(1, 1, 1, 0.72);
    z-index: 0;
    pointer-events: none;
}

.nicegui-content > * {
    position: relative;
    z-index: 1;
}

.q-header { background: #010101 !important; border-bottom: 1px solid rgba(1,48,164,0.4); }
.q-toolbar { padding: 8px 24px !important; }

h1,h2,h3,h4 { font-family: 'Syne', sans-serif !important; }

.hero-title {
    font-family: 'Syne', sans-serif;
    font-size: 2.6rem;
    font-weight: 800;
    line-height: 1.1;
    background: linear-gradient(135deg, #ffffff 0%, #FF8532 60%, #0130A4 100%);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
}

.video-card {
    background: rgba(8,14,30,0.90) !important;
    border: 1px solid rgba(1,48,164,0.3);
    border-radius: 12px;
    overflow: hidden;
    transition: all 0.25s ease;
    cursor: pointer;
    backdrop-filter: blur(4px);
}
.video-card:hover {
    border-color: var(--orange);
    transform: translateY(-3px);
    box-shadow: 0 12px 40px rgba(255,133,50,0.18);
}

.btn-primary {
    background: var(--navy) !important;
    color: white !important;
    font-family: 'Syne', sans-serif !important;
    font-weight: 600 !important;
    border-radius: 6px !important;
    letter-spacing: 0.5px;
}
.btn-primary:hover { background: #0240c8 !important; }

.btn-orange {
    background: var(--orange) !important;
    color: white !important;
    font-family: 'Syne', sans-serif !important;
    font-weight: 600 !important;
    border-radius: 6px !important;
}

.btn-danger {
    background: #c0392b !important;
    color: white !important;
    font-family: 'Syne', sans-serif !important;
    font-weight: 600 !important;
    border-radius: 6px !important;
}

.tag-admin {
    background: var(--orange);
    color: white;
    font-size: 0.65rem;
    padding: 2px 8px;
    border-radius: 20px;
    font-family: 'Syne', sans-serif;
    font-weight: 700;
    letter-spacing: 1px;
    text-transform: uppercase;
}

.tag-user {
    background: var(--navy);
    color: white;
    font-size: 0.65rem;
    padding: 2px 8px;
    border-radius: 20px;
    font-family: 'Syne', sans-serif;
    font-weight: 700;
    letter-spacing: 1px;
    text-transform: uppercase;
}

.tag-author {
    background: #10781F;
    color: white;
    font-size: 0.65rem;
    padding: 2px 8px;
    border-radius: 20px;
    font-family: 'Syne', sans-serif;
    font-weight: 700;
    letter-spacing: 1px;
    text-transform: uppercase;
}

.stat-card {
    background: var(--card-bg);
    border: 1px solid rgba(1,48,164,0.4);
    border-radius: 10px;
    padding: 20px;
}

.nav-link {
    font-family: 'Syne', sans-serif !important;
    font-weight: 600 !important;
    color: rgba(249,249,249,0.8) !important;
    font-size: 0.9rem !important;
}
.nav-link:hover { color: var(--orange) !important; }

.footer-bar {
    border-top: 1px solid rgba(1,48,164,0.35);
    margin-top: 60px;
    padding: 24px 40px;
    background: var(--dark);
    font-size: 0.8rem;
    color: rgba(249,249,249,0.5);
    font-family: 'DM Sans', sans-serif;
}

/* ── Video grid: responsive columns ── */
.video-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 16px;
    align-items: start;
}

/* ── Watch layout: side-by-side by default ── */
.watch-layout {
    display: flex;
    flex-wrap: nowrap;
    align-items: flex-start;
    gap: 24px;
}

/* ── Responsive ── */
@media (max-width: 900px) {
    .video-grid {
        grid-template-columns: repeat(2, 1fr);
        gap: 12px;
    }

    /* Carousel: hide thumbnail, show info full-width */
    .carousel-thumb {
        display: none !important;
    }
    .carousel-slide-inner {
        flex-direction: column !important;
    }
    .carousel-slide-inner > div:last-child {
        border-radius: 16px !important;
    }

    /* Watch: stack video above info panel */
    .watch-layout {
        flex-direction: column !important;
        flex-wrap: wrap !important;
    }
    .watch-info-panel {
        width: 100% !important;
        flex: unset !important;
        border-radius: 12px !important;
        box-sizing: border-box;
    }
}

@media (max-width: 600px) {
    /* Login */
    .login-card {
        min-width: unset !important;
        width: calc(100vw - 32px) !important;
        padding: 28px 18px !important;
        border-radius: 12px !important;
    }

    /* Single-column gallery on phones */
    .video-grid {
        grid-template-columns: 1fr;
        gap: 10px;
    }

    /* Header */
    .header-title { font-size: 0.95rem !important; }

    /* Footer */
    .footer-bar { padding: 16px 14px !important; }

    /* Hero title */
    .hero-title { font-size: 1.7rem !important; }

    /* Watch info panel full padding reduction */
    .watch-info-panel { padding: 18px 16px !important; }
}

@media (max-width: 400px) {
    .login-card { padding: 20px 14px !important; }
    .hero-title { font-size: 1.4rem !important; }
    .video-grid { gap: 8px; }
}

.section-title {
    font-family: 'Syne', sans-serif;
    font-weight: 800;
    font-size: 1.6rem;
    color: var(--off-white);
}

.upload-zone {
    border: 2px dashed rgba(1,48,164,0.5);
    border-radius: 12px;
    padding: 40px;
    text-align: center;
    background: rgba(1,48,164,0.06);
    transition: border-color 0.2s;
}
.upload-zone:hover { border-color: var(--orange); }

.q-carousel { background: transparent !important; }
.q-carousel__slide { padding: 8px !important; }

.q-rating__icon { font-size: 1.4rem !important; }

.login-card {
    background: var(--card-bg);
    border: 1px solid rgba(1,48,164,0.4);
    border-radius: 16px;
    padding: 48px 40px;
    min-width: 380px;
    width: min(440px, calc(100vw - 32px));
    box-shadow: 0 24px 80px rgba(0,0,0,0.5);
    box-sizing: border-box;
}

.q-field--dark .q-field__control { background: rgba(1,48,164,0.12) !important; }
.q-field__label { color: rgba(249,249,249,0.6) !important; }
"""


# ── shared layout helpers ──────────────────────────────────────────────────────
def make_header(current_page="home"):
    user = get_user()
    with ui.header().classes("q-header"):
        with ui.row().classes("items-center full-width q-toolbar"):
            ui.html('<img src="/static/logo_clean.svg" style="height:40px;width:auto;">')
            ui.label("CivesStream").style(
                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.2rem;"
                "color:white;margin-left:10px;letter-spacing:-0.5px;"
            )
            ui.space()
            if user:
                # ── Role badge + username ──────────────────────────────────
                with ui.row().classes("items-center gap-2 q-mr-sm"):
                    _role = get_user().get("role", "user")
                    if _role == "admin":
                        ui.html('<span class="tag-admin">Admin</span>')
                    elif _role == "author":
                        ui.html('<span class="tag-author">Author</span>')
                    elif not is_guest():
                        ui.html('<span class="tag-user">User</span>')
                    if not is_guest():
                        ui.label(user["username"]).style(
                            "color:white;font-family:'Syne',sans-serif;font-weight:600;"
                        )

                # ── Change-password dialog (pre-built at render time) ──────
                if not is_guest():
                    with ui.dialog() as pw_dlg:
                        with ui.card().style(
                            "background:var(--card-bg);border-radius:14px;padding:32px;"
                            "min-width:360px;border:1px solid rgba(1,48,164,0.4);"
                        ):
                            ui.label("Change Password").style(
                                "font-family:'Syne',sans-serif;font-weight:800;"
                                "font-size:1.2rem;color:white;margin-bottom:16px;"
                            )
                            cur_pw  = ui.input("Current password",  password=True, password_toggle_button=True).classes("full-width").props("dark outlined")
                            new_pw1 = ui.input("New password",       password=True, password_toggle_button=True).classes("full-width q-mt-sm").props("dark outlined")
                            new_pw2 = ui.input("Confirm new password", password=True, password_toggle_button=True).classes("full-width q-mt-sm").props("dark outlined")
                            pw_err  = ui.label("").style("color:#e74c3c;font-size:0.85rem;margin-top:6px;")
                            def do_change_pw(uname=user["username"]):
                                if not check_login(uname, cur_pw.value):
                                    pw_err.set_text("Current password is incorrect.")
                                    return
                                if len(new_pw1.value) < 4:
                                    pw_err.set_text("New password must be at least 4 characters.")
                                    return
                                if new_pw1.value != new_pw2.value:
                                    pw_err.set_text("Passwords do not match.")
                                    return
                                change_password(uname, new_pw1.value)
                                stored = get_user()
                                stored["password"] = hash_pw(new_pw1.value)
                                set_user(stored)
                                pw_err.set_text("")
                                cur_pw.set_value("")
                                new_pw1.set_value("")
                                new_pw2.set_value("")
                                pw_dlg.close()
                                ui.notify("Password changed successfully!", color="positive", icon="lock")
                            with ui.row().classes("q-mt-lg gap-2 justify-end"):
                                ui.button("Cancel", on_click=pw_dlg.close).classes("btn-primary")
                                ui.button("Save", on_click=do_change_pw).classes("btn-orange")

                # ── Burger menu ────────────────────────────────────────────
                with ui.button(icon="menu").props("flat round").style("color:white;"):
                    with ui.menu().props("dark").style(
                        "background:rgba(8,14,30,0.97);border:1px solid rgba(1,48,164,0.5);"
                        "border-radius:10px;min-width:200px;"
                    ):
                        ui.menu_item("🎬  Gallery",   on_click=lambda: ui.navigate.to("/")).style(_menu_item_style())
                        ui.separator().style("border-color:rgba(1,48,164,0.3);")
                        if can_upload():
                            ui.menu_item("⬆  Upload Video", on_click=lambda: ui.navigate.to("/upload")).style(_menu_item_style())
                        if is_admin():
                            ui.menu_item("👥  Users",   on_click=lambda: ui.navigate.to("/users")).style(_menu_item_style())
                            ui.menu_item("🏷  Groups",  on_click=lambda: ui.navigate.to("/groups")).style(_menu_item_style())
                            ui.menu_item("📊  Stats",   on_click=lambda: ui.navigate.to("/stats")).style(_menu_item_style())
                            ui.menu_item("📖  Docs",    on_click=lambda: ui.navigate.to("/docs")).style(_menu_item_style())
                        if can_upload():
                            ui.menu_item("📄  PDF → Video", on_click=lambda: ui.navigate.to("/pdf2video")).style(_menu_item_style())
                        ui.separator().style("border-color:rgba(1,48,164,0.3);")
                        if not is_guest():
                            ui.menu_item("🔒  Change Password", on_click=pw_dlg.open).style(_menu_item_style())
                        ui.menu_item("🚪  Logout", on_click=do_logout).style(_menu_item_style("var(--orange)"))


def _menu_item_style(color="rgba(249,249,249,0.85)"):
    return (
        f"color:{color};font-family:'DM Sans',sans-serif;font-size:0.9rem;"
        "padding:10px 18px;"
    )


def do_logout():
    nicegui_app.storage.user.clear()
    ui.navigate.to("/login")


def make_footer():
    with ui.element("div").classes("footer-bar"):
        with ui.row().classes("items-center justify-between"):
            ui.label("© 2026 Cives Ltd. All rights reserved.")
            ui.label("CivesStream Platform")


# ── guest entry point ─────────────────────────────────────────────────────────
@ui.page("/guest")
def guest_page():
    """Auto-login as guest (role=user, no password change, public videos only)."""
    guest = {"id": 0, "username": "guest", "role": "user", "is_guest": True}
    set_user(guest)
    ui.navigate.to("/")


# ── login page ─────────────────────────────────────────────────────────────────
@ui.page("/login")
def login_page():
    ui.add_head_html('<meta name="viewport" content="width=device-width, initial-scale=1.0">')
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    if get_user():
        ui.navigate.to("/")
        return

    with ui.column().classes("items-center justify-center").style("min-height:100vh;"):
        with ui.column().classes("login-card items-center gap-4"):
            ui.html('<img src="/static/logo_clean.svg" style="height:90px;width:auto;">')
            ui.label("CivesStream").classes("hero-title").style("font-size:2rem;text-align:center;")
            ui.label("Sign in to continue").style("color:rgba(249,249,249,0.5);font-size:0.9rem;")
            username = ui.input("Username").classes("full-width").props("dark outlined")
            password = ui.input("Password", password=True, password_toggle_button=True).classes("full-width").props("dark outlined")
            error_label = ui.label("").style("color:#e74c3c;font-size:0.85rem;")

            def do_login():
                u = check_login(username.value.strip(), password.value)
                if u:
                    set_user(u)
                    ui.navigate.to("/")
                else:
                    error_label.set_text("Invalid credentials")

            password.on("keydown.enter", do_login)
            ui.button("Sign In", on_click=do_login).classes("btn-primary full-width").style("height:44px;")


# ── gallery / home page ────────────────────────────────────────────────────────
@ui.page("/")
def home_page():
    ui.add_head_html('<meta name="viewport" content="width=device-width, initial-scale=1.0">')
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user:
        ui.navigate.to("/login")
        return

    make_header("home")
    _u = get_user()
    videos = get_videos(
        public_only=is_guest(),
        username=_u.get("username") if _u else None,
        role=_u.get("role", "user") if _u else "user",
        is_guest_user=is_guest(),
    )

    with ui.column().classes("q-pa-lg full-width").style("max-width:1200px;margin:0 auto;"):
        # hero strip
        with ui.row().classes("items-center justify-between q-mb-lg").style("padding-top:20px;"):
            ui.label("Video Gallery").classes("section-title")
            if can_upload():
                ui.button("+ Upload Video", on_click=lambda: ui.navigate.to("/upload")).classes("btn-orange")

        if not videos:
            with ui.column().classes("items-center q-pa-xl"):
                ui.icon("videocam_off", size="4rem").style("color:rgba(249,249,249,0.2);")
                ui.label("No videos yet.").style("color:rgba(249,249,249,0.4);font-family:'Syne',sans-serif;font-size:1.2rem;")
            make_footer()
            return

        # ── Carousel ──────────────────────────────────────────────────────────
        # Show featured (first) video in carousel, then grid below
        featured = videos[:min(5, len(videos))]

        with ui.carousel(animated=True, arrows=True, navigation=True).props("height=320px").style(
            "background:rgba(8,14,30,0.92);border-radius:16px;border:1px solid rgba(1,48,164,0.4);margin-bottom:40px;backdrop-filter:blur(6px);"
        ):
            for v in featured:
                with ui.carousel_slide().classes("q-pa-none"):
                    with ui.row().classes("full-width full-height no-wrap items-stretch carousel-slide-inner").style("flex-wrap:nowrap;"):
                        # thumbnail
                        thumb_url = f"/static/uploads/{v['thumbnail']}" if v.get("thumbnail") else "https://placehold.co/400x225/0d1a3a/FF8532?text=▶"
                        with ui.element("div").style(
                            "flex:0 0 400px;background:#000;border-radius:16px 0 0 16px;overflow:hidden;"
                            "display:flex;align-items:center;justify-content:center;"
                        ).classes("carousel-thumb"):
                            ui.image(thumb_url).style("width:400px;height:225px;object-fit:cover;")
                        # info
                        with ui.column().classes("q-pa-xl justify-center gap-3").style("flex:1;background:rgba(5,10,25,0.88);border-radius:0 16px 16px 0;min-width:0;"):
                            avg, cnt = avg_rating(v["id"])
                            ui.label(v["title"]).style(
                                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.5rem;color:white;"
                            )
                            ui.label(v.get("description", "") or "").style(
                                "color:rgba(249,249,249,0.6);font-size:0.9rem;line-height:1.5;"
                                "display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden;"
                            )
                            with ui.row().classes("items-center gap-2"):
                                ui.icon("star", size="sm").style("color:#FF8532;")
                                ui.label(f"{avg} ({cnt} vote{'s' if cnt!=1 else ''})").style(
                                    "color:rgba(249,249,249,0.5);font-size:0.85rem;"
                                )
                            vid_id = v["id"]
                            ui.button("▶ Watch Now", on_click=lambda vid=vid_id: ui.navigate.to(f"/watch/{vid}")).classes("btn-orange").style("align-self:flex-start;")

        # ── Filters + Video grid ────────────────────────────────────────────────
        if len(videos) > 0:
            all_groups_for_filter = get_groups()

            # Filter state
            filt = {
                "visibility": "All",   # "All" | "Public" | "Restricted"
                "groups": [],          # list of group ids (empty = all)
                "stars": 0,            # 0 = all, 1-5 = minimum rating
            }

            # ── Filter bar ──────────────────────────────────────────────────
            # count_lbl lives OUTSIDE the refreshable so it isn't destroyed on refresh
            count_lbl = ui.label("").style(
                "color:rgba(249,249,249,0.6);font-size:0.82rem;margin-bottom:4px;"
            )

            with ui.element("div").style(
                "background:rgba(8,14,30,0.88);backdrop-filter:blur(6px);"
                "border:1px solid rgba(1,48,164,0.35);border-radius:12px;"
                "padding:14px 18px;margin-bottom:16px;"
            ):
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    # Visibility dropdown
                    vis_sel = ui.select(
                        ["All", "Public", "Restricted"],
                        value="All",
                        label="Visibility",
                        on_change=lambda _: video_grid.refresh(),
                    ).props("dark outlined dense").style("min-width:140px;")
    
                    # Groups multi-select (only shown if there are groups)
                    group_sel = None
                    if all_groups_for_filter:
                        group_sel = ui.select(
                            [g["name"] for g in all_groups_for_filter],
                            multiple=True,
                            label="Groups",
                            value=[],
                            on_change=lambda _: video_grid.refresh(),
                        ).props("dark outlined dense use-chips").style("min-width:180px;")
    
                    # Stars dropdown
                    star_sel = ui.select(
                        {0: "Any rating", 1: "★ 1+", 2: "★★ 2+",
                         3: "★★★ 3+", 4: "★★★★ 4+", 5: "★★★★★ 5"},
                        value=0,
                        label="Min rating",
                        on_change=lambda _: video_grid.refresh(),
                    ).props("dark outlined dense").style("min-width:140px;")
    
                    # Clear button
                    def clear_filters():
                        vis_sel.set_value("All")
                        if group_sel:
                            group_sel.set_value([])
                        star_sel.set_value(0)
                        video_grid.refresh()
    
                    ui.button("Clear", icon="filter_alt_off",
                              on_click=clear_filters).props("flat dense").style(
                        "color:rgba(249,249,249,0.5);font-size:0.8rem;"
                    )
    
                # ── Refreshable grid ─────────────────────────────────────────────
            @ui.refreshable
            def video_grid():
                # Apply filters
                sel_groups_names = group_sel.value if group_sel else []
                sel_group_ids = {
                    g["id"] for g in all_groups_for_filter
                    if g["name"] in sel_groups_names
                } if sel_groups_names else set()
                min_stars = star_sel.value or 0
                vis = vis_sel.value

                filtered = []
                for v in videos:
                    # Visibility filter
                    if vis == "Public" and not v.get("is_public"):
                        continue
                    if vis == "Restricted" and v.get("is_public"):
                        continue
                    # Group filter
                    if sel_group_ids:
                        vg_ids = {g["id"] for g in get_video_groups(v["id"])}
                        if not (vg_ids & sel_group_ids):
                            continue
                    # Stars filter
                    if min_stars > 0:
                        avg_v, _ = avg_rating(v["id"])
                        if avg_v < min_stars:
                            continue
                    filtered.append(v)

                # Update count label (lives outside the refreshable container)
                try:
                    count_lbl.set_text(
                        f"{len(filtered)} video{'s' if len(filtered) != 1 else ''}"
                    )
                except Exception:
                    pass  # label may not be ready on first render

                if not filtered:
                    with ui.column().classes("items-center q-pa-xl"):
                        ui.icon("search_off", size="3rem").style(
                            "color:rgba(249,249,249,0.2);"
                        )
                        ui.label("No videos match the selected filters.").style(
                            "color:rgba(249,249,249,0.4);font-size:0.95rem;"
                        )
                    return

                with ui.element("div").classes("full-width video-grid"):
                    for v in filtered:
                        vid_id = v["id"]
                        avg, cnt = avg_rating(v["id"])
                        thumb_url = f"/static/uploads/{v['thumbnail']}" if v.get("thumbnail") else "https://placehold.co/300x169/0d1a3a/FF8532?text=▶"
                        with ui.card().classes("video-card"):
                            ui.image(thumb_url).style("width:100%;height:169px;object-fit:cover;")
                            with ui.column().classes("q-pa-sm gap-1"):
                                with ui.row().classes("items-center justify-between"):
                                    ui.label(v["title"]).style(
                                        "font-family:'Syne',sans-serif;font-weight:700;font-size:0.9rem;color:white;"
                                        "overflow:hidden;white-space:nowrap;text-overflow:ellipsis;flex:1;"
                                    )
                                    if v.get("is_public"):
                                        ui.html('<span style="background:#10781F;color:white;font-size:0.6rem;padding:2px 6px;border-radius:10px;font-weight:700;letter-spacing:0.5px;">PUBLIC</span>')
                                    else:
                                        ui.html('<span style="background:#555;color:white;font-size:0.6rem;padding:2px 6px;border-radius:10px;font-weight:700;letter-spacing:0.5px;">RESTRICTED</span>')
                                with ui.row().classes("items-center gap-1"):
                                    ui.icon("star", size="xs").style("color:#FF8532;")
                                    ui.label(f"{avg} · {cnt} votes").style("color:rgba(249,249,249,0.45);font-size:0.75rem;")
                                ui.label(v.get("description", "")[:60] + ("…" if len(v.get("description",""))>60 else "")).style(
                                    "color:rgba(249,249,249,0.5);font-size:0.78rem;line-height:1.4;"
                                )
                                # Group badges (restricted videos only)
                                if not v.get("is_public"):
                                    _vgroups = get_video_groups(v["id"])
                                    if _vgroups:
                                        with ui.row().classes("gap-1 q-mt-xs flex-wrap"):
                                            for _g in _vgroups:
                                                ui.html(
                                                    f'<span style="background:{_g["color"]};color:white;'
                                                    f'font-size:0.58rem;padding:1px 6px;border-radius:8px;'
                                                    f'font-weight:700;letter-spacing:0.4px;">{_g["name"]}</span>'
                                                )
                            # Open button for non-admins (always shown), admin has it in the action row
                            if not is_admin():
                                ui.button("▶ Open", on_click=lambda vid=vid_id: ui.navigate.to(f"/watch/{vid}")).classes("btn-orange q-mt-xs").style(
                                    "width:100%;font-size:0.75rem;height:32px;"
                                )
                            if is_admin():
                                # ── Pre-build dialogs at render time ──────────
                                # Delete dialog
                                with ui.dialog() as dlg, ui.card().style("background:var(--card-bg);border-radius:12px;padding:24px;min-width:320px;"):
                                    ui.label(f'Delete "{v["title"]}"?').style("font-family:'Syne',sans-serif;font-weight:700;font-size:1.1rem;color:white;")
                                    ui.label("This action cannot be undone.").style("color:rgba(249,249,249,0.5);font-size:0.85rem;")
                                    with ui.row().classes("q-mt-md gap-2"):
                                        ui.button("Cancel", on_click=dlg.close).classes("btn-primary")
                                        def confirm(captured_vid=vid_id, captured_dlg=dlg):
                                            delete_video(captured_vid)
                                            captured_dlg.close()
                                            ui.navigate.to("/")
                                        ui.button("Delete", on_click=confirm).classes("btn-danger")

                                # Share dialog (only for restricted)
                                if not v.get("is_public"):
                                    with ui.dialog() as sdlg:
                                        with ui.card().style(
                                            "background:var(--card-bg);border-radius:14px;padding:28px;"
                                            "min-width:480px;border:1px solid rgba(1,48,164,0.4);"
                                        ):
                                            with ui.row().classes("items-center justify-between q-mb-md"):
                                                with ui.row().classes("items-center gap-2"):
                                                    ui.icon("link", size="sm").style("color:var(--orange);")
                                                    ui.label(f"Share — {v['title']}").style(
                                                        "font-family:'Syne',sans-serif;font-weight:700;"
                                                        "font-size:1rem;color:white;"
                                                    )
                                                ui.button(icon="close", on_click=sdlg.close).props("flat round dense").style("color:rgba(249,249,249,0.4);")
                                            ttl_h = SHARE_LINK_TTL_SECONDS // 3600
                                            ttl_label = f"{ttl_h}h" if ttl_h < 24 else f"{ttl_h // 24}d"
                                            ui.label(f"Expires in {ttl_label} · anyone with this link can watch").style(
                                                "color:rgba(249,249,249,0.45);font-size:0.82rem;margin-bottom:12px;"
                                            )
                                            tok_label = ui.label("").style(
                                                "background:rgba(1,48,164,0.2);border:1px solid rgba(1,48,164,0.4);"
                                                "border-radius:8px;padding:10px 14px;font-family:monospace;"
                                                "font-size:0.8rem;color:#a0c4ff;word-break:break-all;display:block;width:100%;"
                                            )
                                            ui.label("(Full URL includes your hostname)").style(
                                                "color:rgba(249,249,249,0.3);font-size:0.72rem;margin-top:4px;"
                                            )
                                            copied_lbl = ui.label("").style("color:#2ecc71;font-size:0.82rem;margin-top:6px;min-height:1.2em;")
                                            with ui.row().classes("gap-2 q-mt-md"):
                                                def do_copy(lbl=copied_lbl, tl=tok_label):
                                                    js = (
                                                        "var u=window.location.protocol+'//'"
                                                        "+window.location.host+'" + tl.text + "';"
                                                        "navigator.clipboard.writeText(u);"
                                                    )
                                                    ui.run_javascript(js)
                                                    lbl.set_text("✓ Copied to clipboard!")
                                                ui.button("Copy to Clipboard", icon="content_copy", on_click=do_copy).classes("btn-orange")
                                                ui.button("Close", on_click=sdlg.close).classes("btn-primary")

                                    def open_share(vid=vid_id, tl=tok_label, dlg=sdlg):
                                        tok = create_share_token(vid, user["username"])
                                        tl.set_text(f"/share/{tok}")
                                        dlg.open()
                                else:
                                    sdlg = None
                                    open_share = None

                                # ── Group assignment dialog (all videos) ──────
                                _all_groups = get_groups()
                                _cur_gids = {g["id"] for g in get_video_groups(vid_id)}
                                with ui.dialog() as gdlg:
                                    with ui.card().style( "background:var(--card-bg);border-radius:14px;padding:28px;" "min-width:420px;border:1px solid rgba(1,48,164,0.4);" ):
                                        with ui.row().classes("items-center justify-between q-mb-md"):
                                            with ui.row().classes("items-center gap-2"):
                                                ui.icon("label", size="sm").style("color:var(--orange);")
                                                ui.label(f"Groups — {v['title']}").style(
                                                    "font-family:'Syne',sans-serif;font-weight:700;font-size:1rem;color:white;"
                                                )
                                            ui.button(icon="close", on_click=gdlg.close).props("flat round dense").style("color:rgba(249,249,249,0.4);")
                                        _hint = ("Groups that can access this restricted video:" if not v.get("is_public")
                                                 else "Tag this video with groups (access control applies only when restricted):")
                                        ui.label(_hint).style("color:rgba(249,249,249,0.45);font-size:0.82rem;margin-bottom:8px;")
                                        if not _all_groups:
                                            ui.label("No groups defined yet. Create groups first.").style("color:rgba(249,249,249,0.4);")
                                        else:
                                            _cbs = {}
                                            for ag in _all_groups:
                                                with ui.row().classes("items-center gap-2 q-py-xs"):
                                                    cb = ui.checkbox(value=ag["id"] in _cur_gids).props("dark")
                                                    ui.html(
                                                        f'<span style="background:{ag["color"]};color:white;'
                                                        f'font-size:0.72rem;padding:2px 8px;border-radius:8px;'
                                                        f'font-weight:700;">{ag["name"]}</span>'
                                                    )
                                                    _cbs[ag["id"]] = cb
                                        _snote = ui.label("").style("color:#2ecc71;font-size:0.82rem;margin-top:6px;")
                                        with ui.row().classes("gap-2 q-mt-md"):
                                            def _save_vgroups(vid=vid_id, cbs=_cbs if _all_groups else {}, note=_snote):
                                                set_video_groups(vid, [gid for gid, cb in cbs.items() if cb.value])
                                                note.set_text("✓ Saved!")
                                                ui.navigate.to("/")
                                            ui.button("Save", icon="save", on_click=_save_vgroups).classes("btn-orange")
                                            ui.button("Cancel", on_click=gdlg.close).classes("btn-primary")

                                # ── Action row: Open + admin icons ────────────
                                with ui.row().classes("items-center gap-1 q-mt-xs"):
                                    # Open button — explicit navigation, no click propagation
                                    ui.button("▶ Open", on_click=lambda vid=vid_id: ui.navigate.to(f"/watch/{vid}")).classes("btn-orange").style(
                                        "flex:1;font-size:0.75rem;height:32px;"
                                    )
                                    # Delete
                                    ui.button(icon="delete_outline", on_click=dlg.open).props(
                                        "flat round dense"
                                    ).style("color:#e74c3c;").tooltip("Delete video")

                                    # Share (restricted only)
                                    if not v.get("is_public") and open_share:
                                        ui.button(icon="share", on_click=open_share).props(
                                            "flat round dense"
                                        ).style("color:var(--orange);").tooltip("Copy share link")

                                    # Assign groups
                                    ui.button(icon="label", on_click=gdlg.open).props(
                                        "flat round dense"
                                    ).style("color:#a0c4ff;").tooltip("Assign groups")

                                    # Toggle public/restricted
                                    def make_toggle(vid=vid_id):
                                        def do_toggle():
                                            toggle_video_public(vid)
                                            ui.navigate.to("/")
                                        return do_toggle
                                    toggle_icon = "lock_open" if v.get("is_public") else "lock"
                                    toggle_tip  = "Make Restricted" if v.get("is_public") else "Make Public"
                                    toggle_col  = "#e74c3c" if v.get("is_public") else "#2ecc71"
                                    ui.button(icon=toggle_icon, on_click=make_toggle()).props(
                                        "flat round dense"
                                    ).style(f"color:{toggle_col};").tooltip(toggle_tip)
            video_grid()



# ── watch page ─────────────────────────────────────────────────────────────────
@ui.page("/watch/{video_id}")
def watch_page(video_id: str, request: Request):
    ui.add_head_html('<meta name="viewport" content="width=device-width, initial-scale=1.0">')
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user:
        ui.navigate.to("/login")
        return
    v = get_video(video_id)
    if not v:
        ui.navigate.to("/")
        return

    # Access check: guests only see public; regular users must share a group
    _wu = get_user()
    _wrole = _wu.get("role", "user") if _wu else "user"
    if not user_can_see_video(user["username"], v, _wrole, is_guest()):
        ui.navigate.to("/")
        return

    # Capture viewer IP and resolve country asynchronously
    async def start_view():
        ip = request.client.host if request.client else ""
        country = await geolocate_ip(ip)
        record_view(video_id, user["username"], ip_address=ip, country=country)
    import asyncio
    asyncio.ensure_future(start_view())
    make_header()

    with ui.column().classes("q-pa-lg full-width").style("max-width:1280px;margin:0 auto;"):
        with ui.row().classes("items-center q-mb-md full-width"):
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("flat nav-link")

        # Side-by-side layout: video left, info+rating right (stacks on mobile)
        with ui.row().classes("full-width items-start gap-6 watch-layout"):

            # ── Left: video player ────────────────────────────────────────────
            with ui.column().style("flex:1 1 60%;min-width:0;"):
                vid_src = "/stream/" + v["filename"]
                ui.html(
                    '<video id="civesplayer" controls controlsList="nodownload" '
                    'style="width:100%;border-radius:12px;'
                    'background:#000;border:1px solid rgba(1,48,164,0.4);display:block;">'
                    f'<source src="{vid_src}" type="video/mp4"></video>'
                )
                _vid_id_js = video_id
                _user_js = user["username"]
                ui.add_body_html(
                    "<script>"
                    "(function(){"
                    "var startTime=Date.now();"
                    "function reportDuration(){"
                    "fetch('/api/view-duration',{"
                    "method:'POST',"
                    "headers:{'Content-Type':'application/json'},"
                    f"body:JSON.stringify({{video_id:'{_vid_id_js}',username:'{_user_js}',duration:(Date.now()-startTime)/1000}})"
                    "});"
                    "}"
                    "var p=document.getElementById('civesplayer');"
                    "if(p)p.addEventListener('ended',reportDuration);"
                    "window.addEventListener('beforeunload',reportDuration);"
                    "})();"
                    "</script>"
                )

            # ── Right: title, description, rating ────────────────────────────
            with ui.column().classes("watch-info-panel").style(
                "flex:0 0 360px;width:360px;"
                "background:rgba(8,14,30,0.88);border-radius:14px;"
                "border:1px solid rgba(1,48,164,0.35);padding:28px 24px;"
                "backdrop-filter:blur(6px);"
            ):
                ui.label(v["title"]).style(
                    "font-family:'Syne',sans-serif;font-weight:800;"
                    "font-size:1.5rem;color:white;line-height:1.2;margin-bottom:12px;"
                )
                if v.get("description"):
                    ui.label(v["description"]).style(
                        "color:rgba(249,249,249,0.65);font-size:0.9rem;"
                        "line-height:1.6;margin-bottom:20px;"
                    )

                ui.separator().style("border-color:rgba(1,48,164,0.35);margin-bottom:16px;")

                # Rating
                avg, cnt = avg_rating(video_id)
                my_stars = get_or_create_rating(video_id, user["username"])

                with ui.row().classes("items-center justify-between q-mb-sm"):
                    ui.label("Rate this video").style("font-family:'Syne',sans-serif;font-weight:700;font-size:0.95rem;color:white;")
                    ui.label(f"★ {avg} ({cnt} votes)").style("color:rgba(249,249,249,0.5);font-size:0.82rem;")

                rating_label = ui.label(f"Your rating: {'★' * my_stars + '☆' * (5 - my_stars)} ({my_stars}/5)").style(
                    "color:var(--orange);font-size:1rem;margin-top:4px;"
                )

                def make_rate_btn(s):
                    def rate():
                        set_rating(video_id, user["username"], s)
                        rating_label.set_text(f"Your rating: {'★' * s + '☆' * (5 - s)} ({s}/5)")
                        ui.notify(f"Rated {s} star{'s' if s > 1 else ''}!", color="positive")
                    return rate

                with ui.row().classes("gap-2 q-mt-sm flex-wrap"):
                    for s in range(1, 6):
                        ui.button("★" * s, on_click=make_rate_btn(s)).classes(
                            "btn-primary" if s != my_stars else "btn-orange"
                        ).style("font-size:0.85rem;")


            # Filter changes are wired via on_change= in the select definitions above

    make_footer()


# ── upload page ────────────────────────────────────────────────────────────────
@ui.page("/upload")
def upload_page():
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user or not can_upload():
        ui.navigate.to("/")
        return
    make_header()

    # State shared between the JS upload and the Python publish button
    pending = {"vid_id": None, "filename": None, "path": None}

    with ui.column().classes("q-pa-lg full-width").style("max-width:700px;margin:0 auto;"):
        with ui.row().classes("items-center q-mb-lg"):
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("flat nav-link")
            ui.label("Upload Video").classes("section-title q-ml-md")

        with ui.card().classes("full-width").style(
            "background:var(--card-bg);border-radius:16px;border:1px solid rgba(1,48,164,0.3);padding:32px;"
        ):
            title_input = ui.input("Video Title *").classes("full-width").props("dark outlined")
            desc_input  = ui.textarea("Description").classes("full-width q-mt-md").props("dark outlined rows=3")
            with ui.row().classes("items-center gap-3 q-mt-md"):
                is_public_toggle = ui.switch("Public (visible to guest viewers)").props("dark").style(
                    "color:rgba(249,249,249,0.8);font-family:'DM Sans',sans-serif;"
                )
                ui.label("Off = Restricted (logged-in users only)").style(
                    "color:rgba(249,249,249,0.35);font-size:0.8rem;"
                )

            # Plain HTML file picker + XHR — bypasses NiceGUI/Quasar/multipart entirely
            ui.html("""
<div style="margin-top:20px;">
  <label style="color:rgba(249,249,249,0.6);font-size:0.85rem;">Video File (MP4 / WebM / MOV)</label>
  <div style="margin-top:8px;border:2px dashed rgba(1,48,164,0.5);border-radius:12px;
              padding:28px;text-align:center;cursor:pointer;background:rgba(1,48,164,0.06);"
       onclick="document.getElementById('vidfile').click()">
    <div style="font-size:2rem;margin-bottom:6px;">&#128193;</div>
    <div id="filelabel" style="color:rgba(249,249,249,0.5);font-size:0.9rem;">
      Click to choose a video file
    </div>
  </div>
  <input id="vidfile" type="file" accept="video/mp4,video/webm,video/quicktime,.mp4,.webm,.mov,.avi"
         style="display:none;" onchange="fileChosen(this)">
  <div style="margin-top:10px;">
    <div id="prog-bar-wrap" style="display:none;background:rgba(1,48,164,0.2);
         border-radius:6px;height:8px;overflow:hidden;">
      <div id="prog-bar" style="height:8px;background:#FF8532;width:0%;transition:width 0.2s;"></div>
    </div>
    <div id="upload-status" style="color:rgba(249,249,249,0.45);font-size:0.82rem;margin-top:6px;"></div>
  </div>
</div>
""")
            # Scripts must go via add_body_html in NiceGUI 3.x
            ui.add_body_html("""
<script>
function fileChosen(inp) {
  var f = inp.files[0];
  if (!f) return;
  document.getElementById('filelabel').textContent = f.name + ' (' + (f.size/1048576).toFixed(1) + ' MB)';
  document.getElementById('filelabel').style.color = 'rgba(249,249,249,0.8)';
  window._pendingFile = f;
  window._uploadDone  = false;
}

function doXhrUpload(file) {
  return new Promise(function(resolve, reject) {
    var xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/upload-video', true);
    xhr.setRequestHeader('X-Filename', file.name);
    xhr.upload.onprogress = function(e) {
      if (e.lengthComputable) {
        var pct = (e.loaded / e.total * 100).toFixed(1);
        document.getElementById('prog-bar').style.width = pct + '%';
        document.getElementById('upload-status').textContent = 'Uploading... ' + pct + '%';
      }
    };
    xhr.onload = function() {
      if (xhr.status === 200) {
        resolve(JSON.parse(xhr.responseText));
      } else {
        reject('Server error ' + xhr.status);
      }
    };
    xhr.onerror = function() { reject('Network error'); };
    xhr.send(file);
  });
}

window.startUploadThenPublish = async function() {
  if (!window._pendingFile) {
    document.getElementById('upload-status').textContent = 'Please select a file first.';
    document.getElementById('upload-status').style.color = '#e74c3c';
    return;
  }
  if (window._uploadDone) {
    emitEvent('upload_done', window._uploadResult);
    return;
  }
  document.getElementById('prog-bar-wrap').style.display = 'block';
  document.getElementById('upload-status').style.color = 'rgba(249,249,249,0.6)';
  try {
    var result = await doXhrUpload(window._pendingFile);
    window._uploadDone   = true;
    window._uploadResult = result;
    document.getElementById('prog-bar').style.width = '100%';
    document.getElementById('upload-status').textContent = 'Upload complete';
    document.getElementById('upload-status').style.color = '#2ecc71';
    emitEvent('upload_done', result);
  } catch(err) {
    document.getElementById('upload-status').textContent = 'Error: ' + err;
    document.getElementById('upload-status').style.color = '#e74c3c';
  }
};
</script>
""")

            err_label = ui.label("").style("color:#e74c3c;font-size:0.85rem;margin-top:8px;")

            def on_upload_done(e):
                """Called from JS via emitEvent once the XHR upload completes."""
                data = e.args
                if not data or not data.get("vid_id"):
                    err_label.set_text("Upload failed — no response from server.")
                    return
                pending["vid_id"]   = data["vid_id"]
                pending["filename"] = data["filename"]
                pending["path"]     = UPLOAD_DIR / data["filename"]
                # Now write to DB and redirect
                _do_publish()

            ui.on("upload_done", on_upload_done)

            def _do_publish():
                if not title_input.value.strip():
                    err_label.set_text("Title is required.")
                    return
                if not pending["filename"]:
                    err_label.set_text("Upload not complete yet.")
                    return
                vid_id     = pending["vid_id"]
                thumb_name = f"{vid_id}.jpg"
                thumb_path = UPLOAD_DIR / thumb_name
                extract_thumbnail(pending["path"], thumb_path)
                with get_db() as db:
                    db.execute(
                        """INSERT INTO videos
                           (id,title,description,filename,thumbnail,uploaded_by,created_at,is_public)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (
                            vid_id,
                            title_input.value.strip(),
                            desc_input.value.strip(),
                            pending["filename"],
                            thumb_name if thumb_path.exists() else None,
                            user["username"],
                            datetime.utcnow().isoformat(),
                            1 if is_public_toggle.value else 0,
                        ),
                    )
                    db.commit()
                ui.notify("Video published successfully!", color="positive", icon="check")
                ui.navigate.to("/")

            def do_upload():
                if not title_input.value.strip():
                    err_label.set_text("Title is required.")
                    return
                err_label.set_text("")
                # Kick off XHR upload from JS; when done JS fires upload_done event
                ui.run_javascript("window.startUploadThenPublish()")

            ui.button("Publish Video", on_click=do_upload).classes(
                "btn-orange full-width q-mt-lg"
            ).style("height:46px;font-size:1rem;")

    make_footer()


# ── users admin page ───────────────────────────────────────────────────────────
@ui.page("/users")
def users_page():
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user or not is_admin():
        ui.navigate.to("/")
        return
    make_header()

    def load_users():
        with get_db() as db:
            return [dict(r) for r in db.execute("SELECT id,username,role FROM users ORDER BY id").fetchall()]

    with ui.column().classes("q-pa-lg full-width").style("max-width:800px;margin:0 auto;"):
        with ui.row().classes("items-center q-mb-lg"):
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("flat nav-link")
            ui.label("User Management").classes("section-title q-ml-md")

        # Add user form
        with ui.card().classes("full-width q-mb-lg").style("background:var(--card-bg);border-radius:12px;border:1px solid rgba(1,48,164,0.3);padding:24px;"):
            ui.label("Add New User").style("font-family:'Syne',sans-serif;font-weight:700;color:white;margin-bottom:12px;")
            with ui.row().classes("full-width gap-3 items-center"):
                new_user = ui.input("Username").props("dark outlined").style("flex:1;")
                new_pw = ui.input("Password", password=True).props("dark outlined").style("flex:1;")
                role_select = ui.select(["user", "author", "admin"], value="user", label="Role").props("dark outlined").style("width:120px;")
            add_err = ui.label("").style("color:#e74c3c;font-size:0.85rem;")

            def add_user():
                u = new_user.value.strip()
                p = new_pw.value.strip()
                if not u or not p:
                    add_err.set_text("Username and password required.")
                    return
                try:
                    with get_db() as db:
                        db.execute(
                            "INSERT INTO users(username,password,role) VALUES(?,?,?)",
                            (u, hash_pw(p), role_select.value),
                        )
                        db.commit()
                    add_err.set_text("")
                    new_user.set_value("")
                    new_pw.set_value("")
                    users_table.refresh()
                    ui.notify("User added!", color="positive")
                except Exception:
                    add_err.set_text("Username already exists.")

            ui.button("Add User", on_click=add_user).classes("btn-primary q-mt-sm")

        # Users list
        @ui.refreshable
        def users_table():
            users = load_users()
            with ui.card().classes("full-width").style("background:var(--card-bg);border-radius:12px;border:1px solid rgba(1,48,164,0.3);padding:0;overflow:hidden;"):
                ui.label("Current Users").style(
                    "font-family:'Syne',sans-serif;font-weight:700;color:white;padding:16px 20px;"
                    "border-bottom:1px solid rgba(1,48,164,0.3);"
                )
                for u in users:
                    with ui.row().classes("items-center justify-between q-px-lg q-py-sm").style(
                        "border-bottom:1px solid rgba(1,48,164,0.15);"
                    ):
                        with ui.row().classes("items-center gap-3"):
                            ui.icon("person").style("color:var(--navy);")
                            ui.label(u["username"]).style("color:white;font-weight:500;")
                        if u["role"] == "admin":
                            ui.html('<span class="tag-admin">Admin</span>')
                        elif u["role"] == "author":
                            ui.html('<span class="tag-author">Author</span>')
                        else:
                            ui.html('<span class="tag-user">User</span>')
                        if u["username"] != "admin":
                            uid = u["id"]
                            cur_role = u["role"]
                            def make_role_change(uid=uid, uname=u["username"]):
                                def on_role_change(e):
                                    with get_db() as db:
                                        db.execute("UPDATE users SET role=? WHERE id=?", (e.value, uid))
                                        db.commit()
                                    users_table.refresh()
                                    ui.notify(f"{uname} role → {e.value}", color="positive")
                                return on_role_change
                            ui.select(
                                ["user", "author", "admin"],
                                value=cur_role,
                                on_change=make_role_change(),
                            ).props("dark outlined dense").style("width:100px;font-size:0.78rem;")

                            # Groups button (opens group assignment dialog)
                            all_grps = get_groups()
                            cur_ugrps = {g["id"] for g in get_user_groups(u["username"])}
                            with ui.dialog() as ugrp_dlg:
                                with ui.card().style(
                                    "background:var(--card-bg);border-radius:14px;padding:24px;"
                                    "min-width:380px;border:1px solid rgba(1,48,164,0.4);"
                                ):
                                    with ui.row().classes("items-center justify-between q-mb-sm"):
                                        with ui.row().classes("items-center gap-2"):
                                            ui.icon("group", size="sm").style("color:var(--orange);")
                                            ui.label(f"Groups — {u['username']}").style(
                                                "font-family:'Syne',sans-serif;font-weight:700;font-size:1rem;color:white;"
                                            )
                                        ui.button(icon="close", on_click=ugrp_dlg.close).props("flat round dense").style("color:rgba(249,249,249,0.4);")
                                    ui.label("Groups this user can access:").style(
                                        "color:rgba(249,249,249,0.45);font-size:0.82rem;margin-bottom:8px;"
                                    )
                                    if not all_grps:
                                        ui.label("No groups defined yet.").style("color:rgba(249,249,249,0.35);")
                                    else:
                                        ucbs = {}
                                        for ag in all_grps:
                                            with ui.row().classes("items-center gap-2 q-py-xs"):
                                                ucb = ui.checkbox(value=ag["id"] in cur_ugrps).props("dark")
                                                ui.html(
                                                    f'<span style="background:{ag["color"]};color:white;'
                                                    f'font-size:0.72rem;padding:2px 8px;border-radius:8px;'
                                                    f'font-weight:700;">{ag["name"]}</span>'
                                                )
                                                ucbs[ag["id"]] = ucb
                                    usave_note = ui.label("").style("color:#2ecc71;font-size:0.82rem;")
                                    with ui.row().classes("gap-2 q-mt-md"):
                                        def save_ugrps(uname=u["username"], cbs=ucbs if all_grps else {}, note=usave_note, dlg=ugrp_dlg):
                                            selected = [gid for gid, cb in cbs.items() if cb.value]
                                            set_user_groups(uname, selected)
                                            note.set_text("✓ Saved!")
                                            users_table.refresh()
                                        ui.button("Save", icon="save", on_click=save_ugrps).classes("btn-orange")
                                        ui.button("Cancel", on_click=ugrp_dlg.close).classes("btn-primary")

                            # Show assigned group badges inline, then edit button
                            with ui.row().classes("items-center gap-1 flex-wrap").style("max-width:200px;"):
                                _ugrps_shown = get_user_groups(u["username"])
                                for _ug in _ugrps_shown:
                                    ui.html(
                                        f'<span style="background:{_ug["color"]};color:white;'
                                        f'font-size:0.6rem;padding:1px 6px;border-radius:8px;'
                                        f'font-weight:700;white-space:nowrap;">{_ug["name"]}</span>'
                                    )
                                if not _ugrps_shown:
                                    ui.label("no groups").style("color:rgba(249,249,249,0.25);font-size:0.72rem;font-style:italic;")
                            ui.button(icon="label", on_click=ugrp_dlg.open).props(
                                "flat round dense"
                            ).style("color:#a0c4ff;").tooltip("Assign groups")

                            def make_del(uid=uid, uname=u["username"]):
                                def del_user():
                                    with get_db() as db:
                                        db.execute("DELETE FROM users WHERE id=?", (uid,))
                                        db.commit()
                                    users_table.refresh()
                                    ui.notify(f"User {uname} deleted.", color="warning")
                                return del_user
                            ui.button("Remove", on_click=make_del()).classes("btn-danger").style("font-size:0.78rem;")
                        else:
                            ui.label("(protected)").style("color:rgba(249,249,249,0.3);font-size:0.8rem;")

        users_table()

    make_footer()



# ── docs page ──────────────────────────────────────────────────────────────────
@ui.page("/docs")
def docs_page():
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    ui.add_head_html("""
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/11.1.1/marked.min.js"></script>
<style>
#doc-body { max-width: 860px; margin: 40px auto 80px; padding: 40px 48px; color: #f0f0f0; font-family: 'DM Sans', sans-serif; line-height: 1.75; background: rgba(8,14,30,0.93); border-radius: 16px; border: 1px solid rgba(1,48,164,0.35); backdrop-filter: blur(6px); position: relative; z-index: 1; }
#doc-body h1 { font-family: 'Syne', sans-serif; font-size: 2.2rem; font-weight: 800;
               background: linear-gradient(135deg,#fff 0%,#FF8532 60%,#0130A4 100%);
               -webkit-background-clip: text; -webkit-text-fill-color: transparent; margin-bottom: 8px; }
#doc-body h2 { font-family: 'Syne', sans-serif; font-size: 1.25rem; font-weight: 700; color: #FF8532;
               border-bottom: 1px solid rgba(1,48,164,0.4); padding-bottom: 6px; margin-top: 40px; }
#doc-body h3 { font-family: 'Syne', sans-serif; font-size: 1rem; font-weight: 700; color: #a0b8e8; margin-top: 24px; }
#doc-body code { background: rgba(1,48,164,0.25); border-radius: 4px; padding: 2px 6px; font-size: 0.88em; color: #FF8532; }
#doc-body pre { background: #0d1a3a; border: 1px solid rgba(1,48,164,0.4); border-radius: 10px; padding: 16px; overflow-x: auto; }
#doc-body pre code { background: none; padding: 0; color: inherit; font-size: 0.85rem; }
#doc-body table { width: 100%; border-collapse: collapse; margin: 16px 0; }
#doc-body th { background: rgba(1,48,164,0.3); padding: 10px 14px; text-align: left; font-family: 'Syne',sans-serif; font-size: 0.85rem; color: #FF8532; }
#doc-body td { padding: 9px 14px; border-bottom: 1px solid rgba(1,48,164,0.2); font-size: 0.9rem; }
#doc-body tr:hover td { background: rgba(1,48,164,0.08); }
#doc-body a { color: #FF8532; text-decoration: none; }
#doc-body a:hover { text-decoration: underline; }
#doc-body blockquote { border-left: 3px solid #FF8532; margin: 0; padding: 8px 16px; background: rgba(255,133,50,0.07); border-radius: 0 8px 8px 0; color: rgba(249,249,249,0.7); }
#doc-body ul, #doc-body ol { padding-left: 24px; }
#doc-body li { margin-bottom: 4px; }
.badge { display:inline-block; padding:2px 8px; border-radius:12px; font-size:0.7rem;
         font-family:'Syne',sans-serif; font-weight:700; letter-spacing:1px; text-transform:uppercase; }
.badge-admin { background:#FF8532; color:#fff; }
.badge-user  { background:#0130A4; color:#fff; }
.badge-guest { background:#10781F; color:#fff; }
</style>
""")
    user = get_user()
    if not user or not is_admin():
        ui.navigate.to("/")
        return
    make_header()

    # Read docs from disk on every request — no restart needed after edits
    docs_path = BASE / "docs.md"
    try:
        md_text = docs_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        md_text = "# Documentation not found\n\nPlace `docs.md` next to `main.py`."
    # Embed the markdown as a JSON string so JS can parse it safely
    import json as _json
    md_json = _json.dumps(md_text)
    ui.add_body_html(f"""
<div style="padding:24px 32px;">
<div id="doc-body"></div>
</div>
<script>
(function() {{
  var md = {md_json};
  document.getElementById('doc-body').innerHTML = marked.parse(md);
  document.querySelectorAll('pre code').forEach(function(el) {{
    hljs.highlightElement(el);
  }});
}})();
</script>
""")
    make_footer()


# ── groups page ────────────────────────────────────────────────────────────────
@ui.page("/groups")
def groups_page():
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user or not is_admin():
        ui.navigate.to("/")
        return
    make_header()

    with ui.column().classes("q-pa-lg full-width").style("max-width:800px;margin:0 auto;"):
        with ui.row().classes("items-center q-mb-lg"):
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("flat nav-link")
            ui.label("Group Management").classes("section-title q-ml-md")

        # ── Create group form ─────────────────────────────────────────────
        with ui.card().classes("full-width q-mb-lg").style(
            "background:var(--card-bg);border-radius:12px;"
            "border:1px solid rgba(1,48,164,0.3);padding:24px;"
        ):
            ui.label("Create New Group").style(
                "font-family:'Syne',sans-serif;font-weight:700;color:white;margin-bottom:14px;"
            )
            with ui.row().classes("items-center gap-4 full-width"):
                name_input = ui.input("Group Name *").props("dark outlined").style("flex:1;")
                # Color picker with preview
                with ui.column().classes("gap-1"):
                    ui.label("Group Color").style("color:rgba(249,249,249,0.5);font-size:0.78rem;")
                    color_input = ui.color_input(value="#0130A4").style("width:160px;")
            create_err = ui.label("").style("color:#e74c3c;font-size:0.85rem;")

            def do_create_group():
                n = name_input.value.strip()
                if not n:
                    create_err.set_text("Group name is required.")
                    return
                if not create_group(n, color_input.value):
                    create_err.set_text("A group with this name already exists.")
                    return
                create_err.set_text("")
                name_input.set_value("")
                groups_table.refresh()
                ui.notify(f'Group "{n}" created!', color="positive", icon="check")

            ui.button("Create Group", icon="add", on_click=do_create_group).classes("btn-orange q-mt-sm")

        # ── Groups table ──────────────────────────────────────────────────
        @ui.refreshable
        def groups_table():
            groups = get_groups()
            # Ensure every group has a permanent token (creates if missing)
            for g in groups:
                if not g.get("group_token"):
                    ensure_group_token(g["id"])
            # Re-fetch so tokens are populated
            groups = get_groups()

            with ui.card().classes("full-width").style(
                "background:var(--card-bg);border-radius:12px;"
                "border:1px solid rgba(1,48,164,0.3);overflow:hidden;"
            ):
                # Header row
                with ui.row().classes("q-px-lg q-py-sm").style("background:rgba(1,48,164,0.25);"):
                    ui.label("Color").style("width:60px;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                    ui.label("Group Name").style("flex:1;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                    ui.label("Created").style("width:140px;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                    ui.label("Group Link").style("width:280px;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                    ui.label("Del").style("width:48px;font-family:'Syne',sans-serif;font-weight:700;color:white;text-align:right;")

                if not groups:
                    with ui.row().classes("items-center justify-center q-pa-xl"):
                        ui.label("No groups yet. Create one above.").style("color:rgba(249,249,249,0.35);")
                else:
                    for g in groups:
                        try:
                            created = datetime.fromisoformat(g["created_at"]).strftime("%d %b %Y")
                        except Exception:
                            created = g["created_at"][:10]

                        tok = g.get("group_token", "")
                        link_path = f"/group-share/{tok}"

                        with ui.row().classes("q-px-lg q-py-md items-center").style(
                            "border-top:1px solid rgba(1,48,164,0.15);"
                        ):
                            # Color swatch
                            ui.html(
                                f'<div style="width:28px;height:28px;border-radius:6px;'
                                f'background:{g["color"]};border:1px solid rgba(255,255,255,0.15);'
                                f'flex-shrink:0;"></div>'
                            ).style("width:60px;")

                            ui.label(g["name"]).style(
                                "flex:1;color:white;font-weight:500;font-size:0.95rem;"
                            )
                            ui.label(created).style(
                                "width:140px;color:rgba(249,249,249,0.45);font-size:0.85rem;"
                            )

                            # Group link + copy button
                            with ui.column().style("width:280px;gap:4px;"):
                                ui.label(link_path).style(
                                    "font-family:monospace;font-size:0.72rem;color:#a0c4ff;"
                                    "background:rgba(1,48,164,0.2);border:1px solid rgba(1,48,164,0.35);"
                                    "border-radius:6px;padding:4px 8px;word-break:break-all;"
                                    "display:block;"
                                )
                                copied_lbl = ui.label("").style("color:#2ecc71;font-size:0.72rem;min-height:1em;")
                                def make_copy(path=link_path, lbl=copied_lbl):
                                    def do_copy():
                                        js = (
                                            "navigator.clipboard.writeText("
                                            f"window.location.protocol+'//'+window.location.host+'{path}'"
                                            ");"
                                        )
                                        ui.run_javascript(js)
                                        lbl.set_text("✓ Copied!")
                                    return do_copy
                                ui.button("Copy Link", icon="content_copy", on_click=make_copy()).props(
                                    "flat no-caps dense"
                                ).style("color:var(--orange);font-size:0.75rem;align-self:flex-start;")

                            # Delete button
                            with ui.element("div").style("width:48px;text-align:right;"):
                                def make_group_delete(gid=g["id"], gname=g["name"]):
                                    with ui.dialog() as confirm_dlg:
                                        with ui.card().style(
                                            "background:var(--card-bg);border-radius:12px;"
                                            "padding:24px;min-width:320px;"
                                            "border:1px solid rgba(1,48,164,0.4);"
                                        ):
                                            ui.label(f'Delete group "{gname}"?').style(
                                                "font-family:'Syne',sans-serif;font-weight:700;"
                                                "font-size:1.05rem;color:white;"
                                            )
                                            ui.label("This cannot be undone.").style(
                                                "color:rgba(249,249,249,0.45);font-size:0.85rem;margin-top:4px;"
                                            )
                                            with ui.row().classes("q-mt-lg gap-2"):
                                                ui.button("Cancel", on_click=confirm_dlg.close).classes("btn-primary")
                                                def do_del(gid=gid, dlg=confirm_dlg):
                                                    delete_group(gid)
                                                    dlg.close()
                                                    groups_table.refresh()
                                                    ui.notify(f'Group "{gname}" deleted.', color="warning")
                                                ui.button("Delete", on_click=do_del).classes("btn-danger")
                                    return confirm_dlg.open
                                ui.button(icon="delete", on_click=make_group_delete()).props("flat round dense").style(
                                    "color:#e74c3c;"
                                )

        groups_table()

    make_footer()

# ── stats page ─────────────────────────────────────────────────────────────────
@ui.page("/stats")
def stats_page():
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    user = get_user()
    if not user or not is_admin():
        ui.navigate.to("/")
        return
    make_header()

    with ui.column().classes("q-pa-lg full-width").style("max-width:900px;margin:0 auto;"):
        with ui.row().classes("items-center q-mb-lg"):
            ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes("flat nav-link")
            ui.label("Streaming Statistics").classes("section-title q-ml-md")

        with ui.card().classes("full-width").style("background:var(--card-bg);border-radius:12px;border:1px solid rgba(1,48,164,0.3);padding:24px;"):
            ui.label("Time Frame").style("font-family:'Syne',sans-serif;font-weight:700;color:white;margin-bottom:12px;")
            default_from = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d")
            default_to = datetime.utcnow().strftime("%Y-%m-%d")

            with ui.row().classes("gap-4 items-center"):
                from_input = ui.input("From", value=default_from).props("dark outlined type=date").style("width:200px;")
                to_input = ui.input("To", value=default_to).props("dark outlined type=date").style("width:200px;")
                ui.button("Show Stats", on_click=lambda: render_stats()).classes("btn-primary")

        # Plain container — clear() and rebuild avoids @ui.refreshable destroying
        # dialog elements and invalidating dlg.open references.
        results_container = ui.column().classes("full-width")

        def render_stats():
            results_container.clear()
            from_dt = from_input.value + "T00:00:00" if from_input.value else "2000-01-01T00:00:00"
            to_dt   = to_input.value   + "T23:59:59" if to_input.value   else datetime.utcnow().isoformat()
            rows = get_stats(from_dt, to_dt)
            with results_container:
                if not rows:
                    with ui.column().classes("items-center q-pa-xl"):
                        ui.icon("bar_chart", size="3rem").style("color:rgba(249,249,249,0.2);")
                        ui.label("No data for this period.").style("color:rgba(249,249,249,0.4);")
                    return

                # Summary cards
                total_views = sum(r["viewers"] for r in rows)
                total_secs  = sum(r["total_secs"] for r in rows)
                with ui.row().classes("full-width gap-4 q-my-lg"):
                    with ui.element("div").classes("stat-card").style("flex:1;text-align:center;"):
                        ui.label(str(total_views)).style("font-family:'Syne',sans-serif;font-size:2.5rem;font-weight:800;color:var(--orange);")
                        ui.label("Total Views").style("color:rgba(249,249,249,0.5);font-size:0.85rem;")
                    with ui.element("div").classes("stat-card").style("flex:1;text-align:center;"):
                        smins = int(total_secs // 60)
                        ui.label(f"{smins}m").style("font-family:'Syne',sans-serif;font-size:2.5rem;font-weight:800;color:#4a90e2;")
                        ui.label("Total Watch Time").style("color:rgba(249,249,249,0.5);font-size:0.85rem;")
                    with ui.element("div").classes("stat-card").style("flex:1;text-align:center;"):
                        ui.label(str(len(rows))).style("font-family:'Syne',sans-serif;font-size:2.5rem;font-weight:800;color:#2ecc71;")
                        ui.label("Videos Watched").style("color:rgba(249,249,249,0.5);font-size:0.85rem;")

                # Per-video table
                with ui.card().classes("full-width").style("background:var(--card-bg);border-radius:12px;border:1px solid rgba(1,48,164,0.3);overflow:hidden;"):
                    with ui.row().classes("q-px-lg q-py-sm").style("background:rgba(1,48,164,0.25);"):
                        ui.label("Video").style("flex:1;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                        ui.label("Viewers").style("width:140px;font-family:'Syne',sans-serif;font-weight:700;color:white;text-align:center;")
                        ui.label("Watch Time").style("width:120px;font-family:'Syne',sans-serif;font-weight:700;color:white;text-align:right;")
                    for r in rows:
                        rmins = int(r["total_secs"] // 60)
                        rsecs = int(r["total_secs"] % 60)
                        vdata = get_video_viewers(r["video_id"], from_dt, to_dt)

                        # Dialog built here (page render context) — dlg.open is valid
                        with ui.dialog() as dlg:
                            with ui.card().style(
                                "background:var(--card-bg);border-radius:14px;padding:0;"
                                "min-width:480px;max-width:600px;overflow:hidden;"
                                "border:1px solid rgba(1,48,164,0.4);"
                            ):
                                with ui.row().classes("items-center justify-between q-px-lg q-py-md").style(
                                    "background:rgba(1,48,164,0.25);border-bottom:1px solid rgba(1,48,164,0.3);"
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.icon("people", size="sm").style("color:var(--orange);")
                                        ui.label(f"Viewers — {r['title']}").style(
                                            "font-family:'Syne',sans-serif;font-weight:700;font-size:1rem;color:white;"
                                        )
                                    ui.button(icon="close", on_click=dlg.close).props("flat round dense").style("color:rgba(249,249,249,0.5);")
                                if not vdata:
                                    with ui.column().classes("items-center q-pa-xl"):
                                        ui.label("No viewer details available.").style("color:rgba(249,249,249,0.4);")
                                else:
                                    with ui.row().classes("q-px-lg q-py-xs").style("background:rgba(0,0,0,0.2);"):
                                        ui.label("Username").style("flex:1;font-size:0.78rem;font-weight:700;color:rgba(249,249,249,0.5);text-transform:uppercase;letter-spacing:1px;")
                                        ui.label("Views").style("width:60px;font-size:0.78rem;font-weight:700;color:rgba(249,249,249,0.5);text-align:center;text-transform:uppercase;letter-spacing:1px;")
                                        ui.label("Last Viewed").style("width:160px;font-size:0.78rem;font-weight:700;color:rgba(249,249,249,0.5);text-align:right;text-transform:uppercase;letter-spacing:1px;")
                                    for vw in vdata:
                                        try:
                                            dt_obj   = datetime.fromisoformat(vw["last_viewed"])
                                            date_str = dt_obj.strftime("%d %b %Y  %H:%M")
                                        except Exception:
                                            date_str = vw["last_viewed"][:16]
                                        with ui.row().classes("q-px-lg q-py-sm items-center").style(
                                            "border-top:1px solid rgba(1,48,164,0.15);"
                                        ):
                                            with ui.row().classes("items-center gap-2").style("flex:1;"):
                                                ui.icon("person", size="xs").style("color:#4a90e2;")
                                                ui.label(vw["user"] or "anonymous").style("color:white;font-size:0.9rem;")
                                            ui.label(str(vw["view_count"])).style(
                                                "width:60px;color:var(--orange);font-weight:700;text-align:center;"
                                            )
                                            ui.label(date_str).style(
                                                "width:160px;color:rgba(249,249,249,0.5);font-size:0.82rem;text-align:right;"
                                            )

                        # Table row — dlg captured by closure over loop iteration
                        def make_opener(d=dlg):
                            return d.open
                        with ui.row().classes("q-px-lg q-py-sm items-center").style("border-top:1px solid rgba(1,48,164,0.15);"):
                            ui.label(r["title"]).style("flex:1;color:white;font-size:0.9rem;")
                            ui.button(
                                f"  {r['viewers']}",
                                icon="visibility",
                                on_click=make_opener(),
                            ).props("flat no-caps").style(
                                "width:140px;color:var(--orange);font-weight:700;font-size:0.95rem;"
                            ).tooltip("Click to see viewer details")
                            ui.label(f"{rmins}m {rsecs}s").style("width:120px;color:rgba(249,249,249,0.6);text-align:right;font-size:0.85rem;")

                # ── Country breakdown ──────────────────────────────────────
                country_rows = get_country_stats(from_dt, to_dt)
                if country_rows:
                    ui.label("Viewers by Country").style(
                        "font-family:'Syne',sans-serif;font-weight:800;font-size:1rem;"
                        "color:white;margin-top:28px;margin-bottom:8px;"
                    )
                    with ui.card().classes("full-width").style(
                        "background:var(--card-bg);border-radius:12px;"
                        "border:1px solid rgba(1,48,164,0.3);overflow:hidden;"
                    ):
                        with ui.row().classes("q-px-lg q-py-sm").style("background:rgba(1,48,164,0.25);"):
                            ui.label("Country").style("flex:1;font-family:'Syne',sans-serif;font-weight:700;color:white;")
                            ui.label("Views").style("width:100px;font-family:'Syne',sans-serif;font-weight:700;color:white;text-align:right;")
                        total_cv = sum(c["views"] for c in country_rows)
                        for c in country_rows:
                            pct = int(c["views"] / total_cv * 100) if total_cv else 0
                            with ui.row().classes("q-px-lg q-py-sm items-center").style(
                                "border-top:1px solid rgba(1,48,164,0.15);"
                            ):
                                with ui.column().style("flex:1;gap:4px;"):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.icon("public", size="xs").style("color:#4a90e2;")
                                        ui.label(c["country"]).style("color:white;font-size:0.9rem;")
                                    # Progress bar
                                    with ui.element("div").style(
                                        "height:4px;background:rgba(1,48,164,0.3);border-radius:2px;width:100%;"
                                    ):
                                        ui.element("div").style(
                                            f"height:4px;background:var(--orange);border-radius:2px;width:{pct}%;"
                                        )
                                ui.label(str(c["views"])).style(
                                    "width:100px;color:var(--orange);font-weight:700;text-align:right;"
                                )

        render_stats()

    make_footer()


# ── shared video watch page ───────────────────────────────────────────────────
@ui.page("/share/{token}")
def share_watch_page(token: str, request: Request):
    """Minimal watch page accessible via a share token — no login required."""
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")
    video_id = validate_share_token(token)
    if not video_id:
        with ui.column().classes("items-center justify-center").style("min-height:100vh;"):
            ui.icon("link_off", size="4rem").style("color:rgba(249,249,249,0.3);")
            ui.label("This link has expired or is invalid.").style(
                "font-family:'Syne',sans-serif;font-size:1.4rem;color:white;margin-top:16px;"
            )
            ui.label("Please request a new link from the video owner.").style(
                "color:rgba(249,249,249,0.4);font-size:0.9rem;"
            )
        return

    v = get_video(video_id)
    if not v:
        ui.navigate.to("/")
        return

    # Record view anonymously
    async def start_view():
        ip = request.client.host if request.client else ""
        country = await geolocate_ip(ip)
        record_view(video_id, "shared_link", ip_address=ip, country=country)
    asyncio.ensure_future(start_view())

    # Minimal branded header — no nav, no login
    with ui.header().classes("q-header"):
        with ui.row().classes("items-center full-width q-toolbar"):
            ui.html('<img src="/static/logo_clean.svg" style="height:36px;width:auto;">')
            ui.label("CivesStream").style(
                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.1rem;"
                "color:white;margin-left:10px;"
            )

    with ui.column().classes("q-pa-lg full-width").style("max-width:1280px;margin:0 auto;"):
        with ui.row().classes("full-width no-wrap items-start gap-6"):
            # Video
            with ui.column().style("flex:1 1 60%;min-width:0;"):
                vid_src = "/stream/" + v["filename"]
                ui.html(
                    '<video id="sharevid" controls controlsList="nodownload" autoplay '
                    'style="width:100%;border-radius:12px;background:#000;'
                    'border:1px solid rgba(1,48,164,0.4);display:block;">'
                    f'<source src="{vid_src}" type="video/mp4"></video>'
                )
            # Info panel
            with ui.column().style(
                "flex:0 0 340px;width:340px;"
                "background:rgba(8,14,30,0.88);border-radius:14px;"
                "border:1px solid rgba(1,48,164,0.35);padding:28px 24px;"
                "backdrop-filter:blur(6px);"
            ):
                ui.html('<img src="/static/logo_clean.svg" style="height:48px;width:auto;margin-bottom:12px;">')
                ui.label(v["title"]).style(
                    "font-family:'Syne',sans-serif;font-weight:800;"
                    "font-size:1.4rem;color:white;line-height:1.2;margin-bottom:10px;"
                )
                if v.get("description"):
                    ui.label(v["description"]).style(
                        "color:rgba(249,249,249,0.6);font-size:0.88rem;line-height:1.6;"
                    )
                ui.separator().style("border-color:rgba(1,48,164,0.35);margin:16px 0;")
                avg, cnt = avg_rating(video_id)
                with ui.row().classes("items-center gap-2"):
                    ui.icon("star", size="sm").style("color:#FF8532;")
                    ui.label(f"{avg} / 5  ({cnt} vote{'s' if cnt != 1 else ''})").style(
                        "color:rgba(249,249,249,0.5);font-size:0.85rem;"
                    )
                ui.separator().style("border-color:rgba(1,48,164,0.35);margin:16px 0;")
                ui.label("Shared via CivesStream").style(
                    "color:rgba(249,249,249,0.3);font-size:0.75rem;font-style:italic;"
                )

    make_footer()


# ── group share page ──────────────────────────────────────────────────────────
@ui.page("/group-share/{token}")
def group_share_page(token: str, request: Request):
    """Gallery of all restricted videos in a group, accessible via a permanent token."""
    ui.add_head_html('<meta name="viewport" content="width=device-width, initial-scale=1.0">')
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")

    group = get_group_by_token(token)
    if not group:
        with ui.column().classes("items-center justify-center").style("min-height:100vh;"):
            ui.icon("link_off", size="4rem").style("color:rgba(249,249,249,0.3);")
            ui.label("This group link is invalid.").style(
                "font-family:'Syne',sans-serif;font-size:1.4rem;color:white;margin-top:16px;"
            )
        return

    videos = get_group_videos(group["id"])

    # Minimal branded header
    with ui.header().classes("q-header"):
        with ui.row().classes("items-center full-width q-toolbar"):
            ui.html('<img src="/static/logo_clean.svg" style="height:36px;width:auto;">')
            ui.label("CivesStream").style(
                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.1rem;"
                "color:white;margin-left:10px;"
            )
            ui.space()
            ui.html(
                f'<span style="background:{group["color"]};color:white;'
                f'font-size:0.8rem;padding:4px 12px;border-radius:16px;'
                f'font-weight:700;letter-spacing:0.5px;">{group["name"]}</span>'
            )

    with ui.column().classes("q-pa-lg full-width").style("max-width:1200px;margin:0 auto;"):
        with ui.row().classes("items-center justify-between q-mb-lg").style("padding-top:20px;"):
            ui.label(f"{group['name']} — Videos").style(
                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.6rem;color:white;"
            )
            ttl_h = SHARE_LINK_TTL_SECONDS // 3600
            ttl_label = f"{ttl_h}h" if ttl_h < 24 else f"{ttl_h // 24}d"

        if not videos:
            with ui.column().classes("items-center q-pa-xl"):
                ui.icon("videocam_off", size="4rem").style("color:rgba(249,249,249,0.2);")
                ui.label("No videos in this group yet.").style(
                    "color:rgba(249,249,249,0.4);font-family:'Syne',sans-serif;font-size:1.2rem;"
                )
        else:
            with ui.element("div").classes("full-width video-grid"):
                for v in videos:
                    thumb_url = (f"/static/uploads/{v['thumbnail']}"
                                 if v.get("thumbnail")
                                 else "https://placehold.co/300x169/0d1a3a/FF8532?text=▶")
                    avg, cnt = avg_rating(v["id"])
                    vid_id = v["id"]

                    # Record view
                    async def record_group_view(vid=vid_id):
                        ip = request.client.host if request.client else ""
                        country = await geolocate_ip(ip)
                        record_view(vid, f"group:{group['name']}", ip_address=ip, country=country)
                    asyncio.ensure_future(record_group_view())

                    with ui.card().classes("video-card").on(
                        "click", lambda vid=vid_id: ui.navigate.to(f"/group-share/{token}/watch/{vid}")
                    ):
                        ui.image(thumb_url).style("width:100%;height:169px;object-fit:cover;")
                        with ui.column().classes("q-pa-sm gap-1"):
                            ui.label(v["title"]).style(
                                "font-family:'Syne',sans-serif;font-weight:700;"
                                "font-size:0.9rem;color:white;overflow:hidden;"
                                "white-space:nowrap;text-overflow:ellipsis;"
                            )
                            with ui.row().classes("items-center gap-1"):
                                ui.icon("star", size="xs").style("color:#FF8532;")
                                ui.label(f"{avg} · {cnt} votes").style(
                                    "color:rgba(249,249,249,0.45);font-size:0.75rem;"
                                )
                            ui.label(
                                v.get("description", "")[:60]
                                + ("…" if len(v.get("description", "")) > 60 else "")
                            ).style("color:rgba(249,249,249,0.5);font-size:0.78rem;line-height:1.4;")

    make_footer()


@ui.page("/group-share/{token}/watch/{video_id}")
def group_share_watch(token: str, video_id: str, request: Request):
    """Watch a single video within a group share — no login needed."""
    ui.add_head_html('<meta name="viewport" content="width=device-width, initial-scale=1.0">')
    ui.add_head_html(f"<style>{GLOBAL_CSS}</style>")

    group = get_group_by_token(token)
    if not group:
        ui.navigate.to("/")
        return
    v = get_video(video_id)
    if not v:
        ui.navigate.to(f"/group-share/{token}")
        return

    async def start_view():
        ip = request.client.host if request.client else ""
        country = await geolocate_ip(ip)
        record_view(video_id, f"group:{group['name']}", ip_address=ip, country=country)
    asyncio.ensure_future(start_view())

    with ui.header().classes("q-header"):
        with ui.row().classes("items-center full-width q-toolbar"):
            ui.html('<img src="/static/logo_clean.svg" style="height:36px;width:auto;">')
            ui.label("CivesStream").style(
                "font-family:'Syne',sans-serif;font-weight:800;font-size:1.1rem;"
                "color:white;margin-left:10px;"
            )
            ui.space()
            ui.button("← Back", on_click=lambda: ui.navigate.to(f"/group-share/{token}")).classes("flat nav-link")
            ui.html(
                f'<span style="background:{group["color"]};color:white;'
                f'font-size:0.8rem;padding:4px 12px;border-radius:16px;'
                f'font-weight:700;">{group["name"]}</span>'
            )

    with ui.column().classes("q-pa-lg full-width").style("max-width:1280px;margin:0 auto;"):
        with ui.row().classes("full-width items-start gap-6 watch-layout"):
            with ui.column().style("flex:1 1 60%;min-width:0;"):
                vid_src = "/stream/" + v["filename"]
                ui.html(
                    '<video id="gsvid" controls controlsList="nodownload" autoplay '
                    'style="width:100%;border-radius:12px;background:#000;'
                    'border:1px solid rgba(1,48,164,0.4);display:block;">'
                    f'<source src="{vid_src}" type="video/mp4"></video>'
                )
                ui.add_body_html(
                    "<script>(function(){"
                    "var s=Date.now();"
                    "function r(){"
                    "fetch('/api/view-duration',{"
                    "method:'POST',"
                    "headers:{'Content-Type':'application/json'},"
                    f"body:JSON.stringify({{video_id:'{video_id}',"
                    f"username:'group:{group["name"]}',"
                    "duration:(Date.now()-s)/1000}})"
                    "});}"
                    "var p=document.getElementById('gsvid');"
                    "if(p)p.addEventListener('ended',r);"
                    "window.addEventListener('beforeunload',r);"
                    "})();</script>"
                )
            with ui.column().classes("watch-info-panel").style(
                "flex:0 0 360px;width:360px;"
                "background:rgba(8,14,30,0.88);border-radius:14px;"
                "border:1px solid rgba(1,48,164,0.35);padding:28px 24px;"
                "backdrop-filter:blur(6px);"
            ):
                ui.html(
                    f'<span style="background:{group["color"]};color:white;'
                    f'font-size:0.75rem;padding:3px 10px;border-radius:10px;'
                    f'font-weight:700;">{group["name"]}</span>'
                )
                ui.label(v["title"]).style(
                    "font-family:'Syne',sans-serif;font-weight:800;"
                    "font-size:1.5rem;color:white;line-height:1.2;margin:10px 0;"
                )
                if v.get("description"):
                    ui.label(v["description"]).style(
                        "color:rgba(249,249,249,0.65);font-size:0.9rem;line-height:1.6;"
                    )
                ui.separator().style("border-color:rgba(1,48,164,0.35);margin:16px 0;")
                avg, cnt = avg_rating(video_id)
                with ui.row().classes("items-center gap-2"):
                    ui.icon("star", size="sm").style("color:#FF8532;")
                    ui.label(f"{avg} / 5  ({cnt} vote{'s' if cnt != 1 else ''})").style(
                        "color:rgba(249,249,249,0.5);font-size:0.85rem;"
                    )
                ui.separator().style("border-color:rgba(1,48,164,0.35);margin:16px 0;")
                ui.label("Shared via CivesStream").style(
                    "color:rgba(249,249,249,0.3);font-size:0.75rem;font-style:italic;"
                )

    make_footer()


# ── raw video upload endpoint (bypasses NiceGUI multipart, no size limit) ──────
from fastapi import Body
from fastapi.responses import JSONResponse

@fast_app.post("/api/upload-video")
async def api_upload_video(request: Request):
    """Receive raw video bytes streamed directly from the browser XHR."""
    filename_hdr = request.headers.get("X-Filename", "video.mp4")
    ext = Path(filename_hdr).suffix.lower()
    if ext not in [".mp4", ".webm", ".mov", ".avi"]:
        return JSONResponse({"error": "Unsupported format"}, status_code=400)
    vid_id = str(uuid.uuid4())
    filename = f"{vid_id}{ext}"
    dest = UPLOAD_DIR / filename
    try:
        async with aiofiles.open(dest, "wb") as f:
            async for chunk in request.stream():
                await f.write(chunk)
        return JSONResponse({"ok": True, "filename": filename, "vid_id": vid_id})
    except Exception as ex:
        if dest.exists():
            dest.unlink()
        return JSONResponse({"error": str(ex)}, status_code=500)


# ── view‑duration API endpoint ─────────────────────────────────────────────────
from fastapi import Body
from fastapi.responses import JSONResponse

@fast_app.get("/api/debug-access")
async def debug_access(username: str, video_id: str):
    """Admin diagnostic: shows exactly why a user can/cannot see a video."""
    with get_db() as db:
        user_row = db.execute("SELECT username, role FROM users WHERE username=?", (username,)).fetchone()
        video_row = db.execute("SELECT id, title, is_public FROM videos WHERE id=?", (video_id,)).fetchone()
    if not user_row:
        return JSONResponse({"error": f"user '{username}' not found"})
    if not video_row:
        return JSONResponse({"error": f"video '{video_id}' not found"})

    u = dict(user_row)
    v = dict(video_row)
    vgroups = get_video_groups(video_id)
    ugroups = get_user_groups(username)
    vgroup_ids = {g["id"] for g in vgroups}
    ugroup_ids = {g["id"] for g in ugroups}
    can_see = user_can_see_video(username, v, u["role"], False)

    return JSONResponse({
        "user": u,
        "video": v,
        "video_groups": vgroups,
        "user_groups": ugroups,
        "video_group_ids": list(vgroup_ids),
        "user_group_ids": list(ugroup_ids),
        "intersection": list(vgroup_ids & ugroup_ids),
        "can_see": can_see,
        "reason": (
            "admin/author sees all" if u["role"] in ("admin","author") else
            "video is public" if v.get("is_public") else
            "no groups on video — restricted to admin/author only" if not vgroup_ids else
            "user has no groups" if not ugroup_ids else
            "groups overlap — access granted" if vgroup_ids & ugroup_ids else
            "no group overlap — access denied"
        )
    })


@fast_app.get("/api/debug-schema")
async def debug_schema():
    """Admin diagnostic: shows DB tables and column names."""
    with get_db() as db:
        tables = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()]
        schema = {}
        for t in tables:
            schema[t] = [r[1] for r in db.execute(f"PRAGMA table_info({t})").fetchall()]
        videos = [dict(r) for r in db.execute(
            "SELECT id, title, is_public FROM videos"
        ).fetchall()]
        groups = [dict(r) for r in db.execute("SELECT * FROM groups").fetchall()]
        vgroups = [dict(r) for r in db.execute("SELECT * FROM video_groups").fetchall()]
        ugroups = [dict(r) for r in db.execute("SELECT * FROM user_groups").fetchall()]
        users   = [dict(r) for r in db.execute(
            "SELECT id, username, role FROM users"
        ).fetchall()]
    return JSONResponse({
        "schema": schema,
        "videos": videos,
        "groups": groups,
        "video_groups": vgroups,
        "user_groups": ugroups,
        "users": users,
    })


@fast_app.post("/api/view-duration")
async def api_view_duration(payload: dict = Body(...)):
    vid = payload.get("video_id", "")
    username = payload.get("username", "")
    duration = float(payload.get("duration", 0))
    if vid and username:
        update_view_duration(vid, username, duration)
    return {"ok": True}


# ── mount pdf_to_video module ─────────────────────────────────────────────────
try:
    import pdf_to_video as _p2v
    _p2v.mount(fast_app)
except ImportError:
    print("pdf_to_video.py not found — PDF→Video feature disabled.")
except Exception as _e:
    print(f"pdf_to_video failed to mount: {_e}")

# ── run ────────────────────────────────────────────────────────────────────────
# NiceGUI 3.x: ui.run_with() only MOUNTS nicegui onto fast_app; it does NOT
# start the server.  We must call uvicorn.run() ourselves afterwards.
# NOTE: large file uploads are handled by nginx (client_max_body_size 1600M)
# and our raw XHR endpoint — no Python-level size patches needed.
ui.run_with(
    fast_app,
    title="CivesStream",
    favicon="🎬",
    storage_secret="civesstream-secret-2024",
    dark=True,
)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(fast_app, host="0.0.0.0", port=3070, timeout_keep_alive=300)