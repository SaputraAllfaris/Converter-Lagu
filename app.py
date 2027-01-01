import base64
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import yt_dlp
from flask import Flask, Response, jsonify, render_template, request, send_file, send_from_directory, stream_with_context

app = Flask(__name__)
YOUTUBE_URL = re.compile(r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+", re.I)
BASE_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True}

# Cache URL stream audio selama 30 menit agar geser detik (Range request) instan
STREAM_CACHE = {}
STREAM_CACHE_LOCK = threading.Lock()
STREAM_CACHE_TTL = 1800
LYRICS_CACHE = {}
LYRICS_CACHE_LOCK = threading.Lock()
LYRICS_CACHE_TTL = 86400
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




@app.get("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


@app.get("/sw.js")
def service_worker():
    resp = send_from_directory("static", "sw.js", mimetype="application/javascript")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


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




def _clean_lyrics_query(title, artist):
    t = (title or "").strip()
    t = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", t)
    t = t.split("|")[0]
    t = re.sub(
        r"\b(official|music|video|lyric|lyrics|lirik|audio|visualizer|mv|hd|4k|"
        r"full\s*album|remix|breakbeat|slow|reverb|bass|jedag\s*jedug|viral|tiktok|"
        r"terbaru|feat\.?|ft\.?|x)\b",
        " ",
        t,
        flags=re.I,
    )
    t = re.sub(r"\s{2,}", " ", t).strip(" -–—")
    a = re.sub(r"\b(official|music|channel|vevo|records|topic)\b", "", artist or "", flags=re.I).strip()
    song = t
    for sep in (" - ", " – ", " — "):
        if sep in t:
            left, right = t.split(sep, 1)
            a, song = left.strip(), right.strip()
            break
    return a, song, t


def _score_lyric_candidate(item, artist, song, target_dur):
    score = 0.0
    if item.get("syncedLyrics"):
        score += 35.0
    elif item.get("plainLyrics"):
        score += 10.0
    else:
        return -1.0

    t_low = (item.get("trackName") or "").lower()
    a_low = (item.get("artistName") or "").lower()
    s_low = (song or "").lower()
    ar_low = (artist or "").lower()

    if s_low:
        if t_low == s_low:
            score += 45.0
        elif s_low in t_low or t_low in s_low:
            score += 25.0
        else:
            s_words = set(re.findall(r"\w+", s_low))
            t_words = set(re.findall(r"\w+", t_low))
            if s_words and t_words:
                score += 20.0 * (len(s_words & t_words) / len(s_words))

    if ar_low:
        if ar_low in a_low or a_low in ar_low:
            score += 25.0
        else:
            ar_words = set(re.findall(r"\w+", ar_low))
            a_words = set(re.findall(r"\w+", a_low))
            if ar_words and a_words:
                score += 15.0 * (len(ar_words & a_words) / len(ar_words))

    cand_dur = item.get("duration") or 0
    if target_dur > 0 and cand_dur > 0:
        diff = abs(float(cand_dur) - float(target_dur))
        if diff <= 3:
            score += 25.0
        elif diff <= 8:
            score += 15.0
        elif diff <= 20:
            score += 5.0
        else:
            score -= min(25.0, diff * 0.4)
    return score


def _fetch_lrclib_json(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ConverterLagu/1.0 (+https://github.com/SaputraAllfaris/Converter-Lagu)"},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


@app.get("/api/lyrics")
def get_lyrics():
    title = request.args.get("title", "").strip()
    artist = request.args.get("artist", "").strip()
    try:
        dur = float(request.args.get("duration", 0) or 0)
    except ValueError:
        dur = 0.0

    if not title:
        return error("Judul lagu diperlukan.", 400)

    cache_key = f"{artist.lower()}|{title.lower()}|{int(round(dur))}"
    now = time.time()
    with LYRICS_CACHE_LOCK:
        cached = LYRICS_CACHE.get(cache_key)
        if cached and cached["expires_at"] > now:
            return jsonify(cached["payload"])

    clean_artist, clean_song, clean_raw = _clean_lyrics_query(title, artist)
    candidates = []

    try:
        if clean_artist and clean_song:
            q_get = urllib.parse.urlencode({"artist_name": clean_artist, "track_name": clean_song})
            try:
                exact = _fetch_lrclib_json(f"https://lrclib.net/api/get?{q_get}")
                if isinstance(exact, dict) and (exact.get("syncedLyrics") or exact.get("plainLyrics")):
                    candidates.append(exact)
            except Exception:
                pass

        for q_text in (f"{clean_artist} {clean_song}".strip(), clean_song, clean_raw):
            if not q_text:
                continue
            q_srch = urllib.parse.urlencode({"q": q_text})
            try:
                res = _fetch_lrclib_json(f"https://lrclib.net/api/search?{q_srch}")
                if isinstance(res, list):
                    candidates.extend(res)
                if len(candidates) >= 6:
                    break
            except Exception:
                pass
    except Exception:
        pass

    best = None
    best_score = 18.0  # ambang batas minimal agar tidak menampilkan lirik salah lagu
    seen_ids = set()
    for c in candidates:
        cid = c.get("id")
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        sc = _score_lyric_candidate(c, clean_artist, clean_song, dur)
        if sc > best_score:
            best_score = sc
            best = c

    payload = {
        "found": bool(best),
        "syncedLyrics": best.get("syncedLyrics") if best else None,
        "plainLyrics": best.get("plainLyrics") if best else None,
        "trackName": best.get("trackName") if best else None,
        "artistName": best.get("artistName") if best else None,
        "score": round(best_score, 1) if best else 0,
    }

    with LYRICS_CACHE_LOCK:
        if len(LYRICS_CACHE) > 120:
            oldest = min(LYRICS_CACHE, key=lambda k: LYRICS_CACHE[k]["expires_at"])
            LYRICS_CACHE.pop(oldest, None)
        LYRICS_CACHE[cache_key] = {"payload": payload, "expires_at": now + LYRICS_CACHE_TTL}

    return jsonify(payload)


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