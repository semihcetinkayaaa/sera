"""Kanallar: SERA'nın görüşme yaptığı dış hatlar. Türler: telefon — Twilio, telefon — SIP trunk (Asterisk),
yazışma — Slack, yazışma — Microsoft Teams.

Twilio hesabı (Account SID + Auth Token) ve arayan numara panelden eklenir; Auth Token veritabanında
şifreli tutulur (mcp_yonetimi ile aynı anahtar: SERA_GIZLI_ANAHTAR). Varsayılan kanal yoktur: her arama
isteği kanal_id gönderir. Ortam değişkenleri (TWILIO_*) yalnızca ilk kurulumda bir kez kanala aktarılır.
SIP trunk kanalında operatör bilgileri (sunucu, kullanıcı, şifre) Asterisk'e asterisk_sip modülü üzerinden
aktarılır; şifre aynı şekilde şifreli saklanır.
"""

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from loguru import logger
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client as TwilioClient

from db import Arama, Kanal, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik, yonetici
from mcp_yonetimi import coz, maske, sifrele

yonlendirici = APIRouter(prefix="/api/v1")

E164 = re.compile(r"^\+[1-9]\d{7,14}$")
ORTAM_ADI = "Twilio (Coolify ayarları)"


@dataclass(frozen=True)
class TelefonKanali:
    """Bir görüşmede kullanılacak kanal bilgileri (gizli değer çözülmüş; yalnızca bellekte).
    tur=twilio: account_sid + auth_token. tur=sip: auth_token = SIP şifresi, sip = sunucu ayarları."""

    id: int | None  # None: yalnızca içe aktarma sırasında
    ad: str
    account_sid: str
    auth_token: str
    numara: str
    telesekreter: bool
    calma_sn: int
    dakika_fiyati: float | None
    tur: str = "twilio"
    sip: dict[str, Any] = field(default_factory=dict)

    def istemci(self) -> TwilioClient:
        return TwilioClient(self.account_sid, self.auth_token)


def _ortam(ad: str, varsayilan: str = "") -> str:
    return (os.getenv(ad) or "").strip() or varsayilan


def _fiyat(deger: str) -> float | None:
    try:
        return float(deger) if deger else None
    except ValueError:
        return None


def ortam_kanali() -> TelefonKanali | None:
    sid, token, numara = _ortam("TWILIO_ACCOUNT_SID"), _ortam("TWILIO_AUTH_TOKEN"), _ortam("TWILIO_NUMARA")
    if not (sid and token and numara):
        return None
    return TelefonKanali(
        id=None,
        ad=ORTAM_ADI,
        account_sid=sid,
        auth_token=token,
        numara=numara,
        telesekreter=_ortam("TWILIO_AMD", "1") == "1",
        calma_sn=int(_ortam("CALMA_SN", "30")),
        dakika_fiyati=_fiyat(_ortam("FIYAT_TWILIO_DK")),
    )


def _calisma(k: Kanal) -> TelefonKanali | None:
    token = coz(k.gizli)
    ay = k.ayarlar or {}
    if k.tur == "sip":
        if k.gizli and token is None:
            return None  # şifre kayıtlı ama çözülemedi
        return TelefonKanali(
            id=k.id,
            ad=k.ad,
            account_sid="",
            auth_token=token or "",
            numara=ay.get("numara", ""),
            telesekreter=False,
            calma_sn=int(ay.get("calma_sn") or 30),
            dakika_fiyati=ay.get("dakika_fiyati"),
            tur="sip",
            sip={x: ay.get(x) for x in SIP_ALANLARI},
        )
    if not token:
        return None
    return TelefonKanali(
        id=k.id,
        ad=k.ad,
        account_sid=ay.get("account_sid", ""),
        auth_token=token,
        numara=ay.get("numara", ""),
        telesekreter=bool(ay.get("telesekreter", True)),
        calma_sn=int(ay.get("calma_sn") or 30),
        dakika_fiyati=ay.get("dakika_fiyati"),
    )


async def _kanal_var_mi(s: AsyncSession) -> bool:
    return bool(await s.scalar(select(Kanal.id).where(Kanal.tur == "twilio").limit(1)))


async def arama_kanali_sec(s: AsyncSession, kanal_id: int) -> TelefonKanali:
    """Yeni arama için istenen kanal (aktif olmalı). Varsayılan kanal yoktur."""
    k = await s.get(Kanal, kanal_id)
    if not k or k.tur not in KANAL_TURLERI:
        raise HTTPException(status_code=404, detail=f"Kanal bulunamadı (kanal_id={kanal_id})")
    if k.tur not in TELEFON_TURLERI:
        raise HTTPException(status_code=422, detail=f"{k.ad} bir telefon kanalı değil (kanal_id={kanal_id})")
    if not k.aktif:
        raise HTTPException(status_code=409, detail=f"{k.ad} kanalı kapalı")
    if not (c := _calisma(k)):
        raise HTTPException(
            status_code=503, detail=f"{k.ad}: gizli değer çözülemedi (anahtar değişmiş olabilir)"
        )
    if c.tur == "sip":
        import asterisk_sip

        asterisk_sip.hazir_mi()  # Asterisk bağlı değilse 503
    return c


async def kanal_getir(s: AsyncSession, kanal_id: int | None) -> TelefonKanali | None:
    """Süren ya da biten bir aramanın kanalı (geri çağrılar, telefonu kapatma, kriz hattı işlemleri)."""
    if kanal_id is not None and (k := await s.get(Kanal, kanal_id)):
        return _calisma(k)
    return None


async def imza_anahtarlari(s: AsyncSession) -> list[str]:
    """Twilio isteklerinin imzasını doğrulayabilecek tüm Auth Token'lar (her kanalın hesabı)."""
    sonuc = [t for k in await s.scalars(select(Kanal).where(Kanal.tur == "twilio")) if (t := coz(k.gizli))]
    return list(dict.fromkeys(sonuc))


async def ortamdan_icere_aktar(s: AsyncSession) -> None:
    """İlk kurulumda (hiç kanal yokken): Coolify'daki Twilio ayarlarını panele bir kanal olarak taşır.
    Bu bir yedek değildir; aktarılan kanal da diğerleri gibi kanal_id ile seçilir."""
    if await _kanal_var_mi(s) or not (c := ortam_kanali()):
        return
    try:
        gizli = sifrele(c.auth_token)
    except HTTPException:
        logger.error("Twilio kanalı içe aktarılamadı: şifreleme anahtarı yok")
        return
    s.add(
        Kanal(
            ad=ORTAM_ADI,
            tur="twilio",
            ayarlar={
                "account_sid": c.account_sid,
                "numara": c.numara,
                "telesekreter": c.telesekreter,
                "calma_sn": c.calma_sn,
                "dakika_fiyati": c.dakika_fiyati,
            },
            gizli=gizli,
            anahtar="ortam",
        )
    )
    await s.commit()
    logger.info("Twilio kanalı Coolify ayarlarından içe aktarıldı")


# ---------------------------------------------------------------- bağlantı testi


def _twilio_testi(sid: str, token: str, numara: str) -> dict[str, Any]:
    istemci = TwilioClient(sid, token)
    hesap = istemci.api.v2010.accounts(sid).fetch()
    numaralar = [n.phone_number for n in istemci.incoming_phone_numbers.list(limit=50)]
    dogrulanmis = [n.phone_number for n in istemci.outgoing_caller_ids.list(limit=50)]
    return {
        "hesap_adi": hesap.friendly_name,
        "hesap_durumu": hesap.status,  # active | suspended | closed
        "hesap_turu": hesap.type,  # Trial | Full
        "numaralar": numaralar,
        "numara_bulundu": numara in numaralar or numara in dogrulanmis,
    }


async def baglanti_testi(k: Kanal) -> None:
    """Kanalın bağlantısını dener; sonucu kanala yazar (durum: bagli | hata | bilinmiyor)."""
    if k.tur == "slack":
        import slack_kanali

        await slack_kanali.baglanti_testi(k)
        logger.info("Kanal {} testi: {}", k.ad, k.durum)
        return
    if k.tur == "widget":
        import widget_kanali

        await widget_kanali.baglanti_testi(k)
        logger.info("Kanal {} testi: {}", k.ad, k.durum)
        return
    if k.tur == "teams":
        import teams_kanali

        await teams_kanali.baglanti_testi(k)
        logger.info("Kanal {} testi: {}", k.ad, k.durum)
        return
    if k.tur == "sip":
        import asterisk_sip

        await asterisk_sip.baglanti_testi(k)
        k.son_test = simdi()
        logger.info("Kanal {} testi: {}", k.ad, k.durum)
        return
    c = _calisma(k)
    if not c:
        k.durum, k.hata = "hata", "Auth Token çözülemedi"
        return
    try:
        sonuc = await asyncio.wait_for(
            asyncio.to_thread(_twilio_testi, c.account_sid, c.auth_token, c.numara), 20
        )
    except TwilioRestException as e:
        neden = (
            "Account SID ya da Auth Token hatalı" if e.status == 401 else f"Twilio hatası {e.status}: {e.msg}"
        )
        k.durum, k.hata, k.bilgi = "hata", neden[:500], None
    except Exception as e:
        k.durum, k.hata, k.bilgi = "hata", f"Twilio'ya bağlanılamadı: {type(e).__name__}: {e}"[:500], None
    else:
        sorun = None
        if sonuc["hesap_durumu"] != "active":
            sorun = f"Twilio hesabı aktif değil ({sonuc['hesap_durumu']})"
        elif not sonuc["numara_bulundu"]:
            sorun = f"{c.numara} bu Twilio hesabında yok; arayan numara olarak kullanılamaz"
        k.durum, k.hata, k.bilgi = ("hata" if sorun else "bagli"), sorun, sonuc
    k.son_test = simdi()
    logger.info("Kanal {} testi: {}", k.ad, k.durum)


# ---------------------------------------------------------------- API


TELEFON_TURLERI = ("twilio", "sip")
YAZILI_TURLER = ("slack", "teams", "widget")
KANAL_TURLERI = (*TELEFON_TURLERI, *YAZILI_TURLER)
SLACK_ALANLARI = ("agent_id", "izinli_kanallar", "izinli_kisiler")
TEAMS_ALANLARI = ("app_id", "tenant_id", "agent_id", "izinli_kanallar", "izinli_kisiler", "web_chat")
_SLACK_HEDEF = re.compile(r"^(#?[a-z0-9._-]{1,80}|[CGUW][A-Z0-9]{6,20}|[^@\s]{1,64}@[^@\s]{1,190})$")
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_TEAMS_KANAL = re.compile(r"^19:[^\s;@]{1,200}@thread\.[a-z0-9]{1,20}$", re.I)
WIDGET_ALANLARI = (
    "mod",
    "agent_id",
    "izinli_alanlar",
    "baslik",
    "karsilama",
    "renk",
    "ekran_goruntusu",
    "sayfa_okuma",
    "ses",
    "ses_dk",
    "gunluk_sinir",
)
_ALAN = re.compile(
    r"^https?://(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:\d{1,5})?$"
)
_EPOSTA = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}$")
SIP_ALANLARI = ("sunucu", "port", "tasima", "kullanici", "kayit", "from_kullanici", "numara_bicimi", "codec")
_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$")
_SIP_KULLANICI = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")


class KanalGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    tur: Literal["twilio", "sip", "slack", "teams", "widget"] = "twilio"
    numara: str | None = None
    calma_sn: int = Field(default=30, ge=10, le=60)
    dakika_fiyati: float | None = Field(default=None, ge=0, le=5)
    aktif: bool = True
    # Twilio
    account_sid: str | None = None
    auth_token: str | None = Field(default=None, max_length=200, description="Boş: kayıtlı değer korunur")
    telesekreter: bool = True
    # SIP trunk
    sunucu: str | None = Field(default=None, description="Operatörün SIP sunucusu (alan adı ya da IP)")
    port: int = Field(default=5060, ge=1, le=65535)
    tasima: Literal["udp", "tcp"] = "udp"
    kullanici: str | None = Field(default=None, description="SIP kullanıcı adı (IP tabanlı trunk'ta boş)")
    sifre: str | None = Field(default=None, max_length=128, description="Boş: kayıtlı değer korunur")
    sifre_sil: bool = False
    kayit: bool = Field(default=True, description="Operatöre kayıt (REGISTER) olunsun mu")
    from_kullanici: str | None = Field(
        default=None, description="From başlığındaki kullanıcı (boş: kullanıcı adı)"
    )
    numara_bicimi: Literal["ulusal", "uluslararasi", "e164"] = "ulusal"
    codec: Literal["alaw", "ulaw", "alaw,ulaw"] = "alaw,ulaw"
    # Slack
    slack_bot_token: str | None = Field(
        default=None, max_length=300, description="xoxb-…; boş: kayıtlı korunur"
    )
    slack_app_token: str | None = Field(
        default=None, max_length=300, description="xapp-…; boş: kayıtlı korunur"
    )
    # Teams (Azure Bot, tek kiracılı)
    teams_app_id: str | None = Field(default=None, description="Uygulama (istemci) kimliği")
    teams_tenant_id: str | None = Field(default=None, description="Dizin (kiracı) kimliği")
    teams_sifre: str | None = Field(
        default=None, max_length=300, description="İstemci secret'ı; boş: korunur"
    )
    teams_web_chat: bool = Field(
        default=False, description="Azure 'Web Sohbetinde Test Et' mesajlarına cevap"
    )
    # Web sitesi widget'ı
    widget_mod: Literal["ic", "musteri"] = Field(
        default="musteri", description="ic: SERA girişi; musteri: açık"
    )
    widget_alanlar: list[str] = Field(
        default_factory=list, max_length=30, description="Gömülebileceği siteler (https://ornek.com)"
    )
    widget_baslik: str = Field(default="SERA", min_length=1, max_length=60)
    widget_karsilama: str = Field(default="Merhaba! Size nasıl yardımcı olabilirim?", max_length=300)
    widget_renk: str = Field(default="#4F46E5", pattern=r"^#[0-9a-fA-F]{6}$")
    widget_ekran: bool = Field(default=True, description="Ekran görüntüsü düğmesi")
    widget_sayfa_okuma: bool = Field(
        default=True, description="Sayfa yapısını okuma ve öğeleri sayfada işaretleme"
    )
    widget_ses: bool = Field(default=False, description="📞 Sesli görüşme (tarayıcı mikrofonuyla)")
    widget_ses_dk: int = Field(default=5, ge=1, le=30, description="Sesli görüşmenin en uzun süresi (dakika)")
    widget_gunluk_sinir: int = Field(default=300, ge=10, le=100000, description="Müşteri modu: günlük mesaj")
    widget_anahtar_yenile: bool = Field(
        default=False, description="Gömme anahtarını yenile (eski kod çalışmaz)"
    )
    # Slack, Teams ve widget
    agent_id: int | None = Field(default=None, description="Slack / Teams'te cevap verecek agent")
    izinli_kanallar: list[str] = Field(
        default_factory=list, max_length=50, description="Slack: #ad ya da C…; Teams: 19:… ya da ekip kimliği"
    )
    izinli_kisiler: list[str] = Field(
        default_factory=list, max_length=200, description="e-posta; Slack: U…, Teams: Entra nesne kimliği"
    )

    @field_validator("slack_bot_token", "slack_app_token")
    @classmethod
    def _slack_token(cls, v: str | None, info) -> str | None:
        v = (v or "").strip()
        if not v:
            return None
        onek = "xoxb-" if info.field_name == "slack_bot_token" else "xapp-"
        if not v.startswith(onek) or any(c.isspace() for c in v):
            raise ValueError(f"{'Bot' if onek == 'xoxb-' else 'App'} token {onek} ile başlamalı")
        return v

    @field_validator("izinli_kanallar", "izinli_kisiler")
    @classmethod
    def _liste(cls, v: list[str]) -> list[str]:
        from urllib.parse import unquote

        temiz = []
        for x in v:
            x = unquote(x.strip())  # Teams bağlantısından kopyalanan kimlik %3a / %40 içerir
            if x and x not in temiz:
                temiz.append(x)
        return temiz

    @field_validator("widget_alanlar")
    @classmethod
    def _widget_alanlar(cls, v: list[str]) -> list[str]:
        temiz = []
        for x in v:
            x = x.strip().lower().rstrip("/")
            if not x:
                continue
            if not _ALAN.match(x):
                raise ValueError(f"Site adresi https://alan.com biçiminde olmalı (yol olmadan): {x[:60]}")
            if x not in temiz:
                temiz.append(x)
        return temiz

    @field_validator("widget_baslik", "widget_karsilama")
    @classmethod
    def _widget_metin(cls, v: str) -> str:
        return re.sub(r"[\x00-\x1f]", " ", v).strip()

    @field_validator("teams_app_id", "teams_tenant_id")
    @classmethod
    def _teams_guid(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if v and not _GUID.match(v):
            raise ValueError("Kimlik GUID biçiminde olmalı (ör. 00000000-0000-0000-0000-000000000000)")
        return v.lower() or None

    @field_validator("teams_sifre")
    @classmethod
    def _teams_sifre(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if v and any(c.isspace() for c in v):
            raise ValueError("Secret boşluk içeremez")
        return v or None

    @field_validator("ad")
    @classmethod
    def _ad(cls, v: str) -> str:
        return v.strip()

    @field_validator("sunucu")
    @classmethod
    def _sunucu(cls, v: str | None) -> str | None:
        v = (v or "").strip().lower()
        if v.startswith("sip:"):
            v = v[4:]
        if v and not _HOST.match(v):
            raise ValueError("SIP sunucusu alan adı ya da IP olmalı (ör. sip.operator.com.tr)")
        return v or None

    @field_validator("kullanici", "from_kullanici")
    @classmethod
    def _kullanici(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if v and not _SIP_KULLANICI.match(v):
            raise ValueError("SIP kullanıcı adı yalnızca harf, rakam ve . _ + - içerebilir")
        return v or None

    @field_validator("sifre")
    @classmethod
    def _sifre(cls, v: str | None) -> str | None:
        if v and any(c in v for c in "\r\n\x00"):
            raise ValueError("Şifre satır sonu içeremez")
        return v or None

    @model_validator(mode="after")
    def _ture_gore(self) -> "KanalGirdi":
        if self.tur == "slack":
            if not self.agent_id:
                raise ValueError("Slack kanalı için cevap verecek agent seçilmeli")
            for x in self.izinli_kanallar + self.izinli_kisiler:
                if not _SLACK_HEDEF.match(x):
                    raise ValueError(f"Geçersiz Slack kanalı/kişisi: {x[:40]}")
            return self
        if self.tur == "widget":
            if not self.agent_id:
                raise ValueError("Widget için cevap verecek agent seçilmeli")
            if not self.widget_alanlar:
                raise ValueError("Widget'ın ekleneceği en az bir site adresi gerekli (ör. https://ornek.com)")
            return self
        if self.tur == "teams":
            if not self.agent_id:
                raise ValueError("Teams kanalı için cevap verecek agent seçilmeli")
            if not (self.teams_app_id and self.teams_tenant_id):
                raise ValueError("Teams için uygulama (istemci) kimliği ve dizin (kiracı) kimliği gerekli")
            for x in self.izinli_kanallar:
                if not (_TEAMS_KANAL.match(x) or _GUID.match(x)):
                    raise ValueError(f"Geçersiz Teams ekip/kanal kimliği (19:…@thread… ya da GUID): {x[:40]}")
            for x in self.izinli_kisiler:
                if not (_EPOSTA.match(x) or _GUID.match(x)):
                    raise ValueError(f"Geçersiz Teams kişisi (e-posta ya da Entra nesne kimliği): {x[:40]}")
            return self
        if not self.numara:
            raise ValueError("Telefon kanalı için arayan numara gerekli")
        if self.tur == "twilio":
            if not self.account_sid:
                raise ValueError("Twilio kanalı için Account SID gerekli")
        else:
            if not self.sunucu:
                raise ValueError("SIP trunk için operatörün SIP sunucusu gerekli")
            if self.kayit and not self.kullanici:
                raise ValueError("Operatöre kayıt (REGISTER) için SIP kullanıcı adı gerekli")
        return self

    @field_validator("account_sid")
    @classmethod
    def _sid(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not re.fullmatch(r"AC[0-9a-fA-F]{32}", v):
            raise ValueError(
                "Account SID 'AC' ile başlayan 34 karakterlik değerdir (Twilio Console ana sayfası)"
            )
        return v

    @field_validator("auth_token")
    @classmethod
    def _token(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if v and not re.fullmatch(r"[0-9a-fA-F]{32}", v):
            raise ValueError("Auth Token 32 karakterlik bir değerdir (Twilio Console → Account Info)")
        return v or None

    @field_validator("numara")
    @classmethod
    def _numara(cls, v: str | None) -> str | None:
        if not v:
            return None
        v = re.sub(r"[\s()-]", "", v)
        if not E164.match(v):
            raise ValueError("Numara ülke koduyla, + ile başlamalı (ör. +12025550123)")
        return v


def _ayarlar(g: KanalGirdi) -> dict[str, Any]:
    if g.tur == "slack":
        return {x: getattr(g, x) for x in SLACK_ALANLARI}
    if g.tur == "widget":
        return {
            "mod": g.widget_mod,
            "agent_id": g.agent_id,
            "izinli_alanlar": g.widget_alanlar,
            "baslik": g.widget_baslik,
            "karsilama": g.widget_karsilama,
            "renk": g.widget_renk,
            "ekran_goruntusu": g.widget_ekran,
            "sayfa_okuma": g.widget_sayfa_okuma,
            "ses": g.widget_ses,
            "ses_dk": g.widget_ses_dk,
            "gunluk_sinir": g.widget_gunluk_sinir,
        }
    if g.tur == "teams":
        return {
            "app_id": g.teams_app_id,
            "tenant_id": g.teams_tenant_id,
            "agent_id": g.agent_id,
            "izinli_kanallar": g.izinli_kanallar,
            "izinli_kisiler": g.izinli_kisiler,
            "web_chat": g.teams_web_chat,
        }
    ortak = {"numara": g.numara, "calma_sn": g.calma_sn, "dakika_fiyati": g.dakika_fiyati}
    if g.tur == "twilio":
        return ortak | {"account_sid": g.account_sid, "telesekreter": g.telesekreter}
    return ortak | {x: getattr(g, x) for x in SIP_ALANLARI}


def _gorunum(k: Kanal, kullanim: int = 0) -> dict[str, Any]:
    ay = k.ayarlar or {}
    sip = (
        {x: ay.get(x) for x in SIP_ALANLARI} | {"sifre_maskeli": maske(coz(k.gizli)) if k.gizli else None}
        if k.tur == "sip"
        else None
    )
    slack = None
    if k.tur == "slack":
        import slack_kanali

        g = slack_kanali.gizli_coz(k)
        calisan = slack_kanali.BAGLANTILAR.get(k.id)
        slack = {x: ay.get(x) for x in SLACK_ALANLARI} | {
            "bot_token_maskeli": maske(g.get("bot")),
            "app_token_maskeli": maske(g.get("app")),
            "baglanti": calisan.durum if calisan else "kapali",
            "baglanti_hatasi": calisan.hata if calisan else None,
        }
    teams = None
    if k.tur == "teams":
        import teams_kanali

        teams = {x: ay.get(x) for x in TEAMS_ALANLARI} | {
            "sifre_maskeli": maske(teams_kanali.gizli_coz(k).get("sifre")),
            "mesaj_adresi": teams_kanali.mesaj_adresi(k.id),
        }
    widget = None
    if k.tur == "widget":
        import widget_kanali

        anahtar = ay.get("anahtar") or ""
        widget = {x: ay.get(x) for x in WIDGET_ALANLARI} | {
            "anahtar": anahtar,
            "gomme_kodu": widget_kanali.gomme_kodu(anahtar),
            "deneme_adresi": f"{widget_kanali.genel_adres()}/widget-deneme/{anahtar}",
        }
    return {
        "id": k.id,
        "ad": k.ad,
        "tur": k.tur,
        "sip": sip,
        "slack": slack,
        "teams": teams,
        "widget": widget,
        "account_sid": ay.get("account_sid"),
        "auth_token_maskeli": maske(coz(k.gizli)) if k.gizli and k.tur == "twilio" else None,
        "numara": ay.get("numara"),
        "telesekreter": bool(ay.get("telesekreter", True)),
        "calma_sn": ay.get("calma_sn") or 30,
        "dakika_fiyati": ay.get("dakika_fiyati"),
        "aktif": k.aktif,
        "ortamdan": k.anahtar == "ortam",
        "durum": k.durum,
        "hata": k.hata,
        "bilgi": k.bilgi,
        "son_test": utc(k.son_test).isoformat(timespec="seconds") if k.son_test else None,
        "arama_sayisi": kullanim,
    }


async def _getir(s: AsyncSession, kid: int) -> Kanal:
    if not (k := await s.get(Kanal, kid)):
        raise HTTPException(status_code=404, detail="Kanal bulunamadı")
    return k


async def _kullanim(s: AsyncSession) -> dict[int, int]:
    satirlar = await s.execute(
        select(Arama.kanal_id, func.count()).where(Arama.kanal_id.is_not(None)).group_by(Arama.kanal_id)
    )
    return {kid: n for kid, n in satirlar.all()}


async def _ad_bos_mu(s: AsyncSession, ad: str, haric: int | None = None) -> None:
    sorgu = select(Kanal.id).where(func.lower(Kanal.ad) == ad.lower())
    if haric is not None:
        sorgu = sorgu.where(Kanal.id != haric)
    if await s.scalar(sorgu):
        raise HTTPException(status_code=409, detail="Bu adla bir kanal zaten var")


@yonlendirici.get("/kanallar")
async def kanal_listesi(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    kullanim = await _kullanim(s)
    satirlar = await s.scalars(select(Kanal).order_by(Kanal.id))
    return {"kanallar": [_gorunum(x, kullanim.get(x.id, 0)) for x in satirlar]}


@yonlendirici.get("/kanallar/{kid}")
async def kanal_ayrintisi(
    kid: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    kn = await _getir(s, kid)
    return _gorunum(kn, (await _kullanim(s)).get(kid, 0))


@yonlendirici.post("/kanallar", status_code=201)
async def kanal_ekle(
    g: KanalGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    if g.tur == "twilio" and not g.auth_token:
        raise HTTPException(status_code=422, detail="Auth Token gerekli")
    if g.tur == "sip" and g.kayit and not g.sifre:
        raise HTTPException(status_code=422, detail="Operatöre kayıt için SIP şifresi gerekli")
    if g.tur == "slack":
        if not (g.slack_bot_token and g.slack_app_token):
            raise HTTPException(
                status_code=422, detail="Slack için Bot token (xoxb-) ve App token (xapp-) gerekli"
            )
        await _agent_var_mi(s, g.agent_id)
    if g.tur == "widget":
        await _agent_var_mi(s, g.agent_id)
    if g.tur == "teams":
        if not g.teams_sifre:
            raise HTTPException(status_code=422, detail="Teams için istemci secret'ı gerekli")
        await _agent_var_mi(s, g.agent_id)
    await _ad_bos_mu(s, g.ad)
    gizli = (
        json.dumps({"bot": g.slack_bot_token, "app": g.slack_app_token})
        if g.tur == "slack"
        else json.dumps({"sifre": g.teams_sifre})
        if g.tur == "teams"
        else g.auth_token
        if g.tur == "twilio"
        else g.sifre
    )
    ayarlar = _ayarlar(g)
    if g.tur == "widget":
        import widget_kanali

        ayarlar["anahtar"] = widget_kanali.yeni_anahtar()
    kn = Kanal(ad=g.ad, tur=g.tur, ayarlar=ayarlar, gizli=sifrele(gizli) if gizli else None, aktif=g.aktif)
    s.add(kn)
    await s.flush()
    await baglanti_testi(kn)
    await s.commit()
    logger.info("Kanal eklendi: {} ({})", kn.ad, k.kullanici.eposta if k.kullanici else "API")
    _slack_eslestir(kn)
    return _gorunum(kn)


@yonlendirici.put("/kanallar/{kid}")
async def kanal_guncelle(
    kid: int, g: KanalGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    kn = await _getir(s, kid)
    if g.tur != kn.tur:
        raise HTTPException(status_code=409, detail="Kanal türü değiştirilemez; yeni kanal ekleyin")
    await _ad_bos_mu(s, g.ad, haric=kid)
    eski = dict(kn.ayarlar or {})
    kn.ad, kn.aktif = g.ad, g.aktif
    kn.ayarlar = _ayarlar(g)
    if g.tur == "widget":
        import widget_kanali

        kn.ayarlar["anahtar"] = (
            widget_kanali.yeni_anahtar()
            if g.widget_anahtar_yenile or not eski.get("anahtar")
            else eski["anahtar"]
        )
    if g.tur == "slack":
        import slack_kanali

        await _agent_var_mi(s, g.agent_id)
        mevcut = slack_kanali.gizli_coz(kn)
        yeni = {"bot": g.slack_bot_token or mevcut.get("bot"), "app": g.slack_app_token or mevcut.get("app")}
        yeni_gizli = json.dumps(yeni) if yeni != mevcut else None
    elif g.tur == "widget":
        await _agent_var_mi(s, g.agent_id)
        yeni_gizli = None
    elif g.tur == "teams":
        await _agent_var_mi(s, g.agent_id)
        yeni_gizli = json.dumps({"sifre": g.teams_sifre}) if g.teams_sifre else None
    else:
        yeni_gizli = g.auth_token if g.tur == "twilio" else g.sifre
    if yeni_gizli:
        kn.gizli = sifrele(yeni_gizli)
    elif g.tur == "sip" and g.sifre_sil:
        kn.gizli = None
    kn.guncelleme = simdi()
    # Bağlantıyı etkileyen bir şey değiştiyse yeniden denenir
    anahtarlar = (
        "account_sid",
        "numara",
        *SIP_ALANLARI,
        *SLACK_ALANLARI,
        *TEAMS_ALANLARI,
        *WIDGET_ALANLARI,
        "anahtar",
    )
    if yeni_gizli or g.sifre_sil or any(eski.get(x) != kn.ayarlar.get(x) for x in anahtarlar):
        await baglanti_testi(kn)
    await s.commit()
    _slack_eslestir(kn)
    return _gorunum(kn, (await _kullanim(s)).get(kid, 0))


@yonlendirici.post("/kanallar/{kid}/test")
async def kanal_testi(
    kid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    kn = await _getir(s, kid)
    await baglanti_testi(kn)
    await s.commit()
    return _gorunum(kn, (await _kullanim(s)).get(kid, 0))


@yonlendirici.delete("/kanallar/{kid}", status_code=204)
async def kanal_sil(kid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> None:
    kn = await _getir(s, kid)
    suren = await s.scalar(select(func.count()).where(Arama.kanal_id == kid, Arama.durum != "bitti"))
    if suren:
        raise HTTPException(status_code=409, detail="Bu kanalda süren arama var; bitince silin")
    await s.delete(kn)
    await s.commit()
    logger.info("Kanal silindi: {}", kn.ad)
    _slack_eslestir(kn)


@yonlendirici.get("/kanallar/{kid}/teams-paketi")
async def teams_paketi(
    kid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> Response:
    """Teams yöneticisinin yükleyeceği uygulama paketi (zip)."""
    import teams_kanali
    from db import Agent

    kn = await _getir(s, kid)
    if kn.tur != "teams":
        raise HTTPException(status_code=409, detail="Bu bir Teams kanalı değil")
    if not os.getenv("SERA_PUBLIC_URL", "").startswith("https://"):
        raise HTTPException(status_code=409, detail="SERA_PUBLIC_URL https:// ile başlamalı (Teams şartı)")
    ag = await s.get(Agent, (kn.ayarlar or {}).get("agent_id") or 0)
    veri = teams_kanali.uygulama_paketi(kn, (ag.isim if ag else None) or "SERA")
    return Response(
        content=veri,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="sera-teams-{kid}.zip"'},
    )


def _slack_eslestir(kn: Kanal) -> None:
    """Slack kanalı eklendi / değişti / silindi: Socket Mode bağlantılarını arka planda güncelle."""
    if kn.tur == "slack":
        import slack_kanali

        slack_kanali.eslestir_arkada()


async def _agent_var_mi(s: AsyncSession, agent_id: int | None) -> None:
    from db import Agent

    a = await s.get(Agent, agent_id) if agent_id else None
    if not a or not a.aktif:
        raise HTTPException(status_code=422, detail=f"Agent bulunamadı ya da kapalı (agent_id={agent_id})")
