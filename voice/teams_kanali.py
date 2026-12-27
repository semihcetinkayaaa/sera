"""Microsoft Teams kanalı: Teams'te bir SERA agent'ı ile yazışma (Azure Bot / Bot Connector üzerinden).

Slack'ten farkı: Microsoft mesajları SERA'ya gönderir (dışarı açık HTTPS adresi gerekir):
    POST {SERA_PUBLIC_URL}/api/teams/{kanal_id}/mesajlar

- Gelen her istek imzalı bir JWT taşır; imza Microsoft'un yayımladığı anahtarlarla, hedef (aud) bu kanalın
  uygulama kimliğiyle, yayımlayan (iss) Bot Framework ile ve serviceUrl iddiası mesajdakiyle doğrulanır.
  Doğrulanmayan mesaja cevap verilmez ve serviceUrl'e asla token gönderilmez.
- Yalnızca kanalın kiracısından (tenant) gelen Teams mesajları kabul edilir (tek kiracılı bot).
- Kanalda @SERA diye etiketlenince (Teams kanal mesajlarını bota yalnızca etiketlenince iletir) ya da özel
  sohbette cevap verir; kanal mesajında konuşma o gönderinin yanıt dizisinde sürer.
- Yalnızca izinli ekip / kanal / grup sohbetlerinde ve izinli kişilere cevap verir (Slack'teki kurallar).
- İsteğe bağlı: Azure portalındaki "Web Sohbetinde Test Et" mesajlarına da cevap verir (kurulum testi).
- Konuşma geçmişi Geçmiş kaydının dökümünden okunur; özel sohbette 60 dk sessizlikten sonra yeni kayıt açılır.
"""

import asyncio
import hashlib
import html
import io
import json
import os
import re
import struct
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request, Response
from loguru import logger
from sqlalchemy import select

import metrikler
import yazisma
from db import Arama, Kanal, OturumYapici, simdi, utc
from mcp_yonetimi import coz

GECMIS_SINIRI = 40  # geçmişten okunacak en fazla mesaj
SESSIZLIK_DK = 60  # özel / grup sohbette bu kadar sessizlikten sonra yeni Geçmiş kaydı
BOT_ISSUER = "https://api.botframework.com"
OPENID_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
GIRIS_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
KAPSAM = "https://api.botframework.com/.default"
SAAT_PAYI = 300  # JWT saat farkı payı (sn)
TEAMS_NOTU = """

BU GÖRÜŞME MICROSOFT TEAMS'TE, YAZILI:
- Sesli konuşma kurallarını (kısa sözlü cümle, rakam okuma, "alo" vb.) uygulama; yazılı, net cevap ver.
- Markdown kullan: **kalın**, _italik_, `kod`, madde için "- ". Başlık (#) ve tablo kullanma.
- Cevaplar kısa olsun; gerekiyorsa birkaç madde. Bilmediğini uydurma, araçlarınla kontrol et.
- Görüşmeyi bitirme, telefonu kapatma ya da kriz hattına bağlama gibi telefon araçların burada yok.
- Değişiklik yapan bir aracı (nöbet devretme, arıza açma vb.) kullanmadan önce kullanıcıdan açık onay iste."""
RET = "Bu kanalda ya da sizin için yetkim yok. Yöneticinizden SERA panelinde izin isteyin."

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

yonlendirici = APIRouter()


def _openid_url() -> str:
    return os.getenv("TEAMS_OPENID_URL") or OPENID_URL  # yalnızca testte (sahte Microsoft) değişir


def _giris_url(tenant: str) -> str:
    return (os.getenv("TEAMS_GIRIS_URL") or GIRIS_URL).replace("{tenant}", quote(tenant, safe=""))


def gizli_coz(k: Kanal) -> dict[str, str]:
    try:
        return json.loads(coz(k.gizli) or "{}")
    except ValueError:
        return {}


def mesaj_adresi(kanal_id: int) -> str:
    return f"{os.getenv('SERA_PUBLIC_URL', '').rstrip('/')}/api/teams/{kanal_id}/mesajlar"


# ---------------------------------------------------------------- gelen isteğin doğrulanması


class _Anahtarlar:
    """Bot Framework'ün imza anahtarları (OpenID belgesindeki jwks_uri). 24 saatte bir, bilinmeyen bir
    anahtar kimliği gelirse en çok dakikada bir yenilenir."""

    def __init__(self) -> None:
        self._anahtarlar: dict[str, tuple[Any, list[str]]] = {}
        self._zaman = 0.0
        self._kilit = asyncio.Lock()

    def _yenilenmeli(self, kid: str) -> bool:
        gecen = time.time() - self._zaman
        return gecen > 24 * 3600 or (kid not in self._anahtarlar and gecen > 60)

    async def getir(self, kid: str) -> tuple[Any, list[str]] | None:
        if self._yenilenmeli(kid):
            async with self._kilit:
                if self._yenilenmeli(kid):  # bekleyen başka istek yenilemiş olabilir
                    await self._yenile()
        return self._anahtarlar.get(kid)

    async def _yenile(self) -> None:
        async with httpx.AsyncClient(timeout=10) as h:
            meta = (await h.get(_openid_url())).raise_for_status().json()
            jwks = (await h.get(meta["jwks_uri"])).raise_for_status().json()
        yeni = {}
        for a in jwks.get("keys", []):
            try:
                yeni[a["kid"]] = (jwt.PyJWK(a, algorithm="RS256").key, list(a.get("endorsements") or []))
            except Exception:
                continue
        self._anahtarlar, self._zaman = yeni, time.time()

    def temizle(self) -> None:
        self._anahtarlar, self._zaman = {}, 0.0


ANAHTARLAR = _Anahtarlar()


class Reddedildi(Exception):
    pass


async def dogrula(yetki: str, app_id: str, aktivite: dict[str, Any]) -> dict[str, Any]:
    """Authorization başlığındaki Bot Framework JWT'sini doğrular; iddiaları döner. Hata: Reddedildi."""
    if not yetki.startswith("Bearer "):
        raise Reddedildi("Authorization başlığı yok")
    token = yetki[7:].strip()
    try:
        baslik = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise Reddedildi(f"JWT okunamadı: {e}") from None
    if baslik.get("alg") != "RS256" or not baslik.get("kid"):
        raise Reddedildi("JWT algoritması / anahtar kimliği geçersiz")
    try:
        bulunan = await ANAHTARLAR.getir(baslik["kid"])
    except Exception as e:
        raise Reddedildi(f"Microsoft imza anahtarları alınamadı: {type(e).__name__}") from None
    if not bulunan:
        raise Reddedildi("Bilinmeyen imza anahtarı")
    anahtar, onaylar = bulunan
    try:
        iddia = jwt.decode(
            token,
            key=anahtar,
            algorithms=["RS256"],
            audience=app_id,
            issuer=BOT_ISSUER,
            leeway=SAAT_PAYI,
            options={"require": ["exp", "iss", "aud"]},
        )
    except jwt.PyJWTError as e:
        raise Reddedildi(f"JWT geçersiz: {type(e).__name__}") from None
    kanal = aktivite.get("channelId") or ""
    if onaylar and kanal not in onaylar:
        raise Reddedildi(f"İmza anahtarı bu kanal için onaylı değil: {kanal}")
    if (iddia.get("serviceUrl") or "").rstrip("/") != (aktivite.get("serviceUrl") or "").rstrip("/"):
        raise Reddedildi("serviceUrl iddiası mesajdakiyle uyuşmuyor")
    return iddia


# ---------------------------------------------------------------- Microsoft'a giden istekler


def giris_hatasi(govde: dict[str, Any], durum: int) -> str:
    """Entra ID token hatasını okunur hale getirir (AADSTS kodlarına göre)."""
    aciklama = str(govde.get("error_description") or govde.get("error") or f"HTTP {durum}")
    kod = re.search(r"AADSTS(\d+)", aciklama)
    bilinen = {
        "700016": "Uygulama (istemci) kimliği bu kiracıda bulunamadı: kimlikleri kontrol edin",
        "7000215": "İstemci gizli anahtarı (secret) hatalı: secret'ın Value alanını girin",
        "7000222": "İstemci gizli anahtarının süresi dolmuş: yeni bir secret oluşturun",
        "90002": "Kiracı (tenant) bulunamadı: Dizin (kiracı) kimliğini kontrol edin",
        "900023": "Kiracı (tenant) kimliği geçersiz",
        "50034": "Kiracı bulunamadı",
    }
    if kod and kod.group(1) in bilinen:
        return bilinen[kod.group(1)]
    return f"Microsoft girişi başarısız: {aciklama.splitlines()[0][:200]}"


@dataclass
class _Token:
    deger: str = ""
    bitis: float = 0.0


async def bot_tokeni(app_id: str, tenant: str, sifre: str, onbellek: _Token | None = None) -> str:
    """İstemci kimlik bilgileriyle Bot Connector'a erişim token'ı (tek kiracılı bot: kendi kiracısından)."""
    if onbellek and onbellek.deger and onbellek.bitis - 120 > time.time():
        return onbellek.deger
    async with httpx.AsyncClient(timeout=15) as h:
        r = await h.post(
            _giris_url(tenant),
            data={
                "grant_type": "client_credentials",
                "client_id": app_id,
                "client_secret": sifre,
                "scope": KAPSAM,
            },
        )
    try:
        govde = r.json()
    except ValueError:
        govde = {}
    if r.status_code != 200 or not govde.get("access_token"):
        raise RuntimeError(giris_hatasi(govde, r.status_code))
    if onbellek is not None:
        onbellek.deger, onbellek.bitis = (
            govde["access_token"],
            time.time() + int(govde.get("expires_in") or 3600),
        )
    return govde["access_token"]


def _png(boyut: int, renk: tuple[int, int, int, int], kenar: int = 0) -> bytes:
    """Tek renkli kare PNG (Teams uygulama simgeleri; kenar > 0: içi saydam çerçeve)."""
    satirlar = b""
    for y in range(boyut):
        satir = b"\x00"
        for x in range(boyut):
            ic = kenar and kenar <= x < boyut - kenar and kenar <= y < boyut - kenar
            satir += bytes((0, 0, 0, 0) if ic else renk)
        satirlar += satir

    def parca(tur: bytes, veri: bytes) -> bytes:
        return (
            struct.pack(">I", len(veri)) + tur + veri + struct.pack(">I", zlib.crc32(tur + veri) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + parca(b"IHDR", struct.pack(">IIBBBBB", boyut, boyut, 8, 6, 0, 0, 0))
        + parca(b"IDAT", zlib.compress(satirlar, 9))
        + parca(b"IEND", b"")
    )


def uygulama_paketi(k: Kanal, kisa_ad: str = "SERA") -> bytes:
    """Teams yöneticisinin yükleyeceği uygulama paketi (manifest.json + simgeler, zip)."""
    ay = k.ayarlar or {}
    adres = os.getenv("SERA_PUBLIC_URL", "").rstrip("/")
    alan = re.sub(r"^https?://", "", adres).split("/")[0]
    manifest = {
        "$schema": "https://developer.microsoft.com/json-schemas/teams/v1.19/MicrosoftTeams.schema.json",
        "manifestVersion": "1.19",
        "version": "1.0.0",
        "id": ay.get("app_id"),
        "developer": {
            "name": "SERA",
            "websiteUrl": adres,
            "privacyUrl": adres,
            "termsOfUseUrl": adres,
        },
        "name": {"short": kisa_ad[:30], "full": f"{kisa_ad} — operasyon asistanı"[:100]},
        "description": {
            "short": "Alarmlar, nöbet ve sistem durumu için SERA asistanı."[:80],
            "full": (
                "SERA'ya özel sohbetten yazın ya da kanalda @SERA diye etiketleyin. SERA, yöneticinizin "
                "izin verdiği araçlarla (izleme, nöbet, bilgi tabanı) cevap verir."
            ),
        },
        "icons": {"color": "color.png", "outline": "outline.png"},
        "accentColor": "#4F46E5",
        "bots": [
            {
                "botId": ay.get("app_id"),
                "scopes": ["personal", "team", "groupChat"],
                "supportsFiles": False,
                "isNotificationOnly": False,
            }
        ],
        "permissions": ["identity", "messageTeamMembers"],
        "validDomains": [alan] if alan else [],
    }
    tampon = io.BytesIO()
    with zipfile.ZipFile(tampon, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        z.writestr("color.png", _png(192, (79, 70, 229, 255)))
        z.writestr("outline.png", _png(32, (255, 255, 255, 255), kenar=4))
    return tampon.getvalue()


# ---------------------------------------------------------------- bir Teams kanalının çalışma hali


def _oda(konusma: str) -> str:
    return "teams:" + hashlib.sha256(konusma.encode()).hexdigest()[:40]


def temiz_metin(a: dict[str, Any]) -> str:
    """Mesajdan bot etiketini (<at>SERA</at>) ve HTML'i ayıklar."""
    metin = a.get("text") or ""
    bot = (a.get("recipient") or {}).get("id")
    for e in a.get("entities") or []:
        if e.get("type") == "mention" and (e.get("mentioned") or {}).get("id") == bot and e.get("text"):
            metin = metin.replace(e["text"], " ")
    metin = re.sub(r"<at>.*?</at>", " ", metin)
    metin = re.sub(r"<br\s*/?>|</p>", "\n", metin, flags=re.I)
    metin = html.unescape(re.sub(r"<[^>]+>", "", metin))
    return re.sub(r"[ \t]+", " ", metin).strip()


@dataclass
class TeamsKanali:
    kanal_id: int
    ad: str
    app_id: str
    tenant: str
    sifre: str
    agent_id: int
    izinli_kanallar: list[str]
    izinli_kisiler: list[str]
    web_chat: bool = False
    _token: _Token = field(default_factory=_Token)
    _kilitler: dict[str, asyncio.Lock] = field(default_factory=dict)
    _gorusmeler: dict[str, tuple[str, float]] = field(default_factory=dict)  # konuşma → (Arama id, son)
    _kisiler: dict[str, tuple[set[str], float]] = field(default_factory=dict)  # from.id → (adlar, zaman)

    @classmethod
    def satirdan(cls, k: Kanal) -> "TeamsKanali | None":
        g, ay = gizli_coz(k), k.ayarlar or {}
        if not (g.get("sifre") and ay.get("app_id") and ay.get("tenant_id") and ay.get("agent_id")):
            return None
        return cls(
            kanal_id=k.id,
            ad=k.ad,
            app_id=ay["app_id"],
            tenant=ay["tenant_id"],
            sifre=g["sifre"],
            agent_id=int(ay["agent_id"]),
            izinli_kanallar=[x.lower() for x in ay.get("izinli_kanallar") or []],
            izinli_kisiler=[x.lower() for x in ay.get("izinli_kisiler") or []],
            web_chat=bool(ay.get("web_chat")),
        )

    def imza(self) -> str:
        return json.dumps(
            [
                self.app_id,
                self.tenant,
                self.sifre,
                self.agent_id,
                self.izinli_kanallar,
                self.izinli_kisiler,
                self.web_chat,
            ]
        )

    # ------------------------------------------------------------ Bot Connector

    async def _istek(
        self, a: dict[str, Any], yol: str, govde: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        token = await bot_tokeni(self.app_id, self.tenant, self.sifre, self._token)
        url = a["serviceUrl"].rstrip("/") + yol
        async with httpx.AsyncClient(timeout=20) as h:
            r = await (
                h.post(url, json=govde, headers={"Authorization": f"Bearer {token}"})
                if govde is not None
                else h.get(url, headers={"Authorization": f"Bearer {token}"})
            )
        if r.status_code >= 400:
            raise RuntimeError(f"Bot Connector {r.status_code}: {r.text[:200]}")
        try:
            return r.json()
        except ValueError:
            return {}

    def _yol(self, a: dict[str, Any], cevap: bool = True) -> str:
        yol = f"/v3/conversations/{quote(a['conversation']['id'], safe='')}/activities"
        return yol + (f"/{quote(a['id'], safe='')}" if cevap and a.get("id") else "")

    async def yaz(self, a: dict[str, Any], metin: str) -> None:
        govde = {
            "type": "message",
            "text": metin[:20000],
            "textFormat": "markdown",
            "replyToId": a.get("id"),
            "from": a.get("recipient"),
            "recipient": a.get("from"),
            "conversation": a.get("conversation"),
        }
        try:
            await self._istek(a, self._yol(a), govde)
        except Exception as e:
            logger.error("Teams mesajı gönderilemedi ({}): {}", self.ad, e)

    async def yaziyor(self, a: dict[str, Any]) -> None:
        try:
            await self._istek(a, self._yol(a, cevap=False), {"type": "typing", "from": a.get("recipient")})
        except Exception:
            pass

    async def _kisi_adlari(self, a: dict[str, Any]) -> set[str]:
        """Yazan kişinin e-posta / UPN'i (izin listesinde e-posta varsa; 1 saat önbellek)."""
        kimlik = (a.get("from") or {}).get("id") or ""
        onceki = self._kisiler.get(kimlik)
        if onceki and time.time() - onceki[1] < 3600:
            return onceki[0]
        adlar: set[str] = set()
        try:
            uye = await self._istek(
                a,
                f"/v3/conversations/{quote(a['conversation']['id'], safe='')}"
                f"/members/{quote(kimlik, safe='')}",
            )
            adlar = {str(uye[x]).lower() for x in ("email", "userPrincipalName") if uye.get(x)}
        except Exception as e:
            logger.warning("Teams {}: kişi bilgisi alınamadı: {}", self.ad, e)
        self._kisiler[kimlik] = (adlar, time.time())
        return adlar

    # ------------------------------------------------------------ izinler

    def _kiraci(self, a: dict[str, Any]) -> str:
        cd = a.get("channelData") or {}
        return str(
            (cd.get("tenant") or {}).get("id") or (a.get("conversation") or {}).get("tenantId") or ""
        ).lower()

    def _kanal_kimlikleri(self, a: dict[str, Any]) -> set[str]:
        cd, konusma = a.get("channelData") or {}, (a.get("conversation") or {}).get("id") or ""
        ids = {
            (cd.get("channel") or {}).get("id"),
            (cd.get("team") or {}).get("id"),
            (cd.get("team") or {}).get("aadGroupId"),
            konusma.split(";")[0],
        }
        return {str(x).lower() for x in ids if x}

    async def izinli_mi(self, a: dict[str, Any]) -> bool:
        tur = (a.get("conversation") or {}).get("conversationType") or "personal"
        if tur != "personal" and not (self._kanal_kimlikleri(a) & set(self.izinli_kanallar)):
            return False
        if tur != "personal" and not self.izinli_kisiler:
            return True  # izinli kanaldaki herkes
        aad = str((a.get("from") or {}).get("aadObjectId") or "").lower()
        if aad and aad in self.izinli_kisiler:
            return True
        if any("@" in x for x in self.izinli_kisiler):
            return bool(await self._kisi_adlari(a) & set(self.izinli_kisiler))
        return False

    # ------------------------------------------------------------ mesaj

    async def isle(self, a: dict[str, Any]) -> None:
        try:
            if a.get("type") != "message":
                return
            kanal_turu = a.get("channelId")
            web = kanal_turu == "webchat"
            if web and not self.web_chat:
                logger.info("Teams {}: Web Chat test mesajı (kapalı) yok sayıldı", self.ad)
                return
            if not web:
                if kanal_turu != "msteams":
                    logger.info("Teams {}: desteklenmeyen kanal {} yok sayıldı", self.ad, kanal_turu)
                    return
                if self._kiraci(a) != self.tenant.lower():
                    logger.warning("Teams {}: başka kiracıdan mesaj reddedildi", self.ad)
                    metrikler.yazili_mesaj("teams", self.ad, "reddedildi")
                    return
            metin = temiz_metin(a)
            if not metin:
                return
            if not web and not await self.izinli_mi(a):
                logger.info(
                    "Teams {}: izin yok ({})", self.ad, (a.get("conversation") or {}).get("conversationType")
                )
                metrikler.yazili_mesaj("teams", self.ad, "reddedildi")
                await self.yaz(a, RET)
                return
            await self._cevapla(a, metin, web)
        except Exception as e:
            logger.exception("Teams mesajı işlenemedi: {}", e)

    async def _gorusme(self, konusma: str, personal: bool) -> str | None:
        """Bu konuşmanın süren Geçmiş kaydı (özel / grup sohbette sessizlikten sonra yeni kayıt)."""
        bellek = self._gorusmeler.get(konusma)
        if bellek is None:
            async with OturumYapici() as s:
                a = await s.scalar(
                    select(Arama)
                    .where(
                        Arama.kaynak == "teams", Arama.kanal_id == self.kanal_id, Arama.oda == _oda(konusma)
                    )
                    .order_by(Arama.olusturma.desc())
                    .limit(1)
                )
            if not a:
                return None
            bellek = (a.id, utc(a.bitis or a.olusturma).timestamp())
            self._gorusmeler[konusma] = bellek
        if personal and time.time() - bellek[1] > SESSIZLIK_DK * 60:
            return None
        return bellek[0]

    async def _gecmis(self, arama_id: str | None) -> list[dict[str, Any]]:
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

    async def _cevapla(self, a: dict[str, Any], metin: str, web: bool) -> None:
        konusma = a["conversation"]["id"]
        tur = a["conversation"].get("conversationType") or "personal"
        kilit = self._kilitler.setdefault(konusma, asyncio.Lock())
        async with kilit:
            await self.yaziyor(a)
            t0 = time.monotonic()
            arama_id = await self._gorusme(konusma, personal=tur != "channel")
            try:
                cevap, ozet = await yazisma.yazili_cevap(
                    self.agent_id, await self._gecmis(arama_id), metin, TEAMS_NOTU, "teams_llm", "Teams"
                )
                metrikler.yazili_mesaj("teams", self.ad, "cevaplandi", time.monotonic() - t0)
                metrikler.yazili_ozet("teams", ozet)
            except Exception as e:
                metrikler.yazili_mesaj("teams", self.ad, "hata")
                logger.exception("Teams cevabı üretilemedi: {}", e)
                cevap, ozet = (
                    "Şu an cevap veremiyorum, bir hata oluştu. Biraz sonra tekrar dener misiniz?",
                    None,
                )
            await self.yaz(a, cevap)
            if ozet:
                etiket = {
                    "personal": "Teams · özel",
                    "groupChat": "Teams · grup",
                    "channel": "Teams · kanal",
                }.get(tur, "Teams")
                if web:
                    etiket = "Teams · Web Chat testi"
                yeni_id = await yazisma.gorusme_kaydet(
                    arama_id,
                    kaynak="teams",
                    etiket=etiket,
                    kanal_id=self.kanal_id,
                    kanal_adi=self.ad,
                    soru=metin,
                    cevap=cevap,
                    ozet=ozet,
                    oda=_oda(konusma),
                )
                self._gorusmeler[konusma] = (yeni_id, time.time())


# ---------------------------------------------------------------- kanallar (bellekte, panelden güncellenir)

KANALLAR: dict[int, TeamsKanali] = {}
_KILIT = asyncio.Lock()


async def kanal_getir(kid: int) -> TeamsKanali | None:
    """Aktif Teams kanalı; panelde değiştiyse yeniden kurulur (sohbet önbellekleri korunmaz)."""
    async with _KILIT:
        async with OturumYapici() as s:
            k = await s.get(Kanal, kid)
        if not k or k.tur != "teams" or not k.aktif:
            KANALLAR.pop(kid, None)
            return None
        yeni = TeamsKanali.satirdan(k)
        if yeni is None:
            KANALLAR.pop(kid, None)
            return None
        eski = KANALLAR.get(kid)
        if eski and eski.imza() == yeni.imza():
            eski.ad = yeni.ad
            return eski
        KANALLAR[kid] = yeni
        return yeni


_GOREVLER: set[asyncio.Task] = set()


@yonlendirici.post("/api/teams/{kid}/mesajlar", include_in_schema=False)
async def teams_mesaji(kid: int, request: Request) -> Response:
    """Bot Connector'ın gönderdiği aktivite. Doğrulanınca hemen 200 döner; cevap arkada üretilir."""
    try:
        aktivite = json.loads(await request.body())
        assert isinstance(aktivite, dict) and aktivite.get("serviceUrl") and aktivite.get("conversation")
    except Exception:
        raise HTTPException(status_code=400, detail="Geçersiz aktivite") from None
    kanal = await kanal_getir(kid)
    if not kanal:
        raise HTTPException(status_code=404, detail="Teams kanalı yok")
    try:
        await dogrula(request.headers.get("authorization", ""), kanal.app_id, aktivite)
    except Reddedildi as e:
        logger.warning("Teams {}: doğrulanmayan istek reddedildi: {}", kanal.ad, e)
        metrikler.yazili_mesaj("teams", kanal.ad, "dogrulanmadi")
        raise HTTPException(status_code=401, detail="Yetkisiz") from None
    logger.info(
        "💬 Teams olayı ({}): {} {} ",
        kanal.ad,
        aktivite.get("type"),
        (aktivite.get("conversation") or {}).get("conversationType"),
    )
    g = asyncio.create_task(kanal.isle(aktivite))
    _GOREVLER.add(g)
    g.add_done_callback(_GOREVLER.discard)
    return Response(status_code=200)


async def baglanti_testi(k: Kanal) -> None:
    """Uygulama kimliği, kiracı ve secret'ı Microsoft'ta dener (token alınabiliyor mu)."""
    g, ay = gizli_coz(k), k.ayarlar or {}
    bilgi: dict[str, Any] = {"mesaj_adresi": mesaj_adresi(k.id)}
    sorun = None
    try:
        await bot_tokeni(ay.get("app_id", ""), ay.get("tenant_id", ""), g.get("sifre", ""))
    except RuntimeError as e:
        sorun = str(e)
    except Exception as e:
        sorun = f"Microsoft'a bağlanılamadı: {type(e).__name__}: {e}"
    if not sorun and not os.getenv("SERA_PUBLIC_URL", "").startswith("https://"):
        sorun = "SERA_PUBLIC_URL https:// ile başlamalı: Teams yalnızca HTTPS adrese mesaj gönderir"
    if (
        not sorun
        and not ay.get("izinli_kanallar")
        and not ay.get("izinli_kisiler")
        and not ay.get("web_chat")
    ):
        sorun = "İzinli ekip/kanal ya da kişi yok: SERA kimseye cevap vermez"
    KANALLAR.pop(k.id, None)  # bir sonraki mesajda yeni ayarlarla kurulur
    k.durum = "hata" if sorun else "bagli"
    k.hata = str(sorun)[:500] if sorun else None
    k.bilgi = bilgi
    k.son_test = simdi()
