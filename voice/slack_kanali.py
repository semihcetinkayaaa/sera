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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anthropic
from loguru import logger
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.aiohttp import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import select

import metrikler
from db import Arama, Kanal, OturumYapici, simdi, utc
from maliyet import claude_maliyeti
from mcp_yonetimi import coz

TUR_SINIRI = 8  # bir mesaj için en fazla araç turu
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


# ---------------------------------------------------------------- dışarıdan verilenler (server.py)


@dataclass
class Geri:
    agent_hazirla: Callable[[int], Awaitable[dict[str, Any]]]  # agent_id → çalışma agent'ı (_mcp, _bilgi…)
    araclar: Callable[[dict[str, Any], Any], Awaitable[list]]  # (agent, denetci) → FunctionSchema listesi
    talimat: Callable[[dict[str, Any]], str]  # agent → sistem talimatı (kişilik + kurallar + skill'ler)


GERI: Geri | None = None


class _SessizLLM:
    """Araç sarmalayıcıları bekleme cümlesini seslendirmek için llm.push_frame çağırır; Slack'te ses yok."""

    async def push_frame(self, *a: Any, **k: Any) -> None:
        return None

    async def queue_frame(self, *a: Any, **k: Any) -> None:
        return None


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
        from guardlar import Denetci, hazir_cumle

        agent = await GERI.agent_hazirla(self.agent_id)
        denetim: list[dict[str, Any]] = []
        denetci = Denetci(agent.get("guardlar"), olay=denetim.append)
        temiz, engel = await denetci.denetle(metin, "giris")
        ozet: dict[str, Any] = {
            "agent": agent,
            "araclar": [],
            "maliyet": 0.0,
            "kalemler": {},
            "denetim": denetim,
        }
        if engel:
            return hazir_cumle(engel), ozet
        semalar = await GERI.araclar(agent, denetci)
        araclar = {f.name: f for f in semalar}
        try:
            tanimlar = [
                {
                    "name": f.name,
                    "description": f.description or "",
                    "input_schema": {
                        "type": "object",
                        "properties": f.properties or {},
                        "required": f.required or [],
                    },
                }
                for f in semalar
            ]
            mesajlar = await self._gecmis(kanal, thread, ts) + [{"role": "user", "content": temiz}]
            if mesajlar[0]["role"] != "user":
                mesajlar = [{"role": "user", "content": temiz}]
            la = agent.get("llm") or {}
            ozel_model = str(agent.get("model") or "").startswith("k")  # özel sunucu modeli: Slack şimdilik yalnızca Claude
            istemci = anthropic.AsyncAnthropic()
            sonuc = "Bu isteği tamamlayamadım (çok fazla adım). Daha dar bir soru sorar mısınız?"
            if ozel_model:
                sonuc = "Bu agent özel sunucu modeli kullanıyor; Slack'te şimdilik yalnızca Claude modelli agent'lar cevap verebilir."
            for _ in range(0 if ozel_model else TUR_SINIRI):
                y = await istemci.messages.create(
                    model=agent["model"],
                    max_tokens=int(la.get("max_token") or 2000),
                    system=GERI.talimat(agent) + SLACK_NOTU,
                    messages=mesajlar,
                    **({"output_config": {"effort": la["efor"]}} if la.get("efor") else {}),
                    **({"tools": tanimlar} if tanimlar else {}),
                )
                tutar = claude_maliyeti(
                    agent["model"],
                    y.usage.input_tokens,
                    y.usage.output_tokens,
                    getattr(y.usage, "cache_read_input_tokens", 0) or 0,
                    getattr(y.usage, "cache_creation_input_tokens", 0) or 0,
                )
                if tutar:
                    ozet["maliyet"] += tutar
                    kalem = f"slack_llm ({agent['model']})"
                    ozet["kalemler"][kalem] = round(ozet["kalemler"].get(kalem, 0.0) + tutar, 6)
                if y.stop_reason == "refusal":
                    sonuc = "Bu isteğe yardımcı olamam."
                    break
                cagrilar = [b for b in y.content if b.type == "tool_use"]
                if not cagrilar:
                    sonuc = "".join(b.text for b in y.content if b.type == "text").strip() or "(boş cevap)"
                    break
                mesajlar.append({"role": "assistant", "content": y.content})
                sonuclar = []
                for c in cagrilar:
                    ozet["araclar"].append(c.name)
                    sonuclar.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": c.id,
                            "content": await _arac(araclar.get(c.name), c),
                        }
                    )
                mesajlar.append({"role": "user", "content": sonuclar})
        finally:
            for f in semalar:
                temizle = getattr(f.handler, "_pipecat_cleanup", None)
                if temizle:
                    try:
                        await temizle()
                    except Exception:
                        pass
        sonuc, engel = await denetci.denetle(sonuc, "cikis")
        if engel:
            sonuc = hazir_cumle(engel)
        return sonuc, ozet

    async def _kaydet(
        self, anahtar: str, kanal: str, dm: bool, soru: str, cevap: str, ozet: dict[str, Any]
    ) -> None:
        """Thread'in Geçmiş kaydını oluşturur ya da günceller (döküm, araçlar, maliyet, guard olayları)."""
        agent = ozet["agent"]
        async with OturumYapici() as s:
            a = await s.get(Arama, self._gorusmeler.get(anahtar, "")) if anahtar in self._gorusmeler else None
            if a is None:
                a = Arama(
                    kaynak="slack",
                    tur="sohbet",
                    telefon_maskeli=("Slack · DM" if dm else f"Slack · {kanal}")[:32],
                    durum="bitti",
                    arama_sonucu="cevaplandi",
                    agent_id=agent.get("id"),
                    agent_surum=agent.get("surum"),
                    kanal_id=self.kanal_id,
                    kanal_adi=self.ad,
                    gorusme_baslangic=simdi(),
                    dokum=[],
                    kullanilan_araclar=[],
                    denetim=[],
                    maliyet={"para_birimi": "USD", "kalemler": {}, "toplam": 0.0},
                )
                s.add(a)
                await s.flush()
                self._gorusmeler[anahtar] = a.id
            sn = round((simdi() - utc(a.gorusme_baslangic or simdi())).total_seconds(), 1)
            ad = agent.get("ad")
            a.dokum = [
                *(a.dokum or []),
                {"konusan": "Kullanıcı", "metin": soru, "sn": sn},
                {"konusan": "SERA", "metin": cevap, "sn": sn, "agent": ad},
            ]
            a.kullanilan_araclar = sorted(set((a.kullanilan_araclar or []) + ozet["araclar"]))
            a.denetim = (a.denetim or []) + ozet["denetim"]
            m = dict(a.maliyet or {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
            kalemler = dict(m.get("kalemler") or {})
            for k, v in ozet["kalemler"].items():
                kalemler[k] = round(kalemler.get(k, 0.0) + v, 6)
            m["kalemler"], m["toplam"] = kalemler, round(m.get("toplam", 0.0) + ozet["maliyet"], 6)
            a.maliyet = m
            a.sure_sn = int(sn)
            a.bitis = simdi()
            a.analiz = {"ozet": f"Slack yazışması ({len(a.dokum) // 2} mesaj): {soru[:150]}"}
            await s.commit()


async def _arac(f: Any, cagri: Any) -> str:
    """Agent aracını (Pipecat FunctionSchema) telefon dışında çalıştırır."""
    from types import SimpleNamespace

    if not f or not f.handler:
        return f"HATA: '{cagri.name}' aracı yok."
    kutu: dict[str, Any] = {}

    async def sonuc_al(sonuc: Any, *, properties: Any = None) -> None:
        kutu["sonuc"] = sonuc

    p = SimpleNamespace(
        function_name=cagri.name,
        tool_call_id=cagri.id,
        arguments=dict(cagri.input or {}),
        llm=_SessizLLM(),
        context=None,
        result_callback=sonuc_al,
    )
    try:
        await f.handler(p)
    except Exception as e:
        return f"HATA: {type(e).__name__}: {e}"
    return str(kutu.get("sonuc", "(sonuç yok)"))[:8000]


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
    global GERI
    GERI = geri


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
