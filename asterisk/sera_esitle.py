"""SERA ⇄ Asterisk eşitleyicisi (Asterisk container'ında çalışır, yalnızca standart kütüphane).

- Her ESITLEME_SN saniyede SERA'dan SIP trunk ayarlarını çeker (GET /api/v1/asterisk/yapilandirma);
  değiştiyse /etc/asterisk/pjsip_sera.conf'u yazar ve pjsip'i yeniden yükler.
- Operatöre kayıt ve erişim durumunu SERA'ya bildirir (POST /api/v1/asterisk/durum).
Şifreler log'a yazılmaz.
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

SERA = os.environ["SERA_URL"].rstrip("/")
TOKEN = os.environ["SERA_ASTERISK_TOKEN"]
HEDEF = "/etc/asterisk/pjsip_sera.conf"
ARALIK = int(os.getenv("ESITLEME_SN", "15"))


def log(mesaj: str) -> None:
    print(f"[sera-esitle] {mesaj}", flush=True)


def istek(yol: str, veri: dict | None = None) -> str:
    r = urllib.request.Request(
        SERA + yol,
        data=json.dumps(veri).encode() if veri is not None else None,
        method="POST" if veri is not None else "GET",
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "sera-asterisk-esitleyici",
        },
    )
    with urllib.request.urlopen(r, timeout=15) as y:
        return y.read().decode()


def cli(komut: str) -> str:
    try:
        return subprocess.run(["asterisk", "-rx", komut], capture_output=True, text=True, timeout=20).stdout
    except Exception as e:
        log(f"Asterisk komutu çalışmadı ({komut}): {e}")
        return ""


def yapilandirmayi_al() -> bool:
    """SERA'dan ayarları alır; dosya değiştiyse True."""
    yeni = istek("/api/v1/asterisk/yapilandirma")
    try:
        with open(HEDEF, encoding="utf-8") as f:
            eski = f.read()
    except FileNotFoundError:
        eski = None
    if yeni == eski:
        return False
    gecici = HEDEF + ".yeni"
    with open(gecici, "w", encoding="utf-8") as f:
        f.write(yeni)
    os.chmod(gecici, 0o640)
    os.replace(gecici, HEDEF)
    return True


def durum() -> dict:
    surum = re.search(r"Asterisk (\S+)", cli("core show version"))
    trunklar = sorted(set(re.findall(r"Endpoint:\s+(sera-trunk-\d+)", cli("pjsip show endpoints"))))
    kayitlar = {
        m.group(1): m.group(2)
        for m in re.finditer(r"^\s*(sera-trunk-\d+)/\S+\s+\S+\s+(\w+)", cli("pjsip show registrations"), re.M)
    }
    erisim = {}
    for m in re.finditer(r"Contact:\s+(sera-trunk-\d+)/\S+\s+\S+\s+(\w+)\s*([\d.]+)?", cli("pjsip show contacts")):
        erisim[m.group(1)] = m.group(2) + (f" {float(m.group(3)):.1f}ms" if m.group(3) else "")
    return {"surum": surum.group(1) if surum else None, "trunklar": trunklar, "kayitlar": kayitlar, "erisim": erisim}


def medya_ip() -> str | None:
    """Ses bağlantısının (SERA_MEDYA_URL) gittiği adresin şu anki IPv4'ü. SERA yeniden deploy edilince değişir."""
    host = urllib.parse.urlsplit(os.getenv("SERA_MEDYA_URL", "")).hostname
    if not host:
        return None
    try:
        return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
    except OSError:
        return None


def main() -> None:
    if "--ilk" in sys.argv:
        yapilandirmayi_al()
        log("İlk ayarlar alındı")
        return
    cli("core waitfullybooted")
    onceki_kayit: dict = {}
    onceki_ip = medya_ip()
    while True:
        try:
            ip = medya_ip()
            if ip and onceki_ip and ip != onceki_ip:
                # Asterisk adresi açılışta çözüp tutuyor: SERA yeni IP aldıysa ses bağlantısını yenile
                log(f"SERA'nın iç adresi değişti ({onceki_ip} → {ip}); ses bağlantısı ayarı yeniden yükleniyor")
                cli("module reload res_websocket_client.so")
                cli("module reload chan_websocket.so")
            if ip:
                onceki_ip = ip
            if yapilandirmayi_al():
                log("Operatör ayarları değişti; pjsip yeniden yükleniyor")
                cli("module reload res_pjsip.so")
                cli("module reload res_pjsip_outbound_registration.so")
                time.sleep(3)
            d = durum()
            if d["kayitlar"] != onceki_kayit:
                log(f"Kayıt durumu: {d['kayitlar'] or 'kayıt yok'}")
                onceki_kayit = d["kayitlar"]
            istek("/api/v1/asterisk/durum", d)
        except Exception as e:
            log(f"SERA ile eşitlenemedi: {type(e).__name__}: {e}")
        time.sleep(ARALIK)


if __name__ == "__main__":
    main()
