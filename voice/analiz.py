"""Görüşme sonu analizi: döküm → Claude ile özet ve karar → JSON kaydı (+ isteğe bağlı webhook).

Karar, n8n'deki "üstlenildi mi / yedek mi aransın" sorusunun cevabıdır. Ölçülebilen her şey
(süre, konuşma sayısı, kullanılan araçlar) koddan hesaplanır; yorum gerektiren kısım Claude'a sorulur.
"""

import hashlib
import hmac
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import aiohttp
import anthropic
from loguru import logger
from pydantic import BaseModel, Field

from maliyet import KullanimSayaci, kullanim_ve_maliyet

KAYIT_KLASORU = Path(__file__).parent / "gorusmeler"


class GorusmeAnalizi(BaseModel):
    ozet: str = Field(description="Görüşmenin 1-3 cümlelik Türkçe özeti: ne konuşuldu, ne sonuca varıldı.")
    karar: Literal["ustlendi", "yedek_istendi", "ustlenmedi", "alarm_yok", "konusulmadi"] = Field(
        description=(
            "ustlendi: kullanıcı alarmı açıkça üstlendi / ilgileneceğini söyledi. "
            "yedek_istendi: müsait olmadığını ya da başkasının aranmasını istedi. "
            "ustlenmedi: alarm anlatıldı ama kullanıcı açıkça üstlenmedi (kararsız, konu dağıldı, kapattı). "
            "alarm_yok: görüşmede bir alarm yoktu (bilgi/soru görüşmesi). "
            "konusulmadi: kullanıcı anlamlı bir şey söylemedi."
        )
    )
    alarm_kabul: bool | None = Field(description="Alarm varsa: açıkça üstlendi mi? Yoksa null.")
    yedegi_ara: bool | None = Field(description="Alarm varsa: yedeğin aranmasını istedi mi? Yoksa null.")
    gerekce: str = Field(description="Kararın kısa gerekçesi; mümkünse kullanıcının kendi sözüne dayan.")
    yapilacaklar: list[str] = Field(description="Görüşmede söz verilen / kararlaştırılan işler; yoksa boş.")


ANALIZ_TALIMATI = """\
Sen bir SRE ekibinin sesli asistanı SERA'nın görüşme kayıtlarını değerlendiriyorsun. Sana bir görüşmenin \
dökümü ve (varsa) görüşmenin konusu olan alarm verilecek. Görüşmeyi özetle ve kararı belirle.

Karar kuralları:
- "ustlendi" yalnızca kullanıcı alarmı açıkça üstlendiyse ("ben bakıyorum", "üstleniyorum", "ilgileniyorum" \
gibi) ya da sorunu incelemeye başladığını açıkça gösterdiyse verilir. Sessizlik, "tamam" deyip kapatmak \
ya da konuyu değiştirmek üstlenmek değildir.
- Telefonu telesekreter, operatör anonsu ya da otomatik bir ses açtıysa karar "ustlenmedi" olur.
- Emin değilsen "ustlenmedi" seç: yanlışlıkla "ustlendi" demek alarmın sahipsiz kalmasına yol açar.
- Dökümdeki "Araç" satırları SERA'nın kullandığı sistem araçlarının sonuçlarıdır; kullanıcı sözü değildir.
- Döküm konuşmadan otomatik yazıya çevrildi; küçük yazım hatalarını görmezden gel.
"""


def _sozluk(x: Any) -> dict:
    """Mesajı/bloğu sözlüğe çevirir (Pydantic ya da SDK nesnesi de olabilir)."""
    if isinstance(x, dict):
        return x
    for donustur in ("model_dump", "to_dict"):
        if callable(f := getattr(x, donustur, None)):
            try:
                return f()
            except Exception:
                pass
    return getattr(x, "__dict__", {}) or {}


def gorusme_dokumu(mesajlar: list[Any]) -> list[dict[str, str]]:
    """Pipecat bağlam mesajlarını okunur bir döküme çevirir: [{"konusan": ..., "metin": ...}].

    İki biçimi de okur: Pipecat'in ortak (OpenAI benzeri: tool_calls, role=tool) biçimi ve servise özel
    (LLMSpecificMessage) Anthropic biçimi (içerik blokları: text, tool_use, tool_result; thinking atlanır).
    """
    dokum: list[dict[str, str]] = []

    def ekle(konusan: str, metin: str) -> None:
        if metin := (metin or "").strip():
            dokum.append({"konusan": konusan, "metin": metin[:600] if konusan == "Araç" else metin})

    for ham in mesajlar:
        m = _sozluk(getattr(ham, "message", ham))  # LLMSpecificMessage → içindeki mesaj
        rol, icerik = m.get("role"), m.get("content")
        konusan = {"user": "Kullanıcı", "assistant": "SERA", "tool": "Araç"}.get(rol)
        if konusan is None:
            continue
        if isinstance(icerik, str):
            if konusan == "Kullanıcı" and icerik.startswith("[Otomatik denetim notu"):
                konusan = "Denetim"  # guard'ın modele bıraktığı not; kullanıcı söylemedi
            ekle(konusan, icerik)
        elif isinstance(icerik, list):
            for blok in map(_sozluk, icerik):
                tur = blok.get("type")
                if tur == "text":
                    ekle(konusan, blok.get("text", ""))
                elif tur == "tool_use":
                    ekle("Araç çağrısı", blok.get("name", "?"))
                elif tur == "tool_result":
                    sonuc = blok.get("content")
                    if isinstance(sonuc, list):
                        sonuc = " ".join(_sozluk(p).get("text", "") for p in sonuc)
                    ekle("Araç", str(sonuc or ""))
        for c in m.get("tool_calls") or []:
            ekle("Araç çağrısı", (_sozluk(c).get("function") or {}).get("name", "?"))
    return dokum


async def _claude_analizi(
    dokum: list[dict[str, str]], alarm: dict | None
) -> tuple[GorusmeAnalizi, dict[str, Any]]:
    client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY") or None)
    girdi = {
        "alarm": alarm or "Bu görüşmede alarm yok.",
        "dokum": [f"{s['konusan']}: {s['metin']}" for s in dokum],
    }
    yanit = await client.beta.messages.parse(
        model=os.getenv("ANALIZ_MODEL") or "claude-opus-5-5",
        max_tokens=4000,
        system=ANALIZ_TALIMATI,
        messages=[{"role": "user", "content": json.dumps(girdi, ensure_ascii=False, indent=1)}],
        output_format=GorusmeAnalizi,
        # Güvenlik sınıflandırıcısı nadiren reddederse istek otomatik olarak uygun modelle yeniden çalışır
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if yanit.stop_reason == "refusal" or yanit.parsed_output is None:
        raise RuntimeError(f"Analiz üretilemedi (stop_reason={yanit.stop_reason})")
    u = yanit.usage
    kullanim = {
        "model": yanit.model,  # yedek (fallback) model devreye girdiyse onun adı
        "giris": u.input_tokens,
        "cikis": u.output_tokens,
        "onbellek_okuma": u.cache_read_input_tokens or 0,
        "onbellek_yazma": u.cache_creation_input_tokens or 0,
    }
    return yanit.parsed_output, kullanim


async def webhooka_gonder(kayit: dict) -> None:
    url = os.getenv("ANALIZ_WEBHOOK_URL", "").strip()
    if not url:
        return
    govde = json.dumps(kayit, ensure_ascii=False).encode()
    basliklar = {"Content-Type": "application/json"}
    if sir := os.getenv("ANALIZ_WEBHOOK_SECRET", "").strip():
        # Alıcı, gövdenin HMAC-SHA256 imzasını aynı sırla hesaplayıp doğrulayabilir
        basliklar["X-Sera-Imza"] = "sha256=" + hmac.new(sir.encode(), govde, hashlib.sha256).hexdigest()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.post(url, data=govde, headers=basliklar) as r:
                logger.info("Analiz webhook'a gönderildi: HTTP {}", r.status)
    except Exception as e:
        logger.error("Analiz webhook'a gönderilemedi: {}", e)


async def gorusmeyi_degerlendir(
    mesajlar: list[dict[str, Any]],
    *,
    baslangic: float | None,
    alarm: dict | None,
    oturum: str | None,
    sayac: KullanimSayaci | None = None,
    webhook: bool = True,
) -> dict:
    """Görüşmeyi analiz eder, voice/gorusmeler/ altına kaydeder, varsa webhook'a gönderir."""
    dokum = gorusme_dokumu(mesajlar)
    kullanici_sozleri = [s for s in dokum if s["konusan"] == "Kullanıcı"]
    araclar = [s["metin"] for s in dokum if s["konusan"] == "Araç çağrısı"]

    if not kullanici_sozleri:
        analiz = GorusmeAnalizi(
            ozet="Kullanıcı konuşmadı.",
            karar="konusulmadi",
            alarm_kabul=False if alarm else None,
            yedegi_ara=None,
            gerekce="Dökümde kullanıcıya ait söz yok.",
            yapilacaklar=[],
        )
        hata = None
        analiz_kullanimi = None
    else:
        analiz_kullanimi = None
        try:
            (analiz, analiz_kullanimi), hata = await _claude_analizi(dokum, alarm), None
        except Exception as e:
            logger.error("Görüşme analizi başarısız: {}", e)
            # Analiz yoksa güvenli taraf: alarm sahipsiz sayılır (yedek aranır)
            analiz = GorusmeAnalizi(
                ozet="Analiz üretilemedi.",
                karar="ustlenmedi" if alarm else "alarm_yok",
                alarm_kabul=False if alarm else None,
                yedegi_ara=None,
                gerekce="Analiz hatası; güvenli varsayılan kullanıldı.",
                yapilacaklar=[],
            )
            hata = str(e)[:300]

    sure_sn = round(time.time() - baslangic) if baslangic else None
    kullanim, maliyet = kullanim_ve_maliyet(sayac, sure_sn, analiz_kullanimi)
    kayit = {
        "gorusme_id": oturum or str(uuid.uuid4()),
        "bitis": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sure_sn": sure_sn,
        "alarm": alarm,
        "kullanici_konusma_sayisi": len(kullanici_sozleri),
        "kullanilan_araclar": araclar,
        "analiz": analiz.model_dump(),
        "analiz_hatasi": hata,
        "kullanim": kullanim,
        "maliyet": maliyet,
        "dokum": dokum,
    }
    KAYIT_KLASORU.mkdir(exist_ok=True)
    dosya = KAYIT_KLASORU / f"{datetime.now():%Y%m%d-%H%M%S}-{kayit['gorusme_id'][:8]}.json"
    dosya.write_text(json.dumps(kayit, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("📋 Görüşme sonucu: {} — {}", analiz.karar, analiz.ozet)
    tl = f" (≈ {maliyet['toplam_tl']:.2f} TL)" if "toplam_tl" in maliyet else ""
    logger.info("💰 Tahmini maliyet: ${:.4f}{}", maliyet["toplam"], tl)
    for kalem, tutar in maliyet["kalemler"].items():
        logger.info("   {}: {}", kalem, f"${tutar:.5f}" if isinstance(tutar, float) else tutar)
    logger.info("   Kayıt: {}", dosya)
    if webhook:
        await webhooka_gonder(kayit)
    return kayit
