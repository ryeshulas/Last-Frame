"""LastFrame — drop a video, grab one of its first or last frames (3–12, default 5).

Single-container FastAPI app. ffmpeg does the decoding, SQLite keeps history,
a 4-digit PIN (from the PIN env var) guards everything.
"""
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer
from PIL import Image

# ---------------------------------------------------------------- config
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
JOBS_DIR = DATA_DIR / "jobs"
DB_PATH = DATA_DIR / "history.db"
def _load_pin() -> tuple[str, str]:
    """PIN from PIN_FILE / Docker secret file, else the PIN env var. Returns (pin, source)."""
    for path in filter(None, [os.environ.get("PIN_FILE"), "/run/secrets/pin", "/run/secrets/PIN"]):
        p = Path(path)
        if p.is_file():
            return p.read_text().strip().strip("'\""), path
    return os.environ.get("PIN", "").strip().strip("'\""), "PIN env var"


PIN, PIN_SOURCE = _load_pin()
EXTRACT_COUNT = 12          # always extract this many; the UI shows the last N (3..12)
FRAMES_SHOWN_DEFAULT, FRAMES_SHOWN_MIN, FRAMES_SHOWN_MAX = 5, 3, EXTRACT_COUNT
KEEP_VIDEOS = os.environ.get("KEEP_VIDEOS", "false").lower() in ("1", "true", "yes")
SESSION_HOURS = float(os.environ.get("SESSION_HOURS", "12"))
MAX_ATTEMPTS = int(os.environ.get("MAX_PIN_ATTEMPTS", "5"))
LOCKOUT_SECONDS = int(os.environ.get("LOCKOUT_SECONDS", "300"))
COOKIE = "lf_session"

if not re.fullmatch(r"\d{4}", PIN):
    if not PIN:
        why = "it is empty or missing — if it's a secret in your stack manager, make sure it reaches the container (see README)"
    elif set(PIN) == {"*"}:
        why = "it arrived masked as '***' — your stack manager passed the redacted placeholder instead of the real value"
    else:
        why = f"got {len(PIN)} character(s), not 4 digits"
    raise SystemExit(f"PIN from {PIN_SOURCE} must be exactly 4 digits (e.g. 0123): {why}")

JOBS_DIR.mkdir(parents=True, exist_ok=True)

# Secret key: env var, else generated once and persisted so sessions survive restarts.
_key_file = DATA_DIR / "secret.key"
SECRET_KEY = os.environ.get("SECRET_KEY") or (
    _key_file.read_text().strip() if _key_file.exists() else None
)
if not SECRET_KEY:
    SECRET_KEY = secrets.token_urlsafe(48)
    _key_file.write_text(SECRET_KEY)
signer = URLSafeTimedSerializer(SECRET_KEY, salt="lastframe-session")

STATIC = Path(__file__).parent / "static"
_vfile = Path(__file__).parent.parent / "VERSION"
VERSION = _vfile.read_text().strip() if _vfile.exists() else "dev"
BUILD = os.environ.get("BUILD", "").strip()[:7]
app = FastAPI(title="LastFrame", docs_url=None, redoc_url=None, openapi_url=None)

# ---------------------------------------------------------------- database
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


with db() as c:
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            size_bytes INTEGER,
            created_at REAL NOT NULL,
            status TEXT NOT NULL,          -- processing | done | error
            error TEXT,
            duration REAL,
            width INTEGER,
            height INTEGER,
            fps REAL,
            codec TEXT,
            total_frames INTEGER
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    _FRAMES_SQL = """
        CREATE TABLE frames (
            job_id TEXT NOT NULL,
            part TEXT NOT NULL DEFAULT 'last', -- 'last' (idx N = very last frame) | 'first' (idx 1 = first frame)
            idx INTEGER NOT NULL,
            pts REAL,
            frame_number INTEGER,          -- position in the video (1-based)
            downloads INTEGER DEFAULT 0,
            last_download REAL,
            PRIMARY KEY (job_id, part, idx)
        )"""
    cols = [r[1] for r in c.execute("PRAGMA table_info(frames)")]
    if not cols:
        c.execute(_FRAMES_SQL)
    elif "part" not in cols:  # migrate pre-1.6 databases: existing rows are last frames
        c.execute("ALTER TABLE frames RENAME TO frames_old")
        c.execute(_FRAMES_SQL)
        c.execute("INSERT INTO frames (job_id, part, idx, pts, frame_number, downloads, last_download) "
                  "SELECT job_id, 'last', idx, pts, frame_number, downloads, last_download FROM frames_old")
        c.execute("DROP TABLE frames_old")
    # anything left "processing" from a crash/restart can't finish now
    c.execute("UPDATE jobs SET status='error', error='Interrupted by restart' WHERE status='processing'")

# ---------------------------------------------------------------- auth
_fails: dict[str, list] = {}  # ip -> [count, locked_until]
_fails_lock = threading.Lock()


_global_fails: list[float] = []  # timestamps of recent wrong PINs from anyone
GLOBAL_MAX = MAX_ATTEMPTS * 4    # ...within 10 minutes locks the login for everyone


def client_ip(request: Request) -> str:
    # uvicorn only rewrites this from X-Forwarded-For for IPs in FORWARDED_ALLOW_IPS
    return request.client.host if request.client else "?"


def is_authed(request: Request) -> bool:
    token = request.cookies.get(COOKIE)
    if not token:
        return False
    try:
        signer.loads(token, max_age=int(SESSION_HOURS * 3600))
        return True
    except BadSignature:
        return False


OPEN_PATHS = {"/login", "/api/login", "/api/version", "/favicon.svg", "/healthz"}


@app.middleware("http")
async def require_pin(request: Request, call_next):
    path = request.url.path
    if path in OPEN_PATHS or path.startswith("/static/login"):
        return await call_next(request)
    if not is_authed(request):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "PIN required"}, status_code=401)
        return RedirectResponse("/login")
    return await call_next(request)


@app.get("/login")
def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/")
    return FileResponse(STATIC / "login.html")


@app.post("/api/login")
async def login(request: Request):
    ip = client_ip(request)
    now = time.time()
    with _fails_lock:
        count, until = _fails.get(ip, [0, 0])
        if until > now:
            raise HTTPException(429, f"Too many attempts. Try again in {int(until - now)}s.")
        _global_fails[:] = [t for t in _global_fails if now - t < 600]
        if len(_global_fails) >= GLOBAL_MAX:
            raise HTTPException(429, "Too many failed attempts overall. Try again in a few minutes.")
    body = await request.json()
    pin = str(body.get("pin", ""))
    if hmac.compare_digest(pin.encode(), PIN.encode()):
        with _fails_lock:
            _fails.pop(ip, None)
        resp = JSONResponse({"ok": True})
        resp.set_cookie(
            COOKIE, signer.dumps({"t": now}), max_age=int(SESSION_HOURS * 3600),
            httponly=True, samesite="strict",
            secure=request.headers.get("x-forwarded-proto", request.url.scheme) == "https",
        )
        return resp
    with _fails_lock:
        _global_fails.append(now)
        count += 1
        if count >= MAX_ATTEMPTS:
            _fails[ip] = [0, now + LOCKOUT_SECONDS]
            raise HTTPException(429, f"Too many attempts. Locked for {LOCKOUT_SECONDS // 60} min.")
        _fails[ip] = [count, 0]
    raise HTTPException(401, f"Wrong PIN ({MAX_ATTEMPTS - count} attempts left)")


@app.post("/api/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE)
    return resp


# ---------------------------------------------------------------- ffmpeg work
def probe(path: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,width,height,avg_frame_rate,r_frame_rate,nb_frames,duration:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "ffprobe failed — is this a video file?")
    info = json.loads(out.stdout)
    if not info.get("streams"):
        raise RuntimeError("No video stream found in this file")
    s = info["streams"][0]

    def rate(v):
        try:
            n, d = v.split("/")
            return float(n) / float(d) if float(d) else 0.0
        except Exception:
            return 0.0

    fps = rate(s.get("avg_frame_rate", "0/0")) or rate(s.get("r_frame_rate", "0/0"))
    duration = float(info.get("format", {}).get("duration") or s.get("duration") or 0)
    nb = s.get("nb_frames")
    return {
        "codec": s.get("codec_name"),
        "width": s.get("width"),
        "height": s.get("height"),
        "fps": round(fps, 3) if fps else None,
        "duration": duration or None,
        "total_frames": int(nb) if nb and str(nb).isdigit() else (round(duration * fps) if duration and fps else None),
    }


PTS_RE = re.compile(r"pts_time:\s*(-?[\d.]+)")


MAX_TRIES = 4  # tail-window growth steps before decoding the whole file
FFMPEG_THREADS = os.environ.get("FFMPEG_THREADS", "2")
FFMPEG_TIMEOUT = int(os.environ.get("FFMPEG_TIMEOUT", "900"))  # seconds per ffmpeg run


def _tail_args(src: Path, window: float | None) -> list[str]:
    # -sseof seeks relative to end of file; None = decode the whole video
    seek = ["-sseof", f"-{window:.3f}"] if window else []
    return ["nice", "-n", "10", "ffmpeg", "-hide_banner", "-nostdin", "-v", "info",
            "-threads", FFMPEG_THREADS, *seek, "-copyts", "-i", str(src)]


def _ffmpeg(args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"ffmpeg took longer than {FFMPEG_TIMEOUT}s on this video and was stopped")


def extract_last_frames(src: Path, out_dir: Path, duration: float | None, fps: float | None) -> list[float]:
    """Return pts of the last EXTRACT_COUNT frames, written as frame_01.png .. frame_NN.png."""
    # Pass 1: find a tail window that contains at least EXTRACT_COUNT frames (decode only, no writes).
    # Window grows 2s -> 6s -> 18s ... ; after MAX_TRIES (or once it covers the whole video)
    # we fall back to decoding the entire file once. Never loops forever, even when the
    # container doesn't report a duration.
    window = max(2.0, (EXTRACT_COUNT * 3) / fps) if fps else 2.0
    for attempt in range(MAX_TRIES + 1):
        last_try = attempt == MAX_TRIES
        use_window = None if (last_try or (duration and window >= duration)) else window
        r = _ffmpeg(_tail_args(src, use_window) + ["-map", "0:v:0", "-vf", "showinfo", "-f", "null", "-"])
        pts = [float(m) for m in PTS_RE.findall(r.stderr)]
        if len(pts) >= EXTRACT_COUNT or use_window is None:
            break
        window *= 3
    if not pts:
        raise RuntimeError("ffmpeg could not decode any frames:\n" + r.stderr[-800:])

    # Pass 2: same seek, keep only the final N decoded frames.
    skip = max(0, len(pts) - EXTRACT_COUNT)
    r = _ffmpeg(_tail_args(src, use_window) + [
        "-map", "0:v:0", "-vf", f"select='gte(n\\,{skip})',showinfo",
        "-fps_mode", "passthrough", "-start_number", "1", str(out_dir / "frame_%02d.png"),
    ])
    kept = [float(m) for m in PTS_RE.findall(r.stderr)]
    files = sorted(out_dir.glob("frame_*.png"))
    if not files:
        raise RuntimeError("Frame export failed:\n" + r.stderr[-800:])
    _make_thumbs(files)
    return kept[: len(files)] if len(kept) >= len(files) else pts[skip:skip + len(files)]


def _make_thumbs(files: list[Path]):
    for f in files:  # JPEG previews for the grid
        with Image.open(f) as im:
            im.thumbnail((1280, 1280))
            im.convert("RGB").save(f.with_name(f.stem + "_thumb.jpg"), quality=82)


def extract_first_frames(src: Path, out_dir: Path) -> list[float]:
    """Return pts of the first EXTRACT_COUNT frames, written as first_01.png .. first_NN.png.
    Cheap: ffmpeg stops after EXTRACT_COUNT decoded frames."""
    r = _ffmpeg(_tail_args(src, None) + [
        "-map", "0:v:0", "-vf", "showinfo", "-frames:v", str(EXTRACT_COUNT),
        "-fps_mode", "passthrough", "-start_number", "1", str(out_dir / "first_%02d.png"),
    ])
    files = sorted(out_dir.glob("first_[0-9][0-9].png"))
    if not files:
        raise RuntimeError("First-frame export failed:\n" + r.stderr[-800:])
    _make_thumbs(files)
    pts = [float(m) for m in PTS_RE.findall(r.stderr)]
    return (pts + [None] * len(files))[: len(files)]


def process_job(job_id: str, src: Path):
    out_dir = JOBS_DIR / job_id
    try:
        meta = probe(src)
        with db() as c:
            c.execute(
                "UPDATE jobs SET duration=?, width=?, height=?, fps=?, codec=?, total_frames=? WHERE id=?",
                (meta["duration"], meta["width"], meta["height"], meta["fps"], meta["codec"], meta["total_frames"], job_id),
            )
        pts_list = extract_last_frames(src, out_dir, meta["duration"], meta["fps"])
        n = len(pts_list)
        with db() as c:
            for i, pts in enumerate(pts_list, start=1):
                fnum = None
                if meta["total_frames"]:
                    fnum = meta["total_frames"] - (n - i)   # 1-based, last frame = total
                elif meta["fps"] and pts is not None:
                    fnum = int(round(pts * meta["fps"])) + 1
                c.execute("INSERT OR REPLACE INTO frames (job_id, part, idx, pts, frame_number) VALUES (?,'last',?,?,?)",
                          (job_id, i, pts, fnum))
        # first frames: nice-to-have; a failure here doesn't fail the job
        try:
            first = extract_first_frames(src, out_dir)
            with db() as c:
                for i, pts in enumerate(first, start=1):
                    c.execute("INSERT OR REPLACE INTO frames (job_id, part, idx, pts, frame_number) VALUES (?,'first',?,?,?)",
                              (job_id, i, pts, i))
        except Exception as e:  # noqa: BLE001
            print(f"[lastframe] first frames failed for {job_id}: {e}", flush=True)
        with db() as c:
            c.execute("UPDATE jobs SET status='done' WHERE id=?", (job_id,))
    except Exception as e:  # noqa: BLE001
        with db() as c:
            c.execute("UPDATE jobs SET status='error', error=? WHERE id=?", (str(e)[:2000], job_id))
    finally:
        if not KEEP_VIDEOS:
            src.unlink(missing_ok=True)


# ---------------------------------------------------------------- API
def job_dict(row, frames=None) -> dict:
    d = dict(row)
    if frames is not None:
        d["frames"] = [dict(f) for f in frames if f["part"] == "last"]
        d["first_frames"] = [dict(f) for f in frames if f["part"] == "first"]
    d["video_kept"] = any((JOBS_DIR / row["id"]).glob("source.*"))
    return d


@app.post("/api/upload")
async def upload(file: UploadFile = File(...)):
    job_id = uuid.uuid4().hex[:12]
    job_dir = JOBS_DIR / job_id
    job_dir.mkdir(parents=True)
    ext = Path(file.filename or "video").suffix.lower()[:10] or ".bin"
    src = job_dir / f"source{ext}"
    with src.open("wb") as fh:
        shutil.copyfileobj(file.file, fh, length=4 * 1024 * 1024)
    with db() as c:
        c.execute(
            "INSERT INTO jobs (id, filename, size_bytes, created_at, status) VALUES (?,?,?,?, 'processing')",
            (job_id, file.filename or "video", src.stat().st_size, time.time()),
        )
    threading.Thread(target=process_job, args=(job_id, src), daemon=True).start()
    return {"id": job_id}


@app.get("/api/jobs")
def list_jobs(q: str = ""):
    with db() as c:
        rows = c.execute(
            "SELECT j.*, (SELECT COALESCE(SUM(downloads),0) FROM frames f WHERE f.job_id=j.id) AS downloads "
            "FROM jobs j WHERE j.filename LIKE ? ORDER BY created_at DESC",
            (f"%{q}%",),
        ).fetchall()
    return [job_dict(r) for r in rows]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    with db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Not found")
        frames = c.execute("SELECT * FROM frames WHERE job_id=? ORDER BY part, idx", (job_id,)).fetchall()
    return job_dict(row, frames)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise HTTPException(400, "Bad id")
    with db() as c:
        c.execute("DELETE FROM frames WHERE job_id=?", (job_id,))
        c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    shutil.rmtree(JOBS_DIR / job_id, ignore_errors=True)
    return {"ok": True}


PARTS = {"last": "frame", "first": "first"}  # part -> file prefix


def _part(part: str) -> str:
    if part not in PARTS:
        raise HTTPException(400, "part must be 'first' or 'last'")
    return part


def _frame_path(job_id: str, idx: int, thumb: bool = False, part: str = "last") -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", job_id) or not (1 <= idx <= 99):
        raise HTTPException(400, "Bad request")
    pre = PARTS[_part(part)]
    p = JOBS_DIR / job_id / (f"{pre}_{idx:02d}_thumb.jpg" if thumb else f"{pre}_{idx:02d}.png")
    if not p.exists():
        raise HTTPException(404, "Frame not found")
    return p


def _download_name(job_id: str, idx: int, part: str = "last") -> str:
    with db() as c:
        j = c.execute("SELECT filename FROM jobs WHERE id=?", (job_id,)).fetchone()
        f = c.execute("SELECT frame_number FROM frames WHERE job_id=? AND part=? AND idx=?", (job_id, part, idx)).fetchone()
        last = c.execute("SELECT MAX(idx) AS m FROM frames WHERE job_id=? AND part=?", (job_id, part)).fetchone()["m"] or idx
    stem = re.sub(r"[^\w.-]+", "_", Path(j["filename"]).stem if j else job_id)[:80]
    if f and f["frame_number"]:
        tag = f"frame{f['frame_number']}"
    else:
        tag = f"first{idx}" if part == "first" else f"last{last - idx + 1}"
    return f"{stem}_{tag}.png"


def _mark_downloaded(job_id: str, idxs: list[int], part: str = "last"):
    with db() as c:
        c.executemany(
            "UPDATE frames SET downloads=downloads+1, last_download=? WHERE job_id=? AND part=? AND idx=?",
            [(time.time(), job_id, part, i) for i in idxs],
        )


@app.get("/api/jobs/{job_id}/thumb")
def job_thumb(job_id: str):
    if not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise HTTPException(400, "Bad id")
    thumbs = sorted((JOBS_DIR / job_id).glob("frame_*_thumb.jpg"))
    if not thumbs:
        raise HTTPException(404, "No frames")
    return FileResponse(thumbs[-1], headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/jobs/{job_id}/frames/{idx}/thumb")
def frame_thumb(job_id: str, idx: int, part: str = "last"):
    return FileResponse(_frame_path(job_id, idx, thumb=True, part=part), headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/jobs/{job_id}/frames/{idx}")
def frame_full(job_id: str, idx: int, download: bool = False, part: str = "last"):
    p = _frame_path(job_id, idx, part=part)
    if download:
        _mark_downloaded(job_id, [idx], part)
        return FileResponse(p, media_type="image/png", filename=_download_name(job_id, idx, part))
    return FileResponse(p, media_type="image/png")


@app.get("/api/jobs/{job_id}/zip")
def frames_zip(job_id: str, idx: str, part: str = "last"):
    idxs = sorted({int(i) for i in idx.split(",") if i.strip().isdigit()})
    if not idxs:
        raise HTTPException(400, "No frames selected")
    paths = [(i, _frame_path(job_id, i, part=part)) for i in idxs]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:  # PNGs are already compressed
        for i, p in paths:
            z.write(p, _download_name(job_id, i, part))
    _mark_downloaded(job_id, idxs, part)
    buf.seek(0)
    name = _download_name(job_id, idxs[0], part).rsplit("_", 1)[0] + f"_{part}_frames.zip"
    return StreamingResponse(buf, media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


def _frames_shown() -> int:
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='frames_shown'").fetchone()
    try:
        v = int(row["value"]) if row else FRAMES_SHOWN_DEFAULT
    except ValueError:
        v = FRAMES_SHOWN_DEFAULT
    return min(FRAMES_SHOWN_MAX, max(FRAMES_SHOWN_MIN, v))


def _frame_part() -> str:
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='frame_part'").fetchone()
    return row["value"] if row and row["value"] in PARTS else "last"


CARD_SIZES = ("small", "medium", "large")


def _card_size() -> str:
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='card_size'").fetchone()
    return row["value"] if row and row["value"] in CARD_SIZES else "small"


def _set(key: str, value: str):
    with db() as c:
        c.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


@app.get("/api/settings")
def get_settings():
    return {"frames_shown": _frames_shown(), "frame_part": _frame_part(), "card_size": _card_size(),
            "min": FRAMES_SHOWN_MIN, "max": FRAMES_SHOWN_MAX, "default": FRAMES_SHOWN_DEFAULT}


@app.put("/api/settings")
async def put_settings(request: Request):
    body = await request.json()
    if "card_size" in body:
        if body["card_size"] not in CARD_SIZES:
            raise HTTPException(400, "card_size must be small, medium or large")
        _set("card_size", body["card_size"])
    if "frame_part" in body:
        _set("frame_part", _part(str(body["frame_part"])))
    if "frames_shown" not in body:
        return get_settings()
    raw = body.get("frames_shown")
    if raw in (None, ""):
        v = FRAMES_SHOWN_DEFAULT                      # blank = back to the default
    else:
        try:
            v = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "frames_shown must be a whole number")
        if not FRAMES_SHOWN_MIN <= v <= FRAMES_SHOWN_MAX:
            raise HTTPException(400, f"frames_shown must be {FRAMES_SHOWN_MIN}–{FRAMES_SHOWN_MAX}")
    _set("frames_shown", str(v))
    return get_settings()


@app.get("/api/version")
def version():
    return {"version": VERSION, "build": BUILD}


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/favicon.svg")
def favicon():
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
