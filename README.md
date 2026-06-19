# CivesStream

A video streaming platform built with **FastAPI**, **NiceGUI**, and **SQLite**.

## Features
- 🔐 Login-protected with user/admin roles
- 🎬 Video upload with automatic thumbnail extraction (16:9, 300px)
- 🎠 Carousel-based gallery featuring the latest videos
- ⭐ Star ratings (1–5) per video per user
- 📊 Admin streaming statistics with date-range filter
- 👥 Admin user management (add / remove users)
- 🎨 Cives-branded dark UI with navy/orange palette

## Quick Start

### 1. Install dependencies
```bash
pip install -r requirements.txt
```

### 2. Copy the Cives logo
Place `logo_white.svg` in `static/` (included in this package).

### 3. Run
```bash
python main.py
```

The app will start at **http://localhost:8080**

## Default credentials
| Username | Password | Role  |
|----------|----------|-------|
| admin    | 1234     | Admin |

## Pages
| Route          | Access     | Description                  |
|----------------|-----------|------------------------------|
| `/login`       | Public    | Login page                   |
| `/`            | All users | Video gallery with carousel  |
| `/watch/{id}`  | All users | Video player + rating widget |
| `/upload`      | Admin     | Upload new video             |
| `/users`       | Admin     | Manage users                 |
| `/stats`       | Admin     | Viewing statistics           |

## Architecture
```
civesstream/
├── main.py              # All app logic (FastAPI + NiceGUI)
├── requirements.txt
├── civesstream.db       # Auto-created SQLite database
└── static/
    ├── logo_white.svg
    └── uploads/         # Uploaded videos + thumbnails
```

## Video Streaming
Videos are streamed via HTTP range requests for efficient seeking.
Thumbnails are extracted from frame ~25% into the video using OpenCV.

## Statistics
- Track viewers and watch duration per video
- Filter by date range (from / to)
- Summary totals + per-video breakdown
