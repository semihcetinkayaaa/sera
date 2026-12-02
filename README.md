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
