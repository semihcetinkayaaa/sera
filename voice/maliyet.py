"""Görüşme başına kullanım (token, ses süresi, karakter) ve tahmini maliyet (USD).

Fiyatlar liste fiyatlarıdır ve değişebilir; faturanızla karşılaştırıp gerekirse aşağıdan ya da
.env'den (FIYAT_DEEPGRAM_DK, FIYAT_AZURE_TTS_1M, USD_TRY) güncelleyin. Ücretsiz kotalar
(Deepgram deneme kredisi, Azure F0'ın aylık 500 bin karakteri) hesaba katılmaz: bu "kota bitince
ödenecek" tutardır.
"""

import os
from collections import defaultdict
from typing import Any

from pipecat.frames.frames import MetricsFrame
from pipecat.metrics.metrics import LLMUsageMetricsData, STTUsageMetricsData, TTSUsageMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed

# Claude: 1 milyon token başına USD (giriş, çıkış, önbellekten okuma, önbelleğe yazma)
CLAUDE_FIYATLARI = {
    "claude-haiku-5-5": {"giris": 0.10, "cikis": 0.50, "onbellek_okuma": 0.01, "onbellek_yazma": 0.125},
    "claude-sonnet-5-5": {"giris": 2.00, "cikis": 10.00, "onbellek_okuma": 0.10, "onbellek_yazma": 2.50},
    "claude-opus-5-5": {"giris": 4.00, "cikis": 20.00, "onbellek_okuma": 0.20, "onbellek_yazma": 5.00},
}


def _fiyat(ad: str, varsayilan: float) -> float:
    try:
        return float(os.getenv(ad) or varsayilan)
    except ValueError:
        return varsayilan


def deepgram_dakika_fiyati() -> float:
    # Nova-3 tek dil, akış (streaming), kullandıkça öde; dönemsel indirimler hariç
    return _fiyat("FIYAT_DEEPGRAM_DK", 0.0077)


def azure_mai_dakika_fiyati() -> float:
    # MAI-Transcribe-2-Streaming önizleme fiyatı: saati 0,54 USD (2026 sonuna kadar)
    return _fiyat("FIYAT_AZURE_MAI_DK", 0.009)


def gemini_tts_saniye_fiyati() -> float:
    # Gemini 3.8 Flash-Lite TTS: 10 sn ses 0,0015 USD (2026 sonuna kadar; 1 Ocak 2027'den itibaren iki katı)
    return _fiyat("FIYAT_GEMINI_TTS_SN", 0.00015)


GEMINI_KARAKTER_SANIYE = 16  # Türkçe konuşmada saniyede okunan yaklaşık karakter (ölçüm: 260 karakter ≈ 16 sn)


def azure_tts_fiyati() -> float:
    # Neural sesler, 1 milyon karakter başına (Standard S0)
    return _fiyat("FIYAT_AZURE_TTS_1M", 16.0)


def claude_maliyeti(model: str, giris: int, cikis: int, okuma: int = 0, yazma: int = 0) -> float | None:
    f = CLAUDE_FIYATLARI.get(model)
    if f is None:
        return None  # fiyatı bilinmeyen model: tutar uydurulmaz
    return (
        giris * f["giris"] + cikis * f["cikis"] + okuma * f["onbellek_okuma"] + yazma * f["onbellek_yazma"]
    ) / 1_000_000


class KullanimSayaci(BaseObserver):
    """Pipeline'dan geçen kullanım metriklerini toplar (her MetricsFrame bir kez sayılır)."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._gorulen: set[int] = set()
        self.llm: dict[str, dict[str, int]] = defaultdict(
            lambda: {"giris": 0, "cikis": 0, "onbellek_okuma": 0, "onbellek_yazma": 0, "istek": 0}
        )
        self.stt_saniye = 0.0
        self.tts_karakter = 0
        self.stt_turu: str | None = "deepgram"  # deepgram | azure_mai | None (yazılı görüşme)
        self.tts_turu = "azure"  # azure | gemini

    async def on_push_frame(self, data: FramePushed):
        frame = data.frame
        if not isinstance(frame, MetricsFrame) or frame.id in self._gorulen:
            return
        self._gorulen.add(frame.id)
        for m in frame.data:
            if isinstance(m, LLMUsageMetricsData):
                s = self.llm[m.model or "bilinmiyor"]
                s["giris"] += m.value.prompt_tokens
                s["cikis"] += m.value.completion_tokens
                s["onbellek_okuma"] += m.value.cache_read_input_tokens or 0
                s["onbellek_yazma"] += m.value.cache_creation_input_tokens or 0
                s["istek"] += 1
            elif isinstance(m, STTUsageMetricsData):
                self.stt_saniye += m.value.audio_seconds
            elif isinstance(m, TTSUsageMetricsData):
                self.tts_karakter += m.value


def kullanim_ve_maliyet(
    sayac: KullanimSayaci | None, sure_sn: float | None, analiz_kullanimi: dict[str, Any] | None
) -> tuple[dict, dict]:
    """(kullanim, maliyet) sözlüklerini üretir. Maliyetler USD; USD_TRY verilirse TL karşılığı da eklenir."""
    kalemler: dict[str, float | None] = {}
    kullanim: dict[str, Any] = {}

    if sayac:
        kullanim["konusma_llm"] = {model: dict(s) for model, s in sayac.llm.items()}
        for model, s in sayac.llm.items():
            kalemler[f"konusma_llm ({model})"] = claude_maliyeti(
                model, s["giris"], s["cikis"], s["onbellek_okuma"], s["onbellek_yazma"]
            )
        kullanim["tts_karakter"] = sayac.tts_karakter
        if sayac.tts_turu == "gemini":
            # Gemini ses süresine göre ücretlendirir: süre, okunan karakterden tahmin edilir
            kalemler["seslendirme (Gemini)"] = sayac.tts_karakter / GEMINI_KARAKTER_SANIYE * gemini_tts_saniye_fiyati()
        elif sayac.tts_turu == "azure":
            kalemler["seslendirme (Azure)"] = sayac.tts_karakter * azure_tts_fiyati() / 1_000_000
        # "ozel": kendi sunucumuzdaki model, sağlayıcı ücreti yok
        kullanim["stt_ses_saniye"] = round(sayac.stt_saniye, 1)

    # Konuşma tanıma akışı bağlantı açık kaldıkça ses alır ve buna göre ücretlendirir: görüşme süresi esas alınır
    stt_turu = sayac.stt_turu if sayac else "deepgram"
    if sure_sn and stt_turu == "azure_mai":
        kalemler["konusma_yaziya (Azure MAI)"] = sure_sn / 60 * azure_mai_dakika_fiyati()
    elif sure_sn and stt_turu == "deepgram":
        kalemler["konusma_yaziya (Deepgram)"] = sure_sn / 60 * deepgram_dakika_fiyati()

    if analiz_kullanimi:
        kullanim["analiz_llm"] = analiz_kullanimi
        kalemler[f"analiz_llm ({analiz_kullanimi['model']})"] = claude_maliyeti(
            analiz_kullanimi["model"],
            analiz_kullanimi["giris"],
            analiz_kullanimi["cikis"],
            analiz_kullanimi.get("onbellek_okuma", 0),
            analiz_kullanimi.get("onbellek_yazma", 0),
        )

    bilinen = [v for v in kalemler.values() if v is not None]
    maliyet: dict[str, Any] = {
        "para_birimi": "USD",
        "kalemler": {k: (round(v, 6) if v is not None else "fiyat bilinmiyor") for k, v in kalemler.items()},
        "toplam": round(sum(bilinen), 6),
        "not": "Liste fiyatlarıyla tahmindir; ücretsiz kotalar düşülmemiştir.",
    }
    if kur := _fiyat("USD_TRY", 0):
        maliyet["toplam_tl"] = round(maliyet["toplam"] * kur, 4)
        maliyet["kur_usd_try"] = kur
    return kullanim, maliyet
