"""
pdf_to_video.py — PDF → narrated video pipeline for CivesStream
================================================================
Add two lines in main.py before ui.run_with():

    import pdf_to_video
    pdf_to_video.mount(fast_app)

Dependencies:
    pip install pymupdf edge-tts moviepy aiofiles
    apt install ffmpeg
"""

from __future__ import annotations
import asyncio, subprocess, tempfile, uuid, aiofiles, queue, threading
from datetime import datetime
from pathlib import Path

import fitz          # pymupdf
import edge_tts
from pptx import Presentation as _Presentation
from fastapi import UploadFile, File
from fastapi.responses import JSONResponse

# ── Configuration ──────────────────────────────────────────────────────────────
P2V_DPI: int            = 150
P2V_VIDEO_WIDTH: int    = 1280
P2V_TRANSITION_MS: int  = 500

# ── Voice catalogue ────────────────────────────────────────────────────────────
VOICES = [
    ("en-US-JennyNeural",     "🇺🇸 English US – Jenny (F)"),
    ("en-US-GuyNeural",       "🇺🇸 English US – Guy (M)"),
    ("en-GB-SoniaNeural",     "🇬🇧 English UK – Sonia (F)"),
    ("en-GB-RyanNeural",      "🇬🇧 English UK – Ryan (M)"),
    ("it-IT-ElsaNeural",      "🇮🇹 Italian – Elsa (F)"),
    ("it-IT-DiegoNeural",     "🇮🇹 Italian – Diego (M)"),
    ("fr-FR-DeniseNeural",    "🇫🇷 French – Denise (F)"),
    ("fr-FR-HenriNeural",     "🇫🇷 French – Henri (M)"),
    ("de-DE-KatjaNeural",     "🇩🇪 German – Katja (F)"),
    ("de-DE-ConradNeural",    "🇩🇪 German – Conrad (M)"),
    ("es-ES-ElviraNeural",    "🇪🇸 Spanish ES – Elvira (F)"),
    ("es-MX-DaliaNeural",     "🇲🇽 Spanish MX – Dalia (F)"),
    ("pt-BR-FranciscaNeural", "🇧🇷 Portuguese BR – Francisca (F)"),
    ("pt-PT-RaquelNeural",    "🇵🇹 Portuguese PT – Raquel (F)"),
    ("zh-CN-XiaoxiaoNeural",  "🇨🇳 Chinese – Xiaoxiao (F)"),
    ("ja-JP-NanamiNeural",    "🇯🇵 Japanese – Nanami (F)"),
    ("ar-SA-ZariyahNeural",   "🇸🇦 Arabic – Zariyah (F)"),
    ("nl-NL-ColetteNeural",   "🇳🇱 Dutch – Colette (F)"),
    ("pl-PL-ZofiaNeural",     "🇵🇱 Polish – Zofia (F)"),
    ("sv-SE-SofieNeural",     "🇸🇪 Swedish – Sofie (F)"),
]
VOICE_LABELS = [lbl  for _, lbl  in VOICES]
VOICE_MAP    = {lbl: name for name, lbl in VOICES}

# ── Text cleaning: join PDF layout lines into natural prose ───────────────────
import re as _re

def _clean_page_text(raw: str) -> str:
    """
    Convert PDF raw text (full of layout newlines) into natural flowing prose
    suitable for TTS. Joins mid-sentence line wraps, removes bullet chars and
    page numbers, adds a period after headings so TTS pauses naturally.
    """
    # Fix hyphenated line-breaks: "connec-\ntion" → "connection"
    text = _re.sub(r'-\n(\w)', r'\1', raw)

    lines = [l.strip() for l in text.split('\n')]
    merged = []
    for line in lines:
        if not line:
            continue
        # Skip standalone page numbers, bullet "o", single/double digits
        if _re.match(r'^[o\d]{1,3}$', line):
            continue
        if merged:
            prev = merged[-1]
            prev_ends = bool(_re.search(r'[.!?:,;]\s*$', prev))
            cur_caps  = bool(_re.match(r'^[A-Z\d\(]', line))
            # Join mid-sentence wraps: no punctuation at end AND continuation lowercase
            if not prev_ends and not cur_caps:
                merged[-1] = prev + ' ' + line
                continue
        merged.append(line)

    # Ensure every segment ends with punctuation so TTS pauses between sections
    parts = []
    for line in merged:
        if not _re.search(r'[.!?,;]\s*$', line):
            line = line + '.'
        parts.append(line)

    result = ' '.join(parts)
    result = _re.sub(r'\s+', ' ', result)
    result = _re.sub(r'(\.\s*){2,}', '. ', result)
    return result.strip()


# ── PPTX helpers ──────────────────────────────────────────────────────────────

def _extract_pptx_data(pptx_path: Path) -> tuple[Path, list[str]]:
    """
    Convert PPTX to PDF (for slide images) and extract per-slide notes.
    Returns (pdf_path, notes_list).
    pdf_path is a temp file that the caller must delete.
    """
    prs = _Presentation(str(pptx_path))

    # Extract speaker notes per slide
    notes = []
    for slide in prs.slides:
        if slide.has_notes_slide:
            raw = slide.notes_slide.notes_text_frame.text.strip()
        else:
            raw = ""
        # Fall back to slide title if notes are empty
        if not raw:
            for shape in slide.shapes:
                if shape.has_text_frame and shape.shape_type == 13:
                    continue  # skip pictures
                txt = shape.text_frame.text.strip() if shape.has_text_frame else ""
                if txt:
                    raw = txt
                    break
        notes.append(raw)

    # Convert PPTX → PDF via LibreOffice (preserves layout/images perfectly)
    pdf_path = pptx_path.parent / (pptx_path.stem + "_slides.pdf")
    subprocess.run([
        "libreoffice", "--headless", "--convert-to", "pdf",
        "--outdir", str(pptx_path.parent), str(pptx_path),
    ], capture_output=True, check=True, timeout=120)
    # LibreOffice names the output after the input stem
    lo_output = pptx_path.parent / (pptx_path.stem + ".pdf")
    if lo_output.exists():
        lo_output.rename(pdf_path)

    return pdf_path, notes


# ── Synchronous TTS (runs in thread, no event-loop dependency) ─────────────────

def _tts_sync(text: str, voice: str, out: Path) -> float:
    """Generate TTS audio synchronously. Returns duration in seconds."""
    if not text.strip():
        subprocess.run(
            ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono",
             "-t", "1", "-acodec", "libmp3lame", str(out)],
            capture_output=True
        )
        return 1.0
    # save_sync() spins up its own event loop in a thread — fully isolated
    edge_tts.Communicate(text, voice).save_sync(str(out))
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(out)],
        capture_output=True, text=True
    )
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 3.0


def _render_page(page: fitz.Page, width: int):
    from PIL import Image
    scale = width / page.rect.width
    pix   = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    img   = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    w, h  = img.size
    return img.resize((w - w % 2, h - h % 2), Image.LANCZOS)


# ── Synchronous pipeline (runs entirely in a ThreadPoolExecutor thread) ────────

def _convert_sync(
    pdf_path: Path,
    voice_name: str,
    out_path: Path,
    progress_q: queue.Queue,       # put (msg: str, pct: int) tuples
    done_q: queue.Queue,           # put None on success, Exception on failure
):
    """
    Blocking conversion pipeline. Runs in a worker thread.
    All progress is communicated via queues — no asyncio, no NiceGUI context.
    """
    def prog(msg, pct):
        progress_q.put((msg, pct))

    try:
        is_pptx = str(pdf_path).lower().endswith(('.pptx', '.ppt'))

        if is_pptx:
            prog("Converting PowerPoint…", 2)
            slide_pdf, slide_notes = _extract_pptx_data(pdf_path)
        else:
            slide_pdf  = pdf_path
            slide_notes = None

        prog("Opening document…", 5)
        doc = fitz.open(str(slide_pdf))
        n   = doc.page_count

        with tempfile.TemporaryDirectory() as _tmp:
            tmp = Path(_tmp)

            prog(f"Rendering {n} slide(s)…", 8)
            img_paths = []
            for i, page in enumerate(doc):
                p = tmp / f"pg_{i:04d}.png"
                _render_page(page, P2V_VIDEO_WIDTH).save(str(p), "PNG")
                img_paths.append(p)

            prog("Preparing voiceover text…", 15)
            if is_pptx and slide_notes is not None:
                # Use speaker notes directly — already natural language
                texts = slide_notes[:n]
                # Pad if fewer notes than slides
                while len(texts) < n:
                    texts.append("")
            else:
                texts = [_clean_page_text(doc[i].get_text("text")) for i in range(n)]
            aud_paths = [tmp / f"au_{i:04d}.mp3" for i in range(n)]
            durations = []
            for i in range(n):
                dur = _tts_sync(texts[i], voice_name, aud_paths[i])
                durations.append(dur)
                prog(f"Voiceover {i+1}/{n}…", 15 + int((i+1)/n*45))

            prog("Assembling video…", 62)
            tr        = P2V_TRANSITION_MS / 1000.0
            seg_paths = []
            for i, (img_p, aud_p, dur) in enumerate(
                zip(img_paths, aud_paths, durations)
            ):
                total = dur + tr
                seg   = tmp / f"seg_{i:04d}.mp4"
                subprocess.run([
                    "ffmpeg", "-y",
                    "-loop", "1", "-i", str(img_p),
                    "-i",           str(aud_p),
                    "-filter_complex", f"[1:a]apad=whole_dur={total}[aout]",
                    "-map", "0:v", "-map", "[aout]",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                    "-c:a", "aac", "-b:a", "128k",
                    "-t", str(total), "-pix_fmt", "yuv420p",
                    str(seg),
                ], capture_output=True, check=True)
                seg_paths.append(seg)
                prog(f"Segment {i+1}/{n}…", 62 + int((i+1)/n*30))

            prog("Concatenating…", 93)
            concat = tmp / "concat.txt"
            concat.write_text("".join(f"file '{p}'\n" for p in seg_paths))
            subprocess.run([
                "ffmpeg", "-y",
                "-f", "concat", "-safe", "0", "-i", str(concat),
                "-c", "copy", str(out_path),
            ], capture_output=True, check=True)

        doc.close()
        # Clean up LibreOffice-generated PDF if this was a PPTX job
        if is_pptx and slide_pdf != pdf_path and slide_pdf.exists():
            slide_pdf.unlink()
        done_q.put(None)           # success

    except Exception as ex:
        done_q.put(ex)             # failure


# ── Module-level upload handler ────────────────────────────────────────────────
_upload_dir: Path | None = None


async def _handle_pdf_upload(file) -> dict:
    if _upload_dir is None:
        return JSONResponse({"error": "Server not ready"}, status_code=503)
    fname = file.filename.lower()
    if not (fname.endswith(".pdf") or fname.endswith(".pptx") or fname.endswith(".ppt")):
        return JSONResponse({"error": "Only PDF or PPTX files accepted"}, status_code=400)
    ext = Path(file.filename).suffix.lower()
    tmp_path = _upload_dir / f"_pdftmp_{uuid.uuid4()}{ext}"
    try:
        content = await file.read()
        async with aiofiles.open(tmp_path, "wb") as f:
            await f.write(content)
        return JSONResponse({"ok": True, "server_path": str(tmp_path)})
    except Exception as ex:
        if tmp_path.exists():
            tmp_path.unlink()
        return JSONResponse({"error": str(ex)}, status_code=500)


# ── XHR glue script ────────────────────────────────────────────────────────────
_XHR_JS = (
    "window._p2vUploadAndConvert=async function(title,desc,pub,voice){"
    "var f=window._p2vFile;"
    "if(!f){emitEvent('p2v_done',{error:'Please select a PDF file first.'});return;}"
    "var fd=new FormData();"
    "fd.append('file',f,f.name);"
    "var x=new XMLHttpRequest();"
    "x.open('POST','/api/upload-pdf',true);"
    "x.upload.onprogress=function(e){"
    "if(e.lengthComputable){"
    "var pct=Math.round(e.loaded/e.total*100);"
    "var el=document.getElementById('p2v_upct');"
    "if(el)el.textContent='Uploading '+pct+'%';}};"
    "x.onload=function(){"
    "if(x.status===200){"
    "var r=JSON.parse(x.responseText);"
    "r.title=title;r.desc=desc;r.pub=pub;r.voice=voice;"
    "emitEvent('p2v_done',r);"
    "}else{emitEvent('p2v_done',{error:'Upload failed (HTTP '+x.status+').'});}};"
    "x.onerror=function(){emitEvent('p2v_done',{error:'Network error.'});};"
    "x.send(fd);"
    "};"
)

_EXTRA_CSS = """
.p2v-zone{border:2px dashed rgba(1,48,164,.5);border-radius:10px;padding:24px;
          text-align:center;cursor:pointer;background:rgba(1,48,164,.06);}
.p2v-zone:hover{border-color:#FF8532;}
.p2v-pbar-wrap{height:10px;background:rgba(1,48,164,.2);
               border-radius:5px;overflow:hidden;margin-top:8px;}
.p2v-pbar{height:10px;background:#FF8532;border-radius:5px;
          width:0%;transition:width .4s;}
"""


# ── mount() ───────────────────────────────────────────────────────────────────
def mount(fast_app):
    global _upload_dir
    import main as _m
    from fastapi import Request as FARequest
    from fastapi.responses import Response as FResponse
    from nicegui import ui

    _upload_dir = _m.UPLOAD_DIR

    @fast_app.post("/api/upload-pdf", response_model=None)
    async def _pdf_upload_ep(file: UploadFile = File(...)):
        return await _handle_pdf_upload(file)

    @fast_app.get("/pdf2video-xhr.js")
    async def _xhr_js():
        return FResponse(content=_XHR_JS, media_type="application/javascript")

    @ui.page("/pdf2video")
    def pdf2video_page():
        ui.add_head_html(
            '<meta name="viewport" content="width=device-width,initial-scale=1.0">'
        )
        ui.add_head_html(f"<style>{_m.GLOBAL_CSS}{_EXTRA_CSS}</style>")
        ui.add_head_html('<script src="/pdf2video-xhr.js"></script>')

        user = _m.get_user()
        if not user or not _m.can_upload():
            ui.navigate.to("/")
            return

        _m.make_header()

        with ui.column().classes("q-pa-lg full-width").style(
            "max-width:680px;margin:0 auto;"
        ):
            with ui.row().classes("items-center q-mb-lg").style("padding-top:8px;"):
                ui.button("← Back", on_click=lambda: ui.navigate.to("/")).classes(
                    "flat nav-link"
                )
                ui.label("PDF → Narrated Video").style(
                    "font-family:'Syne',sans-serif;font-weight:800;"
                    "font-size:1.5rem;color:white;margin-left:10px;"
                )

            def _card():
                return ui.card().style(
                    "background:var(--card-bg);border-radius:14px;"
                    "border:1px solid rgba(1,48,164,.35);"
                    "padding:24px;margin-bottom:16px;"
                )

            with _card():
                ui.label("① Video details").style(
                    "font-family:'Syne',sans-serif;font-weight:700;"
                    "color:#FF8532;margin-bottom:12px;"
                )
                title_in = ui.input("Title *").classes("full-width").props(
                    "dark outlined"
                )
                desc_in = ui.textarea("Description").classes("full-width q-mt-sm").props(
                    "dark outlined rows=2"
                )
                with ui.row().classes("items-center gap-3 q-mt-sm"):
                    pub_sw = ui.switch("Public").props("dark")
                    ui.label("Off = Restricted").style(
                        "color:rgba(249,249,249,.35);font-size:.8rem;"
                    )

            with _card():
                ui.label("② Narration voice").style(
                    "font-family:'Syne',sans-serif;font-weight:700;"
                    "color:#FF8532;margin-bottom:12px;"
                )
                voice_sel = ui.select(
                    VOICE_LABELS, value=VOICE_LABELS[0]
                ).props("dark outlined").classes("full-width")
                ui.label(
                    "For PowerPoint files, speaker notes are used as voiceover. "
                    "For PDFs, text is extracted from each page."
                ).style("color:rgba(249,249,249,.35);font-size:.78rem;margin-top:6px;")

            with _card():
                ui.label("③ PDF or PowerPoint file").style(
                    "font-family:'Syne',sans-serif;font-weight:700;"
                    "color:#FF8532;margin-bottom:12px;"
                )
                ui.html("""
<div class="p2v-zone" onclick="document.getElementById('p2finput').click()">
  <div style="font-size:2.2rem;">📄</div>
  <div id="p2flabel" style="color:rgba(249,249,249,.45);font-size:.9rem;margin-top:6px;">
    Click to select a PDF or PowerPoint file
  </div>
</div>
<input id="p2finput" type="file" accept=".pdf,.pptx,.ppt,application/pdf,application/vnd.openxmlformats-officedocument.presentationml.presentation"
       style="display:none;"
  onchange="window._p2vFile=this.files[0];
    document.getElementById('p2flabel').textContent=
      this.files[0].name+' ('+(this.files[0].size/1024).toFixed(0)+' KB)';
    document.getElementById('p2flabel').style.color='rgba(249,249,249,.85)';">
""")

            prog_card = ui.card().style(
                "background:var(--card-bg);border-radius:14px;"
                "border:1px solid rgba(1,48,164,.35);"
                "padding:20px;margin-bottom:16px;display:none;"
            )
            with prog_card:
                prog_lbl = ui.label("Preparing…").style(
                    "color:rgba(249,249,249,.7);font-size:.9rem;"
                )
                ui.html(
                    '<div class="p2v-pbar-wrap">'
                    '<div id="p2vbar" class="p2v-pbar"></div></div>'
                )
                ui.html(
                    '<div id="p2v_upct" style="color:rgba(249,249,249,.4);'
                    'font-size:.75rem;margin-top:4px;"></div>'
                )

            err_lbl = ui.label("").style("color:#e74c3c;font-size:.85rem;")
            gen_btn = ui.button(
                "Generate Video", icon="smart_display"
            ).classes("btn-orange full-width").style("height:48px;font-size:1rem;")

            def on_generate():
                if not title_in.value.strip():
                    err_lbl.set_text("Title is required.")
                    return
                err_lbl.set_text("")
                import json as _j
                ui.run_javascript(
                    f"window._p2vUploadAndConvert("
                    f"{_j.dumps(title_in.value.strip())},"
                    f"{_j.dumps(desc_in.value.strip())},"
                    f"{'true' if pub_sw.value else 'false'},"
                    f"{_j.dumps(voice_sel.value)})"
                )

            gen_btn.on("click", on_generate)

            async def on_p2v_done(e):
                data = e.args or {}
                if data.get("error"):
                    err_lbl.set_text(str(data["error"]))
                    return

                prog_card.style("display:block;")
                gen_btn.props("disabled")

                pdf_path   = Path(data["server_path"])
                voice_name = VOICE_MAP.get(data.get("voice", ""), VOICES[0][0])
                vid_id     = str(uuid.uuid4())
                out_path   = _m.UPLOAD_DIR / f"{vid_id}.mp4"

                # Queues for thread ↔ main-loop communication
                progress_q: queue.Queue = queue.Queue()
                done_q:     queue.Queue = queue.Queue()

                # Launch the blocking conversion in a thread
                t = threading.Thread(
                    target=_convert_sync,
                    args=(pdf_path, voice_name, out_path, progress_q, done_q),
                    daemon=True,
                )
                t.start()

                # Poll queues in the main loop — UI updates stay in NiceGUI context
                while t.is_alive() or not progress_q.empty():
                    # Drain all pending progress messages
                    while True:
                        try:
                            msg, pct = progress_q.get_nowait()
                            prog_lbl.set_text(msg)
                            _client.run_javascript(
                                f"var b=document.getElementById('p2vbar');"
                                f"if(b)b.style.width='{pct}%';"
                            )
                        except queue.Empty:
                            break
                    await asyncio.sleep(0.3)

                # Check result
                result = done_q.get_nowait() if not done_q.empty() else Exception("No result")
                if isinstance(result, Exception):
                    err_lbl.set_text(f"Conversion error: {result}")
                    prog_card.style("display:none;")
                    gen_btn.props(remove="disabled")
                    if pdf_path.exists():
                        pdf_path.unlink()
                    return

                # Register in DB
                thumb_name = f"{vid_id}.jpg"
                _m.extract_thumbnail(out_path, _m.UPLOAD_DIR / thumb_name)

                with _m.get_db() as db:
                    db.execute(
                        "INSERT INTO videos"
                        "(id,title,description,filename,thumbnail,"
                        " uploaded_by,created_at,is_public) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            vid_id,
                            data.get("title", ""),
                            data.get("desc", ""),
                            f"{vid_id}.mp4",
                            thumb_name
                            if (_m.UPLOAD_DIR / thumb_name).exists()
                            else None,
                            user["username"],
                            datetime.utcnow().isoformat(),
                            1 if data.get("pub") else 0,
                        ),
                    )
                    db.commit()

                if pdf_path.exists():
                    pdf_path.unlink()

                prog_lbl.set_text("✓ Video published!")
                _client.run_javascript(
                    "var b=document.getElementById('p2vbar');"
                    "if(b)b.style.width='100%';"
                )
                ui.notify(
                    "Video generated and published!",
                    color="positive",
                    icon="smart_display",
                )
                await asyncio.sleep(1.5)
                ui.navigate.to("/")

            # Capture client at render time — restored inside the async task
            from nicegui import context as _ctx
            _client = _ctx.client

            def _on_event(e):
                # Re-enter the client context before creating the task
                with _client:
                    asyncio.ensure_future(on_p2v_done(e))

            ui.on("p2v_done", _on_event)

        _m.make_footer()

    print("✓ pdf_to_video mounted on /pdf2video")
