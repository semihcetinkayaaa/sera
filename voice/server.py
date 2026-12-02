"""SERA telefon sunucusu: arama başlatma API'si + Twilio ses akışı.

Akış:
  1. n8n (ya da başka bir istemci)  POST /api/v1/aramalar  {telefon, alarm}   (Bearer SERA_API_TOKEN)
  2. SERA, Twilio'ya "bu numarayı ara, açılınca sesi wss://.../ws/<id>/<gizli> adresine akıt" der
  3. Telefon açılınca Twilio WebSocket'e bağlanır; SERA görüşmeyi yürütür (bot.run_bot)
  4. Görüşme bitince analiz (özet + karar) üretilir
  5. İstemci  GET /api/v1/aramalar/<id>  ile durumu ve kararı okur; ANALIZ_WEBHOOK_URL varsa sonuç
     oraya da gönderilir. Telefon açılmazsa (cevapsız, meşgul, telesekreter) karar "ulasilamadi" olur.

Çalıştırma:  uv run server.py   (Coolify'da Dockerfile ile)
"""

import asyncio
import hmac
import math
import re
import secrets
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pydantic import BaseModel, Field
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import Connect, VoiceResponse

from analiz import webhooka_gonder
from bot import anahtarlari_kontrol_et, ayar, run_bot

app = FastAPI(title="SERA", docs_url=None, redoc_url=None, openapi_url=None)

# Bellekte tutulan aramalar (sunucu yeniden başlarsa silinir; kalıcı kayıt D adımında veritabanına taşınacak).
# Analiz kayıtları ayrıca voice/gorusmeler/ altına JSON olarak yazılır.
ARAMALAR: dict[str, dict[str, Any]] = {}
SAKLAMA_SN = 24 * 3600

E164 = re.compile(r"^\+[1-9]\d{7,14}$")
SON_DURUMLAR = {"completed", "busy", "no-answer", "failed", "canceled"}
TWILIO_SONUC = {
    "completed": "cevaplandi",
    "busy": "mesgul",
    "no-answer": "cevapsiz",
    "failed": "basarisiz",
    "canceled": "iptal",
}


def maskele(telefon: str) -> str:
    return telefon[:4] + "*" * max(len(telefon) - 6, 0) + telefon[-2:]


def twilio() -> TwilioClient:
    return TwilioClient(ayar("TWILIO_ACCOUNT_SID"), ayar("TWILIO_AUTH_TOKEN"))


def genel_adres() -> str:
    return ayar("SERA_PUBLIC_URL").rstrip("/")


# ---------------------------------------------------------------- kimlik doğrulama


def api_anahtari(authorization: str = Header(default="")) -> None:
    beklenen = ayar("SERA_API_TOKEN")
    gelen = authorization.removeprefix("Bearer ").strip()
    if len(beklenen) < 32 or not hmac.compare_digest(gelen.encode(), beklenen.encode()):
        raise HTTPException(status_code=401, detail="Geçersiz API anahtarı")


async def twilio_imzasi(request: Request) -> dict[str, str]:
    """Twilio'dan geldiği doğrulanan form verisini döndürür (X-Twilio-Signature)."""
    form = {k: str(v) for k, v in (await request.form()).items()}
    url = genel_adres() + request.url.path  # vekil sunucu arkasında request.url http olabilir
    imza = request.headers.get("X-Twilio-Signature", "")
    if not RequestValidator(ayar("TWILIO_AUTH_TOKEN")).validate(url, form, imza):
        logger.warning("Twilio imzası geçersiz: {}", request.url.path)
        raise HTTPException(status_code=403, detail="Geçersiz imza")
    return form


# ---------------------------------------------------------------- yardımcılar


def temizle() -> None:
    sinir = time.time() - SAKLAMA_SN
    for gid in [g for g, a in ARAMALAR.items() if a["olusturma"] < sinir]:
        ARAMALAR.pop(gid, None)


def gorunum(a: dict[str, Any], dokum: bool = False) -> dict[str, Any]:
    """İstemciye dönen özet (telefon maskeli). dokum=True ise konuşma dökümü de eklenir:
    görüşme sürerken canlı satırlar, bitince analizdeki tam döküm."""
    kayit = a.get("kayit") or {}
    analiz = kayit.get("analiz") or {}
    ek: dict[str, Any] = {}
    if dokum:
        ek["dokum"] = kayit.get("dokum") or a.get("canli") or []
        ek["gorusme_baslangic"] = (
            datetime.fromtimestamp(a["ws_zaman"]).astimezone().isoformat(timespec="seconds")
            if a.get("ws_zaman")
            else None
        )
    return {
        "gorusme_id": a["id"],
        "durum": a["durum"],
        "arama_sonucu": a.get("arama_sonucu"),
        "karar": a.get("karar"),
        "telefon": maskele(a["telefon"]),
        "alarm": a.get("alarm"),
        "sure_sn": kayit.get("sure_sn"),
        "ozet": analiz.get("ozet"),
        "analiz": analiz or None,
        "kullanilan_araclar": kayit.get("kullanilan_araclar"),
        "maliyet": a.get("maliyet"),
        "olusturma": datetime.fromtimestamp(a["olusturma"]).astimezone().isoformat(timespec="seconds"),
        "bitis": a.get("bitis"),
        **ek,
    }


def twilio_maliyeti(a: dict[str, Any]) -> float | None:
    fiyat = ayar("FIYAT_TWILIO_DK")
    sure = a.get("twilio_sure_sn")
    if not fiyat or sure is None:
        return None
    return math.ceil(int(sure) / 60) * float(fiyat)  # Twilio başlayan her dakikayı ücretlendirir


async def sonuclandir(a: dict[str, Any]) -> None:
    """Aramayı "bitti" yapar (bir kez) ve sonucu webhook'a gönderir."""
    if a["durum"] == "bitti":
        return
    kayit = a.get("kayit")
    if a.get("arama_sonucu") == "telesekreter":
        a["karar"] = "ulasilamadi"  # telesekretere konuşulan alarm üstlenilmiş sayılmaz
    elif kayit:
        a["karar"] = kayit["analiz"]["karar"]
    else:
        a["karar"] = "ulasilamadi"
    maliyet = dict((kayit or {}).get("maliyet") or {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
    if (tutar := twilio_maliyeti(a)) is not None:
        maliyet["kalemler"] = {**maliyet.get("kalemler", {}), "telefon (Twilio)": round(tutar, 6)}
        maliyet["toplam"] = round(maliyet.get("toplam", 0.0) + tutar, 6)
    a["maliyet"] = maliyet
    a["durum"] = "bitti"
    a["bitis"] = datetime.now().astimezone().isoformat(timespec="seconds")
    logger.info("☎️  Arama {} bitti: {} / {}", a["id"][:8], a.get("arama_sonucu"), a["karar"])
    await webhooka_gonder(gorunum(a))


# ---------------------------------------------------------------- API


class Alarm(BaseModel):
    ad: str = Field(min_length=1, max_length=200)
    onem: str = Field(default="kritik", max_length=30)
    detay: str = Field(default="", max_length=1000)


class AramaIstegi(BaseModel):
    telefon: str = Field(description="E.164 biçiminde, ör. +905321234567")
    alarm: Alarm | None = None


@app.get("/health")
async def saglik() -> dict[str, str]:
    return {"durum": "ok"}


@app.post("/api/v1/aramalar", status_code=201, dependencies=[Depends(api_anahtari)])
async def arama_baslat(istek: AramaIstegi) -> dict[str, Any]:
    if not E164.match(istek.telefon):
        raise HTTPException(status_code=422, detail="Telefon E.164 biçiminde olmalı (ör. +905321234567)")
    if not (genel_adres() and ayar("TWILIO_NUMARA")):
        raise HTTPException(status_code=503, detail="SERA_PUBLIC_URL / TWILIO_NUMARA ayarlı değil")
    temizle()
    gid, gizli = str(uuid.uuid4()), secrets.token_urlsafe(24)
    a: dict[str, Any] = {
        "id": gid,
        "gizli": gizli,
        "telefon": istek.telefon,
        "alarm": istek.alarm.model_dump() if istek.alarm else None,
        "durum": "araniyor",
        "olusturma": time.time(),
        "ws_baglandi": False,
    }
    ARAMALAR[gid] = a

    ws_adresi = re.sub(r"^http", "ws", genel_adres()) + f"/ws/{gid}/{gizli}"  # https → wss
    twiml = VoiceResponse()
    baglan = Connect()
    baglan.stream(url=ws_adresi)
    twiml.append(baglan)

    secenekler: dict[str, Any] = {
        "to": istek.telefon,
        "from_": ayar("TWILIO_NUMARA"),
        "twiml": str(twiml),
        "timeout": int(ayar("CALMA_SN", "30")),
        "status_callback": f"{genel_adres()}/twilio/durum/{gid}",
        "status_callback_event": ["initiated", "ringing", "answered", "completed"],
        "status_callback_method": "POST",
    }
    if ayar("TWILIO_AMD", "1") == "1":
        # Telesekreter algılama (arka planda): görüşme hemen başlar, sonuç birkaç saniye sonra gelir
        secenekler |= {
            "machine_detection": "Enable",
            "async_amd": "true",
            "async_amd_status_callback": f"{genel_adres()}/twilio/amd/{gid}",
            "async_amd_status_callback_method": "POST",
        }
    try:
        cagri = await asyncio.to_thread(twilio().calls.create, **secenekler)
    except Exception as e:
        a["arama_sonucu"] = "basarisiz"
        await sonuclandir(a)
        logger.error("Twilio araması başlatılamadı ({}): {}", maskele(istek.telefon), e)
        raise HTTPException(status_code=502, detail=f"Twilio araması başlatılamadı: {str(e)[:200]}") from e
    a["twilio_sid"] = cagri.sid
    logger.info("📞 Arama başlatıldı {} → {}", gid[:8], maskele(istek.telefon))
    return gorunum(a)


@app.get("/api/v1/aramalar", dependencies=[Depends(api_anahtari)])
async def arama_listesi(adet: int = 30) -> list[dict[str, Any]]:
    """Son aramalar (yeniden eskiye). Sunucu yeniden başlarsa liste sıfırlanır."""
    temizle()
    sirali = sorted(ARAMALAR.values(), key=lambda a: a["olusturma"], reverse=True)
    return [gorunum(a) for a in sirali[: max(1, min(adet, 100))]]


@app.get("/api/v1/aramalar/{gid}", dependencies=[Depends(api_anahtari)])
async def arama_durumu(gid: str, dokum: bool = False) -> dict[str, Any]:
    if not (a := ARAMALAR.get(gid)):
        raise HTTPException(status_code=404, detail="Arama bulunamadı")
    return gorunum(a, dokum=dokum)


# ---------------------------------------------------------------- operasyon paneli

PANEL = Path(__file__).with_name("panel.html")
PANEL_BASLIKLARI = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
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
    # Sayfa herkese açık ama veri göstermez; her API isteği SERA_API_TOKEN ister
    return HTMLResponse(PANEL.read_text(encoding="utf-8"), headers=PANEL_BASLIKLARI)


# ---------------------------------------------------------------- Twilio geri çağrıları


@app.post("/twilio/durum/{gid}")
async def twilio_durum(gid: str, form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    a = ARAMALAR.get(gid)
    if not a:
        return Response(status_code=204)
    durum = form.get("CallStatus", "")
    a["twilio_durum"] = durum
    if durum == "ringing" and a["durum"] == "araniyor":
        a["durum"] = "caliyor"
    if durum in SON_DURUMLAR:
        a["twilio_sure_sn"] = form.get("CallDuration")
        a.setdefault("arama_sonucu", None)
        if a["arama_sonucu"] is None:
            a["arama_sonucu"] = TWILIO_SONUC[durum]
        if not a["ws_baglandi"]:
            await sonuclandir(a)  # hiç konuşulmadı: analiz beklenmez
        elif a["durum"] == "gorusuluyor":
            a["durum"] = "degerlendiriliyor"  # hat kapandı, analiz sürüyor
        # görüşme olduysa sonuç, analiz bitince WebSocket tarafında verilir
    return Response(status_code=204)


@app.post("/twilio/amd/{gid}")
async def twilio_amd(gid: str, form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    a = ARAMALAR.get(gid)
    if not a:
        return Response(status_code=204)
    kim = form.get("AnsweredBy", "unknown")
    a["cevaplayan"] = kim
    logger.info("Telesekreter algılama {}: {}", gid[:8], kim)
    if kim.startswith("machine") or kim == "fax":
        a["arama_sonucu"] = "telesekreter"
        try:
            await asyncio.to_thread(twilio().calls(a["twilio_sid"]).update, status="completed")
        except Exception as e:
            logger.error("Telesekreterdeki arama kapatılamadı: {}", e)
    return Response(status_code=204)


# ---------------------------------------------------------------- ses akışı


@app.websocket("/ws/{gid}/{gizli}")
async def ses_akisi(websocket: WebSocket, gid: str, gizli: str) -> None:
    a = ARAMALAR.get(gid)
    if not a or a["ws_baglandi"] or not hmac.compare_digest(gizli.encode(), a["gizli"].encode()):
        logger.warning("Ses akışı reddedildi: {}", gid[:8])
        await websocket.close(code=4003)
        return
    a["ws_baglandi"] = True  # tek kullanımlık
    await websocket.accept()
    _, call_data = await parse_telephony_websocket(websocket)
    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        account_sid=ayar("TWILIO_ACCOUNT_SID"),
        auth_token=ayar("TWILIO_AUTH_TOKEN"),
    )
    transport = FastAPIWebsocketTransport(
        websocket=websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            add_wav_header=False,
            serializer=serializer,
        ),
    )
    a["durum"] = "gorusuluyor"
    a["arama_sonucu"] = a.get("arama_sonucu") or "cevaplandi"
    a["ws_zaman"] = time.time()
    a["canli"] = []

    def canli_yaz(konusan: str, metin: str) -> None:
        satirlar = a["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append({"konusan": konusan, "metin": metin, "sn": round(time.time() - a["ws_zaman"], 1)})

    try:
        a["kayit"] = await run_bot(
            transport, alarm=a["alarm"], oturum=gid, kanal="telefon", webhook=False, olay=canli_yaz
        )
    finally:
        a["durum"] = "degerlendiriliyor" if a["durum"] == "gorusuluyor" else a["durum"]
        await sonuclandir(a)


if __name__ == "__main__":
    anahtarlari_kontrol_et()
    eksik = [
        ad
        for ad in (
            "SERA_API_TOKEN",
            "SERA_PUBLIC_URL",
            "TWILIO_ACCOUNT_SID",
            "TWILIO_AUTH_TOKEN",
            "TWILIO_NUMARA",
        )
        if not ayar(ad)
    ]
    if eksik:
        logger.warning("Telefon için eksik ayar: {} (arama başlatılamaz)", ", ".join(eksik))
    if 0 < len(ayar("SERA_API_TOKEN")) < 32:
        logger.warning("SERA_API_TOKEN en az 32 karakter olmalı; API istekleri reddedilecek")
    uvicorn.run(app, host=ayar("HOST", "0.0.0.0"), port=int(ayar("PORT", "8000")), log_level="info")
