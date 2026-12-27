"""YZ kaynakları: SERA'nın kullandığı yapay zekâ sağlayıcı hesapları ve bunlardan seçilebilen modeller / sesler.

Türler: azure_speech (seslendirme + MAI konuşma tanıma), google_gemini (seslendirme), deepgram (konuşma tanıma),
anthropic (dil modeli). API anahtarları veritabanında şifreli tutulur (SERA_GIZLI_ANAHTAR). Ortam değişkenleri
(AZURE_SPEECH_API_KEY, GEMINI_API_KEY, ...) ilk açılışta bir kez kaynağa aktarılır ve agent'ların eski biçimli
ses / konuşma tanıma değerleri kaynaklara bağlanır.

Agent değerleri: ses = "k<kaynak id>:<ses kimliği>" (ör. "k3:Charon"), stt = "k<kaynak id>:<model>".
Eski biçimler ("tr-TR-EmelNeural", "gemini:Charon", "deepgram", "azure_mai") görüşmede hâlâ çözülür.
"""

import asyncio
import io
import json
import os
import re
import time
import wave
from typing import Any, Literal

import aiohttp
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from loguru import logger
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db import Agent, YzKaynagi, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik, yonetici
from mcp_yonetimi import coz, maske, sifrele

yonlendirici = APIRouter(prefix="/api/v1")

MAI_MODELI = "mai-transcribe-2-streaming"
MAI_BOLGELERI = ("swedencentral", "centralus", "eastus2", "southeastasia")
GEMINI_MODELLERI = {
    "gemini-3.8-flash-lite-tts": "Gemini 3.8 Flash-Lite TTS (hızlı, önerilen)",
    "gemini-3.8-flash-tts": "Gemini 3.8 Flash TTS (daha yüksek kalite, daha yavaş)",
}
GEMINI_SESLERI = [
    "Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede", "Autonoe", "Callirrhoe", "Charon", "Despina",
    "Enceladus", "Erinome", "Fenrir", "Gacrux", "Iapetus", "Kore", "Laomedeia", "Leda", "Orus", "Puck",
    "Pulcherrima", "Rasalgethi", "Sadachbia", "Sadaltager", "Schedar", "Sulafat", "Umbriel", "Vindemiatrix",
    "Zephyr", "Zubenelgenubi",
]
DEEPGRAM_MODELLERI = {"nova-3-general": "Deepgram Nova-3"}

TURLER: dict[str, dict[str, Any]] = {
    "azure_speech": {"ad": "Azure Speech", "yetenekler": ["tts", "stt"], "bolge": True,
                     "yardim": "portal.azure.com → Speech kaynağı → Keys and Endpoint. MAI konuşma tanıma yalnızca "
                               "swedencentral, centralus, eastus2, southeastasia bölgelerinde."},
    "google_gemini": {"ad": "Google Gemini", "yetenekler": ["tts"], "bolge": False,
                      "yardim": "aistudio.google.com → Get API key. Ücretli hesap kullanın (ücretsiz katmanda "
                                "metinler ürün geliştirmede kullanılır)."},
    "deepgram": {"ad": "Deepgram", "yetenekler": ["stt"], "bolge": False,
                 "yardim": "console.deepgram.com → API Keys."},
    "anthropic": {"ad": "Anthropic (Claude)", "yetenekler": ["llm"], "bolge": False,
                  "yardim": "console.anthropic.com → API Keys. Görüşmelerde konuşma modeli bu anahtarla çalışır."},
    "openai_uyumlu": {"ad": "Özel sunucu (OpenAI uyumlu)", "yetenekler": ["llm", "tts", "stt"], "bolge": False,
                      "adres": True,
                      "yardim": "Kendi sunucunuzdaki ya da OpenAI uyumlu bir servisteki modeller (vLLM, Ollama, LocalAI, "
                                "OpenAI, Groq...). Adres /v1 ile biter, ör. http://model-sunucusu:8000/v1. Anahtar "
                                "gerekmiyorsa boş bırakın. Model ve ses adlarını Katalog'a elle ekleyin."},
}
TIP_ADLARI = {"tts": "Seslendirme", "stt": "Konuşma tanıma", "llm": "Dil modeli"}
_BOLGE = re.compile(r"^[a-z0-9]{3,30}$")
_ADRES = re.compile(r"^https?://[^\s/?#]+(/[^\s?#]*)?$")


# ---------------------------------------------------------------- yardımcılar


def _anahtar(k: YzKaynagi) -> str | None:
    return coz(k.gizli)


def _bolge(k: YzKaynagi) -> str:
    return (k.ayarlar or {}).get("bolge") or ""


def _adres(k: YzKaynagi) -> str:
    return ((k.ayarlar or {}).get("base_url") or "").rstrip("/")


def _openai_basliklari(anahtar: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {anahtar}"} if anahtar else {}


def deger(kid: int, oge_id: str) -> str:
    return f"k{kid}:{oge_id}"


def deger_coz(v: str | None) -> tuple[int, str] | None:
    m = re.match(r"^k(\d+):(.+)$", v or "")
    return (int(m[1]), m[2]) if m else None


def _gorunum(k: YzKaynagi, kullanan: int = 0) -> dict[str, Any]:
    tur = TURLER.get(k.tur, {})
    return {
        "id": k.id,
        "ad": k.ad,
        "tur": k.tur,
        "tur_adi": tur.get("ad", k.tur),
        "yetenekler": tur.get("yetenekler", []),
        "bolge": _bolge(k) or None,
        "base_url": _adres(k) or None,
        "tts_model": (k.ayarlar or {}).get("tts_model"),
        "anahtar_maskeli": maske(_anahtar(k)),
        "katalog": k.katalog or [],
        "sozluk": k.sozluk or [],
        "terimler": k.terimler or [],
        "aktif": k.aktif,
        "ortamdan": k.anahtar,
        "durum": k.durum,
        "hata": k.hata,
        "son_test": utc(k.son_test).isoformat() if k.son_test else None,
        "kullanan_agent": kullanan,
    }


async def _getir(s: AsyncSession, kid: int) -> YzKaynagi:
    if not (k := await s.get(YzKaynagi, kid)):
        raise HTTPException(status_code=404, detail="Kaynak bulunamadı")
    return k


async def _kullanim(s: AsyncSession) -> dict[int, int]:
    """Kaynak id → onu kullanan agent sayısı (ses, yedek ses ya da konuşma tanıma)."""
    sayac: dict[int, int] = {}
    for a in await s.scalars(select(Agent)):
        idler = {c[0] for v in (a.ses, a.ses_yedek, a.stt) if (c := deger_coz(v))}
        for i in idler:
            sayac[i] = sayac.get(i, 0) + 1
    return sayac


# ---------------------------------------------------------------- sağlayıcı çağrıları


async def _azure_sesleri(anahtar: str, bolge: str) -> list[dict[str, Any]]:
    url = f"https://{bolge}.tts.speech.microsoft.com/cognitiveservices/voices/list"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as c:
        async with c.get(url, headers={"Ocp-Apim-Subscription-Key": anahtar}) as r:
            if r.status != 200:
                raise RuntimeError(f"Azure HTTP {r.status}: {(await r.text())[:200]}")
            sesler = await r.json()
    sonuc = []
    for v in sesler:
        turkce = v.get("Locale") == "tr-TR"
        cok_dilli = "tr-TR" in (v.get("SecondaryLocaleList") or [])
        if not (turkce or cok_dilli):
            continue
        cins = {"Female": "kadın", "Male": "erkek"}.get(v.get("Gender"), "")
        tip = "HD" if "HD" in (v.get("VoiceType") or "") else "Neural"
        ad = (v.get("DisplayName") or v["ShortName"]) + f" ({'Türkçe' if turkce else 'çok dilli'}, {cins}, {tip})"
        sonuc.append({"tip": "tts", "id": v["ShortName"], "ad": ad, "turkce": turkce})
    sonuc.sort(key=lambda x: (not x["turkce"], x["ad"]))
    return sonuc


async def _gemini_test(anahtar: str, model: str) -> None:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as c:
        async with c.get(url, headers={"x-goog-api-key": anahtar}) as r:
            if r.status != 200:
                raise RuntimeError(f"Gemini HTTP {r.status}: {(await r.text())[:200]}")


async def _deepgram_test(anahtar: str) -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as c:
        async with c.get("https://api.deepgram.com/v1/projects", headers={"Authorization": "Token " + anahtar}) as r:
            if r.status != 200:
                raise RuntimeError(f"Deepgram HTTP {r.status}: {(await r.text())[:200]}")


async def _anthropic_test(anahtar: str) -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as c:
        async with c.get(
            "https://api.anthropic.com/v1/models?limit=1",
            headers={"x-api-key": anahtar, "anthropic-version": "2023-06-01"},
        ) as r:
            if r.status != 200:
                raise RuntimeError(f"Anthropic HTTP {r.status}: {(await r.text())[:200]}")


async def _openai_modelleri(adres: str, anahtar: str | None) -> list[str]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as c:
        async with c.get(f"{adres}/models", headers=_openai_basliklari(anahtar)) as r:
            if r.status != 200:
                raise RuntimeError(f"{adres}/models HTTP {r.status}: {(await r.text())[:200]}")
            veri = await r.json(content_type=None)
    return [m.get("id") for m in (veri.get("data") or veri.get("models") or []) if isinstance(m, dict) and m.get("id")]


def _tahmini_tip(model: str) -> str:
    m = model.lower()
    if any(x in m for x in ("tts", "speech", "kokoro", "piper", "xtts", "voice")):
        return "tts"
    if any(x in m for x in ("whisper", "transcribe", "stt", "asr")):
        return "stt"
    return "llm"


async def secenekler(k: YzKaynagi) -> list[dict[str, Any]]:
    """Kaynaktan kullanılabilecek modeller / sesler (canlı listeden; Azure sesleri API'den gelir)."""
    anahtar = _anahtar(k) or ""
    if k.tur == "azure_speech":
        liste = await _azure_sesleri(anahtar, _bolge(k)) if anahtar and _bolge(k) else []
        if _bolge(k) in MAI_BOLGELERI:
            liste.insert(0, {"tip": "stt", "id": MAI_MODELI, "ad": "Azure MAI-Transcribe-2 (önizleme, tr-TR)"})
        return liste
    if k.tur == "google_gemini":
        return [{"tip": "tts", "id": v, "ad": f"Gemini {v}"} for v in GEMINI_SESLERI]
    if k.tur == "deepgram":
        return [{"tip": "stt", "id": m, "ad": a} for m, a in DEEPGRAM_MODELLERI.items()]
    if k.tur == "anthropic":
        from agentler import MODELLER

        return [{"tip": "llm", "id": m["id"], "ad": m["ad"]} for m in MODELLER]
    if k.tur == "openai_uyumlu":
        # Sunucunun model listesi; türü addan tahmin edilir (seslendirme öğelerinde ses adı ayrıca girilir)
        return [{"tip": _tahmini_tip(m), "id": m, "ad": m} for m in await _openai_modelleri(_adres(k), anahtar or None)]
    return []


async def _test(k: YzKaynagi) -> None:
    anahtar = _anahtar(k)
    if k.tur == "openai_uyumlu":
        if k.gizli and not anahtar:
            raise RuntimeError("API anahtarı çözülemedi (SERA_GIZLI_ANAHTAR değişmiş olabilir)")
        modeller = await _openai_modelleri(_adres(k), anahtar)
        logger.info("Özel sunucu {}: {} model", _adres(k), len(modeller))
        return
    if not anahtar:
        raise RuntimeError("API anahtarı yok ya da çözülemedi (SERA_GIZLI_ANAHTAR değişmiş olabilir)")
    if k.tur == "azure_speech":
        sesler = await _azure_sesleri(anahtar, _bolge(k))
        if not sesler:
            raise RuntimeError("Bu bölgede Türkçe konuşabilen ses bulunamadı")
    elif k.tur == "google_gemini":
        await _gemini_test(anahtar, (k.ayarlar or {}).get("tts_model") or "gemini-3.8-flash-lite-tts")
    elif k.tur == "deepgram":
        await _deepgram_test(anahtar)
    elif k.tur == "anthropic":
        await _anthropic_test(anahtar)


async def test_et(s: AsyncSession, k: YzKaynagi) -> None:
    try:
        await _test(k)
        k.durum, k.hata = "bagli", None
    except Exception as e:
        k.durum, k.hata = "hata", str(e)[:500]
        logger.warning("YZ kaynağı testi başarısız ({}): {}", k.ad, k.hata)
    k.son_test = simdi()


# ---------------------------------------------------------------- telaffuz sözlüğü


def sozluk_uygula(metin: str, sozluk: list[dict[str, str]] | None) -> str:
    """Seslendirmeden önce kelimeleri okunuşlarıyla değiştirir (yalnızca ses; döküm değişmez).
    Büyük-küçük harf duyarsız, kelime sınırına göre; ekler korunur ("backend'de" → "bekend'de")."""
    for g in sozluk or []:
        yazim, okunus = (g.get("yazim") or "").strip(), (g.get("okunus") or "").strip()
        if yazim and okunus:
            metin = re.sub(rf"(?<!\w){re.escape(yazim)}(?!\w)", okunus, metin, flags=re.IGNORECASE)
    return metin


# ---------------------------------------------------------------- dinleme (panelde ses denemesi)


def _wav(pcm: bytes, hiz: int) -> bytes:
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(hiz)
        w.writeframes(pcm)
    return b.getvalue()


async def azure_sentezle(anahtar: str, bolge: str, ses: str, metin: str, hiz: int, oran: str | None = None) -> bytes:
    """Azure REST ile ham 16 bit PCM (hiz: 8000, 16000, 24000 ya da 48000)."""
    from xml.sax.saxutils import escape

    ic = escape(metin)
    if oran:
        ic = f"<prosody rate='{escape(oran)}'>{ic}</prosody>"
    if not ses.startswith("tr-TR"):
        ic = f"<lang xml:lang='tr-TR'>{ic}</lang>"
    ssml = (f"<speak version='1.0' xml:lang='tr-TR' xmlns='http://www.w3.org/2001/10/synthesis'>"
            f"<voice name='{escape(ses)}'>{ic}</voice></speak>")
    url = f"https://{bolge}.tts.speech.microsoft.com/cognitiveservices/v1"
    basliklar = {"Ocp-Apim-Subscription-Key": anahtar, "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": f"raw-{hiz // 1000}khz-16bit-mono-pcm", "User-Agent": "sera"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as c:
        async with c.post(url, data=ssml.encode(), headers=basliklar) as r:
            if r.status != 200:
                raise RuntimeError(f"Azure HTTP {r.status}: {(await r.text())[:200]}")
            return await r.read()


async def gemini_sentezle(anahtar: str, model: str, ses: str, metin: str, stil: str | None = None) -> tuple[bytes, float]:
    """Gemini REST akışı (streamGenerateContent, SSE) ile 24 kHz PCM; (pcm, ilk ses saniyesi).
    Not: ton talimatı (speech_metadata.style) bu uçta henüz kabul edilmiyor; stil gönderilmez."""
    import base64

    govde = {"contents": [{"parts": [{"text": metin}]}],
             "generationConfig": {"responseModalities": ["AUDIO"],
                                  "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": ses}}}}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
    t0, ilk, pcm = time.monotonic(), None, bytearray()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as c:
        async with c.post(url, json=govde, headers={"x-goog-api-key": anahtar}) as r:
            if r.status != 200:
                raise RuntimeError(f"Gemini HTTP {r.status}: {(await r.text())[:200]}")
            async for satir in r.content:
                satir = satir.strip()
                if not satir.startswith(b"data:"):
                    continue
                for aday in json.loads(satir[5:]).get("candidates", []):
                    for p in (aday.get("content") or {}).get("parts", []):
                        if d := (p.get("inlineData") or {}).get("data"):
                            if ilk is None:
                                ilk = time.monotonic() - t0
                            pcm += base64.b64decode(d)
    veri = bytes(pcm)
    if veri[:4] == b"RIFF":
        veri = veri[44:]
    return veri[: len(veri) // 2 * 2], ilk or 0.0


async def openai_sentezle(adres: str, anahtar: str | None, model: str, ses: str, metin: str) -> tuple[bytes, float]:
    """OpenAI uyumlu /audio/speech: 24 kHz 16 bit PCM; (pcm, ilk ses saniyesi)."""
    t0, ilk, pcm = time.monotonic(), None, bytearray()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as c:
        async with c.post(f"{adres}/audio/speech", headers=_openai_basliklari(anahtar),
                          json={"model": model, "voice": ses, "input": metin, "response_format": "pcm"}) as r:
            if r.status != 200:
                raise RuntimeError(f"{adres}/audio/speech HTTP {r.status}: {(await r.text())[:200]}")
            async for parca in r.content.iter_chunked(4096):
                if ilk is None:
                    ilk = time.monotonic() - t0
                pcm += parca
    veri = bytes(pcm)
    if veri[:4] == b"RIFF":
        veri = veri[44:]
    return veri[: len(veri) // 2 * 2], ilk or 0.0


def _seyrelt(pcm: bytes, kaynak_hiz: int, hedef_hiz: int) -> bytes:
    import numpy as np

    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    oran = kaynak_hiz // hedef_hiz
    if oran <= 1:
        return pcm
    a = np.convolve(a, np.ones(oran) / oran, mode="same")[::oran]
    return np.clip(a, -32768, 32767).astype(np.int16).tobytes()


class DinleGirdi(BaseModel):
    ses: str = Field(min_length=1, max_length=100)
    metin: str = Field(min_length=1, max_length=600)
    telefon: bool = False
    stil: str | None = Field(default=None, max_length=300)
    sozluk: bool = True


# ---------------------------------------------------------------- görüşmede kullanım


def _eski_tts(ses: str) -> str | None:
    if ses.startswith("gemini:"):
        return "google_gemini"
    if re.match(r"^[a-z]{2}-[A-Z]{2}-", ses):
        return "azure_speech"
    return None


async def _ilk_kaynak(s: AsyncSession, tur: str, sart=None) -> YzKaynagi | None:
    for k in await s.scalars(select(YzKaynagi).where(YzKaynagi.tur == tur, YzKaynagi.aktif).order_by(YzKaynagi.id)):
        if sart is None or sart(k):
            return k
    return None


async def _tts_coz(s: AsyncSession, ses: str | None) -> dict[str, Any] | None:
    if not ses:
        return None
    if c := deger_coz(ses):
        k = await s.get(YzKaynagi, c[0])
        oge_id = c[1]
    elif tur := _eski_tts(ses):
        k = await _ilk_kaynak(s, tur)
        oge_id = ses.split(":", 1)[1] if ses.startswith("gemini:") else ses
    else:
        return None
    if k and k.aktif and k.tur == "openai_uyumlu":
        oge = next((o for o in k.katalog or [] if o.get("tip") == "tts" and o.get("id") == oge_id), {})
        return {"tur": "openai", "kaynak": k.ad, "base_url": _adres(k), "anahtar": _anahtar(k) or "yok",
                "ses": oge.get("ses") or oge_id, "model": oge.get("model") or oge_id, "sozluk": k.sozluk or []}
    if not k or not k.aktif or not (anahtar := _anahtar(k)):
        logger.warning("Ses kaynağı kullanılamıyor ({}): ortam ayarlarıyla devam", ses)
        return None
    if k.tur == "google_gemini":
        return {"tur": "gemini", "kaynak": k.ad, "anahtar": anahtar, "ses": oge_id,
                "model": (k.ayarlar or {}).get("tts_model") or "gemini-3.8-flash-lite-tts", "sozluk": k.sozluk or []}
    return {"tur": "azure", "kaynak": k.ad, "anahtar": anahtar, "bolge": _bolge(k), "ses": oge_id,
            "sozluk": k.sozluk or []}


async def _stt_coz(s: AsyncSession, stt: str | None) -> dict[str, Any] | None:
    if c := deger_coz(stt):
        k = await s.get(YzKaynagi, c[0])
        model = c[1]
    elif stt == "azure_mai":
        k, model = await _ilk_kaynak(s, "azure_speech", lambda x: _bolge(x) in MAI_BOLGELERI), MAI_MODELI
    elif stt in (None, "", "deepgram"):
        k = await _ilk_kaynak(s, "deepgram")
        model = None
    else:
        return None
    if k and k.aktif and k.tur == "openai_uyumlu":
        return {"tur": "openai", "kaynak": k.ad, "base_url": _adres(k), "anahtar": _anahtar(k) or "yok",
                "model": model, "terimler": k.terimler or []}
    if not k or not k.aktif or not (anahtar := _anahtar(k)):
        if stt not in (None, "", "deepgram"):
            logger.warning("Konuşma tanıma kaynağı kullanılamıyor ({}): Deepgram ile devam", stt)
        return None
    if k.tur == "azure_speech":
        return {"tur": "azure_mai", "kaynak": k.ad, "anahtar": anahtar, "bolge": _bolge(k), "model": model,
                "terimler": k.terimler or []}
    oge = next((o["id"] for o in k.katalog or [] if o.get("tip") == "stt"), None)
    return {"tur": "deepgram", "kaynak": k.ad, "anahtar": anahtar, "model": model or oge or "nova-3-general",
            "terimler": k.terimler or []}


async def calisma_kaynaklari(s: AsyncSession, agent: dict[str, Any]) -> dict[str, Any]:
    """Görüşmede kullanılacak sağlayıcı ayarları (anahtarlar yalnızca bellekte). Boş alan: ortam ayarları."""
    llm = await _ilk_kaynak(s, "anthropic")
    yedek = await _tts_coz(s, agent.get("ses_yedek"))
    ozel_llm = None
    if c := deger_coz(agent.get("model")):
        k = await s.get(YzKaynagi, c[0])
        if k and k.aktif and k.tur == "openai_uyumlu":
            ozel_llm = {"kaynak": k.ad, "base_url": _adres(k), "anahtar": _anahtar(k) or "yok", "model": c[1]}
        else:
            logger.warning("Dil modeli kaynağı kullanılamıyor ({})", agent.get("model"))
    return {
        "llm_ozel": ozel_llm,
        "tts": await _tts_coz(s, agent.get("ses")),
        "tts_yedek": yedek if yedek and yedek["tur"] == "azure" else None,  # yedek yalnızca Azure sesi
        "stt": await _stt_coz(s, agent.get("stt")),
        "llm_anahtar": _anahtar(llm) if llm else None,
    }


async def agent_secenekleri(s: AsyncSession) -> dict[str, list[dict[str, Any]]] | None:
    """Agent ekranındaki ses / konuşma tanıma seçenekleri: aktif kaynakların kataloğundan. Kaynak yoksa None."""
    kaynaklar = list(await s.scalars(select(YzKaynagi).where(YzKaynagi.aktif).order_by(YzKaynagi.id)))
    if not kaynaklar:
        return None
    sesler, stt, llm = [], [], []
    for k in kaynaklar:
        for o in k.katalog or []:
            oge = {"id": deger(k.id, o["id"]), "ad": f"{o.get('ad') or o['id']} · {k.ad}",
                   "saglayici": k.tur}
            if o.get("tip") == "llm" and k.tur == "openai_uyumlu":
                llm.append(oge | {"aciklama": "Özel sunucu (OpenAI uyumlu)"})
            (sesler if o.get("tip") == "tts" else stt if o.get("tip") == "stt" else []).append(oge)
    if not (sesler or stt or llm):
        return None
    return {"sesler": sesler, "stt": stt, "llm": llm}


async def agent_dogrula(s: AsyncSession, ses: str, ses_yedek: str | None, stt: str, model: str | None = None) -> None:
    """Agent'ın seçtiği ses / konuşma tanıma / model kataloğda ve aktif kaynakta mı? (yeni biçimli değerler için)"""
    for alan, v, tip in (("Ses", ses, "tts"), ("Yedek ses", ses_yedek, "tts"), ("Konuşma tanıma", stt, "stt"),
                         ("Model", model, "llm")):
        if not (c := deger_coz(v)):
            continue
        k = await s.get(YzKaynagi, c[0])
        if not k or not k.aktif:
            raise HTTPException(status_code=422, detail=f"{alan}: kaynak #{c[0]} yok ya da kapalı")
        if not any(o.get("tip") == tip and o.get("id") == c[1] for o in k.katalog or []):
            raise HTTPException(status_code=422, detail=f"{alan}: '{c[1]}' {k.ad} kataloğunda seçili değil")
    if c := deger_coz(ses_yedek):
        k = await s.get(YzKaynagi, c[0])
        if k and k.tur != "azure_speech":
            raise HTTPException(status_code=422, detail="Yedek ses bir Azure sesi olmalı")


# ---------------------------------------------------------------- ortamdan içe aktarma


ESKI_AZURE_SESLERI = [
    ("tr-TR-EmelNeural", "Emel (Türkçe, kadın)"),
    ("tr-TR-AhmetNeural", "Ahmet (Türkçe, erkek)"),
    ("en-US-Ava:DragonHDLatestNeural", "Ava HD (kadın)"),
    ("de-DE-Seraphina:DragonHDLatestNeural", "Seraphina HD (kadın)"),
    ("it-IT-Isabella:DragonHDLatestNeural", "Isabella HD (kadın)"),
    ("en-US-Andrew:DragonHDLatestNeural", "Andrew HD (erkek)"),
    ("de-DE-Florian:DragonHDLatestNeural", "Florian HD (erkek)"),
]
ESKI_GEMINI_SESLERI = ["Charon", "Kore", "Aoede", "Leda", "Zephyr", "Puck"]


def _ortam(ad: str) -> str:
    return (os.getenv(ad) or "").strip()


async def ortamdan_icere_aktar(s: AsyncSession) -> None:
    """Hiç kaynak yoksa ortam değişkenlerindeki anahtarları bir kez kaynağa aktarır ve agent'ların eski
    biçimli değerlerini bu kaynaklara bağlar. Sonradan değişkenler Coolify'dan silinebilir."""
    if await s.scalar(select(YzKaynagi.id).limit(1)):
        return
    yeniler: dict[str, YzKaynagi] = {}

    def ekle(anahtar_adi: str, ad: str, tur: str, ayarlar: dict, katalog: list) -> None:
        if not (deger_ := _ortam(anahtar_adi)):
            return
        k = YzKaynagi(ad=ad, tur=tur, ayarlar=ayarlar, gizli=sifrele(deger_), katalog=katalog, anahtar=anahtar_adi)
        s.add(k)
        yeniler[anahtar_adi] = k

    ekle("AZURE_SPEECH_API_KEY", "Azure Speech (Coolify ayarları)", "azure_speech",
         {"bolge": _ortam("AZURE_SPEECH_REGION") or "germanywestcentral"},
         [{"tip": "tts", "id": i, "ad": a} for i, a in ESKI_AZURE_SESLERI])
    if _ortam("AZURE_STT_REGION") in MAI_BOLGELERI:
        ekle("AZURE_STT_KEY", "Azure Speech MAI (Coolify ayarları)", "azure_speech",
             {"bolge": _ortam("AZURE_STT_REGION")},
             [{"tip": "stt", "id": MAI_MODELI, "ad": "Azure MAI-Transcribe-2 (önizleme)"}])
    ekle("DEEPGRAM_API_KEY", "Deepgram (Coolify ayarları)", "deepgram", {},
         [{"tip": "stt", "id": _ortam("DEEPGRAM_MODEL") or "nova-3-general", "ad": "Deepgram Nova-3"}])
    ekle("GEMINI_API_KEY", "Google Gemini (Coolify ayarları)", "google_gemini",
         {"tts_model": "gemini-3.8-flash-lite-tts"},
         [{"tip": "tts", "id": v, "ad": f"Gemini {v}"} for v in ESKI_GEMINI_SESLERI])
    ekle("ANTHROPIC_API_KEY", "Anthropic (Coolify ayarları)", "anthropic", {}, [])
    if not yeniler:
        return
    await s.flush()
    az, mai, dg, gm = (yeniler.get(x) for x in ("AZURE_SPEECH_API_KEY", "AZURE_STT_KEY", "DEEPGRAM_API_KEY", "GEMINI_API_KEY"))
    for a in await s.scalars(select(Agent)):
        if a.ses.startswith("gemini:") and gm:
            a.ses = deger(gm.id, a.ses.split(":", 1)[1])
        elif _eski_tts(a.ses) == "azure_speech" and az:
            if not any(o["id"] == a.ses for o in az.katalog):
                az.katalog = [*az.katalog, {"tip": "tts", "id": a.ses, "ad": a.ses}]
            a.ses = deger(az.id, a.ses)
        if a.stt == "azure_mai" and mai:
            a.stt = deger(mai.id, MAI_MODELI)
        elif a.stt in ("deepgram", "", None) and dg:
            a.stt = deger(dg.id, dg.katalog[0]["id"])
    await s.commit()
    logger.info("YZ kaynakları ortam ayarlarından aktarıldı: {}", ", ".join(k.ad for k in yeniler.values()))


# ---------------------------------------------------------------- uçlar


class KaynakGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    tur: Literal["azure_speech", "google_gemini", "deepgram", "anthropic", "openai_uyumlu"]
    anahtar: str | None = Field(default=None, max_length=300, description="Boş: kayıtlı anahtar korunur")
    bolge: str | None = Field(default=None, max_length=30)
    base_url: str | None = Field(default=None, max_length=300)
    tts_model: str | None = None
    aktif: bool = True

    @field_validator("bolge")
    @classmethod
    def _bolge(cls, v: str | None) -> str | None:
        v = (v or "").strip().lower() or None
        if v and not _BOLGE.match(v):
            raise ValueError("Bölge yalnızca küçük harf ve rakam içerir (ör. germanywestcentral)")
        return v

    @field_validator("base_url")
    @classmethod
    def _adres(cls, v: str | None) -> str | None:
        v = (v or "").strip().rstrip("/") or None
        if v and not _ADRES.match(v):
            raise ValueError("Adres http:// ya da https:// ile başlamalı (ör. http://model-sunucusu:8000/v1)")
        return v

    @field_validator("tts_model")
    @classmethod
    def _model(cls, v: str | None) -> str | None:
        if v and v not in GEMINI_MODELLERI:
            raise ValueError("Bilinmeyen Gemini modeli")
        return v

    @field_validator("anahtar")
    @classmethod
    def _anahtar(cls, v: str | None) -> str | None:
        v = (v or "").strip() or None
        if v and (len(v) < 10 or any(c.isspace() for c in v)):
            raise ValueError("API anahtarı geçersiz görünüyor")
        return v


class OgeGirdi(BaseModel):
    tip: Literal["tts", "stt", "llm"]
    id: str = Field(min_length=1, max_length=100, pattern=r"^[^\s]+$")
    ad: str | None = Field(default=None, max_length=120)
    stil: str | None = Field(default=None, max_length=300)
    model: str | None = Field(default=None, max_length=100)  # özel sunucu seslendirme: model adı
    ses: str | None = Field(default=None, max_length=100)  # özel sunucu seslendirme: ses adı (boşsa id)


class KatalogGirdi(BaseModel):
    ogeler: list[OgeGirdi] = Field(max_length=200)


class SozlukOgesi(BaseModel):
    yazim: str = Field(min_length=1, max_length=60)
    okunus: str = Field(min_length=1, max_length=80)


class DilGirdi(BaseModel):
    sozluk: list[SozlukOgesi] = Field(default_factory=list, max_length=300)
    terimler: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("terimler")
    @classmethod
    def _terimler(cls, v: list[str]) -> list[str]:
        temiz = []
        for t in v:
            t = t.strip()
            if t and len(t) <= 60 and t not in temiz:
                temiz.append(t)
        return temiz


def _ayarlari_uygula(k: YzKaynagi, g: KaynakGirdi) -> None:
    ay = dict(k.ayarlar or {})
    if TURLER[g.tur]["bolge"]:
        if not g.bolge:
            raise HTTPException(status_code=422, detail="Bölge zorunlu (ör. germanywestcentral)")
        ay["bolge"] = g.bolge
    if g.tur == "google_gemini":
        ay["tts_model"] = g.tts_model or ay.get("tts_model") or "gemini-3.8-flash-lite-tts"
    if TURLER[g.tur].get("adres"):
        if not g.base_url:
            raise HTTPException(status_code=422, detail="Sunucu adresi zorunlu (ör. http://model-sunucusu:8000/v1)")
        ay["base_url"] = g.base_url
    k.ayarlar = ay


@yonlendirici.get("/yz-kaynaklari")
async def kaynak_listesi(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    kullanim = await _kullanim(s)
    liste = await s.scalars(select(YzKaynagi).order_by(YzKaynagi.id))
    return {
        "kaynaklar": [_gorunum(x, kullanim.get(x.id, 0)) for x in liste],
        "turler": TURLER,
        "tip_adlari": TIP_ADLARI,
        "gemini_modelleri": GEMINI_MODELLERI,
        "mai_bolgeleri": MAI_BOLGELERI,
    }


@yonlendirici.get("/yz-kaynaklari/{kid}")
async def kaynak_ayrintisi(kid: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict:
    x = await _getir(s, kid)
    return _gorunum(x, (await _kullanim(s)).get(kid, 0))


async def _ad_bos_mu(s: AsyncSession, ad: str, haric: int | None = None) -> None:
    v = await s.scalar(select(YzKaynagi.id).where(YzKaynagi.ad == ad.strip()))
    if v and v != haric:
        raise HTTPException(status_code=409, detail="Bu adda bir kaynak zaten var")


@yonlendirici.post("/yz-kaynaklari", status_code=201)
async def kaynak_ekle(g: KaynakGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> dict:
    await _ad_bos_mu(s, g.ad)
    if not g.anahtar and g.tur != "openai_uyumlu":
        raise HTTPException(status_code=422, detail="API anahtarı zorunlu")
    x = YzKaynagi(ad=g.ad.strip(), tur=g.tur, gizli=sifrele(g.anahtar), aktif=g.aktif, katalog=[],
                  guncelleyen_id=k.kullanici.id if k.kullanici else None)
    _ayarlari_uygula(x, g)
    if g.tur == "deepgram":
        x.katalog = [{"tip": "stt", "id": "nova-3-general", "ad": "Deepgram Nova-3"}]
    elif g.tur == "azure_speech" and g.bolge in MAI_BOLGELERI:
        x.katalog = [{"tip": "stt", "id": MAI_MODELI, "ad": "Azure MAI-Transcribe-2 (önizleme)"}]
    s.add(x)
    await test_et(s, x)
    await s.commit()
    return _gorunum(x)


@yonlendirici.put("/yz-kaynaklari/{kid}")
async def kaynak_guncelle(
    kid: int, g: KaynakGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict:
    x = await _getir(s, kid)
    if g.tur != x.tur:
        raise HTTPException(status_code=422, detail="Kaynak türü değiştirilemez")
    await _ad_bos_mu(s, g.ad, haric=kid)
    kullanan = (await _kullanim(s)).get(kid, 0)
    if not g.aktif and x.aktif and kullanan:
        raise HTTPException(status_code=409, detail=f"Bu kaynağı {kullanan} agent kullanıyor: önce agent'ları başka kaynağa geçirin")
    eski_bolge = _bolge(x)
    x.ad, x.aktif = g.ad.strip(), g.aktif
    _ayarlari_uygula(x, g)
    if g.anahtar:
        x.gizli = sifrele(g.anahtar)
    x.guncelleme, x.guncelleyen_id = simdi(), k.kullanici.id if k.kullanici else None
    if g.anahtar or _bolge(x) != eski_bolge or g.base_url:
        await test_et(s, x)
    await s.commit()
    return _gorunum(x, kullanan)


@yonlendirici.post("/yz-kaynaklari/{kid}/test")
async def kaynak_testi(kid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> dict:
    x = await _getir(s, kid)
    await test_et(s, x)
    await s.commit()
    return _gorunum(x, (await _kullanim(s)).get(kid, 0))


@yonlendirici.delete("/yz-kaynaklari/{kid}", status_code=204)
async def kaynak_sil(kid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> None:
    x = await _getir(s, kid)
    if kullanan := (await _kullanim(s)).get(kid, 0):
        raise HTTPException(status_code=409, detail=f"Bu kaynağı {kullanan} agent kullanıyor: önce agent'ları başka kaynağa geçirin")
    await s.delete(x)
    await s.commit()


@yonlendirici.get("/yz-kaynaklari/{kid}/secenekler")
async def kaynak_secenekleri(kid: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict:
    x = await _getir(s, kid)
    try:
        liste = await secenekler(x)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Liste alınamadı: {str(e)[:200]}") from e
    secili = {(o["tip"], o["id"]): o for o in x.katalog or []}
    return {"secenekler": [o | {"secili": (o["tip"], o["id"]) in secili,
                                "stil": (secili.get((o["tip"], o["id"])) or {}).get("stil")} for o in liste]}


@yonlendirici.put("/yz-kaynaklari/{kid}/katalog")
async def katalog_kaydet(
    kid: int, g: KatalogGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict:
    x = await _getir(s, kid)
    yetenek = TURLER[x.tur]["yetenekler"]
    yeni = []
    for o in g.ogeler:
        if o.tip not in yetenek:
            raise HTTPException(status_code=422, detail=f"{TURLER[x.tur]['ad']} {TIP_ADLARI[o.tip]} sağlamaz")
        if not any(y["tip"] == o.tip and y["id"] == o.id for y in yeni):
            yeni.append(o.model_dump(exclude_none=True))
    # Bir agent'ın kullandığı öğe katalogdan çıkarılamaz
    kalan = {(o["tip"], o["id"]) for o in yeni}
    for a in await s.scalars(select(Agent)):
        for v, tip in ((a.ses, "tts"), (a.ses_yedek, "tts"), (a.stt, "stt")):
            if (c := deger_coz(v)) and c[0] == kid and (tip, c[1]) not in kalan:
                raise HTTPException(status_code=409, detail=f"'{c[1]}' agent '{a.ad}' tarafından kullanılıyor: katalogdan çıkarılamaz")
    x.katalog = yeni
    x.guncelleme = simdi()
    await s.commit()
    return _gorunum(x, (await _kullanim(s)).get(kid, 0))


@yonlendirici.put("/yz-kaynaklari/{kid}/dil")
async def dil_kaydet(kid: int, g: DilGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> dict:
    x = await _getir(s, kid)
    x.sozluk = [o.model_dump() for o in g.sozluk] if "tts" in TURLER[x.tur]["yetenekler"] else x.sozluk
    x.terimler = g.terimler if "stt" in TURLER[x.tur]["yetenekler"] else x.terimler
    x.guncelleme = simdi()
    await s.commit()
    return _gorunum(x, (await _kullanim(s)).get(kid, 0))


@yonlendirici.post("/yz-kaynaklari/{kid}/dinle")
async def dinle(kid: int, g: DinleGirdi, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> Response:
    """Paneldeki ses denemesi: metni seçili sesle okur, WAV döner. X-Ilk-Ses-Ms: ilk ses gelene kadar geçen süre."""
    x = await _getir(s, kid)
    if "tts" not in TURLER[x.tur]["yetenekler"]:
        raise HTTPException(status_code=422, detail="Bu kaynak seslendirme sağlamaz")
    anahtar = _anahtar(x)
    if not anahtar and x.tur != "openai_uyumlu":
        raise HTTPException(status_code=422, detail="Kaynağın API anahtarı yok")
    metin = sozluk_uygula(g.metin, x.sozluk) if g.sozluk else g.metin
    hiz = 8000 if g.telefon else 24000
    t0 = time.monotonic()
    try:
        if x.tur == "openai_uyumlu":
            oge = next((o for o in x.katalog or [] if o.get("tip") == "tts" and o.get("id") == g.ses), {})
            pcm, ilk = await asyncio.wait_for(openai_sentezle(_adres(x), anahtar, oge.get("model") or g.ses,
                                                              oge.get("ses") or g.ses, metin), 60)
            if g.telefon:
                pcm = _seyrelt(pcm, 24000, 8000)
        elif x.tur == "google_gemini":
            model = (x.ayarlar or {}).get("tts_model") or "gemini-3.8-flash-lite-tts"
            pcm, ilk = await asyncio.wait_for(gemini_sentezle(anahtar, model, g.ses, metin, g.stil), 60)
            if g.telefon:
                pcm = _seyrelt(pcm, 24000, 8000)
        else:
            pcm = await azure_sentezle(anahtar, _bolge(x), g.ses, metin, hiz)
            ilk = time.monotonic() - t0
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Seslendirme başarısız: {str(e)[:200]}") from e
    return Response(content=_wav(pcm, hiz), media_type="audio/wav",
                    headers={"X-Ilk-Ses-Ms": str(round(ilk * 1000)), "X-Okunan-Metin": json.dumps(metin)[:900],
                             "Cache-Control": "no-store"})
