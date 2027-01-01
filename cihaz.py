#!/usr/bin/env python3
"""Cihaz anahtari sunucu modulu (Haber/SAT TV) - HAZIR, CANLIYA ALINMADI.

90s Render sunucusuna (server.py, stdlib http.server) eklemek icin:
  1. Bu dosyayi server.py yanina koy, `import cihaz` ekle.
  2. do_POST icinde:  if cihaz.istek_isle(self): return
  3. Render ortam degiskeni: CIHAZ_KAYIT_SIFRE_HASH = sha256(sifre) hex
     (sifreyi kullanici secer; hash uretimi:
      python3 -c "import hashlib;print(hashlib.sha256(b'SIFRE').hexdigest())")
  4. Kayitlar cihazlar.json dosyasinda tutulur (CIHAZ_DOSYA ile degisir).
     UYARI: Render Free disk kalici degil; deploy/yeniden baslatmada
     kayitlar silinebilir, o zaman cihaz sifreyle yeniden kayit olur.
     Kalici cozum istenirse kayitlar ayri kalici depoya tasinmali.

Uclar (iki uygulama da ayni sunucu, ayni sifre):
  Haber finalV2.64:
    POST /cihaz/kayit   {uygulama:"haber", cihazId, acikAnahtar(b64 X509 EC), sifre(duz, HTTPS)}
    POST /cihaz/dogrula {uygulama:"haber", cihazId, zaman, imza(b64 DER ECDSA)}
                        imza mesaji: "haber|cihazId|zaman"
  SAT TV 3.240 (farkli istemci bicimi, sunucu ikisini de karsilar):
    POST /cihaz/kayit   {uygulama:"sat-tv", anahtar:sha256(gizli), sifre:sha256(sifre)}
    POST /cihaz/ping    {uygulama:"sat-tv", anahtar:sha256(gizli), sifre:sha256(sifre)}
  Ortak sifre ozeti tek: Haber duz sifreyi sunucu sha256 yapar, SAT TV
  ozeti hazir gonderir; ikisi ayni _sifre_hash ile karsilastirilir.
  -> 200 tamam/tanindi / 403 sifre yanlis / 401 taninmadi / 400 bozuk
Kisisel bilgi alinmaz/saklanmaz: yalniz uygulama adi, rastgele cihaz
kimligi ve acik anahtar. Sifre saklanmaz, yalniz hash karsilastirilir.
Bagimlilik yok: P-256 ECDSA dogrulama saf Python.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time

_KILIT = threading.Lock()
_DOSYA = os.environ.get("CIHAZ_DOSYA", "cihazlar.json")

# --- P-256 sabitleri ---
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def _topla(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P == 0:
        return None
    if p1 == p2:
        egim = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        egim = (y2 - y1) * pow((x2 - x1) % _P, -1, _P) % _P
    x3 = (egim * egim - x1 - x2) % _P
    y3 = (egim * (x1 - x3) - y1) % _P
    return (x3, y3)


def _carp(k, nokta):
    sonuc = None
    while k:
        if k & 1:
            sonuc = _topla(sonuc, nokta)
        nokta = _topla(nokta, nokta)
        k >>= 1
    return sonuc


def _der_oku(veri, i):
    """DER uzunluk+deger oku; (deger_baytlari, yeni_i) dondur."""
    uzunluk = veri[i]
    i += 1
    if uzunluk & 0x80:
        n = uzunluk & 0x7F
        uzunluk = int.from_bytes(veri[i:i + n], "big")
        i += n
    return veri[i:i + uzunluk], i + uzunluk


def acik_anahtar_noktasi(x509_der):
    """X509 SubjectPublicKeyInfo (EC P-256) -> (x, y) noktasi."""
    # BIT STRING icindeki sikistirilmamis nokta: 0x04 || X(32) || Y(32)
    # X509 govdesinde son 65 bayt bu noktadir (P-256 icin sabit yapi).
    nokta = x509_der[-65:]
    if len(nokta) != 65 or nokta[0] != 0x04:
        raise ValueError("acik anahtar bicimi taninmadi")
    x = int.from_bytes(nokta[1:33], "big")
    y = int.from_bytes(nokta[33:65], "big")
    if (y * y - (x * x * x + _A * x + _B)) % _P != 0:
        raise ValueError("nokta egride degil")
    return (x, y)


def imza_dogrula(acik_x509_der, mesaj_bayt, imza_der):
    """SHA256withECDSA (DER imza) dogrula. True/False."""
    try:
        q = acik_anahtar_noktasi(acik_x509_der)
        if imza_der[0] != 0x30:
            return False
        govde, _ = _der_oku(imza_der, 1)
        if govde[0] != 0x02:
            return False
        r_b, i = _der_oku(govde, 1)
        if govde[i] != 0x02:
            return False
        s_b, _ = _der_oku(govde, i + 1)
        r = int.from_bytes(r_b, "big")
        s = int.from_bytes(s_b, "big")
        if not (1 <= r < _N and 1 <= s < _N):
            return False
        e = int.from_bytes(hashlib.sha256(mesaj_bayt).digest(), "big")
        w = pow(s, -1, _N)
        u1 = (e * w) % _N
        u2 = (r * w) % _N
        nokta = _topla(_carp(u1, (_GX, _GY)), _carp(u2, q))
        return nokta is not None and nokta[0] % _N == r
    except Exception:
        return False


def _kayitlar_oku():
    try:
        with open(_DOSYA, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _kayitlar_yaz(kayitlar):
    gecici = _DOSYA + ".tmp"
    with open(gecici, "w", encoding="utf-8") as f:
        json.dump(kayitlar, f)
    os.replace(gecici, _DOSYA)


def _cevap(handler, kod, nesne):
    govde = json.dumps(nesne).encode("utf-8")
    handler.send_response(kod)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(govde)))
    handler.end_headers()
    handler.wfile.write(govde)


def _sifre_ozeti(uygulama, sifre):
    """Haber duz sifre gonderir, SAT TV sha256 ozeti gonderir."""
    sifre = str(sifre or "")
    if uygulama in ("sat-tv", "sattv"):
        return sifre.strip().lower()
    return hashlib.sha256(sifre.encode("utf-8")).hexdigest()


def istek_isle(handler):
    """do_POST icinden cagrilir. Yol /cihaz/* ise isler ve True doner."""
    yol = handler.path.split("?")[0]
    if yol not in ("/cihaz/kayit", "/cihaz/dogrula", "/cihaz/ping"):
        return False
    try:
        uzunluk = int(handler.headers.get("Content-Length") or 0)
        if uzunluk <= 0 or uzunluk > 8192:
            _cevap(handler, 400, {"ok": False, "hata": "govde boyutu"})
            return True
        veri = json.loads(handler.rfile.read(uzunluk).decode("utf-8"))
        uygulama = str(veri.get("uygulama", ""))[:32]
        if uygulama not in ("haber", "sat-tv", "sattv"):
            _cevap(handler, 400, {"ok": False, "hata": "uygulama taninmadi"})
            return True
        if uygulama == "sattv":
            uygulama = "sat-tv"

        if yol == "/cihaz/kayit":
            gelen = _sifre_ozeti(uygulama, veri.get("sifre", ""))
            if len(gelen) != 64:
                _cevap(handler, 400, {"ok": False, "hata": "sifre bicimi"})
                return True
            # Once kimlik/anahtar bicimini dogrula; bozuk istek ilk
            # sifreyi kilitlemesin.
            if uygulama == "haber":
                cihaz_id = str(veri.get("cihazId", ""))[:64]
                if not cihaz_id:
                    _cevap(handler, 400, {"ok": False, "hata": "eksik alan"})
                    return True
                acik = base64.b64decode(str(veri.get("acikAnahtar", "")), validate=True)
                acik_anahtar_noktasi(acik)
                anahtar = "haber:" + cihaz_id
                kayit = {"acikAnahtar": base64.b64encode(acik).decode("ascii"),
                         "kayitZamani": int(time.time())}
            else:
                anahtar_ozeti = str(veri.get("anahtar", "")).strip().lower()
                if len(anahtar_ozeti) != 64:
                    _cevap(handler, 400, {"ok": False, "hata": "anahtar bicimi"})
                    return True
                anahtar = "sat-tv:" + anahtar_ozeti
                kayit = {"anahtarOzeti": anahtar_ozeti,
                         "kayitZamani": int(time.time())}
            with _KILIT:
                kayitlar = _kayitlar_oku()
                beklenen = (os.environ.get("CIHAZ_KAYIT_SIFRE_HASH", "").strip().lower()
                            or kayitlar.get("_sifre_hash", ""))
                if beklenen and not hmac.compare_digest(gelen, beklenen):
                    _cevap(handler, 403, {"ok": False, "hata": "sifre yanlis"})
                    return True
                if not beklenen:
                    kayitlar["_sifre_hash"] = gelen
                kayitlar[anahtar] = kayit
                _kayitlar_yaz(kayitlar)
            _cevap(handler, 200, {"ok": True})
            return True

        if yol == "/cihaz/ping":
            # SAT TV: kayitli anahtar ozeti + ayni sifre ozeti.
            anahtar_ozeti = str(veri.get("anahtar", "")).strip().lower()
            gelen = _sifre_ozeti(uygulama, veri.get("sifre", ""))
            with _KILIT:
                kayitlar = _kayitlar_oku()
                beklenen = (os.environ.get("CIHAZ_KAYIT_SIFRE_HASH", "").strip().lower()
                            or kayitlar.get("_sifre_hash", ""))
                kayit = kayitlar.get("sat-tv:" + anahtar_ozeti)
            if not kayit or not beklenen or not hmac.compare_digest(gelen, beklenen):
                _cevap(handler, 401, {"ok": False, "hata": "cihaz taninmadi"})
                return True
            _cevap(handler, 200, {"ok": True})
            return True

        # /cihaz/dogrula (Haber, imzayla)
        cihaz_id = str(veri.get("cihazId", ""))[:64]
        if not cihaz_id:
            _cevap(handler, 400, {"ok": False, "hata": "eksik alan"})
            return True
        zaman = int(veri.get("zaman", 0))
        if abs(time.time() - zaman) > 300:
            _cevap(handler, 401, {"ok": False, "hata": "zaman disi"})
            return True
        with _KILIT:
            kayit = _kayitlar_oku().get(uygulama + ":" + cihaz_id)
        if not kayit or "acikAnahtar" not in kayit:
            _cevap(handler, 401, {"ok": False, "hata": "cihaz kayitli degil"})
            return True
        acik = base64.b64decode(kayit["acikAnahtar"])
        imza = base64.b64decode(str(veri.get("imza", "")), validate=True)
        mesaj = ("%s|%s|%d" % (uygulama, cihaz_id, zaman)).encode("utf-8")
        if imza_dogrula(acik, mesaj, imza):
            _cevap(handler, 200, {"ok": True})
        else:
            _cevap(handler, 401, {"ok": False, "hata": "imza dogrulanamadi"})
        return True
    except Exception:
        try:
            _cevap(handler, 400, {"ok": False, "hata": "bozuk istek"})
        except Exception:
            pass
        return True

# NOTLAR (2027-01-01 kullanici kararlari):
# - SAT TV ve Haber AYNI sifreyi kullanir: tek CIHAZ_KAYIT_SIFRE_HASH
#   ikisi icin de gecerli; uygulama adi kayitta ayri tutulur
#   (haber:... / sattv:...), cihaz anahtarlari ayridir.
# - Sifreyi kullanici kendisi belirler, hazir kod dayatilmaz: ilk
#   girilen sifre gecerli olur, yalniz SHA-256 hash'i saklanir.
#   Unutulursa ana ajan hash'i sifirlar, yeni sifre bir kez girilir.
# - Yeni sistem calisinca eski npoint kutusu guvenlik icin silinecek
#   (ana ajan yapar; bu modul kutuya dokunmaz).
# - Sifre girilene kadar istemcide bot/asistan isleri calismaz,
#   uygulama acilir ve uyari surekli tekrarlanir.
