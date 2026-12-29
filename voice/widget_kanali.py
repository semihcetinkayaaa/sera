"""Web sitesi widget'ı: herhangi bir sayfaya tek satırla eklenen SERA sohbeti (+ ekran görüntüsü analizi).

Gömme:  <script src="{SERA_PUBLIC_URL}/widget.js" data-sera="sw_…" async></script>

- widget.js sayfaya bir balon ekler; sohbet SERA'nın kendi adresindeki bir iframe'de (/widget/{anahtar})
  çalışır: sayfanın kodu sohbeti, oturumu ya da token'ı okuyamaz. iframe yalnızca panelde izin verilen
  alan adlarına gömülebilir (Content-Security-Policy frame-ancestors).
- Modlar (kanal başına):
  * ic (iç ekip): SERA kullanıcı girişi ister (widget'a özel 12 saatlik oturum); agent'ın tüm araçları açık.
  * musteri: giriş yok; MCP / ops araçları her zaman kapalı (yalnızca bilgi tabanı ve skill'ler);
    IP başına ve günlük mesaj sınırı.
- Ekran görüntüsü: tarayıcının "sekmeyi paylaş" izniyle alınır, yalnızca o mesajla Claude'a gider;
  sunucuda saklanmaz (Geçmiş'te yalnızca "ekran görüntüsü eklendi" notu kalır).
- Sayfa bilgisi: yalnızca adresin yolu ve başlığı (sorgu ve # kısmı atılır: içinde kişisel veri olabilir).
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import metrikler
import yazisma
from db import Arama, Kanal, OturumYapici, oturum_al, simdi, utc
from kimlik import istemci_ip, kullanici_dogrula, oturum_ac, oturum_kapat, token_kullanicisi

STATIK = Path(__file__).parent / "static"
WIDGET_OTURUM_SURESI = timedelta(hours=12)
MUSTERI_TOKEN_SN = 24 * 3600
GECMIS_SINIRI = 30
SESSIZLIK_DK = 60
GORSEL_SINIRI = 2_800_000  # base64 karakter (~2 MB görüntü)
IP_SINIRI, IP_PENCERESI = 20, 10 * 60  # müşteri modu: IP başına 10 dakikada en çok mesaj
KULLANICI_SINIRI = 60  # iç ekip: kullanıcı başına 10 dakikada en çok mesaj
WIDGET_NOTU = """

BU GÖRÜŞME BİR WEB SAYFASINDAKİ SOHBET PENCERESİNDE, YAZILI:
- Sesli konuşma kurallarını (kısa sözlü cümle, rakam okuma, "alo" vb.) uygulama; yazılı, net cevap ver.
- Markdown kullan: **kalın**, `kod`, madde için "- ". Başlık (#), tablo ve bağlantı kullanma.
- Cevaplar kısa olsun: birkaç cümle ya da birkaç madde. Bilmediğini uydurma.
- Telefon araçların (görüşmeyi bitirme, kriz hattı) burada yok.
- Kullanıcı ekran görüntüsü gönderirse önce görüntüde ne gördüğünü kısaca söyle (hata mesajı, boş alan,
  uyarı, grafikteki sıçrama vb.), sonra olası nedeni ve yapılacak adımı yaz. Görüntüde kişisel veri
  (e-posta, telefon, kart, kimlik numarası) varsa onu cevabında tekrar etme."""
MUSTERI_NOTU = """
- BU BİR MÜŞTERİ SOHBETİ: iç sistemler, sunucular, alarmlar, nöbet, ekip üyeleri ya da maliyet hakkında
  bilgi verme; bilgi tabanında olmayan konularda kibarca destek ekibine yönlendir."""

yonlendirici = APIRouter()


def genel_adres() -> str:
    return os.getenv("SERA_PUBLIC_URL", "").rstrip("/")


def yeni_anahtar() -> str:
    return "sw_" + secrets.token_urlsafe(18)


def gomme_kodu(anahtar: str) -> str:
    return f'<script src="{genel_adres()}/widget.js" data-sera="{anahtar}" async></script>'


def _gizli() -> bytes:
    return hashlib.sha256(("widget:" + os.getenv("SERA_GIZLI_ANAHTAR", "")).encode()).digest()


# ---------------------------------------------------------------- kanal


async def _kanal(s: AsyncSession, anahtar: str) -> Kanal:
    if not re.fullmatch(r"sw_[A-Za-z0-9_-]{16,40}", anahtar or ""):
        raise HTTPException(status_code=404, detail="Widget bulunamadı")
    for k in await s.scalars(select(Kanal).where(Kanal.tur == "widget", Kanal.aktif.is_(True))):
        if hmac.compare_digest(str((k.ayarlar or {}).get("anahtar") or ""), anahtar):
            return k
    raise HTTPException(status_code=404, detail="Widget bulunamadı")


def _ayar(k: Kanal) -> dict[str, Any]:
    ay = k.ayarlar or {}
    return {
        "mod": ay.get("mod") or "musteri",
        "agent_id": ay.get("agent_id"),
        "izinli_alanlar": list(ay.get("izinli_alanlar") or []),
        "baslik": ay.get("baslik") or "SERA",
        "karsilama": ay.get("karsilama") or "Merhaba! Size nasıl yardımcı olabilirim?",
        "renk": ay.get("renk") or "#4F46E5",
        "ekran_goruntusu": ay.get("ekran_goruntusu", True),
        "gunluk_sinir": int(ay.get("gunluk_sinir") or 300),
    }


def _origin_kontrol(request: Request) -> None:
    """API'ye yalnızca widget iframe'i (SERA'nın kendi adresi) istek atar."""
    origin = request.headers.get("origin") or ""
    beklenen = genel_adres()
    yerel = origin.startswith(("http://127.0.0.1", "http://localhost")) and not beklenen.startswith(
        "https://"
    )
    if not (origin == beklenen or yerel):
        raise HTTPException(status_code=403, detail="Geçersiz istek kaynağı")


# -------------------------------------------------- müşteri token'ı (imzalı, sunucuda durum yok)


def musteri_tokeni(kanal_id: int) -> str:
    govde = f"{kanal_id}.{secrets.token_urlsafe(12)}.{int(time.time()) + MUSTERI_TOKEN_SN}"
    imza = hmac.new(_gizli(), govde.encode(), hashlib.sha256).hexdigest()[:32]
    return f"m.{govde}.{imza}"


def musteri_tokeni_coz(token: str, kanal_id: int) -> str | None:
    """Geçerliyse ziyaretçi kimliği (oturum başına rastgele)."""
    try:
        _, kid, ziyaretci, bitis, imza = token.split(".")
    except ValueError:
        return None
    govde = f"{kid}.{ziyaretci}.{bitis}"
    beklenen = hmac.new(_gizli(), govde.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(imza, beklenen) or kid != str(kanal_id) or int(bitis) < time.time():
        return None
    return ziyaretci


# ---------------------------------------------------------------- sınırlar

_PENCERELER: dict[str, deque[float]] = defaultdict(deque)
_GUNLUK: dict[tuple[int, date], int] = defaultdict(int)


def _sinir(anahtar: str, sinir: int) -> None:
    q = _PENCERELER[anahtar]
    while q and q[0] < time.time() - IP_PENCERESI:
        q.popleft()
    if len(q) >= sinir:
        raise HTTPException(status_code=429, detail="Çok fazla mesaj. Birkaç dakika sonra tekrar deneyin.")
    q.append(time.time())


def _gunluk(kanal_id: int, sinir: int) -> None:
    anahtar = (kanal_id, date.today())
    if _GUNLUK[anahtar] >= sinir:
        raise HTTPException(status_code=429, detail="Bugünlük mesaj sınırına ulaşıldı. Yarın tekrar deneyin.")
    _GUNLUK[anahtar] += 1


# ---------------------------------------------------------------- sayfalar


@yonlendirici.get("/widget.js", include_in_schema=False)
async def widget_js() -> Response:
    return Response(
        (STATIK / "widget.js").read_text(encoding="utf-8"),
        media_type="text/javascript; charset=utf-8",
        headers={"Cache-Control": "public, max-age=300", "X-Content-Type-Options": "nosniff"},
    )


def _csp(alanlar: list[str]) -> str:
    ata = " ".join(["'self'", *alanlar])
    return (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; "
        f"frame-ancestors {ata}; base-uri 'none'; form-action 'none'"
    )


@yonlendirici.get("/widget/{anahtar}", include_in_schema=False)
async def widget_sayfasi(anahtar: str, s: AsyncSession = Depends(oturum_al)) -> HTMLResponse:
    """iframe'in içi: sohbet penceresi. Yalnızca izinli alan adlarına gömülebilir."""
    k = await _kanal(s, anahtar)
    ay = _ayar(k)
    yapilandirma = {
        "anahtar": anahtar,
        "mod": ay["mod"],
        "baslik": ay["baslik"],
        "karsilama": ay["karsilama"],
        "renk": ay["renk"],
        "ekran": bool(ay["ekran_goruntusu"]),
    }
    sayfa = (STATIK / "widget.html").read_text(encoding="utf-8")
    # JSON <script> içine güvenli gömülsün (</script> kaçışı)
    gomulu = json.dumps(yapilandirma, ensure_ascii=False).replace("<", "\\u003c")
    sayfa = sayfa.replace("/*YAPILANDIRMA*/{}", gomulu)
    return HTMLResponse(
        sayfa,
        headers={
            "Content-Security-Policy": _csp(ay["izinli_alanlar"]),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
            "Permissions-Policy": "display-capture=(self)",
        },
    )


@yonlendirici.get("/widget-deneme/{anahtar}", include_in_schema=False)
async def widget_deneme(anahtar: str, s: AsyncSession = Depends(oturum_al)) -> HTMLResponse:
    """Gömmeden denemek için SERA'nın kendi adresinde örnek bir sayfa."""
    k = await _kanal(s, anahtar)
    ad = re.sub(r"[<>&\"']", "", k.ad)
    sayfa = f"""<!DOCTYPE html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Widget denemesi — {ad}</title>
<style>body{{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;color:#1f2937}}
.kutu{{border:1px solid #e5e7eb;border-radius:12px;padding:16px;margin:16px 0}}
.hata{{background:#fef2f2;border-color:#fecaca;color:#991b1b}}
</style>
</head><body><h1>Widget denemesi: {ad}</h1>
<p>Bu sayfa, widget'ı bir siteye eklemeden denemek içindir. Sağ alttaki balona tıklayın.</p>
<div class="kutu hata"><b>Örnek hata:</b> Ödeme sayfası yüklenemedi (HTTP 503 — Service Unavailable).
Lütfen daha sonra tekrar deneyin. Hata kodu: PAY-503-GW</div>
<div class="kutu"><b>Bugünkü satışlar:</b> 128 bilet · Doluluk %64 · Son sipariş 2 dk önce</div>
<p>📷 düğmesiyle bu sayfanın ekran görüntüsünü gönderip "bu hata ne?" diye sorabilirsiniz.</p>
<script src="/widget.js" data-sera="{anahtar}" async></script></body></html>"""
    return HTMLResponse(
        sayfa,
        headers={
            "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; frame-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'",
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------- API (iframe'den)


class GirisGirdi(BaseModel):
    eposta: str = Field(min_length=3, max_length=254)
    sifre: str = Field(min_length=1, max_length=200)


class Sayfa(BaseModel):
    url: str = Field(default="", max_length=2000)
    baslik: str = Field(default="", max_length=300)


class MesajGirdi(BaseModel):
    metin: str = Field(default="", max_length=4000)
    gorsel: str | None = Field(default=None, max_length=GORSEL_SINIRI, description="data:image/jpeg;base64,…")
    sayfa: Sayfa = Field(default_factory=Sayfa)
    sohbet: str = Field(default="", max_length=64, description="Yeni sohbet düğmesiyle değişen kimlik")


def _token(request: Request) -> str:
    y = request.headers.get("authorization", "")
    return y[7:].strip() if y.startswith("Bearer ") else ""


async def _kim(s: AsyncSession, k: Kanal, request: Request) -> tuple[str, Any]:
    """(sohbet sahibi anahtarı, kullanıcı ya da None). Geçersiz: 401."""
    token = _token(request)
    if _ayar(k)["mod"] == "ic":
        kullanici = await token_kullanicisi(s, token) if token and not token.startswith("m.") else None
        if not kullanici:
            raise HTTPException(status_code=401, detail="Oturum açın")
        return f"u{kullanici.id}", kullanici
    ziyaretci = musteri_tokeni_coz(token, k.id) if token.startswith("m.") else None
    if not ziyaretci:
        raise HTTPException(status_code=401, detail="Sohbet süresi doldu, sayfayı yenileyin")
    return f"z{ziyaretci}", None


@yonlendirici.post("/api/v1/widget/{anahtar}/baslat", include_in_schema=False)
async def baslat(anahtar: str, request: Request, s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    """Müşteri modu: ziyaretçiye imzalı, 24 saatlik sohbet token'ı."""
    _origin_kontrol(request)
    k = await _kanal(s, anahtar)
    if _ayar(k)["mod"] != "musteri":
        raise HTTPException(status_code=409, detail="Bu widget giriş ister")
    _sinir(f"baslat:{istemci_ip(request)}", IP_SINIRI)
    return {"token": musteri_tokeni(k.id)}


@yonlendirici.post("/api/v1/widget/{anahtar}/giris", include_in_schema=False)
async def giris(
    anahtar: str, g: GirisGirdi, request: Request, s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """İç ekip modu: SERA kullanıcısıyla giriş (widget'a özel, 12 saatlik oturum)."""
    _origin_kontrol(request)
    k = await _kanal(s, anahtar)
    if _ayar(k)["mod"] != "ic":
        raise HTTPException(status_code=409, detail="Bu widget giriş istemez")
    kullanici = await kullanici_dogrula(s, g.eposta, g.sifre, istemci_ip(request))
    token = await oturum_ac(s, kullanici, WIDGET_OTURUM_SURESI)
    logger.info("💬 Widget {} girişi: kullanıcı #{}", k.ad, kullanici.id)
    return {"token": token, "ad": kullanici.ad}


@yonlendirici.get("/api/v1/widget/{anahtar}/ben", include_in_schema=False)
async def ben(anahtar: str, request: Request, s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    k = await _kanal(s, anahtar)
    _, kullanici = await _kim(s, k, request)
    return {"ad": kullanici.ad if kullanici else None}


@yonlendirici.delete("/api/v1/widget/{anahtar}/oturum", status_code=204, include_in_schema=False)
async def cikis(anahtar: str, request: Request, s: AsyncSession = Depends(oturum_al)) -> None:
    _origin_kontrol(request)
    await _kanal(s, anahtar)
    token = _token(request)
    if token and not token.startswith("m."):
        await oturum_kapat(s, token)


def _gorsel_coz(veri: str) -> tuple[str, str]:
    m = re.fullmatch(r"data:(image/(?:jpeg|png));base64,([A-Za-z0-9+/=]+)", veri.strip())
    if not m:
        raise HTTPException(status_code=422, detail="Ekran görüntüsü JPEG ya da PNG olmalı")
    try:
        ham = base64.b64decode(m.group(2), validate=True)
    except binascii.Error:
        raise HTTPException(status_code=422, detail="Ekran görüntüsü okunamadı") from None
    if not (ham.startswith(b"\xff\xd8\xff") or ham.startswith(b"\x89PNG\r\n\x1a\n")):
        raise HTTPException(status_code=422, detail="Ekran görüntüsü JPEG ya da PNG olmalı")
    tur = "image/jpeg" if ham.startswith(b"\xff\xd8") else "image/png"
    return tur, m.group(2)


def sayfa_temizle(url: str) -> tuple[str, str]:
    """(alan adı, yol): sorgu ve # kısmı atılır."""
    try:
        p = urlsplit(url)
    except ValueError:
        return "", ""
    if p.scheme not in ("http", "https"):
        return "", ""
    return (p.hostname or "")[:120], (p.path or "/")[:300]


def _oda(kanal_id: int, sahip: str, sohbet: str) -> str:
    return "widget:" + hashlib.sha256(f"{kanal_id}|{sahip}|{sohbet}".encode()).hexdigest()[:40]


_GORUSMELER: dict[str, tuple[str, float]] = {}


async def _gorusme(kanal_id: int, oda: str) -> str | None:
    bellek = _GORUSMELER.get(oda)
    if bellek is None:
        async with OturumYapici() as s:
            a = await s.scalar(
                select(Arama)
                .where(Arama.kaynak == "widget", Arama.kanal_id == kanal_id, Arama.oda == oda)
                .order_by(Arama.olusturma.desc())
                .limit(1)
            )
        if not a:
            return None
        bellek = (a.id, utc(a.bitis or a.olusturma).timestamp())
        _GORUSMELER[oda] = bellek
    if time.time() - bellek[1] > SESSIZLIK_DK * 60:
        return None
    return bellek[0]


async def _gecmis(arama_id: str | None) -> list[dict[str, Any]]:
    if not arama_id:
        return []
    async with OturumYapici() as s:
        a = await s.get(Arama, arama_id)
    mesajlar: list[dict[str, Any]] = []
    for d in (a.dokum if a else None) or []:
        rol = "assistant" if d.get("konusan") == "SERA" else "user"
        metin = str(d.get("metin") or "").strip()
        if not metin:
            continue
        if mesajlar and mesajlar[-1]["role"] == rol:
            mesajlar[-1]["content"] += "\n\n" + metin
        else:
            mesajlar.append({"role": rol, "content": metin})
    mesajlar = mesajlar[-GECMIS_SINIRI:]
    while mesajlar and mesajlar[0]["role"] != "user":
        mesajlar.pop(0)
    return mesajlar


@yonlendirici.post("/api/v1/widget/{anahtar}/mesaj", include_in_schema=False)
async def mesaj(
    anahtar: str, g: MesajGirdi, request: Request, s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    _origin_kontrol(request)
    k = await _kanal(s, anahtar)
    ay = _ayar(k)
    sahip, kullanici = await _kim(s, k, request)
    musteri = ay["mod"] == "musteri"
    metin = g.metin.strip()
    gorsel = None
    if g.gorsel:
        if not ay["ekran_goruntusu"]:
            raise HTTPException(status_code=422, detail="Bu widget'ta ekran görüntüsü kapalı")
        gorsel = _gorsel_coz(g.gorsel)
        metin = (
            metin
            or "Bu ekran görüntüsünde ne görüyorsun? Bir sorun varsa nedenini ve ne yapmam gerektiğini söyle."
        )
    if not metin:
        raise HTTPException(status_code=422, detail="Mesaj boş")
    if not ay["agent_id"]:
        raise HTTPException(status_code=503, detail="Widget'a agent atanmamış")
    if musteri:
        _sinir(f"ip:{k.id}:{istemci_ip(request)}", IP_SINIRI)
        _gunluk(k.id, ay["gunluk_sinir"])
    else:
        _sinir(f"kullanici:{k.id}:{sahip}", KULLANICI_SINIRI)
    alan, yol = sayfa_temizle(g.sayfa.url)
    baslik = re.sub(r"[\r\n]+", " ", g.sayfa.baslik)[:200]
    not_ = WIDGET_NOTU + (MUSTERI_NOTU if musteri else "")
    if alan:
        not_ += f"\n- Kullanıcının şu an bulunduğu sayfa: {alan}{yol}" + (
            f" (başlık: {baslik})" if baslik else ""
        )
    if kullanici:
        not_ += f"\n- Yazan: {kullanici.ad} (SERA kullanıcısı)"
    oda = _oda(k.id, sahip, g.sohbet or "varsayilan")
    arama_id = await _gorusme(k.id, oda)
    t0 = time.monotonic()
    try:
        cevap, ozet = await yazisma.yazili_cevap(
            int(ay["agent_id"]),
            await _gecmis(arama_id),
            metin,
            not_,
            "widget_llm",
            "Widget",
            gorsel=gorsel,
            mcp=not musteri,
        )
        metrikler.yazili_mesaj("widget", k.ad, "cevaplandi", time.monotonic() - t0)
        metrikler.yazili_ozet("widget", ozet)
    except Exception as e:
        metrikler.yazili_mesaj("widget", k.ad, "hata")
        logger.exception("Widget cevabı üretilemedi: {}", e)
        raise HTTPException(
            status_code=502, detail="Şu an cevap veremiyorum, biraz sonra tekrar dener misiniz?"
        ) from e
    ek: dict[str, Any] = {}
    if yol:
        ek["sayfa"] = f"{alan}{yol}"
    if gorsel:
        ek["ekran_goruntusu"] = True
    soru = metin + ("\n[ekran görüntüsü eklendi]" if gorsel else "")
    yeni_id = await yazisma.gorusme_kaydet(
        arama_id,
        kaynak="widget",
        etiket=f"Widget · {alan or k.ad}",
        kanal_id=k.id,
        kanal_adi=k.ad,
        soru=soru,
        cevap=cevap,
        ozet=ozet,
        oda=oda,
        soru_ek=ek,
    )
    _GORUSMELER[oda] = (yeni_id, time.time())
    return {"cevap": cevap}


async def baglanti_testi(k: Kanal) -> None:
    """Widget hazır mı: agent, HTTPS adres ve izinli siteler."""
    from db import Agent

    ay = _ayar(k)
    sorun = None
    async with OturumYapici() as s:
        ag = await s.get(Agent, ay["agent_id"] or 0)
    if not ag or not ag.aktif:
        sorun = "Agent bulunamadı ya da kapalı"
    elif not genel_adres().startswith("https://"):
        sorun = "SERA_PUBLIC_URL https:// ile başlamalı: siteler widget'ı yalnızca HTTPS adresten yükler"
    elif not ay["izinli_alanlar"]:
        sorun = "İzinli site yok: widget hiçbir siteye gömülemez"
    k.durum = "hata" if sorun else "bagli"
    k.hata = sorun
    k.bilgi = {"mod": ay["mod"], "agent": ag.ad if ag else None}
    k.son_test = simdi()
