# SERA

Türkçe konuşan sesli agent platformu. İlk modül: tarayıcıdan (WebRTC) SERA ile sesli konuşma.

```
mikrofon → Deepgram (konuşma → yazı) → Claude (cevap) → Azure Speech (yazı → ses) → hoparlör
```

## Yapı

| Klasör | Ne |
|---|---|
| `voice/` | Ses motoru (Python, [Pipecat](https://github.com/pipecat-ai/pipecat)) |

Sıradaki parçalar: `backend/` (şirketler, agent ayarları, API), `frontend/` (yönetim paneli), telefon kanalı (Twilio).

## Yerelde çalıştırma

Gerekenler: [uv](https://docs.astral.sh/uv/), Deepgram, Anthropic ve Azure Speech API anahtarları.

```bash
cd voice
cp .env.example .env      # anahtarları .env içine yazın
uv sync
uv run bot.py -t webrtc
```

Tarayıcıda http://localhost:7860 → **Connect**. Mikrofon izni verin; SERA selam verir.
Terminalde her cevabın gecikmesi (ms) ve parça parça dökümü görünür.

## Görüşme sonu analizi

Görüşme bitince döküm Claude ile değerlendirilir ve `voice/gorusmeler/` altına JSON olarak yazılır
(kişisel veri içerir, git'e girmez). `ANALIZ_WEBHOOK_URL` doluysa aynı kayıt oraya POST edilir
(`ANALIZ_WEBHOOK_SECRET` ile `X-Sera-Imza: sha256=<hmac>` imzası).

| Alan | Anlamı |
|---|---|
| `analiz.karar` | `ustlendi` · `yedek_istendi` · `ustlenmedi` · `alarm_yok` · `konusulmadi` |
| `analiz.alarm_kabul` / `analiz.yedegi_ara` | Alarm görüşmelerinde açık kabul / yedek isteği |
| `analiz.ozet`, `gerekce`, `yapilacaklar` | Türkçe özet, kararın dayanağı, söz verilen işler |
| `sure_sn`, `kullanici_konusma_sayisi`, `kullanilan_araclar` | Koddan ölçülen bilgiler |
| `kullanim` | Claude token’ları (konuşma + analiz), Azure karakter, Deepgram ses saniyesi |
| `maliyet` | Kalem kalem tahmini USD tutarı ve toplam (`USD_TRY` verilirse TL); fiyatlar `voice/maliyet.py` |

Emin olunamayan durumda karar `ustlenmedi` olur (alarm sahipsiz kalmasın diye yedek aranır).
Telefonsuz denemek için `.env` içinde `SERA_TEST_ALARM=1`: SERA görüşmeyi bir alarm okuyarak açar.
