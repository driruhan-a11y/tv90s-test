#!/usr/bin/env python3
"""90s GERCEK kanal yayini - Render Free icin tek dosyalik sunucu (v2).

Davranis (gercek canli TV modeli):
- Kanal listesi acilista npoint kutusundan cekilir: once "program"
  alani, yoksa "m3u" alani okunur (LIST_URL ile degistirilebilir).
  Liste cekilemezse tanitim dongusune
  (assets/channel-loop.mp4) dusulur.
- Dongu = listedeki sira; her icerik ogesinin ardindan 6 sn kanal promosu
  (assets/promo.mp4) girer. Oge sureleri tahminidir:
  Film 105 dk, Dizi 45 dk, Tarih 50 dk, Cizgi Film 22 dk, Muzik 30 dk.
- Konum = (simdi - 2026-12-29 00:00 UTC) mod dongu. Giriste o anki oge,
  icindeki konumdan baslar (uzak dosyada girdi-seek; m3u8/canli ogelerde
  seek yok, canli kenar). Baslayan oge dogal sonuna kadar oynar; saat
  yalniz giriste ve dogal sonlarda yeniden hesaplanir.
- Her oge ffmpeg ile cekilir, 854x480'e olceklenir, kose logosu
  (assets/logo.png, seffaf PNG) bindirilir, HLS'e yazilir.
- Program aralari (break): once assets/ads/ klasorunden siradaki reklam
  (donusumlu; klasor bossa yok), sonra assets/segments/ icindeki hava
  durumu parcasi (segment-hava.mp4; varsa), en son 6 sn kanal promosu.
  Klasorler bossa akis yalniz promo ile surer.
- KULLANICI KARARI (2026-12-29): yapay parcalardan akisa yalniz hava
  durumu + reklamlar girer. Yarisma ve haber parcalari akisa GIRMEZ;
  segments klasorunde baska dosya olsa bile sunucu onlari yok sayar
  (yalnız adinda "hava" gecen dosyalar kullanilir).
- Oge acilmazsa / ffmpeg erken olurse o oge bu donguluk atlanir,
  sonrakine gecilir. Ust uste hatalarda tanitim dongusune DUSULMEZ;
  listeden devam edilir.
- ffmpeg bekcisi: surec segment uretmeden takilirsa veya beklenenden
  cok uzun surerse oldurulur; HLS segment numaralari surecler arasinda
  devam eder (append_list + start_number).

Ortam degiskenleri (test/esneklik):
  PORT, HLS_DIR, LIST_URL, EPOCH_UNIX,
  DUR_FILM, DUR_DIZI, DUR_TARIH, DUR_CIZGI, DUR_MUZIK, DUR_PROMO (sn)

- HTTP: / durum sayfasi (calan ogenin adi dahil), /live.m3u8, /seg_*.ts
- HLS ciktisi gecici dizinde; kalici durum yok. Tek ffmpeg sureci.
"""
import cihaz
import datetime
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
LOOP = os.path.join(BASE, "assets", "channel-loop.mp4")
LOGO = os.path.join(BASE, "assets", "logo.png")
PROMO = os.path.join(BASE, "assets", "promo.mp4")
ADS_DIR = os.path.join(BASE, "assets", "ads")
SEGMENTS_DIR = os.path.join(BASE, "assets", "segments")
MEDIA_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts")
PORT = int(os.environ.get("PORT", "10000"))
HLS_DIR = os.environ.get("HLS_DIR", os.path.join(tempfile.gettempdir(), "hls"))
LIST_URL = os.environ.get(
    "LIST_URL", "https://api.npoint.io/97c68ee1b9f1ed11ada3")
EPOCH = int(os.environ.get(
    "EPOCH_UNIX",
    str(int(datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc)
            .timestamp()))))


def _dur_env(name, minutes):
    v = os.environ.get(name)
    return int(v) if v else minutes * 60


DUR = {
    "film": _dur_env("DUR_FILM", 105),
    "dizi": _dur_env("DUR_DIZI", 45),
    "tarih": _dur_env("DUR_TARIH", 50),
    "cizgi": _dur_env("DUR_CIZGI", 22),
    "muzik": _dur_env("DUR_MUZIK", 30),
}
PROMO_DUR = int(os.environ.get("DUR_PROMO", "6"))

STALL_LIMIT = 45          # sn: bu kadar sure yeni segment yoksa surec takili say
OVERRUN_SLACK = 120       # sn: beklenen surenin ustune tolerans
MIN_OK = 8                # sn: bundan kisa calan surec "erken oldu" sayilir

stop = False
child = None
httpd = None
started_at = time.time()
ffmpeg_restarts = 0

state = {
    "mode": "basliyor",        # basliyor | liste | dongu (tanitim)
    "current": "-",            # calan ogenin adi
    "current_kind": "-",       # oge turu / promo / tanitim
    "items": 0,
    "cycle_len": 0,
    "skipped": 0,              # bu calismada atlanan oge sayisi
    "last_error": "-",
    "ads": 0,                  # assets/ads icindeki dosya sayisi
    "hava": 0,                 # segments icindeki hava durumu dosyasi sayisi
}
state_lock = threading.Lock()

# break rotasyonu (yalniz playout thread'i kullanir)
break_state = {"ad": 0, "hava": 0}


def set_state(**kw):
    with state_lock:
        state.update(kw)


def handle_signal(signum, frame):
    global stop
    stop = True
    if child and child.poll() is None:
        child.terminate()
    if httpd is not None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()


# ---------------------------------------------------------------- liste ---

_TR = str.maketrans({
    "ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c",
    "İ": "i", "Ş": "s", "Ğ": "g", "Ü": "u", "Ö": "o", "Ç": "c",
})


def _fold(s):
    """Turkce karakterleri ascii'ye katla (kategori eslemesi icin).
    Not: 'i' (noktasiz) NFKD ile ayrismaz; once elle ceviri sart."""
    s = (s or "").translate(_TR)
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def categorize(group):
    g = _fold(group)
    if "cizgi" in g:
        return "cizgi"
    if "dizi" in g:
        return "dizi"
    if "tarih" in g:
        return "tarih"
    if "muzik" in g:
        return "muzik"
    return "film"


def parse_m3u(text):
    items = []
    pending = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF"):
            m = re.search(r'group-title="([^"]*)"', line)
            group = m.group(1) if m else ""
            name = line.rsplit(",", 1)[-1].strip()
            pending = (name, group)
        elif line and not line.startswith("#") and pending:
            items.append({
                "name": pending[0],
                "group": pending[1],
                "url": line,
                "cat": categorize(pending[1]),
                "live": ".m3u8" in line.lower(),
            })
            pending = None
    return items


def fetch_items():
    req = urllib.request.Request(
        LIST_URL, headers={"User-Agent": "Mozilla/5.0 (90s-channel)"})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8"))
    # Kutuda "program" alani varsa program listesi odur; yoksa eski
    # duzendeki "m3u" alanina dusulur. ("m3u" alani artik uygulamanin
    # 90s satirina yalniz canli yayin adresini verir.)
    text = data.get("program") or data.get("m3u")
    items = parse_m3u(text)
    if not items:
        raise ValueError("liste bos")
    return items


# ------------------------------------------------------- yerel parcalar ---

def list_media_files(d):
    """Klasordeki video dosyalarini ada gore sirali dondur (yoksa bos)."""
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    return [os.path.join(d, n) for n in names
            if n.lower().endswith(MEDIA_EXTS)]


def probe_duration(path):
    """ffprobe ile sure (sn, int); olculemezse None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=15)
        return max(1, int(float(out.stdout.strip())))
    except Exception:  # noqa: BLE001
        return None


def scan_weather():
    """segments klasorundeki hava durumu dosyalari (kullanici karari:
    akisa giren tek yapay parca budur). Adinda 'hava' gecen dosyalar
    sayilir; baska her dosya yok sayilir."""
    hava = [p for p in list_media_files(SEGMENTS_DIR)
            if "hava" in _fold(os.path.basename(p))]
    set_state(ads=len(list_media_files(ADS_DIR)), hava=len(hava))
    return hava


# ------------------------------------------------------------- zamanlama ---

def build_timeline(items):
    """[(kind, idx, start, dur)] — her ogenin ardindan promo dilimi."""
    tl = []
    t = 0
    for i, it in enumerate(items):
        d = DUR[it["cat"]]
        tl.append(("item", i, t, d))
        t += d
        tl.append(("promo", None, t, PROMO_DUR))
        t += PROMO_DUR
    return tl, t


def locate(tl, cycle, now):
    """Saate gore dilim: (kind, idx, offset, remaining)."""
    pos = (now - EPOCH) % cycle
    for kind, idx, start, d in tl:
        if start <= pos < start + d:
            return kind, idx, pos - start, d - (pos - start)
    kind, idx, start, d = tl[-1]
    return kind, idx, 0, d


def resolve(tl, cycle, now, skipped, last_played):
    """Calinacak dilimi bul: saatteki dilim atlanmissa veya az once calinan
    ogenin ta kendisiyse timeline'da ileriye, ilk uygun ogeye kay."""
    kind, idx, off, rem = locate(tl, cycle, now)
    if kind == "promo":
        return kind, idx, off, rem
    cyc = int((now - EPOCH) // cycle)
    skip = skipped.get(cyc, set())
    if idx not in skip and idx != last_played:
        return kind, idx, off, rem
    # ileri tara: bu ogenin diliminden sonraki ilk uygun oge (offset 0)
    order = [e for e in tl if e[0] == "item"]
    pos_in_order = [e[1] for e in order].index(idx)
    for step in range(1, len(order) + 1):
        cand = order[(pos_in_order + step) % len(order)]
        if cand[1] not in skip and cand[1] != last_played:
            return "item", cand[1], 0, cand[3]
    return kind, idx, off, rem


# ---------------------------------------------------------------- ffmpeg ---

def newest_seg():
    """(max_no, en yeni mtime) — segment ilerlemesini izlemek icin."""
    mx, mt = -1, 0.0
    try:
        for f in os.listdir(HLS_DIR):
            m = re.match(r"seg_(\d+)\.ts$", f)
            if m:
                mx = max(mx, int(m.group(1)))
                mt = max(mt, os.path.getmtime(os.path.join(HLS_DIR, f)))
    except OSError:
        pass
    return mx, mt


def hls_args():
    return [
        "-f", "hls",
        "-hls_time", "4",
        "-hls_list_size", "6",
        "-hls_flags", "delete_segments+append_list+omit_endlist",
        "-start_number", str(newest_seg()[0] + 1),
        "-hls_segment_filename", os.path.join(HLS_DIR, "seg_%06d.ts"),
        os.path.join(HLS_DIR, "live.m3u8"),
    ]


def enc_args(with_logo):
    scale = ("[0:v]scale=854:480:force_original_aspect_ratio=decrease,"
             "pad=854:480:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25")
    if with_logo:
        fc = scale + "[bg];[bg][1:v]overlay=W-w-12:12[v]"
    else:
        fc = scale + "[v]"
    return [
        "-filter_complex", fc,
        "-map", "[v]", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
        "-maxrate", "1400k", "-bufsize", "2800k",
        "-force_key_frames", "expr:gte(t,n_forced*4)",
        "-c:a", "aac", "-b:a", "96k", "-ar", "44100",
    ]


def net_args(url):
    if url.startswith(("http://", "https://")):
        return ["-rw_timeout", "20000000",
                "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
                "-user_agent", "Mozilla/5.0 (90s-channel)"]
    return []


def run_ffmpeg(args, expected, label, min_ok=MIN_OK):
    """ffmpeg calistir ve bekcilik et.

    Donus: 'ok' (dogal son / yeterli caldi), 'fail' (erken oldu/takildi),
    'stop' (kapanis). min_ok: dogal bitis sayilmak icin gereken en kisa
    calisma (kisa dosyalar icin cagiran dusurur).
    """
    global child, ffmpeg_restarts
    logf = open(os.path.join(tempfile.gettempdir(), "ffmpeg-last.log"), "ab")
    child = subprocess.Popen(args, stdout=logf, stderr=logf)
    set_state(current=label)
    print(f"[90s] ffmpeg started pid={child.pid}: {label}", flush=True)
    start = time.time()
    _, last_mtime = newest_seg()
    last_progress = start
    result = "ok"
    while not stop:
        rc = child.poll()
        now = time.time()
        _, mt = newest_seg()
        if mt > last_mtime:
            last_mtime = mt
            last_progress = now
        if rc is not None:
            ran = now - start
            if rc != 0 or ran < min_ok:
                result = "fail"
                set_state(last_error=f"{label}: rc={rc}, {ran:.0f} sn")
            break
        if now - start > expected + OVERRUN_SLACK:
            result = "fail"
            set_state(last_error=f"{label}: sure asimi")
            child.kill()
            break
        if now - last_progress > STALL_LIMIT:
            result = "fail"
            set_state(last_error=f"{label}: segment takildi")
            child.kill()
            break
        time.sleep(1)
    if stop:
        if child and child.poll() is None:
            child.terminate()
        return "stop"
    ffmpeg_restarts += 1
    return result


def play_item(item, offset, remaining):
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning"]
    args += net_args(item["url"])
    if item["live"]:
        # canli kenar: seek yok, -re yok; tahmini sure kadar cal
        args += ["-i", item["url"], "-i", LOGO]
        dur = remaining
    else:
        if offset > 5:
            args += ["-ss", str(int(offset))]
        args += ["-re", "-i", item["url"], "-i", LOGO]
        dur = remaining
    args += enc_args(with_logo=True)
    args += ["-t", str(int(max(dur, 1)))]
    args += hls_args()
    label = item["name"]
    set_state(current=label, current_kind=item["cat"])
    # kalan sure kisa ise dogal-bitis esigini orantila (yanlis atlama olmasin)
    return run_ffmpeg(args, dur, label,
                      min_ok=min(MIN_OK, max(2, int(dur * 0.25))))


def play_promo(remaining):
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-re", "-i", PROMO]
    args += enc_args(with_logo=False)
    args += ["-t", str(int(max(remaining, 1)))]
    args += hls_args()
    set_state(current="Kanal promosu", current_kind="promo")
    return run_ffmpeg(args, remaining, "promo", min_ok=2)


def play_local_file(path, label, kind):
    """Yerel video dosyasini (reklam / hava durumu) tam boyu cal.
    Logo bindirilmez; olcek/pad zinciri ogelerle ayni."""
    dur = probe_duration(path) or 120
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-re", "-i", path]
    args += enc_args(with_logo=False)
    args += hls_args()
    set_state(current=label, current_kind=kind)
    return run_ffmpeg(args, dur, label, min_ok=2)


def _next_rotated(files, key):
    if not files:
        return None
    i = break_state[key] % len(files)
    break_state[key] += 1
    return files[i]


def play_break():
    """Program arasi: siradaki reklam (varsa) -> hava durumu parcasi
    (varsa) -> kanal promosu. Klasorler her aralikta yeniden taranir;
    sonradan eklenen dosyalar yeniden baslatmadan girer."""
    ad = _next_rotated(list_media_files(ADS_DIR), "ad")
    if ad:
        play_local_file(ad, f"Reklam: {os.path.basename(ad)}", "reklam")
        if stop:
            return
    seg = _next_rotated(scan_weather(), "hava")
    if seg:
        play_local_file(seg, f"Hava durumu: {os.path.basename(seg)}",
                        "hava durumu")
        if stop:
            return
    play_promo(PROMO_DUR)


def play_fallback_loop():
    """Tanitim dongusu (liste yokken): v1 davranisi, -c copy sonsuz dongu."""
    args = ["ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-re", "-stream_loop", "-1", "-i", LOOP, "-c", "copy"]
    args += hls_args()
    set_state(current="Tanitim dongusu", current_kind="tanitim")
    return run_ffmpeg(args, 10 ** 9, "tanitim dongusu")


# --------------------------------------------------------------- playout ---

def playout():
    global child
    items = []
    tl, cycle = [], 0
    skipped = {}          # cycle_no -> set(idx)
    last_played = None
    last_ok_item = False  # onceki calinan sey basarili bir oge miydi
    consec_fail = 0
    last_list_try = 0.0

    while not stop:
        now = time.time()
        if not items:
            # listeyi (yeniden) dene; olmazsa tanitim dongusu
            if now - last_list_try > 60:
                last_list_try = now
                try:
                    items = fetch_items()
                    tl, cycle = build_timeline(items)
                    set_state(mode="liste", items=len(items), cycle_len=cycle)
                    print(f"[90s] liste alindi: {len(items)} oge, "
                          f"dongu {cycle} sn", flush=True)
                    continue
                except Exception as e:  # noqa: BLE001
                    set_state(mode="dongu", last_error=f"liste: {e}")
                    print(f"[90s] liste alinamadi: {e}", flush=True)
            if play_fallback_loop() == "stop":
                break
            continue

        # dongu turu degisti: eski atlama kayitlarini birak, listeyi tazele
        cyc = int((now - EPOCH) // cycle)
        if cyc != getattr(playout, "_cyc", None):
            playout._cyc = cyc
            skipped = {cyc: skipped.get(cyc, set())}
            try:
                fresh = fetch_items()
                tl2, cycle2 = build_timeline(fresh)
                items, tl, cycle = fresh, tl2, cycle2
                set_state(items=len(items), cycle_len=cycle)
                print(f"[90s] liste tazelendi: {len(items)} oge", flush=True)
            except Exception as e:  # noqa: BLE001
                print(f"[90s] liste tazelenemedi, eskiyle devam: {e}",
                      flush=True)

        kind, idx, off, rem = resolve(tl, cycle, now, skipped, last_played)
        if kind == "promo":
            play_break()
            last_ok_item = False
            continue
        if last_ok_item:
            # ogeden ogeye dogrudan gecis: araya reklam/hava durumu/promo gir
            play_break()
            if stop:
                break
        item = items[idx]
        res = play_item(item, off, rem)
        if res == "stop":
            break
        if res == "ok":
            consec_fail = 0
            last_played = idx
            last_ok_item = True
        else:
            last_ok_item = False
            skipped.setdefault(cyc, set()).add(idx)
            consec_fail += 1
            with state_lock:
                state["skipped"] += 1
            print(f"[90s] oge atlandi: {item['name']}", flush=True)
            if consec_fail >= max(len(items), 1):
                # tam tur basarisiz: biraz bekle, atlamalari sifirla, devam
                print("[90s] tam tur basarisiz; 60 sn bekleyip devam",
                      flush=True)
                skipped = {}
                consec_fail = 0
                for _ in range(60):
                    if stop:
                        break
                    time.sleep(1)


# ----------------------------------------------------------------- http ---

def fmt_dur(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def status_page():
    now = time.time()
    playlist = os.path.join(HLS_DIR, "live.m3u8")
    live = os.path.exists(playlist)
    seg_count, last_seg_age = 0, "-"
    if os.path.isdir(HLS_DIR):
        segs = [f for f in os.listdir(HLS_DIR) if f.endswith(".ts")]
        seg_count = len(segs)
        if segs:
            newest = max(os.path.getmtime(os.path.join(HLS_DIR, f))
                         for f in segs)
            last_seg_age = f"{now - newest:.0f} sn once"
    ff = "calisiyor" if (child and child.poll() is None) else "KAPALI"
    with state_lock:
        st = dict(state)
    mode = {"liste": "GERCEK LISTE", "dongu": "TANITIM DONGUSU (liste yok)",
            "basliyor": "BASLIYOR"}.get(st["mode"], st["mode"])
    body = f"""<!DOCTYPE html>
<html lang="tr"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="10">
<title>90s Kanal</title></head>
<body style="font-family:sans-serif;background:#111;color:#eee;padding:2em">
<h1>90s Kanal</h1>
<p>Durum: <b>{'CANLI' if live else 'BASLIYOR'}</b> — {mode}</p>
<p>Su an calan: <b>{st['current']}</b> ({st['current_kind']})</p>
<ul>
<li>Calisma suresi: {fmt_dur(now - started_at)}</li>
<li>ffmpeg: {ff} (yeniden baslatma: {ffmpeg_restarts})</li>
<li>Segment sayisi: {seg_count} (son segment: {last_seg_age})</li>
<li>Liste: {st['items']} oge, dongu {fmt_dur(st['cycle_len'])}</li>
<li>Reklam: {st['ads']} dosya — hava durumu parcasi: {st['hava']}</li>
<li>Atlanan oge: {st['skipped']} — son hata: {st['last_error']}</li>
</ul>
<p>Yayin adresi: <a style="color:#6cf" href="/live.m3u8">/live.m3u8</a></p>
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

    def do_POST(self):
        if cihaz.istek_isle(self):
            return
        self._send(404, "text/plain", b"yok\n")
  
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
                    self._send(200, "video/mp2t", fh.read(),
                               cache="public, max-age=60")
                return
        self._send(404, "text/plain", b"yok\n")


def main():
    global httpd
    os.makedirs(HLS_DIR, exist_ok=True)
    for f in os.listdir(HLS_DIR):
        try:
            os.remove(os.path.join(HLS_DIR, f))
        except OSError:
            pass
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    scan_weather()  # durum sayfasi sayaclari en bastan dogru olsun
    t = threading.Thread(target=playout, daemon=True)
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
