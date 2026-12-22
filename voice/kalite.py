"""Görüşme kalite analizi: panelde "Analiz et" düğmesiyle çalışır.

Konuşma dökümünü, görüşmenin teknik logunu ve agent ayarlarını Claude'a verir; neyin ters gittiğini,
nedenini ve önerilen iyileştirmeyi döndürür. Hiçbir ayarı kendisi değiştirmez: yalnızca öneri verir.
"""

import json
import os
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, Field

from maliyet import claude_maliyeti

KALITE_TALIMATI = """\
Sen SERA adlı Türkçe sesli asistan platformunun kalite mühendisisin. SERA nöbetçileri telefonla arayıp \
alarmları anlatır, üstlenmelerini sağlar. Sana tek bir görüşmenin konuşma dökümü, teknik logu ve agent \
ayarları verilecek. Görevin bu görüşmede neyin ters gittiğini ve nasıl iyileştirileceğini bulmak.

Bileşenler: konuşma tanıma (Deepgram ya da Azure MAI) → Claude (cevap) → seslendirme (Azure ya da Gemini) → \
telefon (Twilio ya da SIP/Asterisk). Ses algılama (VAD) kullanıcının konuşmaya başladığını sezer; SERA konuşurken \
kullanıcı konuşursa SERA susar (söz kesme). Kelimesiz bir kesintiden sonra SERA kaldığı yerden devam etmelidir. \
Kullanıcı SESSIZLIK_SN saniye sessiz kalırsa SERA "duyamıyorum" der.

Bakacağın şeyler:
- Kullanıcı deneyimi: SERA'nın cevapları telefon için çok mu uzun (üç kısa cümleyi aşan), gereksiz tekrar, \
yanlış anlama, konuyu dağıtma, alarmı üstlendirmede başarısızlık, kaba ya da robotik dil.
- Konuşma tanıma: kullanıcının sözlerinin yanlış yazılması (ör. "backend" yerine "bakent"), boş kalan sıralar.
- Sıra alma: SERA'nın sebepsiz kesilmesi (gürültü, yankı), kullanıcının sözünün kesilmesi, uzun sessizlikler.
- Gecikme: "Cevap gecikmesi" satırları; 2,5 saniyeyi aşan cevaplar ve hangi aşamada gecikildiği.
- Hatalar: ERROR / WARNING satırları, seslendirme ya da araç hataları, hattın beklenmedik kapanması.
- Araçlar: gereksiz ya da eksik araç çağrısı, araç sonucunun yanlış aktarılması.

Kurallar:
- Her sorun için kanıt göster: dökümden ya da logdan kısa bir alıntı ve saati. Kanıtı olmayan sorun yazma.
- Nedeni bilmiyorsan "olası" de; uydurma.
- Öneri somut olsun: hangi ayar hangi değere, agent talimatına hangi cümle, hangi kod parçasında ne değişmeli.
- Sorunları önem sırasına koy. Sorun yoksa boş liste ver; iyi gidenleri de kısaca yaz.
- Telefon numarası gibi kişisel bilgileri yazma. Türkçe yaz.
"""


class Sorun(BaseModel):
    baslik: str = Field(description="Kısa başlık")
    onem: Literal["yuksek", "orta", "dusuk"]
    alan: Literal["agent_talimati", "agent_ayari", "sistem_ayari", "konusma_tanima", "seslendirme", "telefon", "kod", "diger"]
    kanit: str = Field(description="Döküm ya da logdan kısa alıntı, saatiyle")
    neden: str
    oneri: str = Field(description="Somut iyileştirme adımı")


class KaliteAnalizi(BaseModel):
    genel: str = Field(description="Görüşmenin iki-üç cümlelik değerlendirmesi")
    puan: int = Field(ge=1, le=5, description="1 çok kötü, 5 kusursuz")
    sorunlar: list[Sorun]
    iyi_gidenler: list[str]


SISTEM_AYARLARI = ("SESSIZLIK_SN", "SOZ_KESME_KELIME", "MAKS_GORUSME_SN", "CALMA_SN", "TWILIO_AMD", "AZURE_TTS_MODU")


def girdi_hazirla(arama: dict[str, Any], teknik_log: list[str] | None, agent: dict[str, Any] | None) -> dict:
    return {
        "gorusme": {k: arama.get(k) for k in ("tur", "kaynak", "arama_sonucu", "karar", "sure_sn", "alarm", "kanal")},
        "sonuc_analizi": (arama.get("analiz") or {}).get("ozet"),
        "dokum": [f"{s.get('sn', '')} {s['konusan']}: {s['metin']}" for s in (arama.get("dokum") or [])],
        "teknik_log": teknik_log or "Bu görüşmenin teknik logu yok (log toplama eklenmeden önceki bir görüşme).",
        "agent": agent,
        "sistem_ayarlari": {k: os.getenv(k) or "(varsayılan)" for k in SISTEM_AYARLARI},
    }


async def analiz_et(girdi: dict) -> tuple[KaliteAnalizi, dict[str, Any]]:
    client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY") or None)
    yanit = await client.beta.messages.parse(
        model=os.getenv("ANALIZ_MODEL") or "claude-opus-5-5",
        max_tokens=8000,
        system=KALITE_TALIMATI,
        messages=[{"role": "user", "content": json.dumps(girdi, ensure_ascii=False, indent=1)}],
        output_format=KaliteAnalizi,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if yanit.stop_reason == "refusal" or yanit.parsed_output is None:
        raise RuntimeError(f"Kalite analizi üretilemedi (stop_reason={yanit.stop_reason})")
    u = yanit.usage
    tutar = claude_maliyeti(yanit.model, u.input_tokens, u.output_tokens,
                            u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0)
    return yanit.parsed_output, {"model": yanit.model, "maliyet_usd": round(tutar, 4) if tutar is not None else None}
