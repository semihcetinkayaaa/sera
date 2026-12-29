"""SERA telefon sunucusu: arama API'si, Twilio ses akışı ve operasyon paneli.

Akış:
  1. Panel kullanıcısı (oturum çerezi) ya da entegrasyon (Bearer SERA_API_TOKEN, ör. n8n)
     POST /api/v1/aramalar  {telefon, alarm}
  2. SERA, Twilio'ya "bu numarayı ara, açılınca sesi wss://.../ws/<id>/<gizli> adresine akıt" der
  3. Telefon açılınca Twilio WebSocket'e bağlanır; SERA görüşmeyi yürütür (bot.run_bot)
  4. Görüşme bitince analiz (özet + karar) üretilir, her şey veritabanına yazılır
  5. GET /api/v1/aramalar/<id> durumu ve kararı verir; ANALIZ_WEBHOOK_URL varsa sonuç oraya da gider.
     Telefon açılmazsa (cevapsız, meşgul, telesekreter) karar "ulasilamadi" olur.

Çalıştırma:  uv run alembic upgrade head && uv run server.py   (Coolify'da Dockerfile ile)
"""

import asyncio
import base64
import contextlib
import hmac
import math
import re
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import aiohttp
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pipecat.frames.frames import CancelFrame, EndFrame
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import Connect, Dial, VoiceResponse

import agentler
import alt_agentler
import asterisk_sip
import bilgi
import cagri_log
import kalite
import kanallar
import kaynaklar
import mcp_yonetimi
import metrikler
import skiller
import slack_kanali
import teams_kanali
import widget_kanali
import yazisma
from agentler import ALANLAR, AgentGirdi, agent_sec, anlik_goruntu, varsayilani_hazirla
from analiz import webhooka_gonder
from bot import anahtarlari_kontrol_et, ayar, run_bot
from db import Agent, AgentSurumu, Arama, OturumYapici, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik
from kimlik import yonlendirici as kimlik_yonlendirici
from prompts import TEST_ALARMI
from tarayici import MetinSerializer, TarayiciSerializer

# Süren aramaların bellekteki çalışma bilgisi (gizli ses adresi, canlı döküm). Kalıcı her şey veritabanında.
CANLI: dict[str, dict[str, Any]] = {}
metrikler.AKTIF_GORUSME = CANLI.__len__

E164 = re.compile(r"^\+[1-9]\d{7,14}$")
SON_DURUMLAR = {"completed", "busy", "no-answer", "failed", "canceled"}
AMD_KONUSMA_ESIGI_MS = 4000  # Twilio: açılış konuşması bundan uzunsa telesekreter sayılır (varsayılan 2400)
TWILIO_SONUC = {
    "completed": "cevaplandi",
    "busy": "mesgul",
    "no-answer": "cevapsiz",
    "failed": "basarisiz",
    "canceled": "iptal",
}


@asynccontextmanager
async def yasam(app: FastAPI):
    cagri_log.kur(lambda: list(CANLI))  # görüşme başına teknik log (kalite analizi için)
    # Sunucu bir görüşmenin ortasında yeniden başladıysa o arama yarım kalmıştır: açık bırakma
    async with OturumYapici() as s:
        sonuc = await s.execute(
            update(Arama)
            .where(Arama.durum != "bitti")
            .values(
                durum="bitti",
                arama_sonucu="kesildi",
                karar="ulasilamadi",
                bitis=simdi(),
                hata="Sunucu yeniden başladığı için arama yarım kaldı",
            )
        )
        await s.commit()
        if sonuc.rowcount:
            logger.warning("{} yarım kalmış arama 'kesildi' olarak kapatıldı", sonuc.rowcount)
        await varsayilani_hazirla(s)
        try:
            await mcp_yonetimi.ortamdan_icere_aktar(s)
        except Exception as e:  # MCP içe aktarma sunucunun açılmasını engellemesin
            logger.error("MCP sunucuları içe aktarılamadı: {}", e)
        try:
            await kanallar.ortamdan_icere_aktar(s)
        except Exception as e:  # kanal içe aktarma da açılışı engellemesin
            logger.error("Twilio kanalı içe aktarılamadı: {}", e)
        try:
            await kaynaklar.ortamdan_icere_aktar(s)
        except Exception as e:
            logger.error("YZ kaynakları içe aktarılamadı: {}", e)
    asterisk_sip.kur(
        asterisk_sip.Geri(
            guncelle=guncelle,
            sonuclandir=sonuclandir,
            kriz_olay=sip_kriz_olayi,
            ses_baglandi=lambda gid: bool(CANLI.get(gid, {}).get("ws_baglandi")),
        )
    )
    # Yazılı kanallar (Slack, Teams) aynı agent hazırlığını kullanır
    yazisma.kur(yazisma.Geri(agent_hazirla=slack_agenti, araclar=slack_araclari, talimat=slack_talimati))
    # Widget'tan sesli görüşme: panelin tarayıcı ses yolunu (/ws/web) kullanır
    widget_kanali.SES = widget_kanali.SesGeri(ac=widget_ses_ac, canli=CANLI.get)
    slack_kanali.eslestir_arkada()
    yield
    await asterisk_sip.ARI.durdur()
    await slack_kanali.kapat()


async def _zenginlestir(s: AsyncSession, agent: dict[str, Any]) -> dict[str, Any]:
    """Agent anlık görüntüsüne skill, MCP sunucusu ve bilgi tabanlarını ekler (gizli değerler yalnızca
    bellekte). Skill'lerin gerektirdiği araçlar agent'a açılır."""
    skl = await skiller.calisma_skilleri(s, agent)
    agent = await skiller.skill_araclarini_ac(s, agent, skl)
    mcp = await mcp_yonetimi.calisma_sunuculari(s, agent)
    return {
        **agent,
        "_skiller": skl,
        **({"_mcp": mcp} if mcp is not None else {}),  # None: panel kaydı yok, ortamdaki sunucular
        "_bilgi": await bilgi.calisma_tabanlari(s, agent),
        "_kaynak": await kaynaklar.calisma_kaynaklari(s, agent),
    }


async def gorusme_agenti(s: AsyncSession, agent: dict[str, Any]) -> dict[str, Any]:
    """Görüşmede kullanılacak agent: kendi kaynakları + alt agent'ları (onlar da kendi kaynaklarıyla)."""
    ana = await _zenginlestir(s, agent)
    ana["_alt"] = await alt_agentler.calisma_alt_agentleri(s, agent, _zenginlestir)
    return ana


async def slack_agenti(agent_id: int) -> dict[str, Any]:
    """Slack'te cevap verecek agent: kendi kaynaklarıyla (MCP, bilgi tabanı, skill'ler)."""
    async with OturumYapici() as s:
        return await _zenginlestir(s, await agent_sec(s, agent_id))


async def slack_araclari(agent: dict[str, Any], denetci: Any, mcp: bool = True) -> list:
    """Yazışmada (Slack, Teams, widget) agent'ın araçları: MCP + bilgi tabanı + skill yükleme (telefon
    araçları yok). mcp=False (müşteri widget'ı): MCP / ops araçlarına hiç bağlanılmaz."""
    from bot import araclari_baglan

    baglanti = await araclari_baglan(agent) if mcp else None
    liste = list(baglanti.standard_tools if baglanti else [])
    if agent.get("_bilgi"):
        liste.append(
            bilgi.arama_araci(
                agent["_bilgi"], olay=lambda t, a, ay: denetci.sistem_olayi(t, a, ay, "arama", "arandı")
            )
        )
    skill_araci = skiller.yukleme_araci(
        agent.get("_skiller") or [],
        olay=lambda t, a, ay: denetci.sistem_olayi(t, a, ay, "skill", "yüklendi"),
    )
    if skill_araci:
        liste.append(skill_araci)
    return liste


def slack_talimati(agent: dict[str, Any]) -> str:
    from bot import sistem_talimati

    return sistem_talimati(agent["kisilik"]) + skiller.sistem_bolumu(agent.get("_skiller") or [])


app = FastAPI(title="SERA", docs_url=None, redoc_url=None, openapi_url=None, lifespan=yasam)
app.include_router(kimlik_yonlendirici)
app.include_router(agentler.yonlendirici)
app.include_router(mcp_yonetimi.yonlendirici)
app.include_router(bilgi.yonlendirici)
app.include_router(skiller.yonlendirici)
app.include_router(kanallar.yonlendirici)
app.include_router(kaynaklar.yonlendirici)
app.include_router(asterisk_sip.yonlendirici)
app.include_router(teams_kanali.yonlendirici)
app.include_router(widget_kanali.yonlendirici)
app.include_router(metrikler.yonlendirici)


def maskele(telefon: str) -> str:
    return telefon[:4] + "*" * max(len(telefon) - 6, 0) + telefon[-2:]


def genel_adres() -> str:
    return ayar("SERA_PUBLIC_URL").rstrip("/")


def iso(dt: datetime | None) -> str | None:
    return utc(dt).astimezone().isoformat(timespec="seconds") if dt else None


async def guncelle(gid: str, **alanlar: Any) -> None:
    async with OturumYapici() as s:
        await s.execute(update(Arama).where(Arama.id == gid).values(**alanlar))
        await s.commit()


async def arama_getir(gid: str) -> Arama | None:
    async with OturumYapici() as s:
        return await s.get(Arama, gid)


async def twilio_imzasi(request: Request) -> dict[str, str]:
    """Twilio'dan geldiği doğrulanan form verisini döndürür (X-Twilio-Signature)."""
    form = {k: str(v) for k, v in (await request.form()).items()}
    url = genel_adres() + request.url.path  # vekil sunucu arkasında request.url http olabilir
    imza = request.headers.get("X-Twilio-Signature", "")
    async with OturumYapici() as s:
        anahtarlar = await kanallar.imza_anahtarlari(s)  # her kanalın hesabı kendi token'ıyla imzalar
    if not any(RequestValidator(t).validate(url, form, imza) for t in anahtarlar):
        logger.warning("Twilio imzası geçersiz: {}", request.url.path)
        raise HTTPException(status_code=403, detail="Geçersiz imza")
    return form


def gorunum(a: Arama, dokum: bool = False) -> dict[str, Any]:
    """İstemciye dönen görünüm (telefon maskeli). dokum=True ise konuşma dökümü de eklenir:
    görüşme sürerken canlı satırlar, bitince analizdeki tam döküm."""
    calisma = CANLI.get(a.id, {})
    sonuc = {
        "gorusme_id": a.id,
        "durum": a.durum,
        "arama_sonucu": a.arama_sonucu,
        "karar": a.karar,
        "telefon": a.telefon_maskeli,
        "alarm": a.alarm,
        "kaynak": a.kaynak,
        "baslatan": a.baslatan.ad if a.baslatan else ("Entegrasyon (API)" if a.kaynak == "api" else None),
        "sure_sn": a.sure_sn,
        "ozet": (a.analiz or {}).get("ozet"),
        "analiz": a.analiz,
        "kullanilan_araclar": a.kullanilan_araclar,
        "maliyet": a.maliyet,
        "olusturma": iso(a.olusturma),
        "gorusme_baslangic": iso(a.gorusme_baslangic),
        "bitis": iso(a.bitis),
        "son_satir": (calisma.get("canli") or [None])[-1],
        "tur": a.tur,
        "katilim": a.katilim,
        "kriz": a.kriz,
        "denetim": a.denetim if a.denetim is not None else calisma.get("denetim"),
        "kanal": {"id": a.kanal_id, "ad": a.kanal_adi} if a.kanal_adi else None,
        "agent": (
            {"id": a.agent_id, "ad": a.agent.ad if a.agent else "(silinmiş)", "surum": a.agent_surum}
            if a.agent_id
            else ({"id": None, "ad": "Taslak", "surum": None} if a.kaynak == "test" else None)
        ),
    }
    sonuc["kalite"] = a.kalite
    sonuc["teknik_log_satir"] = len(a.teknik_log or [])
    if dokum:
        sonuc["dokum"] = a.dokum if a.dokum is not None else calisma.get("canli", [])
    return sonuc


def twilio_maliyeti(sure_sn: int | None, fiyat: float | None) -> float | None:
    if not fiyat or sure_sn is None:
        return None
    return math.ceil(int(sure_sn) / 60) * float(fiyat)  # Twilio başlayan her dakikayı ücretlendirir


SONUCLANIYOR: set[str] = set()


async def sonuclandir(gid: str) -> None:
    """Aramayı "bitti" yapar (bir kez), kalıcı kaydı tamamlar ve sonucu webhook'a gönderir.
    Aynı arama için eşzamanlı ikinci çağrı (ör. hat kapandı olayı) beklemeden döner: ilk çağrı
    görüşme verisini (analiz) taşır, ikincisi boş veriyle kararı ezmemeli."""
    if gid in SONUCLANIYOR:
        return
    SONUCLANIYOR.add(gid)
    try:
        await _sonuclandir(gid)
    finally:
        SONUCLANIYOR.discard(gid)


async def _sonuclandir(gid: str) -> None:
    calisma = CANLI.pop(gid, {})
    if bitince := calisma.get("bitince"):  # ör. widget'ın eşzamanlı görüşme sayacı
        try:
            bitince(gid)
        except Exception as e:
            logger.warning("Görüşme bitiş işlemi çalışmadı: {}", e)
    teknik_log = cagri_log.al(gid)
    async with OturumYapici() as s:
        a = await s.get(Arama, gid)
        if not a or a.durum == "bitti":
            return
        if teknik_log:
            a.teknik_log = teknik_log
        kayit = calisma.get("kayit")
        kriz_bildirimi: tuple[str, str | None] | None = None
        if a.tur == "kriz":
            a.karar, kriz_bildirimi = kriz_karari(a, kayit, calisma.get("kriz_durum") or {})
        elif a.arama_sonucu == "telesekreter":
            a.karar = "ulasilamadi"  # telesekretere konuşulan alarm üstlenilmiş sayılmaz
        elif kayit:
            a.karar = kayit["analiz"]["karar"]
        else:
            a.karar = "ulasilamadi"
        maliyet = dict((kayit or {}).get("maliyet") or {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
        kanal = await kanallar.kanal_getir(s, a.kanal_id) if a.twilio_sure_sn is not None else None
        if (tutar := twilio_maliyeti(a.twilio_sure_sn, kanal and kanal.dakika_fiyati)) is not None:
            etiket = "telefon (SIP)" if kanal and kanal.tur == "sip" else "telefon (Twilio)"
            maliyet["kalemler"] = {**maliyet.get("kalemler", {}), etiket: round(tutar, 6)}
            maliyet["toplam"] = round(maliyet.get("toplam", 0.0) + tutar, 6)
        if kayit:
            a.sure_sn = kayit.get("sure_sn")
            a.analiz = kayit.get("analiz")
            a.kullanilan_araclar = kayit.get("kullanilan_araclar")
            a.kullanim = kayit.get("kullanim")
            a.dokum = kayit.get("dokum")
            a.denetim = kayit.get("denetim")
        elif calisma.get("canli"):
            a.dokum = calisma["canli"]
        if a.denetim is None and calisma.get("denetim"):
            a.denetim = calisma["denetim"]
        a.maliyet = maliyet
        a.durum = "bitti"
        a.bitis = simdi()
        await s.commit()
        await s.refresh(a)
        logger.info("☎️  Arama {} bitti: {} / {}", gid[:8], a.arama_sonucu, a.karar)
        kanal_nesnesi = calisma.get("kanal")
        metrikler.gorusme_bitti(
            a,
            kanal_nesnesi.tur
            if kanal_nesnesi
            else (a.kaynak if a.kaynak in ("web", "test", "widget") else "yok"),
            maliyet,
        )
        gorunus = gorunum(a)
        tur, bildirim_url = a.tur, a.geri_bildirim_url
    if tur == "kriz":
        if kriz_bildirimi and bildirim_url:
            await kriz_bildir(bildirim_url, gid, *kriz_bildirimi)
    elif gorunus["kaynak"] not in ("test", "widget"):  # test ve widget görüşmeleri n8n'e bildirilmez
        await webhooka_gonder(gorunus)


ULASILAMADI_NEDEN = {
    "cevapsiz": "telefonu açmadı",
    "mesgul": "meşguldü",
    "telesekreter": "telesekretere düştü",
    "basarisiz": "arama bağlanamadı",
    "iptal": "arama iptal edildi",
    "kesildi": "görüşme yarım kaldı",
}


def kriz_karari(a: Arama, kayit: dict | None, kriz_durum: dict) -> tuple[str, tuple[str, str | None] | None]:
    """Kriz hattı davetinin sonucu: (karar, Purpleline'a gidecek bildirim ya da None).
    Katılım bildirimi konferans olayından ayrıca gelir; burada yalnızca katılmayanlar bildirilir."""
    if a.katilim in ("katildi", "ayrildi") or kriz_durum.get("baglan"):
        return "katildi", None
    if kriz_durum.get("neden"):
        return "gelemiyor", ("gelemiyor", kriz_durum["neden"])
    if a.arama_sonucu in ULASILAMADI_NEDEN or not kayit or kayit["analiz"]["karar"] == "konusulmadi":
        return "ulasilamadi", ("ulasilamadi", ULASILAMADI_NEDEN.get(a.arama_sonucu or "", "görüşme olmadı"))
    ozet = (kayit.get("analiz") or {}).get("ozet")
    return "gelemiyor", ("gelemiyor", ozet or "kriz hattına bağlanmayı kabul etmedi")


async def kriz_bildir(url: str, gid: str, olay: str, not_: str | None = None) -> None:
    """Kriz hattı katılım durumunu davet edenin verdiği adrese bildirir (ör. Purpleline)."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as oturum:
            async with oturum.post(url, json={"olay": olay, "not": not_, "gorusme_id": gid}) as r:
                logger.info("Kriz hattı bildirimi {} → {}: HTTP {}", gid[:8], olay, r.status)
    except Exception as e:
        logger.error("Kriz hattı bildirimi gönderilemedi ({}): {}", olay, e)


# ---------------------------------------------------------------- API: aramalar


class Alarm(BaseModel):
    ad: str = Field(min_length=1, max_length=200)
    onem: str = Field(default="kritik", max_length=30)
    detay: str = Field(default="", max_length=1000)


class AramaIstegi(BaseModel):
    telefon: str = Field(description="E.164 biçiminde, ör. +905321234567")
    alarm: Alarm | None = None
    kisi_adi: str | None = Field(
        default=None, max_length=60, description="Selamlamada kullanılır: 'Merhaba Ayşe'"
    )
    agent_id: int = Field(description="Görüşmeyi yapacak agent (panel → Agentlar, adın yanındaki #)")
    kanal_id: int = Field(description="Aramanın yapılacağı kanal (panel → Kanallar, adın yanındaki #)")


@app.get("/health")
async def saglik() -> dict[str, str]:
    return {"durum": "ok"}


@app.post("/api/v1/aramalar", status_code=201)
async def arama_baslat(
    istek: AramaIstegi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    telefon = re.sub(r"[\s()-]", "", istek.telefon)
    if not E164.match(telefon):
        raise HTTPException(status_code=422, detail="Telefon E.164 biçiminde olmalı (ör. +905321234567)")
    if not genel_adres():
        raise HTTPException(status_code=503, detail="SERA_PUBLIC_URL ayarlı değil")
    kanal = await kanallar.arama_kanali_sec(s, istek.kanal_id)
    agent = await gorusme_agenti(s, await agent_sec(s, istek.agent_id))

    a = Arama(
        kaynak=k.kaynak,
        agent_id=agent["id"],
        agent_surum=agent["surum"],
        kanal_id=kanal.id,
        kanal_adi=kanal.ad,
        baslatan_id=k.kullanici.id if k.kullanici else None,
        telefon_maskeli=maskele(telefon),
        alarm=(
            {**istek.alarm.model_dump(), **({"kisi_adi": istek.kisi_adi.strip()} if istek.kisi_adi else {})}
            if istek.alarm
            else None
        ),
    )
    s.add(a)
    await s.commit()
    gid, gizli = a.id, secrets.token_urlsafe(24)
    CANLI[gid] = {"gizli": gizli, "ws_baglandi": False, "canli": [], "agent": agent, "kanal": kanal}

    if kanal.tur == "sip":
        await sip_aramasi(gid, telefon, kanal)
    else:
        ws_adresi = re.sub(r"^http", "ws", genel_adres()) + f"/ws/{gid}/{gizli}"  # https → wss
        twiml = VoiceResponse()
        baglan = Connect()
        baglan.stream(url=ws_adresi)
        twiml.append(baglan)
        await twilio_aramasi(gid, telefon, twiml, kanal)
    kim = k.kullanici.eposta if k.kullanici else "API"
    logger.info("📞 Arama başlatıldı {} → {} ({}, kanal {})", gid[:8], maskele(telefon), kim, kanal.ad)
    return gorunum(await arama_getir(gid))


async def sip_aramasi(
    gid: str,
    telefon: str,
    kanal: kanallar.TelefonKanali,
    *,
    kriz_oda: str | None = None,
    dogrudan: bool = False,
) -> None:
    """Operatör (SIP trunk) üzerinden Asterisk ile aramayı başlatır. Hata olursa kaydı kapatır."""
    try:
        await asterisk_sip.ara(gid, telefon, kanal, kriz_oda=kriz_oda, dogrudan=dogrudan)
    except Exception as e:
        neden = e.detail if isinstance(e, HTTPException) else str(e)
        logger.error("SIP araması başlatılamadı ({}): {}", maskele(telefon), neden)
        await guncelle(gid, arama_sonucu="basarisiz", hata=str(neden)[:500])
        await sonuclandir(gid)
        raise HTTPException(status_code=502, detail=f"SIP araması başlatılamadı: {str(neden)[:200]}") from e
    await guncelle(gid, twilio_sid=f"sera-{gid}-t")  # kriz hattı işlemleri için kanal kimliği


async def sip_kriz_olayi(gid: str, olay: str) -> None:
    """SIP kriz hattı: konferansa katıldı / ayrıldı → davet edene (Purpleline) bildirilir."""
    async with OturumYapici() as s:
        a = await s.get(Arama, gid)
        if not a:
            return
        if olay == "katildi" and a.durum in ("araniyor", "caliyor"):
            a.durum, a.gorusme_baslangic = "gorusuluyor", simdi()
            await s.commit()
        url = a.geri_bildirim_url
    if url:
        await kriz_bildir(url, gid, olay)


async def twilio_aramasi(gid: str, telefon: str, twiml: VoiceResponse, kanal: kanallar.TelefonKanali) -> None:
    """Twilio ile aramayı başlatır (durum ve telesekreter geri çağrılarıyla). Hata olursa kaydı kapatır."""
    secenekler: dict[str, Any] = {
        "to": telefon,
        "from_": kanal.numara,
        "twiml": str(twiml),
        "timeout": kanal.calma_sn,
        "status_callback": f"{genel_adres()}/twilio/durum/{gid}",
        "status_callback_event": ["initiated", "ringing", "answered", "completed"],
        "status_callback_method": "POST",
    }
    if kanal.telesekreter:
        # Telesekreter algılama (arka planda): görüşme hemen başlar, sonuç birkaç saniye sonra gelir
        secenekler |= {
            "machine_detection": "Enable",
            "async_amd": "true",
            "async_amd_status_callback": f"{genel_adres()}/twilio/amd/{gid}",
            "async_amd_status_callback_method": "POST",
            # Varsayılan 2400 ms: "Alo, efendim, buyurun…" gibi uzun açılışlar telesekreter sanılıyordu
            "machine_detection_speech_threshold": AMD_KONUSMA_ESIGI_MS,
        }
    try:
        cagri = await asyncio.to_thread(kanal.istemci().calls.create, **secenekler)
    except Exception as e:
        logger.error("Twilio araması başlatılamadı ({}): {}", maskele(telefon), e)
        await guncelle(gid, arama_sonucu="basarisiz", hata=str(e)[:500])
        await sonuclandir(gid)
        raise HTTPException(status_code=502, detail=f"Twilio araması başlatılamadı: {str(e)[:200]}") from e
    await guncelle(gid, twilio_sid=cagri.sid)


# ---------------------------------------------------------------- API: kriz hattı (arıza toplantısı)


class Kriz(BaseModel):
    baslik: str = Field(min_length=1, max_length=200)
    onem: str = Field(default="", max_length=30)
    ozet: str = Field(default="", max_length=1000)
    yonetici: str = Field(default="", max_length=120)
    rol: str = Field(default="", max_length=60)


class KrizDavetIstegi(BaseModel):
    telefon: str
    kisi_adi: str | None = Field(default=None, max_length=60)
    oda: str = Field(
        pattern=r"^[A-Za-z0-9_-]{1,60}$", description="Konferans odası (aynı arıza için aynı ad)"
    )
    dogrudan: bool = Field(default=False, description="True: SERA konuşmadan kişiyi hemen hatta bağlar")
    kriz: Kriz
    geri_bildirim_url: str | None = Field(default=None, max_length=500)
    agent_id: int = Field(description="Görüşmeyi yapacak agent (panel → Agentlar, adın yanındaki #)")
    kanal_id: int = Field(description="Aramanın yapılacağı kanal (panel → Kanallar, adın yanındaki #)")


def konferans(twiml: VoiceResponse, oda: str) -> None:
    """Kişiyi kriz hattına (Twilio konferansı) bağlayan TwiML. Katılma/ayrılma olayları SERA'ya bildirilir."""
    dial = Dial()
    dial.conference(
        f"sera-{oda}",
        beep=True,
        start_conference_on_enter=True,
        end_conference_on_exit=False,
        wait_url="",  # tek başınayken müzik yerine sessizlik
        status_callback=f"{genel_adres()}/twilio/konferans",
        status_callback_event="join leave",
        status_callback_method="POST",
    )
    twiml.append(dial)


@app.post("/api/v1/kriz/davetler", status_code=201)
async def kriz_daveti(
    istek: KrizDavetIstegi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Bir kişiyi kriz hattına çağırır: SERA arar, arızayı anlatır, kabul ederse konferansa bağlar.
    Katılım durumu (katildi, ayrildi, gelemiyor, ulasilamadi) geri_bildirim_url'e POST edilir."""
    telefon = re.sub(r"[\s()-]", "", istek.telefon)
    if not E164.match(telefon):
        raise HTTPException(status_code=422, detail="Telefon E.164 biçiminde olmalı (ör. +905321234567)")
    if not genel_adres():
        raise HTTPException(status_code=503, detail="SERA_PUBLIC_URL ayarlı değil")
    url = istek.geri_bildirim_url
    yerel = bool(url and re.match(r"^http://(localhost|127\.0\.0\.1)[:/]", url))
    if url and not (url.startswith("https://") or (yerel and not genel_adres().startswith("https"))):
        raise HTTPException(status_code=422, detail="geri_bildirim_url https olmalı")
    kriz = istek.kriz.model_dump()
    kanal = await kanallar.arama_kanali_sec(s, istek.kanal_id)
    agent = await gorusme_agenti(s, await agent_sec(s, istek.agent_id))
    a = Arama(
        kaynak=k.kaynak,
        agent_id=agent["id"],
        agent_surum=agent["surum"],
        kanal_id=kanal.id,
        kanal_adi=kanal.ad,
        baslatan_id=k.kullanici.id if k.kullanici else None,
        telefon_maskeli=maskele(telefon),
        tur="kriz",
        oda=istek.oda,
        kriz=kriz,
        geri_bildirim_url=url,
        alarm={
            "ad": f"Kriz hattı: {istek.kriz.baslik}"[:200],
            "onem": istek.kriz.onem or "kriz",
            "detay": istek.kriz.ozet,
            **({"kisi_adi": istek.kisi_adi.strip()} if istek.kisi_adi else {}),
        },
    )
    s.add(a)
    await s.commit()
    gid = a.id
    if kanal.tur == "sip":
        CANLI[gid] = {
            "gizli": secrets.token_urlsafe(24),
            "ws_baglandi": False,
            "canli": [],
            "kanal": kanal,
            **({} if istek.dogrudan else {"agent": agent}),
        }
        await sip_aramasi(gid, telefon, kanal, kriz_oda=istek.oda, dogrudan=istek.dogrudan)
        logger.info("🆘 Kriz hattı daveti (SIP) {} → {} (oda {})", gid[:8], maskele(telefon), istek.oda)
        return gorunum(await arama_getir(gid))
    twiml = VoiceResponse()
    if istek.dogrudan:
        # Konuşma yok: kısa bir anonsla doğrudan hatta
        CANLI[gid] = {"gizli": secrets.token_urlsafe(24), "ws_baglandi": False, "canli": [], "kanal": kanal}
        twiml.say(
            f"Kriz hattına bağlanıyorsunuz: {istek.kriz.baslik}.", voice="Polly.Filiz", language="tr-TR"
        )
    else:
        gizli = secrets.token_urlsafe(24)
        CANLI[gid] = {"gizli": gizli, "ws_baglandi": False, "canli": [], "agent": agent, "kanal": kanal}
        baglan = Connect()
        baglan.stream(url=re.sub(r"^http", "ws", genel_adres()) + f"/ws/{gid}/{gizli}")
        twiml.append(baglan)
    # SERA görüşmeyi "bağla" diyerek bitirirse ses akışı kapanır ve Twilio bir sonraki adıma geçer: konferans
    konferans(twiml, istek.oda)
    await twilio_aramasi(gid, telefon, twiml, kanal)
    logger.info(
        "🆘 Kriz hattı daveti {} → {} (oda {}, {})",
        gid[:8],
        maskele(telefon),
        istek.oda,
        "doğrudan" if istek.dogrudan else "SERA görüşmesiyle",
    )
    return gorunum(await arama_getir(gid))


class HatIslemi(BaseModel):
    islem: str = Field(pattern="^(sessiz|sesli|cikar)$")


@app.post("/api/v1/kriz/katilimcilar/{gid}")
async def kriz_hat_islemi(
    gid: str, istek: HatIslemi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Kriz hattındaki kişiyi sessize al, sesini aç ya da hattan çıkar."""
    a = await s.get(Arama, gid)
    if not a or a.tur != "kriz":
        raise HTTPException(status_code=404, detail="Kriz hattı görüşmesi bulunamadı")
    if a.katilim != "katildi" or not (a.konferans_sid and a.twilio_sid):
        raise HTTPException(status_code=409, detail="Kişi şu an kriz hattında değil")
    if not (kanal := await kanallar.kanal_getir(s, a.kanal_id)):
        raise HTTPException(status_code=503, detail="Bu aramanın telefon kanalı artık yok")
    if kanal.tur == "sip":
        try:
            await asterisk_sip.hat_islemi(gid, istek.islem)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Asterisk işlemi yapılamadı: {str(e)[:200]}") from e
        logger.info("Kriz hattı (SIP) {} → {}", gid[:8], istek.islem)
        return {"ok": True}
    katilimci = kanal.istemci().conferences(a.konferans_sid).participants(a.twilio_sid)
    try:
        if istek.islem == "cikar":
            await asyncio.to_thread(katilimci.delete)
        else:
            await asyncio.to_thread(katilimci.update, muted=istek.islem == "sessiz")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Twilio işlemi yapılamadı: {str(e)[:200]}") from e
    logger.info("Kriz hattı {} → {}", gid[:8], istek.islem)
    return {"ok": True}


@app.get("/api/v1/aramalar")
async def arama_listesi(
    durum: str = Query(default="tumu", pattern="^(tumu|aktif|bitti)$"),
    karar: str | None = Query(default=None, max_length=24),
    kaynak: str | None = Query(default=None, pattern="^(panel|api|web|test)$"),
    sayfa: int = Query(default=1, ge=1),
    adet: int = Query(default=25, ge=1, le=100),
    k: Kimlik = Depends(kimlik),
    s: AsyncSession = Depends(oturum_al),
) -> dict[str, Any]:
    """Aramalar, en yeni önce. durum=aktif o anda süren tüm aramaları verir (kim başlatmış olursa olsun)."""
    sorgu = select(Arama)
    if durum == "aktif":
        sorgu = sorgu.where(Arama.durum != "bitti")
    elif durum == "bitti":
        sorgu = sorgu.where(Arama.durum == "bitti")
    if karar:
        sorgu = sorgu.where(Arama.karar == karar)
    # Agent ekranındaki test görüşmeleri canlı ekrana ve geçmişe karışmaz (yalnızca kaynak=test ile)
    sorgu = sorgu.where(Arama.kaynak == kaynak) if kaynak else sorgu.where(Arama.kaynak != "test")
    toplam = await s.scalar(select(func.count()).select_from(sorgu.subquery()))
    satirlar = await s.scalars(sorgu.order_by(Arama.olusturma.desc()).offset((sayfa - 1) * adet).limit(adet))
    return {"toplam": toplam, "sayfa": sayfa, "adet": adet, "aramalar": [gorunum(a) for a in satirlar]}


@app.get("/api/v1/aramalar/{gid}")
async def arama_durumu(
    gid: str,
    dokum: bool = False,
    log: bool = False,
    k: Kimlik = Depends(kimlik),
    s: AsyncSession = Depends(oturum_al),
) -> dict[str, Any]:
    if not (a := await s.get(Arama, gid)):
        raise HTTPException(status_code=404, detail="Arama bulunamadı")
    sonuc = gorunum(a, dokum=dokum)
    if log:  # paneldeki "Teknik log" sekmesi (numaralar zaten maskeli)
        sonuc["teknik_log"] = a.teknik_log or []
    return sonuc


@app.post("/api/v1/aramalar/{gid}/kalite-analizi")
async def kalite_analizi(
    gid: str, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Panelde "Analiz et": dökümü ve teknik logu inceleyip sorunları ve iyileştirme önerilerini çıkarır."""
    if not (a := await s.get(Arama, gid)):
        raise HTTPException(status_code=404, detail="Arama bulunamadı")
    if a.durum != "bitti":
        raise HTTPException(status_code=409, detail="Görüşme bitince analiz edilebilir")
    if not a.dokum and not a.teknik_log:
        raise HTTPException(status_code=422, detail="Bu görüşmede incelenecek döküm ya da log yok")
    agent = None
    if a.agent_id and a.agent_surum:
        surum = await s.scalar(
            select(AgentSurumu).where(AgentSurumu.agent_id == a.agent_id, AgentSurumu.surum == a.agent_surum)
        )
        if surum:
            ic = surum.icerik or {}
            agent = {x: ic.get(x) for x in ("ad", "model", "ses", "hiz", "stt", "llm")} | {
                "kisilik": (ic.get("kisilik") or "")[:4000]
            }
    try:
        sonuc, bilgi_ = await kalite.analiz_et(
            kalite.girdi_hazirla(gorunum(a, dokum=True), a.teknik_log, agent)
        )
    except Exception as e:
        logger.error("Kalite analizi başarısız {}: {}", gid[:8], e)
        raise HTTPException(status_code=502, detail=f"Analiz yapılamadı: {str(e)[:200]}") from e
    a.kalite = (
        sonuc.model_dump()
        | bilgi_
        | {"zaman": iso(simdi()), "isteyen": k.kullanici.ad if k.kullanici else "API"}
    )
    await s.commit()
    logger.info("🔍 Kalite analizi {}: puan {}, {} sorun", gid[:8], sonuc.puan, len(sonuc.sorunlar))
    return a.kalite


@app.get("/api/v1/ozet")
async def ozet(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    """Panelin üst şeridi: süren aramalar, bugün ve son 30 gün."""
    bugun = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    otuz_gun = bugun - timedelta(days=30)
    gercek = Arama.kaynak != "test"
    aktif = await s.scalar(select(func.count()).where(Arama.durum != "bitti", gercek))
    tumu = list(await s.scalars(select(Arama).where(Arama.olusturma >= otuz_gun, gercek)))
    son = [
        a for a in tumu if a.kaynak not in ("slack", "teams", "widget")
    ]  # arama sayıları: yazışmalar hariç
    bugunku = [a for a in son if utc(a.olusturma) >= bugun]
    bugun_tumu = [a for a in tumu if utc(a.olusturma) >= bugun]

    def toplam_maliyet(liste: list[Arama]) -> float:
        return round(sum((a.maliyet or {}).get("toplam", 0.0) for a in liste), 4)

    biten = [a for a in bugunku if a.durum == "bitti"]
    return {
        "aktif": aktif,
        "bugun": len(bugunku),
        "bugun_ustlenilen": sum(1 for a in biten if a.karar == "ustlendi"),
        "bugun_ulasilamayan": sum(1 for a in biten if a.karar == "ulasilamadi"),
        "bugun_maliyet": toplam_maliyet(bugun_tumu),
        "otuz_gun": len(son),
        "otuz_gun_maliyet": toplam_maliyet(tumu),
    }


# ---------------------------------------------------------------- tarayıcıdan (web) görüşme


class WebGorusmeIstegi(BaseModel):
    alarm: Alarm | None = None
    agent_id: int = Field(description="Görüşmeyi yapacak agent (panel → Agentlar, adın yanındaki #)")


WEB_BAGLANMA_SN = 60


async def web_baglanmazsa_kapat(gid: str) -> None:
    """Tarayıcı ses bağlantısını hiç açmazsa (mikrofon izni verilmedi, sekme kapandı) kaydı kapat."""
    await asyncio.sleep(WEB_BAGLANMA_SN)
    if (c := CANLI.get(gid)) and not c["ws_baglandi"]:
        await guncelle(gid, arama_sonucu="baglanmadi", hata="Tarayıcı ses bağlantısını açmadı")
        await sonuclandir(gid)


@app.post("/api/v1/web-gorusmeler", status_code=201)
async def web_gorusme_baslat(
    istek: WebGorusmeIstegi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Panelden, tarayıcının mikrofonu ve hoparlörüyle SERA görüşmesi (telefonsuz)."""
    if not k.kullanici:
        raise HTTPException(status_code=403, detail="Web görüşmesi yalnızca panel kullanıcılarına açık")
    agent = await gorusme_agenti(s, await agent_sec(s, istek.agent_id))
    a = Arama(
        kaynak="web",
        agent_id=agent["id"],
        agent_surum=agent["surum"],
        baslatan_id=k.kullanici.id,
        telefon_maskeli="Tarayıcı",
        alarm=istek.alarm.model_dump() if istek.alarm else None,
    )
    s.add(a)
    await s.commit()
    gizli = secrets.token_urlsafe(24)
    CANLI[a.id] = {"gizli": gizli, "ws_baglandi": False, "canli": [], "agent": agent}
    asyncio.create_task(web_baglanmazsa_kapat(a.id))
    logger.info("🌐 Web görüşmesi açıldı {} ({})", a.id[:8], k.kullanici.eposta)
    return {**gorunum(await arama_getir(a.id)), "ses_yolu": f"/ws/web/{a.id}/{gizli}"}


async def widget_ses_ac(
    *,
    agent_id: int,
    ek_talimat: str,
    musteri: bool,
    azami_sn: int,
    bitince: Callable[[str], None],
    alanlar: dict[str, Any],
) -> tuple[str, str]:
    """Web sitesi widget'ından sesli görüşme kaydı (widget_kanali doğrulamayı ve sınırları yapar).
    Müşteri modunda MCP / ops araçları ve alt agent'lar hiç verilmez (yalnızca bilgi tabanı ve skill'ler)."""
    async with OturumYapici() as s:
        agent = await gorusme_agenti(s, await agent_sec(s, agent_id))
        if musteri:
            agent = {**agent, "mcp_ops": False, "mcp_purpleline": False, "mcp": [], "_mcp": [], "_alt": []}
        agent = {**agent, "kisilik": (agent.get("kisilik") or "") + ek_talimat}
        a = Arama(kaynak="widget", tur="sohbet", agent_id=agent["id"], agent_surum=agent["surum"], **alanlar)
        s.add(a)
        await s.commit()
    gizli = secrets.token_urlsafe(24)
    CANLI[a.id] = {
        "gizli": gizli,
        "ws_baglandi": False,
        "canli": [],
        "agent": agent,
        "azami_sn": azami_sn,
        "bitince": bitince,
    }
    asyncio.create_task(web_baglanmazsa_kapat(a.id))
    logger.info("📞 Widget sesli görüşmesi açıldı {} ({})", a.id[:8], alanlar.get("kanal_adi"))
    return a.id, gizli


async def tarayici_akisi_dogrula(websocket: WebSocket, gid: str, gizli: str) -> dict | None:
    """Panelden açılan tek kullanımlık WebSocket: gizli anahtar ve kaynak (Origin) doğrulanır."""
    calisma = CANLI.get(gid)
    origin = websocket.headers.get("origin", "")
    yerel = origin.startswith(("http://localhost", "http://127.0.0.1")) and not genel_adres().startswith(
        "https"
    )
    if (
        not calisma
        or calisma["ws_baglandi"]
        or not hmac.compare_digest(gizli.encode(), calisma["gizli"].encode())
        or not (origin == genel_adres() or yerel)
    ):
        logger.warning("Tarayıcı akışı reddedildi: {}", gid[:8])
        await websocket.close(code=4003)
        return None
    calisma["ws_baglandi"] = True  # tek kullanımlık
    return calisma


@app.websocket("/ws/web/{gid}/{gizli}")
async def web_ses_akisi(websocket: WebSocket, gid: str, gizli: str) -> None:
    if not (calisma := await tarayici_akisi_dogrula(websocket, gid, gizli)):
        return
    a = await arama_getir(gid)
    await websocket.accept()
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=TarayiciSerializer(),
        ),
    )
    baslangic = time.time()
    await guncelle(gid, durum="gorusuluyor", arama_sonucu="web", gorusme_baslangic=simdi())
    zamanlayici = None
    if azami := calisma.get("azami_sn"):  # widget: görüşmenin en uzun süresi

        async def sure_doldu() -> None:
            await asyncio.sleep(azami)
            logger.info("⏱️ Görüşme {} süre sınırına ulaştı ({} sn)", gid[:8], azami)
            with contextlib.suppress(Exception):
                await websocket.close(code=4008)

        zamanlayici = asyncio.create_task(sure_doldu())

    def canli_yaz(konusan: str, metin: str, agent: str | None = None) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append(
            {"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)}
            | ({"agent": agent} if agent else {})
        )

    try:
        calisma["kayit"] = await run_bot(
            transport,
            alarm=a.alarm,
            oturum=gid,
            kanal="web",
            webhook=False,
            olay=canli_yaz,
            agent=calisma.get("agent"),
            denetim_olay=calisma.setdefault("denetim", []).append,
            kriz=a.kriz if a.tur == "kriz" else None,
            kriz_durum=calisma.setdefault("kriz_durum", {}),
        )
    finally:
        if zamanlayici:
            zamanlayici.cancel()
        await sonuclandir(gid)


# ---------------------------------------------------------------- agent testi (agent ekranından)

TEST_KRIZI = {
    "baslik": "Ödeme servisi yanıt vermiyor",
    "onem": "kritik",
    "ozet": "Son on dakikadır ödemelerin yarısı zaman aşımına düşüyor; kriz hattında ekip toplanıyor.",
    "yonetici": "Test Yöneticisi",
    "rol": "backend",
}


class TestIstegi(BaseModel):
    agent_id: int | None = None
    taslak: AgentGirdi | None = Field(default=None, description="Kaydedilmemiş hali denemek için (yönetici)")
    senaryo: Literal["alarmsiz", "alarm", "kriz"] = "alarmsiz"
    mod: Literal["ses", "metin"] = "ses"
    araclar: bool = Field(default=True, description="False: MCP araçları kapalı (yalnızca konuşma)")


@app.post("/api/v1/test-gorusmeleri", status_code=201)
async def test_gorusmesi(
    istek: TestIstegi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Agent ekranından deneme görüşmesi (sesli ya da yazılı). Canlı ekrana, geçmişe, özete ve
    n8n'e karışmaz; agent'ın test geçmişinde görünür."""
    if not k.kullanici:
        raise HTTPException(status_code=403, detail="Test görüşmesi yalnızca panel kullanıcılarına açık")
    kayitli = await s.get(Agent, istek.agent_id) if istek.agent_id is not None else None
    if istek.agent_id is not None and not kayitli:
        raise HTTPException(status_code=404, detail="Agent bulunamadı")
    if istek.taslak:
        if k.kullanici.rol != "yonetici":
            raise HTTPException(status_code=403, detail="Kaydedilmemiş hali yalnızca yöneticiler deneyebilir")
        taslak = istek.taslak.degerler()
        ayni = kayitli is not None and all(getattr(kayitli, x) == taslak[x] for x in ALANLAR)
        agent = {"id": kayitli.id if kayitli else None, "surum": kayitli.surum if ayni else None, **taslak}
    elif kayitli:
        agent = anlik_goruntu(kayitli)
    else:
        raise HTTPException(status_code=422, detail="agent_id ya da taslak gerekli")
    agent = await gorusme_agenti(s, agent)
    if not istek.araclar:
        agent = {**agent, "mcp_ops": False, "mcp_purpleline": False, "mcp": [], "_mcp": []}
    kriz = TEST_KRIZI if istek.senaryo == "kriz" else None
    a = Arama(
        kaynak="test",
        baslatan_id=k.kullanici.id,
        telefon_maskeli="Test · " + ("yazılı" if istek.mod == "metin" else "sesli"),
        agent_id=agent["id"],
        agent_surum=agent["surum"],
        tur="kriz" if kriz else "alarm",
        oda="test" if kriz else None,
        kriz=kriz,
        alarm=(
            {"ad": f"Kriz hattı: {kriz['baslik']}", "onem": kriz["onem"], "detay": kriz["ozet"]}
            if kriz
            else dict(TEST_ALARMI)
            if istek.senaryo == "alarm"
            else None
        ),
    )
    s.add(a)
    await s.commit()
    gizli = secrets.token_urlsafe(24)
    CANLI[a.id] = {"gizli": gizli, "ws_baglandi": False, "canli": [], "agent": agent}
    asyncio.create_task(web_baglanmazsa_kapat(a.id))
    logger.info(
        "🧪 Test görüşmesi {} ({}, {}, agent {} s{})",
        a.id[:8],
        istek.mod,
        istek.senaryo,
        agent["ad"],
        agent["surum"] or "taslak",
    )
    yol = "metin" if istek.mod == "metin" else "web"
    return {**gorunum(await arama_getir(a.id)), "yol": f"/ws/{yol}/{a.id}/{gizli}"}


@app.get("/api/v1/agentlar/{agent_id}/testler")
async def agent_testleri(
    agent_id: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> list[dict[str, Any]]:
    satirlar = await s.scalars(
        select(Arama)
        .where(Arama.kaynak == "test", Arama.agent_id == agent_id)
        .order_by(Arama.olusturma.desc())
        .limit(10)
    )
    return [gorunum(a) for a in satirlar]


@app.websocket("/ws/metin/{gid}/{gizli}")
async def metin_akisi(websocket: WebSocket, gid: str, gizli: str) -> None:
    """Yazılı test görüşmesi: ses yok, mesajlar metin olarak gider gelir (tarayici.MetinSerializer)."""
    if not (calisma := await tarayici_akisi_dogrula(websocket, gid, gizli)):
        return
    a = await arama_getir(gid)
    await websocket.accept()
    baslangic = time.time()

    def canli_yaz(konusan: str, metin: str, agent: str | None = None) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append(
            {"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)}
            | ({"agent": agent} if agent else {})
        )

    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=False,
            audio_out_enabled=False,
            add_wav_header=False,
            serializer=MetinSerializer(),
        ),
    )
    await guncelle(gid, durum="gorusuluyor", arama_sonucu="web", gorusme_baslangic=simdi())
    try:
        calisma["kayit"] = await run_bot(
            transport,
            alarm=a.alarm,
            oturum=gid,
            kanal="metin",
            webhook=False,
            olay=canli_yaz,
            agent=calisma.get("agent"),
            denetim_olay=calisma.setdefault("denetim", []).append,
            kriz=a.kriz if a.tur == "kriz" else None,
            kriz_durum=calisma.setdefault("kriz_durum", {}),
        )
    finally:
        await sonuclandir(gid)


# ---------------------------------------------------------------- operasyon paneli

PANEL = Path(__file__).with_name("panel.html")
PANEL_BASLIKLARI = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; media-src 'self' blob:; font-src 'self'; worker-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


@app.get("/", include_in_schema=False)
async def kok() -> RedirectResponse:
    return RedirectResponse("/panel")


@app.get("/panel", include_in_schema=False)
async def panel() -> HTMLResponse:
    # Sayfa herkese açık ama veri göstermez; her API isteği oturum ister
    return HTMLResponse(PANEL.read_text(encoding="utf-8"), headers=PANEL_BASLIKLARI)


# Panelin yanındaki sabit dosyalar (yalnızca bu liste sunulur)
PANEL_DOSYALARI = {
    "panel_ses.js": ("text/javascript; charset=utf-8", "no-cache"),
    "giris.gif": ("image/gif", "public, max-age=86400"),
    # Manrope (SIL Open Font License): panel yazı tipi; dışarıdan (Google Fonts) yüklenmez
    "manrope-latin.woff2": ("font/woff2", "public, max-age=2592000, immutable"),
    "manrope-latin-ext.woff2": ("font/woff2", "public, max-age=2592000, immutable"),
}


@app.get("/panel/{dosya}", include_in_schema=False)
async def panel_dosyasi(dosya: str) -> Response:
    if dosya not in PANEL_DOSYALARI:
        raise HTTPException(status_code=404)
    tur, onbellek = PANEL_DOSYALARI[dosya]
    yol = Path(__file__).parent / "static" / dosya
    return Response(
        yol.read_bytes(),
        media_type=tur,
        headers={"Cache-Control": onbellek, "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------- Twilio geri çağrıları


@app.post("/twilio/durum/{gid}")
async def twilio_durum(gid: str, form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    a = await arama_getir(gid)
    if not a or a.durum == "bitti":
        return Response(status_code=204)
    durum = form.get("CallStatus", "")
    calisma = CANLI.get(gid, {})
    if durum == "ringing" and a.durum == "araniyor":
        await guncelle(gid, durum="caliyor")
    if durum in SON_DURUMLAR:
        sure = form.get("CallDuration")
        alanlar: dict[str, Any] = {"twilio_sure_sn": int(sure) if sure and sure.isdigit() else None}
        if a.arama_sonucu is None:
            alanlar["arama_sonucu"] = TWILIO_SONUC[durum]
        if calisma.get("ws_baglandi") and a.durum == "gorusuluyor":
            alanlar["durum"] = "degerlendiriliyor"  # hat kapandı, analiz sürüyor
        await guncelle(gid, **alanlar)
        if not calisma.get("ws_baglandi"):
            await sonuclandir(gid)  # hiç konuşulmadı: analiz beklenmez
        # görüşme olduysa sonuç, analiz bitince WebSocket tarafında verilir
    return Response(status_code=204)


def karsilikli_konusma(satirlar: list[dict]) -> bool:
    """Canlı dökümde kişi konuşmuş ve SERA ona (sonrasında) cevap vermiş mi?"""
    kisi_konustu = False
    for s in satirlar:
        if s.get("konusan") != "SERA":
            kisi_konustu = True
        elif kisi_konustu:
            return True
    return False


@app.post("/twilio/amd/{gid}")
async def twilio_amd(gid: str, form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    a = await arama_getir(gid)
    if not a:
        return Response(status_code=204)
    kim = form.get("AnsweredBy", "unknown")
    logger.info("Telesekreter algılama {}: {}", gid[:8], kim)
    alanlar: dict[str, Any] = {"cevaplayan": kim[:32]}
    makine = kim.startswith("machine") or kim == "fax"
    if makine and karsilikli_konusma((CANLI.get(gid) or {}).get("canli") or []):
        # Twilio uzun bir "Alo, efendim, ne oldu?" açılışını telesekreter sanabiliyor. Kişi konuşmuş ve SERA
        # ona cevap vermişse bu gerçek bir görüşmedir: kapatılmaz (telesekreterse analiz yine üstlenilmedi der).
        logger.info("Telesekreter kararı yok sayıldı {}: karşılıklı konuşma sürüyor", gid[:8])
        alanlar["cevaplayan"] = f"{kim[:20]}-yoksayildi"
        makine = False
    if makine:
        alanlar["arama_sonucu"] = "telesekreter"
        try:
            async with OturumYapici() as s:
                kanal = await kanallar.kanal_getir(s, a.kanal_id)
            await asyncio.to_thread(kanal.istemci().calls(a.twilio_sid).update, status="completed")
        except Exception as e:
            logger.error("Telesekreterdeki arama kapatılamadı: {}", e)
    await guncelle(gid, **alanlar)
    return Response(status_code=204)


@app.post("/twilio/konferans")
async def twilio_konferans(form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    """Kriz hattı (konferans) olayları: kim katıldı, kim ayrıldı. Purpleline'a bildirilir."""
    olay, call_sid = form.get("StatusCallbackEvent", ""), form.get("CallSid", "")
    if olay not in ("participant-join", "participant-leave") or not call_sid:
        return Response(status_code=204)
    async with OturumYapici() as s:
        a = await s.scalar(
            select(Arama)
            .where(Arama.twilio_sid == call_sid, Arama.tur == "kriz")
            .order_by(Arama.olusturma.desc())
            .limit(1)
        )
        if not a:
            return Response(status_code=204)
        if olay == "participant-join":
            a.katilim, a.konferans_sid = "katildi", form.get("ConferenceSid") or a.konferans_sid
            if a.durum in ("araniyor", "caliyor"):  # doğrudan bağlananlar
                a.durum, a.gorusme_baslangic = "gorusuluyor", simdi()
        else:
            a.katilim = "ayrildi"
        await s.commit()
        gid, url = a.id, a.geri_bildirim_url
    logger.info("🆘 Kriz hattı {}: {}", gid[:8], "katıldı" if olay == "participant-join" else "ayrıldı")
    if url:
        await kriz_bildir(url, gid, "katildi" if olay == "participant-join" else "ayrildi")
    return Response(status_code=204)


class KrizSerializer(TwilioFrameSerializer):
    """Kriz daveti kabul edildiyse görüşme sonunda telefonu KAPATMAZ: ses akışı kapanınca Twilio kişiyi
    TwiML'deki konferansa (kriz hattı) alır. Kabul edilmediyse normal şekilde kapatır."""

    def __init__(self, *args, kriz_durum: dict, **kwargs):
        super().__init__(*args, **kwargs)
        self._kriz_durum = kriz_durum

    async def serialize(self, frame):
        if isinstance(frame, (EndFrame, CancelFrame)) and self._kriz_durum.get("baglan"):
            return None
        return await super().serialize(frame)


# ---------------------------------------------------------------- ses akışı


@app.websocket("/ws/{gid}/{gizli}")
async def ses_akisi(websocket: WebSocket, gid: str, gizli: str) -> None:
    calisma = CANLI.get(gid)
    if (
        not calisma
        or calisma["ws_baglandi"]
        or not hmac.compare_digest(gizli.encode(), calisma["gizli"].encode())
    ):
        logger.warning("Ses akışı reddedildi: {}", gid[:8])
        await websocket.close(code=4003)
        return
    calisma["ws_baglandi"] = True  # tek kullanımlık
    a = await arama_getir(gid)
    await websocket.accept()
    _, call_data = await parse_telephony_websocket(websocket)
    kriz_durum: dict = {}
    calisma["kriz_durum"] = kriz_durum
    kanal = calisma.get("kanal")
    if kanal is None:
        async with OturumYapici() as s:
            kanal = await kanallar.kanal_getir(s, a.kanal_id)
    serializer_sinifi = KrizSerializer if a.tur == "kriz" else TwilioFrameSerializer
    serializer = serializer_sinifi(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        account_sid=kanal.account_sid if kanal else "",
        auth_token=kanal.auth_token if kanal else "",
        **({"kriz_durum": kriz_durum} if a.tur == "kriz" else {}),
    )
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False, serializer=serializer
        ),
    )
    baslangic = time.time()
    await guncelle(
        gid, durum="gorusuluyor", arama_sonucu=a.arama_sonucu or "cevaplandi", gorusme_baslangic=simdi()
    )

    def canli_yaz(konusan: str, metin: str, agent: str | None = None) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append(
            {"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)}
            | ({"agent": agent} if agent else {})
        )

    try:
        calisma["kayit"] = await run_bot(
            transport,
            alarm=a.alarm,
            oturum=gid,
            kanal="telefon",
            webhook=False,
            olay=canli_yaz,
            kriz=a.kriz if a.tur == "kriz" else None,
            kriz_durum=kriz_durum,
            agent=calisma.get("agent"),
            denetim_olay=calisma.setdefault("denetim", []).append,
        )
    finally:
        await sonuclandir(gid)


@app.websocket("/asterisk/ses")
@app.websocket("/asterisk/ses/{token}")
async def asterisk_ses_akisi(websocket: WebSocket, token: str = "") -> None:
    """Asterisk (chan_websocket) her SIP görüşmesi için buraya bağlanır. Kimlik: HTTP Basic (kullanıcı
    asterisk, şifre SERA_ASTERISK_TOKEN; websocket_client.conf username/password) ya da yedek olarak
    adresteki anahtar. İlk kontrol mesajı MEDIA_START hangi görüşme olduğunu (channel_id) söyler;
    ses ham slin (8 kHz) ikili mesajlarla akar."""
    if not token:
        baslik = websocket.headers.get("authorization", "")
        if baslik.lower().startswith("basic "):
            try:
                token = base64.b64decode(baslik[6:].strip()).decode().partition(":")[2]
            except ValueError:
                token = ""
    if not asterisk_sip.token_dogru(token):
        logger.warning("Asterisk ses akışı reddedildi: geçersiz anahtar")
        await websocket.close(code=4003)
        return
    alt = websocket.scope.get("subprotocols") or []
    await websocket.accept(subprotocol="media" if "media" in alt else None)
    baslat: dict[str, Any] = {}
    try:
        for _ in range(50):  # MEDIA_START'tan önce gelen ses atılır
            mesaj = await asyncio.wait_for(websocket.receive(), timeout=10)
            if mesaj.get("type") == "websocket.disconnect":
                return
            if mesaj.get("text"):
                baslat = asterisk_sip.kontrol_mesaji(mesaj["text"])
                if baslat.get("event") == "MEDIA_START":
                    break
    except TimeoutError:
        pass
    gid = asterisk_sip.gid_coz(str(baslat.get("channel_id") or ""))
    calisma = CANLI.get(gid or "")
    if not gid or not calisma or calisma["ws_baglandi"]:
        logger.warning("Asterisk ses akışı eşleşmedi: {}", baslat.get("channel_id"))
        await websocket.close(code=4004)
        return
    calisma["ws_baglandi"] = True
    a = await arama_getir(gid)
    cerceve = int(baslat.get("optimal_frame_size") or asterisk_sip.CERCEVE)
    kriz_durum: dict = {}
    calisma["kriz_durum"] = kriz_durum
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            # Konuşma biter bitmez kriz hattına al / telefonu kapat (analiz arka planda sürer)
            serializer=asterisk_sip.AsteriskSerializer(
                bitince=lambda: asterisk_sip.gorusme_bitti(gid, kriz_durum)
            ),
            fixed_audio_packet_size=cerceve,
        ),
    )
    baslangic = time.time()
    await guncelle(
        gid, durum="gorusuluyor", arama_sonucu=a.arama_sonucu or "cevaplandi", gorusme_baslangic=simdi()
    )

    def canli_yaz(konusan: str, metin: str, agent: str | None = None) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append(
            {"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)}
            | ({"agent": agent} if agent else {})
        )

    try:
        calisma["kayit"] = await run_bot(
            transport,
            alarm=a.alarm,
            oturum=gid,
            kanal="telefon",
            webhook=False,
            olay=canli_yaz,
            kriz=a.kriz if a.tur == "kriz" else None,
            kriz_durum=kriz_durum,
            agent=calisma.get("agent"),
            denetim_olay=calisma.setdefault("denetim", []).append,
        )
    finally:
        try:
            await asterisk_sip.gorusme_bitti(gid, kriz_durum)
        finally:
            await sonuclandir(gid)


if __name__ == "__main__":
    anahtarlari_kontrol_et()
    if not ayar("SERA_PUBLIC_URL"):
        logger.warning("SERA_PUBLIC_URL ayarlı değil: telefon araması başlatılamaz")
    if 0 < len(ayar("SERA_API_TOKEN")) < 32:
        logger.warning("SERA_API_TOKEN en az 32 karakter olmalı; entegrasyon istekleri reddedilecek")
    uvicorn.run(app, host=ayar("HOST", "0.0.0.0"), port=int(ayar("PORT", "8000")), log_level="info")
