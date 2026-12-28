import io
import os
import re
import shutil
import tempfile

import yt_dlp
from flask import Flask, jsonify, render_template, request, send_file

app = Flask(__name__)
YOUTUBE_URL = re.compile(r"^https?://(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/.+", re.I)
BASE_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True}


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
    opts = {**BASE_OPTS, "extract_flat": "in_playlist"}
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(query if is_url else f"ytsearch10:{query}", download=False)
        entries = info.get("entries", [info]) if info else []
        return jsonify({"results": [normalize(e) for e in entries if e]})
    except Exception as exc:
        return error(f"Gagal mencari: {exc}", 500)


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
        opts = {**BASE_OPTS, "outtmpl": os.path.join(tmp, "%(title).120s.%(ext)s")}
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
    app.run(host="0.0.0.0", port=port)
