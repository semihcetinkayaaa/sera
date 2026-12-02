"""SERA yönetim komutları (sunucuda Coolify Terminal'den çalıştırılır).

    python yonetim.py yonetici-olustur --eposta ad@ornek.com --ad "Ad Soyad"
    python yonetim.py sifre-sifirla --eposta ad@ornek.com

Şifre ekranda görünmeden sorulur. Diğer kullanıcıları yönetici panelden (Kullanıcılar sekmesi) ekler.
"""

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import delete, func, select

from db import Kullanici, Oturum, OturumYapici
from kimlik import sifre_ozetle


def sifre_sor() -> str:
    if sifre := os.getenv("SERA_YENI_SIFRE"):  # otomatik testler için
        return sifre
    while True:
        s1 = getpass.getpass("Şifre (en az 10 karakter): ")
        if len(s1) < 10:
            print("Şifre en az 10 karakter olmalı.")
            continue
        if s1 != getpass.getpass("Şifre (tekrar): "):
            print("Şifreler aynı değil.")
            continue
        return s1


async def yonetici_olustur(eposta: str, ad: str) -> int:
    eposta = eposta.strip().lower()
    async with OturumYapici() as s:
        if await s.scalar(select(Kullanici.id).where(func.lower(Kullanici.eposta) == eposta)):
            print(f"{eposta} zaten kayıtlı. Şifreyi değiştirmek için: python yonetim.py sifre-sifirla")
            return 1
        s.add(Kullanici(eposta=eposta, ad=ad.strip(), sifre_hash=sifre_ozetle(sifre_sor()), rol="yonetici"))
        await s.commit()
    print(f"Yönetici oluşturuldu: {eposta}")
    return 0


async def sifre_sifirla(eposta: str) -> int:
    eposta = eposta.strip().lower()
    async with OturumYapici() as s:
        k = await s.scalar(select(Kullanici).where(func.lower(Kullanici.eposta) == eposta))
        if not k:
            print(f"{eposta} bulunamadı.")
            return 1
        k.sifre_hash = sifre_ozetle(sifre_sor())
        k.aktif = True
        await s.execute(delete(Oturum).where(Oturum.kullanici_id == k.id))
        await s.commit()
    print(f"Şifre değiştirildi, açık oturumlar kapatıldı: {eposta}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="SERA yönetim komutları")
    alt = p.add_subparsers(dest="komut", required=True)
    y = alt.add_parser("yonetici-olustur", help="Yönetici hesabı oluşturur")
    y.add_argument("--eposta", required=True)
    y.add_argument("--ad", required=True)
    r = alt.add_parser("sifre-sifirla", help="Bir kullanıcının şifresini değiştirir")
    r.add_argument("--eposta", required=True)
    a = p.parse_args()
    if a.komut == "yonetici-olustur":
        return asyncio.run(yonetici_olustur(a.eposta, a.ad))
    return asyncio.run(sifre_sifirla(a.eposta))


if __name__ == "__main__":
    sys.exit(main())
