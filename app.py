import base64
import io
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request

import yt_dlp
from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context

app = Flask(__name__)
YOUTUBE_URL = re.compile(r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+", re.I)
BASE_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True}

# Cache URL stream audio selama 30 menit agar geser detik (Range request) instan
STREAM_CACHE = {}
STREAM_CACHE_LOCK = threading.Lock()
STREAM_CACHE_TTL = 1800
COOKIE_FILE_PATH = None


def _get_cookie_file():
    """Muat cookies YouTube dari env var YT_COOKIES_B64 jika tersedia (opsional)."""
    global COOKIE_FILE_PATH
    if COOKIE_FILE_PATH and os.path.exists(COOKIE_FILE_PATH):
        return COOKIE_FILE_PATH
    b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if not b64:
        return None
    try:
        raw = base64.b64decode(b64)
        fd, path = tempfile.mkstemp(prefix="yt_cookies_", suffix=".txt")
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        COOKIE_FILE_PATH = path
        return path
    except Exception:
        return None


def get_ytdl_opts(**extra):
    opts = {**BASE_OPTS, **extra}
    cookie_file = _get_cookie_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    return opts


def error(message, code):
    return jsonify({"error": message}), code


def format_duration(seconds):
    if not seconds:
        return "Durasi tidak diketahui"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def normalize(entry):
    video_id = entry.get("id", "")
    url = entry.get("webpage_url") or entry.get("url") or ""
    if not url.startswith("http"):
        url = f"https://www.youtube.com/watch?v={video_id}"
    return {
        "title": entry.get("title") or "Tanpa judul",
        "uploader": entry.get("uploader") or entry.get("channel") or "YouTube",
        "duration": format_duration(entry.get("duration")),
        "thumbnail": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        "url": url,
    }


def _extract_audio_stream(url, force_refresh=False):
    now = time.time()
    with STREAM_CACHE_LOCK:
        cached = STREAM_CACHE.get(url)
        if not force_refresh and cached and cached["expires_at"] > now:
            return cached

    opts = get_ytdl_opts(format="bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best")
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    stream_url = info.get("url")
    if not stream_url:
        raise RuntimeError("URL stream audio tidak ditemukan.")

    ext = (info.get("ext") or "").lower()
    mime_map = {
        "m4a": "audio/mp4",
        "mp4": "audio/mp4",
        "webm": "audio/webm",
        "opus": "audio/ogg",
        "ogg": "audio/ogg",
        "mp3": "audio/mpeg",
    }
    entry = {
        "url": stream_url,
        "headers": info.get("http_headers") or {},
        "content_type": mime_map.get(ext, "audio/mp4"),
        "expires_at": now + STREAM_CACHE_TTL,
    }
    # Batasi ukuran cache agar memori tetap ringan
    with STREAM_CACHE_LOCK:
        if len(STREAM_CACHE) > 40:
            oldest_key = min(STREAM_CACHE, key=lambda k: STREAM_CACHE[k]["expires_at"])
            STREAM_CACHE.pop(oldest_key, None)
        STREAM_CACHE[url] = entry
    return entry


@app.route("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/api/search")
def search():
    query = ((request.get_json(silent=True) or {}).get("query") or "").strip()
    if not query:
        return error("Masukkan kata kunci atau link YouTube.", 400)
    is_url = bool(YOUTUBE_URL.match(query))
    opts = get_ytdl_opts(extract_flat="in_playlist")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query if is_url else f"ytsearch10:{query}", download=False)
        entries = info.get("entries", [info]) if info else []
        return jsonify({"results": [normalize(e) for e in entries if e]})
    except Exception as exc:
        return error(f"Gagal mencari: {exc}", 500)


@app.get("/api/stream")
def stream_audio():
    """Proxy stream audio langsung dengan dukungan Range request untuk pemutaran latar belakang."""
    url = request.args.get("url", "").strip()
    if not YOUTUBE_URL.match(url):
        return error("Link YouTube tidak valid.", 400)

    range_header = request.headers.get("Range")
    upstream = None
    content_type = "audio/mp4"

    for attempt in range(2):
        try:
            entry = _extract_audio_stream(url, force_refresh=(attempt == 1))
            req_headers = {
                "User-Agent": entry["headers"].get(
                    "User-Agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                )
            }
            if range_header:
                req_headers["Range"] = range_header
            req = urllib.request.Request(entry["url"], headers=req_headers)
            upstream = urllib.request.urlopen(req, timeout=20)
            content_type = upstream.headers.get("Content-Type") or entry["content_type"]
            break
        except urllib.error.HTTPError as exc:
            with STREAM_CACHE_LOCK:
                STREAM_CACHE.pop(url, None)
            if attempt == 0 and exc.code in (403, 410):
                continue
            return error(f"Gagal memuat stream audio ({exc.code}).", 502)
        except Exception as exc:
            with STREAM_CACHE_LOCK:
                STREAM_CACHE.pop(url, None)
            if attempt == 1:
                return error(f"Gagal memutar stream: {exc}", 500)

    if upstream is None:
        return error("Stream audio tidak tersedia.", 502)

    status_code = getattr(upstream, "status", 200)
    resp_headers = {
        "Content-Type": content_type,
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    for hdr in ("Content-Length", "Content-Range"):
        val = upstream.headers.get(hdr)
        if val:
            resp_headers[hdr] = val

    def generate():
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                yield chunk
        except (GeneratorExit, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    return Response(stream_with_context(generate()), status=status_code, headers=resp_headers)


@app.get("/api/download")
def download():
    url = request.args.get("url", "").strip()
    fmt = request.args.get("format", "mp3").lower()
    quality = request.args.get("quality", "high").lower()
    if not YOUTUBE_URL.match(url):
        return error("Link YouTube tidak valid.", 400)
    if fmt not in ("mp3", "mp4") or quality not in ("low", "high"):
        return error("Format atau kualitas tidak valid.", 400)
    if not shutil.which("ffmpeg"):
        return error("FFmpeg belum terpasang. Pasang FFmpeg lalu jalankan ulang server.", 500)

    with tempfile.TemporaryDirectory(prefix="ytdl_", ignore_cleanup_errors=True) as tmp:
        opts = get_ytdl_opts(outtmpl=os.path.join(tmp, "%(title).120s.%(ext)s"))
        if fmt == "mp3":
            opts["format"] = "bestaudio/best"
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128" if quality == "low" else "320",
            }]
        else:
            height = 480 if quality == "low" else 1080
            opts["format"] = (
                f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/"
                f"best[height<={height}]/bestvideo[height<={height}]+bestaudio"
            )
            opts["merge_output_format"] = "mp4"

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            name = next((f for f in os.listdir(tmp) if f.endswith(f".{fmt}")), None)
            if not name:
                return error("File hasil unduhan tidak ditemukan.", 500)
            with open(os.path.join(tmp, name), "rb") as f:
                data = io.BytesIO(f.read())
        except Exception as exc:
            return error(f"Gagal mengunduh: {exc}", 500)

    return send_file(
        data,
        as_attachment=True,
        download_name=name,
        mimetype="audio/mpeg" if fmt == "mp3" else "video/mp4",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)