"""SIP trunk kanalı: Twilio olmadan, doğrudan operatöre bağlı Asterisk üzerinden telefon görüşmesi.

Yapı:
    Operatör (SIP trunk) ⇄ Asterisk ⇄ SERA
      - ARI (REST + olay WebSocket'i): SERA aramayı başlatır, köprüleri ve kriz hattı konferansını yönetir
      - chan_websocket: Asterisk her görüşme için SERA'ya bir WebSocket açar, ses bunun üzerinden akar
        (slin, 8 kHz, 20 ms'lik çerçeveler)
      - Asterisk container'ındaki eşitleyici (asterisk/sera_esitle.py) operatör ayarlarını SERA'dan çeker
        (GET /api/v1/asterisk/yapilandirma) ve kayıt durumunu bildirir (POST /api/v1/asterisk/durum)

Ortam değişkenleri:
    ASTERISK_ARI_URL       ör. http://asterisk:8088 (iç ağ; dışarı açılmaz)
    ASTERISK_ARI_KULLANICI ARI kullanıcısı (varsayılan: sera)
    ASTERISK_ARI_SIFRE     ARI şifresi (Asterisk container'ındaki ile aynı)
    SERA_ASTERISK_TOKEN    Asterisk ⇄ SERA ortak anahtarı (en az 32 karakter): eşitleyici ve ses bağlantısı
"""

import asyncio
import hmac
import json
import math
import os
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from loguru import logger
from pipecat.audio.dtmf.types import KeypadEntry
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InputDTMFFrame,
    InterruptionFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db import Kanal, oturum_al
from mcp_yonetimi import coz

UYGULAMA = "sera"  # ARI (Stasis) uygulama adı
MEDYA_BAGLANTISI = "sera-medya"  # Asterisk'teki websocket_client.conf bölümü
SES_HIZI = 8000  # operatör G.711 (8 kHz) konuşur; Asterisk sesi slin (8 kHz) olarak verir
CERCEVE = 320  # 20 ms, 8 kHz, 16 bit
KAPATMA_PAYI_SN = 0.5  # son ses çalındıktan sonra hat kapanmadan önce ek pay (ağ ve operatör gecikmesi)
KAPATMA_EN_COK_SN = 20.0  # kapatma en fazla bu kadar geciktirilir
_KANAL_KIMLIGI = re.compile(r"^sera-(?P<gid>[0-9a-f-]{36})-(?P<rol>[tm])$")


def _ortam(ad: str, varsayilan: str = "") -> str:
    return (os.getenv(ad) or "").strip() or varsayilan


def ari_adresi() -> str:
    return _ortam("ASTERISK_ARI_URL").rstrip("/")


def asterisk_tokeni() -> str:
    t = _ortam("SERA_ASTERISK_TOKEN")
    return t if len(t) >= 32 else ""


def token_dogru(verilen: str) -> bool:
    t = asterisk_tokeni()
    return bool(t) and hmac.compare_digest(verilen.encode(), t.encode())


def trunk_adi(kanal_id: int) -> str:
    return f"sera-trunk-{kanal_id}"


# ---------------------------------------------------------------- numara biçimi


def bicimle(telefon: str, bicim: str) -> str:
    """E.164 numarayı operatörün beklediği biçime çevirir.
    ulusal: Türkiye numaraları 0 ile (05321234567), yurt dışı 00 ile; uluslararasi: 905321234567; e164: +90…"""
    rakam = telefon.lstrip("+")
    if bicim == "e164":
        return "+" + rakam
    if bicim == "uluslararasi":
        return rakam
    return "0" + rakam[2:] if rakam.startswith("90") else "00" + rakam


# ---------------------------------------------------------------- Asterisk yapılandırması (pjsip)


def _kacis(deger: str) -> str:
    """Asterisk yapılandırma değeri: ';' yorum başlatır, kaçırılır."""
    return deger.replace("\\", "\\\\").replace(";", "\\;")


def trunk_yapilandirmasi(k: Kanal) -> str:
    """Bir SIP trunk kanalının pjsip.conf bölümleri (endpoint, aor, auth, registration, identify)."""
    ay = k.ayarlar or {}
    ad = trunk_adi(k.id)
    sunucu, port, tasima = ay["sunucu"], int(ay.get("port") or 5060), ay.get("tasima") or "udp"
    kullanici, sifre = ay.get("kullanici") or "", coz(k.gizli) or ""
    from_kullanici = (
        ay.get("from_kullanici")
        or kullanici
        or bicimle(ay.get("numara", ""), ay.get("numara_bicimi") or "ulusal")
    )
    codec = ay.get("codec") or "alaw,ulaw"
    hedef = f"sip:{sunucu}:{port}"
    satirlar = [f"; {k.ad} (kanal #{k.id}) — SERA panelinden üretildi, elle değiştirmeyin", ""]
    if kullanici:
        satirlar += [
            f"[{ad}-auth]",
            "type=auth",
            "auth_type=userpass",
            f"username={kullanici}",
            f"password={_kacis(sifre)}",
            "",
        ]
    satirlar += [
        f"[{ad}]",
        "type=aor",
        f"contact={hedef}",
        "qualify_frequency=60",
        "",
        f"[{ad}]",
        "type=endpoint",
        f"transport=sera-{tasima}",
        "context=sera-gelen",  # gelen çağrı yok: bu bağlamda hemen kapatılır
        "disallow=all",
        f"allow={codec}",
        f"aors={ad}",
        *([f"outbound_auth={ad}-auth"] if kullanici else []),
        f"from_user={from_kullanici}",
        f"from_domain={sunucu}",
        "direct_media=no",
        "rtp_symmetric=yes",
        "force_rport=yes",
        "rewrite_contact=yes",
        "send_pai=yes",
        "trust_id_outbound=yes",
        "dtmf_mode=rfc4733",
        "",
        f"[{ad}]",
        "type=identify",
        f"endpoint={ad}",
        f"match={sunucu}",
        "",
    ]
    if ay.get("kayit") and kullanici:
        satirlar += [
            f"[{ad}]",
            "type=registration",
            f"transport=sera-{tasima}",
            f"outbound_auth={ad}-auth",
            f"server_uri={hedef}",
            f"client_uri=sip:{kullanici}@{sunucu}",
            f"contact_user={kullanici}",
            "retry_interval=60",
            "forbidden_retry_interval=600",
            "fatal_retry_interval=600",
            "expiration=600",
            "line=yes",
            f"endpoint={ad}",
            "",
        ]
    return "\n".join(satirlar)


async def yapilandirma(s: AsyncSession) -> str:
    """Asterisk'in pjsip_sera.conf dosyası: tüm aktif SIP trunk kanalları."""
    parcalar = ["; SERA SIP trunk kanalları (otomatik)\n"]
    for k in await s.scalars(
        select(Kanal).where(Kanal.tur == "sip", Kanal.aktif.is_(True)).order_by(Kanal.id)
    ):
        if (k.ayarlar or {}).get("sunucu"):
            parcalar.append(trunk_yapilandirmasi(k))
    return "\n".join(parcalar)


# ---------------------------------------------------------------- eşitleyiciden gelen durum

# {"zaman": epoch, "surum": "...", "kayitlar": {trunk: "Registered"}, "erisim": {trunk: "Avail 23.1ms"}}
DURUM: dict[str, Any] = {}
DURUM_ESKIME_SN = 90


def trunk_durumu(kanal_id: int) -> dict[str, Any]:
    ad = trunk_adi(kanal_id)
    taze = bool(DURUM) and time.time() - DURUM.get("zaman", 0) < DURUM_ESKIME_SN
    return {
        "esitleyici": "bagli" if taze else ("eski" if DURUM else "yok"),
        "rapor_zamani": DURUM.get("zaman"),
        "asterisk_surum": DURUM.get("surum"),
        "kayit": (DURUM.get("kayitlar") or {}).get(ad) if taze else None,
        "erisim": (DURUM.get("erisim") or {}).get(ad) if taze else None,
        "yuklu": ad in (DURUM.get("trunklar") or []) if taze else None,
    }


async def baglanti_testi(k: Kanal) -> None:
    """SIP trunk testi: Asterisk'e ulaşılıyor mu, eşitleyici çalışıyor mu, operatöre kayıt/erişim var mı."""
    bilgi: dict[str, Any] = {"ari": None}
    sorun = None
    try:
        hazir_mi()
        ari_bilgi = await ARI.istek("GET", "/asterisk/info")
        bilgi["ari"] = "bagli"
        bilgi["asterisk_surum"] = (ari_bilgi.get("system") or {}).get("version")
    except HTTPException as e:
        sorun = e.detail
    except Exception as e:
        sorun = f"Asterisk'e (ARI) ulaşılamadı: {type(e).__name__}: {e}"
    durum = trunk_durumu(k.id)
    bilgi |= durum
    ay = k.ayarlar or {}
    if not sorun:
        if durum["esitleyici"] != "bagli":
            sorun = "Asterisk eşitleyicisi SERA'ya rapor vermiyor (Asterisk container'ının loglarına bakın)"
        elif not durum["yuklu"]:
            sorun = "Asterisk bu kanalı henüz almadı; yaklaşık 15 saniye sonra tekrar test edin"
        elif ay.get("kayit") and (durum["kayit"] or "").lower() != "registered":
            sorun = f"Operatöre kayıt olunamadı (durum: {durum['kayit'] or 'bilinmiyor'}). Kullanıcı adı, şifre ve sunucuyu kontrol edin"
        elif not ay.get("kayit") and not (durum["erisim"] or "").lower().startswith(("avail", "reachable")):
            sorun = f"Operatör sunucusu yanıt vermiyor (durum: {durum['erisim'] or 'bilinmiyor'})"
    k.durum = "hata" if sorun else "bagli"
    k.hata = str(sorun)[:500] if sorun else None
    k.bilgi = bilgi


# ---------------------------------------------------------------- ARI istemcisi


class AriHatasi(Exception):
    def __init__(self, durum: int, metin: str):
        super().__init__(f"ARI {durum}: {metin[:200]}")
        self.durum = durum


def hazir_mi() -> None:
    if not ari_adresi():
        raise HTTPException(status_code=503, detail="Asterisk ayarlı değil (ASTERISK_ARI_URL)")
    if not asterisk_tokeni():
        raise HTTPException(status_code=503, detail="SERA_ASTERISK_TOKEN ayarlı değil (en az 32 karakter)")
    if not ARI.bagli:
        raise HTTPException(
            status_code=503, detail="Asterisk'e (ARI) bağlı değil; Asterisk servisi çalışıyor mu?"
        )


class Ari:
    def __init__(self) -> None:
        self.bagli = False
        self._oturum: aiohttp.ClientSession | None = None
        self._gorev: asyncio.Task | None = None
        self.olay_isleyici: Callable[[dict], Awaitable[None]] | None = None

    def _kimlik(self) -> aiohttp.BasicAuth:
        return aiohttp.BasicAuth(_ortam("ASTERISK_ARI_KULLANICI", "sera"), _ortam("ASTERISK_ARI_SIFRE"))

    def _oturum_al(self) -> aiohttp.ClientSession:
        if self._oturum is None or self._oturum.closed:
            self._oturum = aiohttp.ClientSession(auth=self._kimlik(), timeout=aiohttp.ClientTimeout(total=10))
        return self._oturum

    async def istek(self, yontem: str, yol: str, **params: Any) -> Any:
        temiz = {
            k: (str(v).lower() if isinstance(v, bool) else str(v)) for k, v in params.items() if v is not None
        }
        async with self._oturum_al().request(yontem, f"{ari_adresi()}/ari{yol}", params=temiz) as r:
            metin = await r.text()
            if r.status >= 400:
                raise AriHatasi(r.status, metin)
            return json.loads(metin) if metin.strip() else None

    async def sessiz(self, yontem: str, yol: str, **params: Any) -> None:
        """Olmayan kanal/köprü (404, 422) hata sayılmaz: kapatma ve temizlik için."""
        try:
            await self.istek(yontem, yol, **params)
        except AriHatasi as e:
            if e.durum not in (404, 422):
                logger.warning("ARI {} {}: {}", yontem, yol, e)
        except Exception as e:
            logger.warning("ARI {} {}: {}", yontem, yol, e)

    def baslat(self) -> None:
        if not ari_adresi():
            logger.info("SIP trunk kapalı: ASTERISK_ARI_URL ayarlı değil")
            return
        if self._gorev is None:
            logger.info("Asterisk'e (ARI) bağlanılıyor: {}", ari_adresi())
            self._gorev = asyncio.create_task(self._dongu())

    async def durdur(self) -> None:
        if self._gorev:
            self._gorev.cancel()
            self._gorev = None
        if self._oturum and not self._oturum.closed:
            await self._oturum.close()
        self.bagli = False

    async def _dongu(self) -> None:
        url = re.sub(r"^http", "ws", ari_adresi()) + f"/ari/events?app={UYGULAMA}&subscribeAll=false"
        bekleme, deneme = 2, 0
        while True:
            try:
                async with self._oturum_al().ws_connect(
                    url, heartbeat=30, timeout=aiohttp.ClientWSTimeout(ws_close=5)
                ) as ws:
                    self.bagli, bekleme = True, 2
                    logger.info("☎️  Asterisk'e (ARI) bağlanıldı")
                    async for mesaj in ws:
                        if mesaj.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            olay = json.loads(mesaj.data)
                            if self.olay_isleyici:
                                await self.olay_isleyici(olay)
                        except Exception as e:  # bir olay hatası bağlantıyı düşürmesin
                            logger.exception("ARI olayı işlenemedi: {}", e)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                deneme += 1
                if self.bagli:
                    logger.warning("Asterisk (ARI) bağlantısı koptu: {}", e)
                elif deneme == 1 or deneme % 20 == 0:  # ilk hata ve sonra ara ara (log taşmasın)
                    neden = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                    if isinstance(e, aiohttp.WSServerHandshakeError) and e.status == 401:
                        neden = "401: ARI kullanıcı adı/şifresi uyuşmuyor (ASTERISK_ARI_SIFRE iki tarafta aynı mı?)"
                    logger.warning("Asterisk'e (ARI) bağlanılamadı ({}. deneme): {}", deneme, neden)
            else:
                deneme = 0
            self.bagli = False
            await asyncio.sleep(bekleme)
            bekleme = min(bekleme * 2, 30)


ARI = Ari()


# ---------------------------------------------------------------- arama yönetimi

# Hangup cause (Q.850) → arama sonucu (cevaplanmadan biten aramalar)
_SONUC = {17: "mesgul", 21: "mesgul", 18: "cevapsiz", 19: "cevapsiz", 16: "cevapsiz", 0: "cevapsiz"}


@dataclass
class SipCagri:
    gid: str
    kanal_id: int | None
    kriz_oda: str | None = None
    dogrudan: bool = False
    cevap: float | None = None  # açıldığı an
    konferansta: bool = False
    bitti: bool = False  # SERA görüşmeyi kapattı (süre yazıldı)
    ek: dict[str, Any] = field(default_factory=dict)

    @property
    def tid(self) -> str:
        return f"sera-{self.gid}-t"

    @property
    def mid(self) -> str:
        return f"sera-{self.gid}-m"

    @property
    def bid(self) -> str:
        return f"sera-{self.gid}-b"


@dataclass
class Geri:
    """server.py'den verilen işlevler (döngüsel içe aktarmayı önler)."""

    guncelle: Callable[..., Awaitable[None]]
    sonuclandir: Callable[[str], Awaitable[None]]
    kriz_olay: Callable[[str, str], Awaitable[None]]  # (gid, "katildi" | "ayrildi")
    ses_baglandi: Callable[[str], bool]  # SERA ses akışı bu arama için açıldı mı


CAGRILAR: dict[str, SipCagri] = {}
GERI: Geri | None = None


def kur(geri: Geri) -> None:
    global GERI
    GERI = geri
    ARI.olay_isleyici = olay_isle
    ARI.baslat()


def konferans_kopru(oda: str) -> str:
    return f"sera-kriz-{oda}"


async def ara(
    gid: str, telefon: str, kanal: Any, *, kriz_oda: str | None = None, dogrudan: bool = False
) -> None:
    """Operatör üzerinden aramayı başlatır. Açılınca SERA'nın ses akışı bağlanır (ya da doğrudan konferans)."""
    hazir_mi()
    bicim = kanal.sip.get("numara_bicimi") or "ulusal"
    c = SipCagri(gid=gid, kanal_id=kanal.id, kriz_oda=kriz_oda, dogrudan=dogrudan)
    CAGRILAR[gid] = c
    try:
        await ARI.istek(
            "POST",
            "/channels",
            endpoint=f"PJSIP/{bicimle(telefon, bicim)}@{trunk_adi(kanal.id)}",
            app=UYGULAMA,
            appArgs=gid,
            callerId=bicimle(kanal.numara, bicim),
            timeout=kanal.calma_sn,
            channelId=c.tid,
        )
    except Exception:
        CAGRILAR.pop(gid, None)
        raise


async def olay_isle(olay: dict) -> None:
    tur = olay.get("type")
    kanal = olay.get("channel") or {}
    m = _KANAL_KIMLIGI.match(kanal.get("id", ""))
    if not m or not GERI:
        return
    c = CAGRILAR.get(m["gid"])
    if not c:
        return
    rol = m["rol"]
    if tur == "ChannelStateChange" and rol == "t" and kanal.get("state") == "Ringing":
        await GERI.guncelle(c.gid, durum="caliyor")
    elif tur == "StasisStart" and rol == "t":
        try:
            await _acildi(c)
        except Exception as e:  # köprü / ses kanalı kurulamadı: kişiyi sessiz hatta bekletme
            logger.error("SIP {}: açılan arama SERA'ya bağlanamadı: {}", c.gid[:8], e)
            await GERI.guncelle(c.gid, hata=f"Asterisk köprüsü kurulamadı: {e}"[:500])
            await ARI.sessiz("DELETE", f"/channels/{c.tid}")
    elif tur == "StasisStart" and rol == "m":
        await ARI.sessiz("POST", f"/bridges/{c.bid}/addChannel", channel=c.mid)
    elif tur == "ChannelDestroyed" and rol == "t":
        await _trunk_kapandi(c, int(olay.get("cause") or 0), olay.get("cause_txt") or "")


async def _acildi(c: SipCagri) -> None:
    """Karşı taraf açtı: ses köprüsü + SERA'ya WebSocket ses kanalı (ya da doğrudan konferans)."""
    c.cevap = time.monotonic()
    logger.info("📞 SIP araması açıldı {}", c.gid[:8])
    await GERI.guncelle(c.gid, arama_sonucu="cevaplandi")
    if c.dogrudan and c.kriz_oda:
        await ARI.sessiz("POST", f"/channels/{c.tid}/play", media="sound:beep")
        await konferansa_al(c)
        await GERI.guncelle(c.gid, durum="gorusuluyor", arama_sonucu="cevaplandi")
        return
    await ARI.istek("POST", f"/bridges/{c.bid}", type="mixing", name=c.bid)
    await ARI.istek("POST", f"/bridges/{c.bid}/addChannel", channel=c.tid)
    await ARI.istek(
        "POST",
        "/channels/externalMedia",
        app=UYGULAMA,
        channelId=c.mid,
        external_host=MEDYA_BAGLANTISI,
        transport="websocket",
        encapsulation="none",
        format="slin",
        direction="both",
    )
    asyncio.create_task(_ses_bekle(c))


SES_BAGLANMA_SN = 10.0


async def _ses_bekle(c: SipCagri) -> None:
    """Açılan aramada Asterisk SERA'ya ses bağlantısı kuramazsa kişi sessiz hatta beklemesin: kapat."""
    await asyncio.sleep(SES_BAGLANMA_SN)
    if CAGRILAR.get(c.gid) is c and GERI and not GERI.ses_baglandi(c.gid) and not c.konferansta:
        logger.error(
            "SIP {}: Asterisk ses bağlantısı {} sn içinde gelmedi (websocket_client.conf / SERA_ASTERISK_TOKEN?)",
            c.gid[:8],
            SES_BAGLANMA_SN,
        )
        await GERI.guncelle(c.gid, hata="Asterisk'ten SERA'ya ses bağlantısı kurulamadı")
        c.bitti = True
        await ARI.sessiz("DELETE", f"/channels/{c.tid}")


async def _trunk_kapandi(c: SipCagri, sebep: int, sebep_metni: str) -> None:
    CAGRILAR.pop(c.gid, None)
    if c.cevap is None:
        sonuc = _SONUC.get(sebep, "basarisiz")
        logger.info("☎️  SIP araması {} açılmadı: {} ({} {})", c.gid[:8], sonuc, sebep, sebep_metni)
        await GERI.guncelle(
            c.gid,
            arama_sonucu=sonuc,
            twilio_sure_sn=0,
            **({"hata": f"SIP {sebep} {sebep_metni}"[:500]} if sonuc == "basarisiz" else {}),
        )
        await GERI.sonuclandir(c.gid)
        return
    sure = math.ceil(time.monotonic() - c.cevap)
    logger.info(
        "☎️  SIP araması {} kapandı: {} sn, {} ({} {})",
        c.gid[:8],
        sure,
        "SERA kapattı"
        if c.bitti
        else ("kriz hattında" if c.konferansta else "karşı taraf / operatör kapattı"),
        sebep,
        sebep_metni,
    )
    if not c.bitti:  # karşı taraf kapattı (SERA kapatmadı)
        await GERI.guncelle(c.gid, twilio_sure_sn=sure)
    if c.konferansta:
        await GERI.guncelle(c.gid, katilim="ayrildi")
        await GERI.kriz_olay(c.gid, "ayrildi")
        await _bos_konferansi_kapat(c)
    await ARI.sessiz("DELETE", f"/channels/{c.mid}")
    await ARI.sessiz("DELETE", f"/bridges/{c.bid}")
    if not GERI.ses_baglandi(c.gid):
        await GERI.sonuclandir(c.gid)  # SERA görüşmesi yoktu (doğrudan bağlanma): kaydı burada kapat


async def konferansa_al(c: SipCagri) -> None:
    kopru = konferans_kopru(c.kriz_oda or "")
    try:
        await ARI.istek("GET", f"/bridges/{kopru}")
    except AriHatasi as e:
        if e.durum != 404:
            raise
        await ARI.istek("POST", f"/bridges/{kopru}", type="mixing", name=kopru)
    await ARI.sessiz("POST", f"/bridges/{c.bid}/removeChannel", channel=c.tid)
    await ARI.istek("POST", f"/bridges/{kopru}/addChannel", channel=c.tid)
    c.konferansta = True
    await _konferans_sessizligi(kopru)
    await GERI.guncelle(c.gid, katilim="katildi", konferans_sid=kopru)
    await GERI.kriz_olay(c.gid, "katildi")
    logger.info("🆘 SIP: {} kriz hattına ({}) bağlandı", c.gid[:8], kopru)


SESSIZLIK_SINIFI = "sera-sessiz"  # Asterisk musiconhold.conf: duyulmayan sessizlik


async def _konferans_sessizligi(kopru: str, giden: str | None = None) -> None:
    """Kriz hattında tek kişi kalınca köprüye sessizlik akışı çalınır: hatta ses (RTP) gitmezse operatör
    hattı ölü sayıp kapatabiliyor. İki ve daha fazla kişide durdurulur. Boş köprü kapatılır."""
    try:
        k = await ARI.istek("GET", f"/bridges/{kopru}")
    except Exception:
        return
    kalan = [x for x in (k or {}).get("channels", []) if x != giden]
    if not kalan:
        await ARI.sessiz("DELETE", f"/bridges/{kopru}")
    elif len(kalan) == 1:
        await ARI.sessiz("POST", f"/bridges/{kopru}/moh", mohClass=SESSIZLIK_SINIFI)
    else:
        await ARI.sessiz("DELETE", f"/bridges/{kopru}/moh")


async def _bos_konferansi_kapat(c: SipCagri) -> None:
    await _konferans_sessizligi(konferans_kopru(c.kriz_oda or ""), giden=c.tid)


async def gorusme_bitti(gid: str, kriz_durum: dict) -> None:
    """SERA görüşmesi bitti: kriz hattına bağlanmayı kabul ettiyse konferansa al, değilse telefonu kapat."""
    c = CAGRILAR.get(gid)
    if not c or c.ek.get("bitti_islendi"):
        return
    c.ek["bitti_islendi"] = True
    await asyncio.sleep(0.4)  # son cümlenin Asterisk'teki tamponu çalınsın
    if c.kriz_oda and kriz_durum.get("baglan"):
        try:
            await konferansa_al(c)
        except Exception as e:
            logger.error("SIP: kriz hattına alınamadı {}: {}", gid[:8], e)
            kriz_durum["baglan"] = False
    if not c.konferansta:
        c.bitti = True
        if c.cevap is not None and GERI:
            await GERI.guncelle(gid, twilio_sure_sn=math.ceil(time.monotonic() - c.cevap))
        await ARI.sessiz("DELETE", f"/channels/{c.tid}")
    await ARI.sessiz("DELETE", f"/channels/{c.mid}")
    await ARI.sessiz("DELETE", f"/bridges/{c.bid}")


async def hat_islemi(gid: str, islem: str) -> None:
    """Kriz hattındaki kişi: sessiz | sesli | cikar."""
    tid = f"sera-{gid}-t"
    if islem == "sessiz":
        await ARI.istek("POST", f"/channels/{tid}/mute", direction="in")
    elif islem == "sesli":
        await ARI.istek("DELETE", f"/channels/{tid}/mute", direction="in")
    else:
        await ARI.istek("DELETE", f"/channels/{tid}")


def gid_coz(kanal_kimligi: str) -> str | None:
    m = _KANAL_KIMLIGI.match(kanal_kimligi or "")
    return m["gid"] if m and m["rol"] == "m" else None


# ---------------------------------------------------------------- ses (chan_websocket)


def kontrol_mesaji(metin: str) -> dict[str, Any]:
    """chan_websocket kontrol mesajı: JSON ya da düz metin ("MEDIA_START channel_id:x format:slin ...")."""
    metin = metin.strip()
    if metin.startswith("{"):
        try:
            v = json.loads(metin)
            return {**v, "event": v.get("event") or v.get("type") or v.get("command")}
        except ValueError:
            return {}
    parcalar = metin.split()
    if not parcalar:
        return {}
    sonuc: dict[str, Any] = {"event": parcalar[0]}
    for p in parcalar[1:]:
        if ":" in p:
            k, v = p.split(":", 1)
            sonuc[k] = v
    return sonuc


class AsteriskSerializer(FrameSerializer):
    """chan_websocket ses protokolü: ikili mesajlar ham slin ses, metin mesajları kontrol komutları."""

    def __init__(self, hiz: int = SES_HIZI, bitince: Callable[[], Awaitable[None]] | None = None):
        """bitince: konuşma bittiği anda (analizi beklemeden) çağrılır: kriz hattına al ya da telefonu kapat."""
        super().__init__(FrameSerializer.InputParams(audio_in_sample_rate=hiz, audio_out_sample_rate=hiz))
        self._kapatildi = False
        self._bitince = bitince
        self._hiz = hiz
        # Asterisk gönderilen sesi kendi kuyruğunda gerçek zamanlı çalar; HANGUP gelince kuyrukta
        # kalan ses çalınmadan atılır. Kuyruğun ne zaman boşalacağını tahmin edip kapatmayı geciktiririz.
        self._calma_bitisi = 0.0

    def kalan_ses_sn(self) -> float:
        """Asterisk'in kuyruğunda henüz çalınmamış sesin tahmini süresi (saniye)."""
        return max(0.0, self._calma_bitisi - time.monotonic())

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, (EndFrame, CancelFrame)):
            if self._kapatildi:
                return None
            self._kapatildi = True
            if isinstance(frame, EndFrame):
                # Son cümle (veda) Asterisk'te çalınıp bitsin; yoksa kişi hiçbir şey duymadan hat kapanır
                bekle = min(self.kalan_ses_sn() + KAPATMA_PAYI_SN, KAPATMA_EN_COK_SN)
                logger.info("SIP: kapatmadan önce {:.1f} sn ses çalınması bekleniyor", bekle)
                await asyncio.sleep(bekle)
            if self._bitince:
                asyncio.create_task(self._bitince())
            return "HANGUP"
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            self._calma_bitisi = 0.0  # FLUSH_MEDIA kuyruğu boşaltır
            return "FLUSH_MEDIA"
        if isinstance(frame, AudioRawFrame):
            veri = await self._resample_audio_out(frame)
            if veri:
                sure = len(veri) / (self._hiz * 2)  # slin: örnek başına 2 bayt
                self._calma_bitisi = max(self._calma_bitisi, time.monotonic()) + sure
            return veri or None
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)):
            ses = await self._resample_audio_in(bytes(data))
            if not ses:
                return None
            return InputAudioRawFrame(audio=ses, num_channels=1, sample_rate=self._sample_rate)
        olay = kontrol_mesaji(data)
        ad = olay.get("event")
        if ad == "ERROR":
            logger.warning("Asterisk ses hatası: {}", str(data)[:300])
        elif ad in ("MEDIA_XOFF", "MEDIA_XON"):
            logger.info("Asterisk ses kuyruğu: {} (kalan tahmini {:.1f} sn)", ad, self.kalan_ses_sn())
        if ad == "DTMF_END" and olay.get("digit"):
            try:
                return InputDTMFFrame(KeypadEntry(str(olay["digit"])))
            except ValueError:
                return None
        return None


# ---------------------------------------------------------------- eşitleyici uçları (Asterisk container'ı)

yonlendirici = APIRouter(prefix="/api/v1/asterisk")


def _esitleyici(request: Request) -> None:
    if not asterisk_tokeni():
        raise HTTPException(status_code=503, detail="SERA_ASTERISK_TOKEN ayarlı değil")
    baslik = request.headers.get("authorization", "")
    if not (baslik.startswith("Bearer ") and token_dogru(baslik[7:].strip())):
        raise HTTPException(status_code=401, detail="Geçersiz anahtar")


@yonlendirici.get("/yapilandirma", response_class=PlainTextResponse, dependencies=[Depends(_esitleyici)])
async def yapilandirma_ver(s: AsyncSession = Depends(oturum_al)) -> str:
    return await yapilandirma(s)


class DurumRaporu(BaseModel):
    surum: str | None = None
    trunklar: list[str] = []
    kayitlar: dict[str, str] = {}
    erisim: dict[str, str] = {}


@yonlendirici.post("/durum", status_code=204, dependencies=[Depends(_esitleyici)])
async def durum_al(r: DurumRaporu) -> None:
    onceki = dict(DURUM.get("kayitlar") or {})
    DURUM.clear()
    DURUM.update(r.model_dump() | {"zaman": time.time()})
    for ad, durum in r.kayitlar.items():
        if onceki.get(ad) != durum:
            logger.info("☎️  SIP kaydı {}: {}", ad, durum)
