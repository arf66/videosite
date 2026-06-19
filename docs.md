# CivesStream — Administrator Guide

> **CivesStream** is a private video streaming platform built with FastAPI, NiceGUI and SQLite.
> This guide covers all pages, roles, groups, and integration options.

---

## Roles & Access

| Role | How to obtain | Capabilities |
|------|--------------|--------------|
| **Admin** | Created by another admin | All features — sees all videos regardless of group assignments |
| **Author** | Created by an admin | Upload videos; subject to group-based access like regular users |
| **User** | Created by an admin | Watch videos they have group access to, rate, change password |
| **Guest** | Automatic via `/guest` URL | Watch **Public** videos only, no login required |

The platform ships with a single default admin account: `admin / 1234`.  
**Change this password immediately after first login.**

> **Important:** Only **Admin** bypasses group-based access control. Authors and Users must share at least one group with a restricted video to see it.

---

## Access Control Model

Access to **Restricted** videos is governed by groups:

| Video type | Who can see it |
|------------|---------------|
| **Public** | Everyone (including guests) |
| **Restricted — no groups assigned** | Admin only |
| **Restricted — groups assigned** | Admin + users/authors who share at least one of those groups |

Public videos are visible to all logged-in users and guests regardless of group membership.

---

## Pages

### Gallery (`/`)
The main video grid:
- A **carousel** featuring the 5 most recent visible videos at the top
- A **4-column card grid** of all accessible videos below
- Each card shows thumbnail, title, average star rating, description excerpt, and group badges for restricted videos
- **Admin card controls** (icon strip at the bottom of each card):
  - 🗑 **Delete** — with confirmation dialog
  - 🔗 **Share Link** — generates a time-limited shareable URL (restricted videos only)
  - 🏷 **Assign Groups** — opens a checkbox dialog to tag the video with groups
  - 🔒 / 🔓 **Toggle Public/Restricted** — flips the video's visibility mode
- Videos the user has no group access to are automatically hidden

### Watch (`/watch/<id>`)
The video player page:
- Side-by-side layout: video player (left) + info panel with title, description and rating (right)
- Full HTML5 video with range-request streaming (seekable, no full download)
- Download button disabled (`controlsList="nodownload"`)
- **Star rating widget** (1–5 stars, one vote per user per video)
- Watch duration tracked and reported to the Stats page
- Access enforced: users without group membership are redirected to gallery

### Upload (`/upload`) — Admin & Author
Upload a new video:
1. Enter **Title** (required) and **Description**
2. Toggle **Public** on/off (default: off = Restricted)
3. Click the file picker zone or drop a video file (MP4, WebM, MOV, AVI)
4. A real-time XHR progress bar shows upload progress
5. Click **Publish Video** — a thumbnail is auto-extracted at 25% into the video (300 × 169 px, 16:9)

> **Large files:** uploads up to 1.5 GB are supported provided nginx is configured with  
> `client_max_body_size 1600M;` in the site block. See the nginx section below.

### Users (`/users`) — Admin only
Manage platform accounts:
- **Add** users with username, password, and role (User / Author / Admin)
- **Change role** inline via dropdown — takes effect immediately
- **Assign groups** via the 🏷 icon — group badges appear inline in the user row showing current assignments
- **Remove** any user except the protected `admin` account

### Groups (`/groups`) — Admin only
Manage access groups:
- **Create** a group with a name and a colour (picked from a colour wheel)
- Groups are displayed in a table with a colour swatch, name, and creation date
- **Delete** a group (with confirmation) — removes all video and user associations
- Groups are used to control which users can see which restricted videos

### Stats (`/stats`) — Admin only
Streaming analytics with a date-range filter:
- **Summary cards**: total views, total watch time, number of videos watched
- **Per-video table**: click the 👁 viewer count to open a modal with per-user view detail (username, view count, last viewed timestamp)
- **Viewers by Country**: geographic breakdown with a proportional bar, resolved from viewer IP via [ip-api.com](http://ip-api.com) with [ipapi.co](https://ipapi.co) as fallback

### Docs (`/docs`) — Admin only
This page. Loaded from `docs.md` on disk — edit the file and refresh the browser; no server restart required.

### Change Password
Available to all logged-in non-guest users via the burger menu (☰).  
Requires current password verification before accepting a new one (minimum 4 characters).

---

## Groups

Groups are the core of CivesStream's access control for restricted content.

### Workflow

1. **Create groups** on the Groups page (`/groups`)
2. **Assign groups to videos** — via the 🏷 icon on each video card in the gallery
3. **Assign groups to users** — via the 🏷 icon on each user row in the Users page
4. A user can see a restricted video only if they share **at least one group** with it

### Group badges
- Restricted videos display their assigned group badges (coloured pills) on the gallery card
- The Users page shows each user's assigned groups inline as coloured badges

---

## Shareable Links

Admin users can generate time-limited links to restricted videos without requiring the recipient to log in.

- Click the 🔗 **Share Link** icon on any restricted video card
- A dialog shows the link path and an expiry label
- Click **Copy to Clipboard** — the full URL (including hostname) is copied
- Anyone with the link can watch the video on the `/share/<token>` page until expiry

The default expiry is configured at the top of `main.py`:

```python
SHARE_LINK_TTL_SECONDS: int = 86400  # 24 hours
#   3600  =  1 hour
#  604800 =  1 week
```

Change the value and restart the server to apply a new default.

---

## Guest / Public Access

### The `/guest` endpoint

Navigating to `/guest` auto-logs in a visitor as a **guest** (read-only, no password, no change-password button).  
The guest session sees only videos flagged as **Public**.

**Intended use:** embed a link on your main website that sends visitors directly into the video gallery without requiring them to register.

#### Embedding on www.cives.ai

Add a button or navigation link pointing to:

```
https://video.cives.ai/guest
```

Example HTML snippet for the Cives website:

```html
<a href="https://video.cives.ai/guest"
   target="_blank"
   style="display:inline-block;padding:12px 28px;background:#FF8532;
          color:#fff;border-radius:6px;font-weight:700;text-decoration:none;">
  Watch Our Videos ▶
</a>
```

#### Making a video visible to guests

When uploading, toggle **Public (visible to guest viewers)** ON.  
To change an existing video, use the 🔓 toggle icon on its gallery card.

---

## Database Migrations

When updating from an older deployment, run the migration script once before restarting:

```bash
python migrate.py
```

This safely adds any missing columns and tables (safe to run multiple times).  
The script prints every action taken and the final schema for verification.

---

## Diagnostic Endpoints

Two diagnostic endpoints are available for troubleshooting access issues:

```
GET /api/debug-schema
```
Returns the full DB schema, all videos, groups, video-group and user-group assignments.

```
GET /api/debug-access?username=<user>&video_id=<id>
```
Returns the exact access decision and reason for a specific user/video combination. Useful for verifying group assignments are working correctly.

---

## Nginx Configuration

CivesStream listens on port **3070**. A reverse proxy is required for production.

```nginx
server {
    listen 80;
    server_name video.cives.ai;

    # Required for video uploads up to 1.6 GB
    client_max_body_size 1600M;

    location / {
        proxy_pass http://127.0.0.1:3070;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header Upgrade           $http_upgrade;
        proxy_set_header Connection        "upgrade";

        # Timeouts for large uploads on slow connections
        proxy_read_timeout    3600;
        proxy_connect_timeout 3600;
        proxy_send_timeout    3600;
        send_timeout          3600;
    }
}
```

```bash
sudo nginx -t && sudo systemctl reload nginx
```

---

## Running the Application

```bash
# Install dependencies
pip install fastapi nicegui uvicorn python-multipart aiofiles pillow opencv-python-headless httpx

# Run migration (first deployment or after any update)
python migrate.py

# Start
python main.py
```

The app auto-creates `civesstream.db` and the `static/uploads/` directory on first run.

### Running as a systemd service

```ini
[Unit]
Description=CivesStream Video Platform
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/videosite
ExecStart=/home/ubuntu/miniconda3/envs/videosite/bin/python main.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable civesstream
sudo systemctl start civesstream
sudo journalctl -u civesstream -f   # live logs
```

---

## URL Reference

| URL | Access | Description |
|-----|--------|-------------|
| `/` | All logged-in | Video gallery |
| `/login` | Public | Login page |
| `/guest` | Public | Auto-login as guest, public videos only |
| `/watch/<id>` | Logged-in + group access | Video player |
| `/share/<token>` | Public (token required) | Time-limited shared video view |
| `/upload` | Admin, Author | Upload new video |
| `/users` | Admin | User management + group assignments |
| `/groups` | Admin | Group management |
| `/stats` | Admin | Streaming analytics |
| `/docs` | Admin | This documentation |
| `/stream/<filename>` | All logged-in | Raw video stream (range requests) |
| `POST /api/upload-video` | Admin/Author session | Raw XHR video upload endpoint |
| `POST /api/view-duration` | Internal | Watch-time tracking |
| `GET /api/debug-schema` | Admin diagnostic | DB schema and all data |
| `GET /api/debug-access` | Admin diagnostic | Access decision for user+video |

---

## Project File Structure

```
videosite/
├── main.py              # All application logic
├── migrate.py           # One-time DB migration script
├── docs.md              # This documentation (edit live, no restart needed)
├── civesstream.db       # SQLite database (auto-created)
└── static/
    ├── logo_clean.svg   # Cives logo (transparent background)
    ├── bg.png           # Background image
    └── uploads/         # Uploaded videos and thumbnails
```

---

*CivesStream © 2026 Cives Ltd.*
