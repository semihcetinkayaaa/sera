"""Kanallar: SERA'nın görüşme yaptığı dış hatlar. İlk tür: telefon (Twilio).

Twilio hesabı (Account SID + Auth Token) ve arayan numara panelden eklenir; Auth Token veritabanında
şifreli tutulur (mcp_yonetimi ile aynı anahtar: SERA_GIZLI_ANAHTAR). Panelde hiç telefon kanalı yoksa
SERA eskisi gibi ortam değişkenlerini (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_NUMARA) kullanır.
"""

import asyncio
import os
import re
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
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
    """Bir görüşmede kullanılacak Twilio bilgileri (Auth Token çözülmüş; yalnızca bellekte)."""

    id: int | None  # None: ortam değişkenleri
    ad: str
    account_sid: str
    auth_token: str
    numara: str
    telesekreter: bool
    calma_sn: int
    dakika_fiyati: float | None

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
    if not token:
        return None
    ay = k.ayarlar or {}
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


async def arama_kanali_sec(s: AsyncSession, kanal_id: int | None) -> TelefonKanali:
    """Yeni arama için kanal: istenen (aktif olmalı) → varsayılan → ilk aktif → ortam değişkenleri."""
    if kanal_id is not None:
        k = await s.get(Kanal, kanal_id)
        if not k or k.tur != "twilio":
            raise HTTPException(status_code=404, detail="Kanal bulunamadı")
        if not k.aktif:
            raise HTTPException(status_code=409, detail=f"{k.ad} kanalı kapalı")
        if not (c := _calisma(k)):
            raise HTTPException(
                status_code=503, detail=f"{k.ad}: Auth Token çözülemedi (anahtar değişmiş olabilir)"
            )
        return c
    if await _kanal_var_mi(s):
        aktifler = list(
            await s.scalars(
                select(Kanal)
                .where(Kanal.tur == "twilio", Kanal.aktif.is_(True))
                .order_by(Kanal.varsayilan.desc(), Kanal.id)
            )
        )
        for k in aktifler:
            if c := _calisma(k):
                return c
        raise HTTPException(status_code=503, detail="Aktif telefon kanalı yok (Kanallar sekmesinden açın)")
    if c := ortam_kanali():
        return c
    raise HTTPException(status_code=503, detail="Telefon kanalı yok: Kanallar sekmesinden Twilio ekleyin")


async def kanal_getir(s: AsyncSession, kanal_id: int | None) -> TelefonKanali | None:
    """Süren ya da biten bir aramanın kanalı (geri çağrılar, telefonu kapatma, kriz hattı işlemleri)."""
    if kanal_id is not None and (k := await s.get(Kanal, kanal_id)):
        return _calisma(k)
    return ortam_kanali()


async def imza_anahtarlari(s: AsyncSession) -> list[str]:
    """Twilio isteklerinin imzasını doğrulayabilecek tüm Auth Token'lar (kanallar + ortam)."""
    sonuc = [t for k in await s.scalars(select(Kanal).where(Kanal.tur == "twilio")) if (t := coz(k.gizli))]
    if t := _ortam("TWILIO_AUTH_TOKEN"):
        sonuc.append(t)
    return list(dict.fromkeys(sonuc))


async def ortamdan_icere_aktar(s: AsyncSession) -> None:
    """İlk açılışta: Coolify'daki Twilio ayarlarını panele bir kanal olarak taşır."""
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
            varsayilan=True,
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
    """Twilio'ya bağlanır; hesap ve numara bilgisini kanala yazar (durum: bagli | hata)."""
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


class KanalGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    tur: Literal["twilio"] = "twilio"
    account_sid: str
    auth_token: str | None = Field(default=None, max_length=200, description="Boş: kayıtlı değer korunur")
    numara: str
    telesekreter: bool = True
    calma_sn: int = Field(default=30, ge=10, le=60)
    dakika_fiyati: float | None = Field(default=None, ge=0, le=5)
    varsayilan: bool = False
    aktif: bool = True

    @field_validator("ad")
    @classmethod
    def _ad(cls, v: str) -> str:
        return v.strip()

    @field_validator("account_sid")
    @classmethod
    def _sid(cls, v: str) -> str:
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
    def _numara(cls, v: str) -> str:
        v = re.sub(r"[\s()-]", "", v)
        if not E164.match(v):
            raise ValueError("Numara ülke koduyla, + ile başlamalı (ör. +12025550123)")
        return v


def _gorunum(k: Kanal, kullanim: int = 0) -> dict[str, Any]:
    ay = k.ayarlar or {}
    return {
        "id": k.id,
        "ad": k.ad,
        "tur": k.tur,
        "account_sid": ay.get("account_sid"),
        "auth_token_maskeli": maske(coz(k.gizli)) if k.gizli else None,
        "numara": ay.get("numara"),
        "telesekreter": bool(ay.get("telesekreter", True)),
        "calma_sn": ay.get("calma_sn") or 30,
        "dakika_fiyati": ay.get("dakika_fiyati"),
        "varsayilan": k.varsayilan,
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


async def _varsayilani_duzenle(s: AsyncSession, k: Kanal) -> None:
    """Tek varsayılan kanal olur; hiç varsayılan yoksa ilk aktif kanal varsayılan yapılır."""
    if k.varsayilan:
        await s.execute(update(Kanal).where(Kanal.id != k.id, Kanal.tur == k.tur).values(varsayilan=False))
    elif not await s.scalar(select(Kanal.id).where(Kanal.varsayilan.is_(True), Kanal.id != k.id)):
        k.varsayilan = True


@yonlendirici.get("/kanallar")
async def kanal_listesi(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    kullanim = await _kullanim(s)
    satirlar = await s.scalars(select(Kanal).order_by(Kanal.varsayilan.desc(), Kanal.id))
    kanallar = [_gorunum(x, kullanim.get(x.id, 0)) for x in satirlar]
    ortam = ortam_kanali()
    return {
        "kanallar": kanallar,
        # Panelde kanal yoksa aramalar Coolify ayarlarıyla yapılır: kullanıcı bunu görsün
        "ortam_yedegi": ({"ad": ORTAM_ADI, "numara": ortam.numara} if ortam and not kanallar else None),
    }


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
    if not g.auth_token:
        raise HTTPException(status_code=422, detail="Auth Token gerekli")
    await _ad_bos_mu(s, g.ad)
    kn = Kanal(
        ad=g.ad,
        tur=g.tur,
        ayarlar={
            "account_sid": g.account_sid,
            "numara": g.numara,
            "telesekreter": g.telesekreter,
            "calma_sn": g.calma_sn,
            "dakika_fiyati": g.dakika_fiyati,
        },
        gizli=sifrele(g.auth_token),
        varsayilan=g.varsayilan,
        aktif=g.aktif,
    )
    s.add(kn)
    await s.flush()
    await _varsayilani_duzenle(s, kn)
    await baglanti_testi(kn)
    await s.commit()
    logger.info("Kanal eklendi: {} ({})", kn.ad, k.kullanici.eposta if k.kullanici else "API")
    return _gorunum(kn)


@yonlendirici.put("/kanallar/{kid}")
async def kanal_guncelle(
    kid: int, g: KanalGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    kn = await _getir(s, kid)
    await _ad_bos_mu(s, g.ad, haric=kid)
    eski = dict(kn.ayarlar or {})
    kn.ad, kn.aktif, kn.varsayilan = g.ad, g.aktif, g.varsayilan
    kn.ayarlar = {
        "account_sid": g.account_sid,
        "numara": g.numara,
        "telesekreter": g.telesekreter,
        "calma_sn": g.calma_sn,
        "dakika_fiyati": g.dakika_fiyati,
    }
    if g.auth_token:
        kn.gizli = sifrele(g.auth_token)
    kn.guncelleme = simdi()
    await _varsayilani_duzenle(s, kn)
    # Hesap, numara ya da token değiştiyse bağlantı yeniden denenir
    if g.auth_token or eski.get("account_sid") != g.account_sid or eski.get("numara") != g.numara:
        await baglanti_testi(kn)
    await s.commit()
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
    varsayilandi = kn.varsayilan
    await s.delete(kn)
    await s.flush()
    if varsayilandi:
        yeni = await s.scalar(select(Kanal).where(Kanal.aktif.is_(True)).order_by(Kanal.id).limit(1))
        if yeni:
            yeni.varsayilan = True
    await s.commit()
    logger.info("Kanal silindi: {}", kn.ad)
