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
import hmac
import math
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from loguru import logger
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.request_validator import RequestValidator
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import Connect, VoiceResponse

from analiz import webhooka_gonder
from bot import anahtarlari_kontrol_et, ayar, run_bot
from db import Arama, OturumYapici, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik
from kimlik import yonlendirici as kimlik_yonlendirici
from tarayici import TarayiciSerializer

# Süren aramaların bellekteki çalışma bilgisi (gizli ses adresi, canlı döküm). Kalıcı her şey veritabanında.
CANLI: dict[str, dict[str, Any]] = {}

E164 = re.compile(r"^\+[1-9]\d{7,14}$")
SON_DURUMLAR = {"completed", "busy", "no-answer", "failed", "canceled"}
TWILIO_SONUC = {
    "completed": "cevaplandi",
    "busy": "mesgul",
    "no-answer": "cevapsiz",
    "failed": "basarisiz",
    "canceled": "iptal",
}


@asynccontextmanager
async def yasam(app: FastAPI):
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
    yield


app = FastAPI(title="SERA", docs_url=None, redoc_url=None, openapi_url=None, lifespan=yasam)
app.include_router(kimlik_yonlendirici)


def maskele(telefon: str) -> str:
    return telefon[:4] + "*" * max(len(telefon) - 6, 0) + telefon[-2:]


def twilio() -> TwilioClient:
    return TwilioClient(ayar("TWILIO_ACCOUNT_SID"), ayar("TWILIO_AUTH_TOKEN"))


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
    if not RequestValidator(ayar("TWILIO_AUTH_TOKEN")).validate(url, form, imza):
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
    }
    if dokum:
        sonuc["dokum"] = a.dokum if a.dokum is not None else calisma.get("canli", [])
    return sonuc


def twilio_maliyeti(sure_sn: int | None) -> float | None:
    fiyat = ayar("FIYAT_TWILIO_DK")
    if not fiyat or sure_sn is None:
        return None
    return math.ceil(int(sure_sn) / 60) * float(fiyat)  # Twilio başlayan her dakikayı ücretlendirir


async def sonuclandir(gid: str) -> None:
    """Aramayı "bitti" yapar (bir kez), kalıcı kaydı tamamlar ve sonucu webhook'a gönderir."""
    calisma = CANLI.pop(gid, {})
    async with OturumYapici() as s:
        a = await s.get(Arama, gid)
        if not a or a.durum == "bitti":
            return
        kayit = calisma.get("kayit")
        if a.arama_sonucu == "telesekreter":
            a.karar = "ulasilamadi"  # telesekretere konuşulan alarm üstlenilmiş sayılmaz
        elif kayit:
            a.karar = kayit["analiz"]["karar"]
        else:
            a.karar = "ulasilamadi"
        maliyet = dict((kayit or {}).get("maliyet") or {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
        if (tutar := twilio_maliyeti(a.twilio_sure_sn)) is not None:
            maliyet["kalemler"] = {**maliyet.get("kalemler", {}), "telefon (Twilio)": round(tutar, 6)}
            maliyet["toplam"] = round(maliyet.get("toplam", 0.0) + tutar, 6)
        if kayit:
            a.sure_sn = kayit.get("sure_sn")
            a.analiz = kayit.get("analiz")
            a.kullanilan_araclar = kayit.get("kullanilan_araclar")
            a.kullanim = kayit.get("kullanim")
            a.dokum = kayit.get("dokum")
        elif calisma.get("canli"):
            a.dokum = calisma["canli"]
        a.maliyet = maliyet
        a.durum = "bitti"
        a.bitis = simdi()
        await s.commit()
        await s.refresh(a)
        logger.info("☎️  Arama {} bitti: {} / {}", gid[:8], a.arama_sonucu, a.karar)
        gorunus = gorunum(a)
    await webhooka_gonder(gorunus)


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
    if not (genel_adres() and ayar("TWILIO_NUMARA")):
        raise HTTPException(status_code=503, detail="SERA_PUBLIC_URL / TWILIO_NUMARA ayarlı değil")

    a = Arama(
        kaynak=k.kaynak,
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
    CANLI[gid] = {"gizli": gizli, "ws_baglandi": False, "canli": []}

    ws_adresi = re.sub(r"^http", "ws", genel_adres()) + f"/ws/{gid}/{gizli}"  # https → wss
    twiml = VoiceResponse()
    baglan = Connect()
    baglan.stream(url=ws_adresi)
    twiml.append(baglan)
    secenekler: dict[str, Any] = {
        "to": telefon,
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
        logger.error("Twilio araması başlatılamadı ({}): {}", maskele(telefon), e)
        await guncelle(gid, arama_sonucu="basarisiz", hata=str(e)[:500])
        await sonuclandir(gid)
        raise HTTPException(status_code=502, detail=f"Twilio araması başlatılamadı: {str(e)[:200]}") from e
    await guncelle(gid, twilio_sid=cagri.sid)
    kim = k.kullanici.eposta if k.kullanici else "API"
    logger.info("📞 Arama başlatıldı {} → {} ({})", gid[:8], maskele(telefon), kim)
    return gorunum(await arama_getir(gid))


@app.get("/api/v1/aramalar")
async def arama_listesi(
    durum: str = Query(default="tumu", pattern="^(tumu|aktif|bitti)$"),
    karar: str | None = Query(default=None, max_length=24),
    kaynak: str | None = Query(default=None, pattern="^(panel|api|web)$"),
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
    if kaynak:
        sorgu = sorgu.where(Arama.kaynak == kaynak)
    toplam = await s.scalar(select(func.count()).select_from(sorgu.subquery()))
    satirlar = await s.scalars(sorgu.order_by(Arama.olusturma.desc()).offset((sayfa - 1) * adet).limit(adet))
    return {"toplam": toplam, "sayfa": sayfa, "adet": adet, "aramalar": [gorunum(a) for a in satirlar]}


@app.get("/api/v1/aramalar/{gid}")
async def arama_durumu(
    gid: str, dokum: bool = False, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    if not (a := await s.get(Arama, gid)):
        raise HTTPException(status_code=404, detail="Arama bulunamadı")
    return gorunum(a, dokum=dokum)


@app.get("/api/v1/ozet")
async def ozet(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    """Panelin üst şeridi: süren aramalar, bugün ve son 30 gün."""
    bugun = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    otuz_gun = bugun - timedelta(days=30)
    aktif = await s.scalar(select(func.count()).where(Arama.durum != "bitti"))
    son = list(await s.scalars(select(Arama).where(Arama.olusturma >= otuz_gun)))
    bugunku = [a for a in son if utc(a.olusturma) >= bugun]

    def toplam_maliyet(liste: list[Arama]) -> float:
        return round(sum((a.maliyet or {}).get("toplam", 0.0) for a in liste), 4)

    biten = [a for a in bugunku if a.durum == "bitti"]
    return {
        "aktif": aktif,
        "bugun": len(bugunku),
        "bugun_ustlenilen": sum(1 for a in biten if a.karar == "ustlendi"),
        "bugun_ulasilamayan": sum(1 for a in biten if a.karar == "ulasilamadi"),
        "bugun_maliyet": toplam_maliyet(bugunku),
        "otuz_gun": len(son),
        "otuz_gun_maliyet": toplam_maliyet(son),
    }


# ---------------------------------------------------------------- tarayıcıdan (web) görüşme


class WebGorusmeIstegi(BaseModel):
    alarm: Alarm | None = None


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
    a = Arama(
        kaynak="web",
        baslatan_id=k.kullanici.id,
        telefon_maskeli="Tarayıcı",
        alarm=istek.alarm.model_dump() if istek.alarm else None,
    )
    s.add(a)
    await s.commit()
    gizli = secrets.token_urlsafe(24)
    CANLI[a.id] = {"gizli": gizli, "ws_baglandi": False, "canli": []}
    asyncio.create_task(web_baglanmazsa_kapat(a.id))
    logger.info("🌐 Web görüşmesi açıldı {} ({})", a.id[:8], k.kullanici.eposta)
    return {**gorunum(await arama_getir(a.id)), "ses_yolu": f"/ws/web/{a.id}/{gizli}"}


@app.websocket("/ws/web/{gid}/{gizli}")
async def web_ses_akisi(websocket: WebSocket, gid: str, gizli: str) -> None:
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
        logger.warning("Web ses akışı reddedildi: {}", gid[:8])
        await websocket.close(code=4003)
        return
    calisma["ws_baglandi"] = True  # tek kullanımlık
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

    def canli_yaz(konusan: str, metin: str) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append({"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)})

    try:
        calisma["kayit"] = await run_bot(
            transport, alarm=a.alarm, oturum=gid, kanal="web", webhook=False, olay=canli_yaz
        )
    finally:
        await sonuclandir(gid)


# ---------------------------------------------------------------- operasyon paneli

PANEL = Path(__file__).with_name("panel.html")
PANEL_BASLIKLARI = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; media-src 'self'; worker-src 'self'; "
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


@app.post("/twilio/amd/{gid}")
async def twilio_amd(gid: str, form: dict[str, str] = Depends(twilio_imzasi)) -> Response:
    a = await arama_getir(gid)
    if not a:
        return Response(status_code=204)
    kim = form.get("AnsweredBy", "unknown")
    logger.info("Telesekreter algılama {}: {}", gid[:8], kim)
    alanlar: dict[str, Any] = {"cevaplayan": kim[:32]}
    if kim.startswith("machine") or kim == "fax":
        alanlar["arama_sonucu"] = "telesekreter"
        try:
            await asyncio.to_thread(twilio().calls(a.twilio_sid).update, status="completed")
        except Exception as e:
            logger.error("Telesekreterdeki arama kapatılamadı: {}", e)
    await guncelle(gid, **alanlar)
    return Response(status_code=204)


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
    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        account_sid=ayar("TWILIO_ACCOUNT_SID"),
        auth_token=ayar("TWILIO_AUTH_TOKEN"),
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

    def canli_yaz(konusan: str, metin: str) -> None:
        satirlar = calisma["canli"]
        if satirlar and satirlar[-1]["konusan"] == konusan and satirlar[-1]["metin"] == metin:
            return
        satirlar.append({"konusan": konusan, "metin": metin, "sn": round(time.time() - baslangic, 1)})

    try:
        calisma["kayit"] = await run_bot(
            transport, alarm=a.alarm, oturum=gid, kanal="telefon", webhook=False, olay=canli_yaz
        )
    finally:
        await sonuclandir(gid)


if __name__ == "__main__":
    anahtarlari_kontrol_et()
    telefon_ayarlari = ("SERA_PUBLIC_URL", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_NUMARA")
    if eksik := [ad for ad in telefon_ayarlari if not ayar(ad)]:
        logger.warning("Telefon için eksik ayar: {} (arama başlatılamaz)", ", ".join(eksik))
    if 0 < len(ayar("SERA_API_TOKEN")) < 32:
        logger.warning("SERA_API_TOKEN en az 32 karakter olmalı; entegrasyon istekleri reddedilecek")
    uvicorn.run(app, host=ayar("HOST", "0.0.0.0"), port=int(ayar("PORT", "8000")), log_level="info")
