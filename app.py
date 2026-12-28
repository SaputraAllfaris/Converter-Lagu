import io
import os
import subprocess
import tempfile

from flask import Flask, jsonify, render_template, request, send_file

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024
ALLOWED = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".3gp"}


def error(message, code):
    return jsonify({"error": message}), code


@app.errorhandler(413)
def too_large(_):
    return error("Ukuran video maksimal 100 MB.", 413)


@app.get("/")
def index():
    return render_template("index.html")


@app.post("/api/convert")
def convert():
    video = request.files.get("video")
    bitrate = request.form.get("bitrate", "192")
    if not video or not video.filename:
        return error("Pilih file video dulu.", 400)
    name, ext = os.path.splitext(os.path.basename(video.filename))
    if ext.lower() not in ALLOWED:
        return error("Format video tidak didukung.", 400)
    if bitrate not in {"128", "192", "320"}:
        return error("Kualitas tidak valid.", 400)

    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "input" + ext.lower())
        target = os.path.join(tmp, "output.mp3")
        video.save(source)
        command = ["ffmpeg", "-nostdin", "-protocol_whitelist", "file", "-i", source,
                   "-vn", "-b:a", f"{bitrate}k", target]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=240)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return error("Gagal mengonversi. Pastikan videonya punya suara dan tidak rusak.", 422)
        with open(target, "rb") as f:
            data = io.BytesIO(f.read())

    return send_file(data, mimetype="audio/mpeg", as_attachment=True,
                     download_name=f"{name}.mp3")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
