# 90s Test Yayını — Render Paketi

Prototipteki test döngüsünün (test programı + "90s" köşe logosu + 6 sn promo,
54 sn, 854×480 HLS) Render Free üzerinde çalışan hâli. **Gerçek 90s listesi
değildir; yalnız test yayınıdır.**

## İçerik
- `Dockerfile` — python:3.12-slim + ffmpeg; uygulama `$PORT` üzerinde sunar.
- `server.py` — HTTP sunucu + ffmpeg bekçisi (ffmpeg ölürse 2 sn içinde yeniden başlatır).
  - `/` → durum sayfası
  - `/live.m3u8` → canlı HLS playlist
  - HLS çıktısı geçici dizinde tutulur; kalıcı durum yok (Render Free diski geçici, 512 MB RAM).
- `assets/channel-loop.mp4` — önceden hazırlanmış test döngüsü.
- `render.yaml` — Blueprint tanımı (web service, free plan, docker).

## Render kurulumu (elle)
1. Bu klasörü bir GitHub reposuna koy.
2. Render Dashboard → **New → Web Service** → repoyu seç.
3. Runtime: **Docker**, Plan: **Free** seç. (Ya da **New → Blueprint** ile `render.yaml` doğrudan uygulanır.)
4. Deploy bitince adres: `https://<servis-adi>.onrender.com/live.m3u8`
   Kök adres (`/`) durum sayfasını gösterir.

## Bilinen sınırlar (Render Free)
- Servis ~15 dk istek almazsa uyur; ilk istekte uyanması ~30-60 sn sürer ve
  yayın o anda baştan başlar. 7/24 kesintisiz yayın için uygun değildir; test içindir.
- Ücretsiz giden trafik kotası düşüktür (aylık ~5 GB sınıfı); uzun süreli izleme kotayı bitirir.
- Segmentler kaynak anahtar kare aralığı nedeniyle 10 sn'dir (prototipteki davranışın aynısı).

## Yerel test (Docker'sız da olur)
```bash
PORT=18090 python3 server.py
curl http://127.0.0.1:18090/live.m3u8
```
