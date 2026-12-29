#!/usr/bin/env python3
"""90s TEST yayini - Render Free icin tek dosyalik sunucu.

Icerik: prototipteki test dongusu (test programi + kose logosu + 6 sn promo,
54 sn, 854x480). Gercek 90s listesi DEGIL; yalniz test yayini.

- HTTP sunucu $PORT uzerinde calisir (Render PORT verir; yoksa 10000).
- /           -> basit durum sayfasi
- /live.m3u8  -> canli HLS playlist
- /seg_*.ts   -> HLS segmentleri
- ffmpeg cocugu olurse bekci (watchdog) 2 sn icinde yeniden baslatir.
- HLS cikisi gecici dizinde tutulur; diskte kalici durum YOK.
"""
import http.server
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
LOOP = os.path.join(BASE, "assets", "channel-loop.mp4")
PORT = int(os.environ.get("PORT", "10000"))
HLS_DIR = os.environ.get("HLS_DIR", os.path.join(tempfile.gettempdir(), "hls"))

stop = False
child = None
httpd = None
started_at = time.time()
ffmpeg_restarts = 0
ffmpeg_started_at = None


def handle_signal(signum, frame):
    global stop
    stop = True
    if child and child.poll() is None:
        child.terminate()
    if httpd is not None:
        # serve_forever'i ayri thread'de durdur (sinyal isleyiciden dogrudan
        # shutdown() cagirmak kilitlenmeye yol acabilir).
        threading.Thread(target=httpd.shutdown, daemon=True).start()


def ffmpeg_cmd():
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-re", "-stream_loop", "-1", "-i", LOOP,
        "-c", "copy",
        "-f", "hls",
        "-hls_time", "4",
        "-hls_list_size", "6",
        "-hls_flags", "delete_segments+append_list+omit_endlist",
        "-hls_segment_filename", os.path.join(HLS_DIR, "seg_%06d.ts"),
        os.path.join(HLS_DIR, "live.m3u8"),
    ]


def supervise():
    """Watchdog: ffmpeg olurse 2 sn bekleyip yeniden baslatir."""
    global child, ffmpeg_restarts, ffmpeg_started_at
    while not stop:
        child = subprocess.Popen(ffmpeg_cmd())
        ffmpeg_started_at = time.time()
        print(f"[90s] ffmpeg started pid={child.pid}", flush=True)
        while not stop and child.poll() is None:
            time.sleep(0.5)
        if stop:
            break
        ffmpeg_restarts += 1
        print(f"[90s] ffmpeg exited rc={child.returncode}; restarting in 2s", flush=True)
        time.sleep(2)


def fmt_dur(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def status_page():
    now = time.time()
    playlist = os.path.join(HLS_DIR, "live.m3u8")
    live = os.path.exists(playlist)
    seg_count = 0
    last_seg_age = "-"
    if os.path.isdir(HLS_DIR):
        segs = [f for f in os.listdir(HLS_DIR) if f.endswith(".ts")]
        seg_count = len(segs)
        if segs:
            newest = max(os.path.getmtime(os.path.join(HLS_DIR, f)) for f in segs)
            last_seg_age = f"{now - newest:.0f} sn once"
    ff = "calisiyor" if (child and child.poll() is None) else "KAPALI"
    body = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="10">
<title>90s Test Yayini</title></head>
<body style="font-family:sans-serif;background:#111;color:#eee;padding:2em">
<h1>90s Test Yayini</h1>
<p>Durum: <b>{'CANLI' if live else 'BASLIYOR'}</b></p>
<ul>
<li>Calisma suresi: {fmt_dur(now - started_at)}</li>
<li>ffmpeg: {ff} (yeniden baslatma: {ffmpeg_restarts})</li>
<li>Segment sayisi: {seg_count} (son segment: {last_seg_age})</li>
</ul>
<p>Yayin adresi: <a style="color:#6cf" href="/live.m3u8">/live.m3u8</a></p>
<p><small>Bu yalniz bir TEST yayinidir (test programi + logo + promo dongusu).</small></p>
</body></html>"""
    return body.encode("utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[http] %s\n" % (fmt % args))

    def _send(self, code, ctype, data, cache="no-cache"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, "text/html; charset=utf-8", status_page())
            return
        if path == "/live.m3u8":
            f = os.path.join(HLS_DIR, "live.m3u8")
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    self._send(200, "application/vnd.apple.mpegurl", fh.read())
            else:
                self._send(503, "text/plain", b"playlist hazir degil\n")
            return
        name = os.path.basename(path)
        if name.startswith("seg_") and name.endswith(".ts"):
            f = os.path.join(HLS_DIR, name)
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    self._send(200, "video/mp2t", fh.read(), cache="public, max-age=60")
                return
        self._send(404, "text/plain", b"yok\n")


def main():
    global httpd
    os.makedirs(HLS_DIR, exist_ok=True)
    for f in os.listdir(HLS_DIR):  # eski artiklari temizle
        try:
            os.remove(os.path.join(HLS_DIR, f))
        except OSError:
            pass
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    t = threading.Thread(target=supervise, daemon=True)
    t.start()
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[90s] serving on :{PORT}, HLS dir {HLS_DIR}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        handle_signal(signal.SIGTERM, None)
        httpd.server_close()


if __name__ == "__main__":
    main()
