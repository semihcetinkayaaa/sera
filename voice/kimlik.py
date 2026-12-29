"""Kimlik doğrulama: panel kullanıcıları (çerezli oturum) ve entegrasyonlar (Bearer SERA_API_TOKEN).

- Şifreler Argon2 ile özetlenir; oturum anahtarının yalnızca SHA-256 özeti veritabanında durur.
- Oturum çerezi HttpOnly + Secure + SameSite=Strict; ayrıca değiştiren isteklerde Origin denetlenir (CSRF).
- Hesap açma yoktur: ilk yöneticiyi `python yonetim.py yonetici-olustur` oluşturur,
  diğerlerini yönetici ekler.
"""

import hashlib
import hmac
import os
import secrets
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db import Kullanici, Oturum, oturum_al, simdi, utc

CEREZ = "sera_oturum"
OTURUM_SURESI = timedelta(days=int(os.getenv("OTURUM_GUN") or 7))
_hasher = PasswordHasher()
# Bilinmeyen e-postada da aynı sürede cevap verilsin (kullanıcı var mı yok mu sızmasın)
_SAHTE_HASH = _hasher.hash(secrets.token_urlsafe(16))


def sifre_ozetle(sifre: str) -> str:
    return _hasher.hash(sifre)


def sifre_dogru(ozet: str, sifre: str) -> bool:
    try:
        return _hasher.verify(ozet, sifre)
    except (VerificationError, InvalidHashError):
        return False


def _ozet(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def guvenli_baglanti() -> bool:
    return (os.getenv("SERA_PUBLIC_URL") or "").startswith("https://")


# ---------------------------------------------------------------- deneme sınırı (kaba kuvvete karşı)

_denemeler: dict[str, deque[float]] = defaultdict(deque)
DENEME_SINIRI, DENEME_PENCERESI = 8, 15 * 60


def _deneme_kontrol(anahtar: str) -> None:
    q = _denemeler[anahtar]
    while q and q[0] < time.time() - DENEME_PENCERESI:
        q.popleft()
    if len(q) >= DENEME_SINIRI:
        raise HTTPException(
            status_code=429, detail="Çok fazla hatalı deneme. 15 dakika sonra tekrar deneyin."
        )


def _deneme_ekle(anahtar: str) -> None:
    _denemeler[anahtar].append(time.time())


# ---------------------------------------------------------------- kimin istek attığı


@dataclass
class Kimlik:
    kaynak: str  # "panel" (oturumlu kullanıcı) | "api" (SERA_API_TOKEN)
    kullanici: Kullanici | None = None

    @property
    def yonetici(self) -> bool:
        return self.kullanici is not None and self.kullanici.rol == "yonetici"


def _origin_uygun(request: Request) -> bool:
    """Çerezle yapılan değiştirici isteklerde Origin aynı site olmalı (CSRF koruması)."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    origin = request.headers.get("origin")
    if not origin:
        return True  # tarayıcı dışı istemci; SameSite=Strict çerez zaten başka siteden gönderilmez
    beklenen = (os.getenv("SERA_PUBLIC_URL") or "").rstrip("/")
    yerel = origin.startswith(("http://localhost", "http://127.0.0.1"))
    return origin == beklenen or (yerel and not guvenli_baglanti())


async def kimlik(request: Request, s: AsyncSession = Depends(oturum_al)) -> Kimlik:
    # 1) Entegrasyon anahtarı (n8n vb.)
    yetki = request.headers.get("authorization", "")
    if yetki.startswith("Bearer "):
        beklenen = os.getenv("SERA_API_TOKEN") or ""
        gelen = yetki.removeprefix("Bearer ").strip()
        if len(beklenen) >= 32 and hmac.compare_digest(gelen.encode(), beklenen.encode()):
            return Kimlik(kaynak="api")
        raise HTTPException(status_code=401, detail="Geçersiz API anahtarı")
    # 2) Panel oturumu
    token = request.cookies.get(CEREZ)
    if token:
        o = await s.scalar(select(Oturum).where(Oturum.token_hash == _ozet(token)))
        if o and utc(o.son_kullanma) > simdi() and o.kullanici.aktif:
            if not _origin_uygun(request):
                raise HTTPException(status_code=403, detail="Geçersiz istek kaynağı")
            return Kimlik(kaynak="panel", kullanici=o.kullanici)
    raise HTTPException(status_code=401, detail="Oturum açın")


async def yonetici(k: Kimlik = Depends(kimlik)) -> Kimlik:
    if not k.yonetici:
        raise HTTPException(status_code=403, detail="Bu işlem yalnızca yöneticiye açık")
    return k


# ---------------------------------------------------------------- giriş (panel ve widget ortak)


def istemci_ip(request: Request) -> str:
    """Cloudflare / Traefik arkasında gerçek istemci adresi."""
    return (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[
            0
        ]
    ).strip()


async def kullanici_dogrula(s: AsyncSession, eposta: str, sifre: str, ip: str) -> Kullanici:
    """E-posta + şifre; hatalı denemeler IP ve e-posta başına sınırlanır. Hata: 401 / 429."""
    eposta = eposta.lower()
    _deneme_kontrol(f"ip:{ip}")
    _deneme_kontrol(f"eposta:{eposta}")
    k = await s.scalar(select(Kullanici).where(func.lower(Kullanici.eposta) == eposta))
    if not k or not k.aktif or not sifre_dogru(k.sifre_hash if k else _SAHTE_HASH, sifre):
        if not k:
            sifre_dogru(_SAHTE_HASH, sifre)
        _deneme_ekle(f"ip:{ip}")
        _deneme_ekle(f"eposta:{eposta}")
        raise HTTPException(status_code=401, detail="E-posta ya da şifre hatalı")
    if _hasher.check_needs_rehash(k.sifre_hash):
        k.sifre_hash = sifre_ozetle(sifre)
    return k


async def oturum_ac(s: AsyncSession, k: Kullanici, sure: timedelta) -> str:
    """Yeni oturum; ham token yalnızca döner, veritabanında SHA-256 özeti durur."""
    token = secrets.token_urlsafe(32)
    s.add(Oturum(kullanici_id=k.id, token_hash=_ozet(token), son_kullanma=simdi() + sure))
    k.son_giris = simdi()
    await s.commit()
    return token


async def token_kullanicisi(s: AsyncSession, token: str) -> Kullanici | None:
    """Oturum token'ının (geçerli, aktif) kullanıcısı."""
    if not token:
        return None
    o = await s.scalar(select(Oturum).where(Oturum.token_hash == _ozet(token)))
    if o and utc(o.son_kullanma) > simdi() and o.kullanici.aktif:
        return o.kullanici
    return None


async def oturum_kapat(s: AsyncSession, token: str) -> None:
    if o := await s.scalar(select(Oturum).where(Oturum.token_hash == _ozet(token))):
        await s.delete(o)
        await s.commit()


# ---------------------------------------------------------------- uçlar

yonlendirici = APIRouter(prefix="/api/v1")


class GirisIstegi(BaseModel):
    eposta: EmailStr
    sifre: str = Field(min_length=1, max_length=200)


class KullaniciCikti(BaseModel):
    id: int
    eposta: str
    ad: str
    rol: str
    aktif: bool
    son_giris: str | None

    @classmethod
    def from_kullanici(cls, k: Kullanici) -> "KullaniciCikti":
        return cls(
            id=k.id,
            eposta=k.eposta,
            ad=k.ad,
            rol=k.rol,
            aktif=k.aktif,
            son_giris=k.son_giris.isoformat(timespec="seconds") if k.son_giris else None,
        )


def _sifre_kurali(v: str) -> str:
    if len(v) < 10:
        raise ValueError("Şifre en az 10 karakter olmalı")
    return v


@yonlendirici.post("/oturum")
async def giris(
    istek: GirisIstegi, request: Request, response: Response, s: AsyncSession = Depends(oturum_al)
):
    k = await kullanici_dogrula(s, istek.eposta, istek.sifre, istemci_ip(request))
    token = await oturum_ac(s, k, OTURUM_SURESI)
    response.set_cookie(
        CEREZ,
        token,
        max_age=int(OTURUM_SURESI.total_seconds()),
        httponly=True,
        secure=guvenli_baglanti(),
        samesite="strict",
        path="/",
    )
    return KullaniciCikti.from_kullanici(k)


@yonlendirici.delete("/oturum", status_code=204)
async def cikis(request: Request, response: Response, s: AsyncSession = Depends(oturum_al)) -> None:
    if token := request.cookies.get(CEREZ):
        if o := await s.scalar(select(Oturum).where(Oturum.token_hash == _ozet(token))):
            await s.delete(o)
            await s.commit()
    response.delete_cookie(CEREZ, path="/")


@yonlendirici.get("/ben")
async def ben(k: Kimlik = Depends(kimlik)) -> KullaniciCikti:
    if not k.kullanici:
        raise HTTPException(status_code=404, detail="API anahtarının kullanıcısı yok")
    return KullaniciCikti.from_kullanici(k.kullanici)


class SifreDegistir(BaseModel):
    mevcut: str
    yeni: str

    _kural = field_validator("yeni")(_sifre_kurali)


@yonlendirici.post("/ben/sifre", status_code=204)
async def sifre_degistir(
    istek: SifreDegistir, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
):
    if not k.kullanici:
        raise HTTPException(status_code=403, detail="Panel kullanıcısı değil")
    kul = await s.get(Kullanici, k.kullanici.id)
    if not sifre_dogru(kul.sifre_hash, istek.mevcut):
        raise HTTPException(status_code=400, detail="Mevcut şifre hatalı")
    kul.sifre_hash = sifre_ozetle(istek.yeni)
    await s.commit()


# ---------------------------------------------------------------- kullanıcı yönetimi (yönetici)


class YeniKullanici(BaseModel):
    eposta: EmailStr
    ad: str = Field(min_length=1, max_length=120)
    sifre: str
    rol: str = Field(default="kullanici", pattern="^(yonetici|kullanici)$")

    _kural = field_validator("sifre")(_sifre_kurali)


class KullaniciGuncelle(BaseModel):
    ad: str | None = Field(default=None, min_length=1, max_length=120)
    rol: str | None = Field(default=None, pattern="^(yonetici|kullanici)$")
    aktif: bool | None = None
    sifre: str | None = None

    @field_validator("sifre")
    @classmethod
    def _sifre(cls, v: str | None) -> str | None:
        return _sifre_kurali(v) if v is not None else v


@yonlendirici.get("/kullanicilar", dependencies=[Depends(yonetici)])
async def kullanicilar(s: AsyncSession = Depends(oturum_al)) -> list[KullaniciCikti]:
    sonuc = await s.scalars(select(Kullanici).order_by(Kullanici.ad))
    return [KullaniciCikti.from_kullanici(k) for k in sonuc]


@yonlendirici.post("/kullanicilar", status_code=201, dependencies=[Depends(yonetici)])
async def kullanici_ekle(istek: YeniKullanici, s: AsyncSession = Depends(oturum_al)) -> KullaniciCikti:
    eposta = istek.eposta.lower()
    if await s.scalar(select(Kullanici.id).where(func.lower(Kullanici.eposta) == eposta)):
        raise HTTPException(status_code=409, detail="Bu e-postayla bir kullanıcı zaten var")
    k = Kullanici(eposta=eposta, ad=istek.ad.strip(), sifre_hash=sifre_ozetle(istek.sifre), rol=istek.rol)
    s.add(k)
    await s.commit()
    return KullaniciCikti.from_kullanici(k)


@yonlendirici.patch("/kullanicilar/{kid}")
async def kullanici_guncelle(
    kid: int, istek: KullaniciGuncelle, ben: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> KullaniciCikti:
    k = await s.get(Kullanici, kid)
    if not k:
        raise HTTPException(status_code=404, detail="Kullanıcı bulunamadı")
    kendisi = ben.kullanici and ben.kullanici.id == k.id
    if kendisi and (istek.aktif is False or istek.rol == "kullanici"):
        raise HTTPException(
            status_code=400, detail="Kendi yönetici yetkinizi ya da hesabınızı kapatamazsınız"
        )
    if istek.ad is not None:
        k.ad = istek.ad.strip()
    if istek.rol is not None:
        k.rol = istek.rol
    if istek.sifre is not None:
        k.sifre_hash = sifre_ozetle(istek.sifre)
    if istek.aktif is not None:
        k.aktif = istek.aktif
    if istek.aktif is False or istek.sifre is not None:
        # hesabı kapanan ya da şifresi sıfırlanan kullanıcının açık oturumları sonlanır
        for o in await s.scalars(select(Oturum).where(Oturum.kullanici_id == k.id)):
            await s.delete(o)
    await s.commit()
    return KullaniciCikti.from_kullanici(k)
