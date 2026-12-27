"""Slack kanalı: Slack'te bir SERA agent'ı ile yazışma (Socket Mode: dışarı açık adres gerekmez).

- Kanalda @SERA diye etiketlenince ya da özel mesajda (DM) cevap verir; konuşma thread'de sürer ve
  thread içinde tekrar etiketlemek gerekmez.
- Yalnızca panelde seçilen Slack kanallarında ve izinli kişilere cevap verir (ops araçları var).
- Agent'ın araçları (MCP), bilgi tabanı, skill'leri ve guard'ları telefondaki gibi geçerlidir; değişiklik
  yapan araçlar yine önce onay ister.
- Konuşma geçmişi her mesajda Slack thread'inden okunur (sunucu yeniden başlasa da bağlam kaybolmaz).
- Her thread Geçmiş'te bir kayıt (kaynak "slack") olarak dökümü ve maliyetiyle görünür.
"""

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import select

import metrikler
import yazisma
from db import Kanal, OturumYapici, simdi
from mcp_yonetimi import coz

GECMIS_SINIRI = 40  # thread'den okunacak en fazla mesaj
SLACK_NOTU = """

BU GÖRÜŞME SLACK'TE, YAZILI:
- Sesli konuşma kurallarını (kısa sözlü cümleler, rakamları okuma, "alo" vb.) uygulama; yazılı ve net cevap ver.
- Slack biçimi kullan: *kalın* (tek yıldız), _italik_, `kod`, madde için "• ". Başlık (#) ve tablo kullanma.
- Cevaplar kısa olsun; gerekiyorsa birkaç madde. Bilmediğini uydurma, araçlarınla kontrol et.
- Görüşmeyi bitirme, telefonu kapatma ya da kriz hattına bağlama gibi telefon araçların burada yok.
- Değişiklik yapan bir aracı (nöbet devretme, arıza açma vb.) kullanmadan önce kullanıcıdan açık onay iste."""


def _web(token: str) -> AsyncWebClient:
    """Slack Web API istemcisi. SLACK_API_URL yalnızca testte (sahte Slack) kullanılır."""
    adres = os.getenv("SLACK_API_URL")
    return AsyncWebClient(token=token, **({"base_url": adres} if adres else {}))


def slack_hatasi(e: SlackApiError) -> str:
    """Slack API hatasını okunur hale getirir (eksik izinde hangi izin gerektiğini de söyler)."""
    r = e.response
    hata = r.get("error", str(e))
    if hata == "missing_scope":
        return f"Slack uygulamasında eksik izin: {r.get('needed') or '?'} (OAuth & Permissions'a ekleyip Reinstall to Workspace)"
    return {
        "invalid_auth": "Token geçersiz",
        "not_allowed_token_type": "Token türü yanlış: Bot token xoxb-, App token xapp- ile başlamalı",
        "not_in_channel": "SERA bu kanalda değil: kanalda /invite @SERA yazın",
    }.get(hata, f"Slack hatası: {hata}")


def gizli_coz(k: Kanal) -> dict[str, str]:
    try:
        return json.loads(coz(k.gizli) or "{}")
    except ValueError:
        return {}


Geri = yazisma.Geri  # server.py: slack_kanali.Geri(...) ile kurar


# ---------------------------------------------------------------- bir Slack kanalının bağlantısı


@dataclass
class SlackBaglantisi:
    kanal_id: int
    ad: str
    bot_token: str
    app_token: str
    agent_id: int
    izinli_kanallar: list[str]
    izinli_kisiler: list[str]
    durum: str = "baglaniyor"  # baglaniyor | bagli | hata
    hata: str | None = None
    takim: str | None = None
    bot_adi: str | None = None
    _bot_id: str = ""
    _web: AsyncWebClient | None = None
    _istemci: SocketModeClient | None = None
    _kanallar: set[str] = field(default_factory=set)  # çözülmüş kanal kimlikleri
    _kisiler: set[str] = field(default_factory=set)  # çözülmüş kullanıcı kimlikleri
    _kilitler: dict[str, asyncio.Lock] = field(default_factory=dict)
    _gorusmeler: dict[str, str] = field(default_factory=dict)  # thread anahtarı → Arama id

    def imza(self) -> str:
        return json.dumps(
            [self.bot_token, self.app_token, self.agent_id, self.izinli_kanallar, self.izinli_kisiler],
            sort_keys=True,
        )

    async def baslat(self) -> None:
        try:
            self._web = _web(self.bot_token)
            kim = await self._web.auth_test()
            self._bot_id, self.takim, self.bot_adi = kim["user_id"], kim.get("team"), kim.get("user")
            await self._izinleri_coz()
            self._istemci = SocketModeClient(app_token=self.app_token, web_client=self._web)
            self._istemci.socket_mode_request_listeners.append(self._istek)
            await self._istemci.connect()
            self.durum, self.hata = "bagli", None
            logger.info("💬 Slack kanalı {} bağlandı ({} / @{})", self.ad, self.takim, self.bot_adi)
        except SlackApiError as e:
            self.durum, self.hata = "hata", slack_hatasi(e)
            logger.error("Slack kanalı {} bağlanamadı: {}", self.ad, self.hata)
        except Exception as e:
            self.durum, self.hata = "hata", f"{type(e).__name__}: {e}"[:300]
            logger.error("Slack kanalı {} bağlanamadı: {}", self.ad, self.hata)

    async def durdur(self) -> None:
        if self._istemci:
            try:
                await self._istemci.disconnect()
                await self._istemci.close()
            except Exception:
                pass
        self._istemci = None
        self.durum = "kapali"

    async def _izinleri_coz(self) -> None:
        """Panelde ad (#genel) ya da kimlik (C0123…) olarak girilen kanalları, e-posta ya da kimlik (U0123…)
        olarak girilen kişileri Slack kimliklerine çevirir."""
        kanallar, adlar = set(), set()
        for k in self.izinli_kanallar:
            k = k.strip()
            if re.fullmatch(r"[CG][A-Z0-9]{6,}", k):
                kanallar.add(k)
            elif k:
                adlar.add(k.lstrip("#").lower())
        if adlar:
            imlec = None
            while True:
                y = await self._web.conversations_list(
                    types="public_channel,private_channel", limit=500, exclude_archived=True, cursor=imlec
                )
                for c in y.get("channels", []):
                    if c.get("name", "").lower() in adlar:
                        kanallar.add(c["id"])
                        adlar.discard(c["name"].lower())
                imlec = (y.get("response_metadata") or {}).get("next_cursor")
                if not imlec or not adlar:
                    break
            if adlar:
                logger.warning("Slack {}: bulunamayan kanallar: {}", self.ad, ", ".join(sorted(adlar)))
        kisiler = set()
        for p in self.izinli_kisiler:
            p = p.strip()
            if re.fullmatch(r"[UW][A-Z0-9]{6,}", p):
                kisiler.add(p)
            elif "@" in p:
                try:
                    kisiler.add((await self._web.users_lookupByEmail(email=p))["user"]["id"])
                except SlackApiError:
                    logger.warning("Slack {}: e-postası bulunamayan kişi atlandı", self.ad)
        self._kanallar, self._kisiler = kanallar, kisiler

    def izinli_mi(self, kullanici: str, kanal: str, dm: bool) -> bool:
        if dm:  # özel mesaj yalnızca izinli kişilere
            return kullanici in self._kisiler
        if kanal not in self._kanallar:
            return False
        return not self._kisiler or kullanici in self._kisiler

    # ------------------------------------------------------------ olaylar

    async def _istek(self, istemci: SocketModeClient, istek: SocketModeRequest) -> None:
        if istek.type != "events_api":
            return
        await istemci.send_socket_mode_response(SocketModeResponse(envelope_id=istek.envelope_id))
        olay = (istek.payload or {}).get("event") or {}
        asyncio.create_task(self._olay(olay))

    async def _olay(self, e: dict[str, Any]) -> None:
        try:
            tur = e.get("type")
            if e.get("bot_id") or e.get("subtype") or not e.get("user") or e.get("user") == self._bot_id:
                return
            kanal, ts, metin = e.get("channel", ""), e.get("ts", ""), e.get("text") or ""
            thread = e.get("thread_ts") or ts
            dm = e.get("channel_type") == "im"
            logger.info("💬 Slack olayı ({}): {} kanal={} kişi={}", self.ad, tur, kanal, e.get("user"))
            etiket = f"<@{self._bot_id}>"
            if tur == "message" and not dm:
                # Kanal mesajı: yalnızca SERA'nın içinde olduğu thread'deki devam mesajları (etiketliler app_mention'la gelir)
                if (
                    etiket in metin
                    or not e.get("thread_ts")
                    or self._anahtar(kanal, thread) not in self._gorusmeler
                ):
                    return
            elif tur not in ("app_mention", "message"):
                return
            if not self.izinli_mi(e["user"], kanal, dm):
                logger.info(
                    "💬 Slack: izin yok (kanal {} tanımlı mı: {}, kişi tanımlı mı: {})",
                    kanal,
                    kanal in self._kanallar,
                    e["user"] in self._kisiler,
                )
                if tur == "app_mention" or dm:
                    metrikler.slack_mesaji(self.ad, "reddedildi")
                    await self._yaz(
                        kanal,
                        thread,
                        "Bu kanalda ya da sizin için yetkim yok. Yöneticinizden SERA panelinde izin isteyin.",
                    )
                return
            metin = metin.replace(etiket, "").strip()
            if not metin:
                return
            await self._cevapla(kanal, thread, ts, e["user"], metin, dm)
        except Exception as hata:
            logger.exception("Slack olayı işlenemedi: {}", hata)

    @staticmethod
    def _anahtar(kanal: str, thread: str) -> str:
        return f"{kanal}:{thread}"

    async def _yaz(self, kanal: str, thread: str, metin: str) -> None:
        try:
            await self._web.chat_postMessage(channel=kanal, thread_ts=thread, text=metin[:3900])
        except SlackApiError as e:
            logger.error("Slack mesajı gönderilemedi: {}", e.response.get("error"))

    async def _tepki(self, kanal: str, ts: str, ad: str, ekle: bool) -> None:
        try:
            if ekle:
                await self._web.reactions_add(channel=kanal, timestamp=ts, name=ad)
            else:
                await self._web.reactions_remove(channel=kanal, timestamp=ts, name=ad)
        except SlackApiError:
            pass  # reactions:write izni yoksa sessizce geç

    async def _gecmis(self, kanal: str, thread: str, simdiki_ts: str) -> list[dict[str, Any]]:
        """Thread'deki önceki mesajlar → Claude mesajları (SERA'nınkiler assistant)."""
        try:
            y = await self._web.conversations_replies(channel=kanal, ts=thread, limit=GECMIS_SINIRI + 1)
        except SlackApiError:
            return []
        mesajlar: list[dict[str, Any]] = []
        for m in y.get("messages", []):
            if m.get("ts") == simdiki_ts or not (m.get("text") or "").strip():
                continue
            rol = "assistant" if m.get("user") == self._bot_id or m.get("bot_id") else "user"
            metin = m["text"].replace(f"<@{self._bot_id}>", "").strip()
            if mesajlar and mesajlar[-1]["role"] == rol:
                mesajlar[-1]["content"] += "\n\n" + metin
            else:
                mesajlar.append({"role": rol, "content": metin})
        while mesajlar and mesajlar[0]["role"] != "user":
            mesajlar.pop(0)
        return mesajlar[-GECMIS_SINIRI:]

    async def _cevapla(self, kanal: str, thread: str, ts: str, kullanici: str, metin: str, dm: bool) -> None:
        anahtar = self._anahtar(kanal, thread)
        kilit = self._kilitler.setdefault(anahtar, asyncio.Lock())
        async with kilit:
            await self._tepki(kanal, ts, "hourglass_flowing_sand", True)
            t0 = time.monotonic()
            try:
                cevap, ozet = await self._calistir(anahtar, kanal, thread, ts, metin, dm)
                metrikler.slack_mesaji(self.ad, "cevaplandi", time.monotonic() - t0)
                metrikler.slack_ozeti(ozet)
            except Exception as e:
                metrikler.slack_mesaji(self.ad, "hata")
                logger.exception("Slack cevabı üretilemedi: {}", e)
                cevap, ozet = (
                    "Şu an cevap veremiyorum, bir hata oluştu. Biraz sonra tekrar dener misiniz?",
                    None,
                )
            await self._yaz(kanal, thread, cevap)
            await self._tepki(kanal, ts, "hourglass_flowing_sand", False)
            if ozet:
                await self._kaydet(anahtar, kanal, dm, metin, cevap, ozet)

    async def _calistir(
        self, anahtar: str, kanal: str, thread: str, ts: str, metin: str, dm: bool
    ) -> tuple[str, dict[str, Any]]:
        gecmis = await self._gecmis(kanal, thread, ts)
        return await yazisma.yazili_cevap(self.agent_id, gecmis, metin, SLACK_NOTU, "slack_llm", "Slack")

    async def _kaydet(
        self, anahtar: str, kanal: str, dm: bool, soru: str, cevap: str, ozet: dict[str, Any]
    ) -> None:
        """Thread'in Geçmiş kaydını oluşturur ya da günceller (döküm, araçlar, maliyet, guard olayları)."""
        self._gorusmeler[anahtar] = await yazisma.gorusme_kaydet(
            self._gorusmeler.get(anahtar),
            kaynak="slack",
            etiket="Slack · DM" if dm else f"Slack · {kanal}",
            kanal_id=self.kanal_id,
            kanal_adi=self.ad,
            soru=soru,
            cevap=cevap,
            ozet=ozet,
        )


# ---------------------------------------------------------------- kanalları yönet

BAGLANTILAR: dict[int, SlackBaglantisi] = {}
_KILIT = asyncio.Lock()


async def eslestir() -> None:
    """Paneldeki aktif Slack kanallarına göre bağlantıları açar, kapatır ya da yeniden kurar."""
    async with _KILIT:
        async with OturumYapici() as s:
            satirlar = list(await s.scalars(select(Kanal).where(Kanal.tur == "slack", Kanal.aktif.is_(True))))
        istenen: dict[int, SlackBaglantisi] = {}
        for k in satirlar:
            g, ay = gizli_coz(k), k.ayarlar or {}
            if not (g.get("bot") and g.get("app") and ay.get("agent_id")):
                continue
            istenen[k.id] = SlackBaglantisi(
                kanal_id=k.id,
                ad=k.ad,
                bot_token=g["bot"],
                app_token=g["app"],
                agent_id=int(ay["agent_id"]),
                izinli_kanallar=list(ay.get("izinli_kanallar") or []),
                izinli_kisiler=list(ay.get("izinli_kisiler") or []),
            )
        for kid in list(BAGLANTILAR):
            if kid not in istenen or BAGLANTILAR[kid].imza() != istenen[kid].imza():
                await BAGLANTILAR.pop(kid).durdur()
        for kid, b in istenen.items():
            if kid not in BAGLANTILAR:
                BAGLANTILAR[kid] = b
                await b.baslat()
            elif BAGLANTILAR[kid].ad != b.ad:
                BAGLANTILAR[kid].ad = b.ad


def eslestir_arkada() -> None:
    asyncio.create_task(eslestir())


async def kapat() -> None:
    for b in list(BAGLANTILAR.values()):
        await b.durdur()
    BAGLANTILAR.clear()


def kur(geri: Geri) -> None:
    yazisma.kur(geri)


async def baglanti_testi(k: Kanal) -> None:
    """Bot ve App token'larını Slack'te dener; bağlantı durumunu kanala yazar."""
    g, ay = gizli_coz(k), k.ayarlar or {}
    bilgi: dict[str, Any] = {}
    sorun = None
    try:
        web = _web(g.get("bot", ""))
        kim = await web.auth_test()
        bilgi |= {"takim": kim.get("team"), "bot_adi": kim.get("user")}
        y = await _web(g.get("app", "")).apps_connections_open(app_token=g.get("app", ""))
        if not y.get("ok"):
            sorun = "App token (xapp-) Socket Mode bağlantısı açamadı"
    except SlackApiError as e:
        sorun = slack_hatasi(e)
    except Exception as e:
        sorun = f"Slack'e bağlanılamadı: {type(e).__name__}: {e}"
    calisan = BAGLANTILAR.get(k.id)
    if calisan and calisan.durum == "hata" and not sorun:
        # Slack'te izinler düzeltilip uygulama yeniden kurulduysa token aynı kalır: bağlantıyı yeniden dene
        await calisan.durdur()
        await calisan.baslat()
    elif calisan and calisan.durum == "bagli" and not sorun:
        # Kanal adları / e-postalar yeniden çözülür (Slack'te izin ya da kanal sonradan değiştiyse)
        try:
            await calisan._izinleri_coz()
        except SlackApiError as e:
            sorun = slack_hatasi(e)
    if calisan:
        bilgi["baglanti"] = calisan.durum
        if not sorun and calisan.durum == "hata":
            sorun = calisan.hata
        bilgi["kanal_sayisi"] = len(calisan._kanallar)
        bilgi["kisi_sayisi"] = len(calisan._kisiler)
    if not sorun and not ay.get("izinli_kanallar") and not ay.get("izinli_kisiler"):
        sorun = "İzinli kanal ya da kişi yok: SERA kimseye cevap vermez"
    k.durum = "hata" if sorun else "bagli"
    k.hata = str(sorun)[:500] if sorun else None
    k.bilgi = bilgi
    k.son_test = simdi()
