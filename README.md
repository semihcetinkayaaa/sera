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

## Telefon (Twilio) — `voice/server.py`

SERA, bir API isteğiyle telefonla arama yapar; Twilio sesi WebSocket ile SERA'ya akıtır.

| Uç | Ne yapar |
|---|---|
| `POST /api/v1/aramalar` | `{"telefon": "+90…", "agent_id": 1, "kanal_id": 1, "alarm": {"ad", "onem", "detay"}}` → aramayı başlatır (Bearer `SERA_API_TOKEN`). `agent_id` ve `kanal_id` zorunludur (varsayılan yok); değerler panelde adların yanındaki `#` |
| `GET /api/v1/aramalar/{id}` | `durum` (araniyor · caliyor · gorusuluyor · degerlendiriliyor · bitti), `arama_sonucu`, `karar`, `ozet`, `maliyet` |
| `GET /api/v1/aramalar` | Son aramalar (en yeni önce) |
| `GET /api/v1/aramalar/{id}?dokum=true` | Konuşma dökümüyle birlikte (görüşme sürerken canlı) |
| `GET /panel` | Operasyon paneli (kullanıcı girişli): canlı aramalar, geçmiş, telefonla ya da tarayıcıdan görüşme, kullanıcı yönetimi |
| `POST /api/v1/web-gorusmeler` + `WS /ws/web/{id}/{gizli}` | Tarayıcıdan görüşme (panel kullanıcısı; 16 kHz PCM giriş, 24 kHz PCM çıkış) |
| `GET /health` | Sağlık kontrolü |
| `/twilio/durum/{id}`, `/twilio/amd/{id}` | Twilio geri çağrıları (X-Twilio-Signature doğrulanır) |
| `WS /ws/{id}/{gizli}` | Twilio ses akışı (tek kullanımlık gizli adres) |

`karar`: `ustlendi` · `yedek_istendi` · `ustlenmedi` · `konusulmadi` · `ulasilamadi` (cevapsız, meşgul, telesekreter).
`ustlendi` dışındaki her sonuçta sıradaki kişi aranmalıdır.

SERA veda edince hattı kendisi kapatır; kullanıcı sessiz kalırsa bir kez sorar, sonra kapatır;
`MAKS_GORUSME_SN` sonunda her durumda kapatır. Coolify'da `voice/Dockerfile` ile çalışır (port 8000).

## Panel ve kullanıcılar

`/panel` e-posta + şifreyle açılır; hesap açma yoktur. Tüm aramalar (panelden ya da n8n'den) PostgreSQL'e yazılır:
canlı sekmesinde o anda süren aramalar ve dökümleri, geçmiş sekmesinde filtrelenebilir tüm kayıtlar görünür.

İlk yönetici (sunucuda, Coolify → Terminal):

```bash
python yonetim.py yonetici-olustur --eposta ad@ornek.com --ad "Ad Soyad"
```

Diğer kullanıcıları yönetici panelin **Kullanıcılar** sekmesinden ekler. Entegrasyonlar (n8n) panel hesabı yerine
`Authorization: Bearer <SERA_API_TOKEN>` ile çağırır. Şema: `uv run alembic upgrade head` (Docker açılışta kendisi çalıştırır).

## Kriz hattı (arıza toplantısı)

Purpleline'daki arıza süreçleri katılımcıları SERA ile telefonla çağırır:

| Uç | Ne yapar |
|---|---|
| `POST /api/v1/kriz/davetler` | `{telefon, kisi_adi, oda, dogrudan, kriz{baslik, onem, ozet, yonetici, rol}, geri_bildirim_url}` — SERA arar, arızayı anlatır, kabul edeni Twilio konferansına (`sera-<oda>`) bağlar. `dogrudan: true` konuşmadan bağlar |
| `POST /api/v1/kriz/katilimcilar/{id}` | `{islem: sessiz \| sesli \| cikar}` — hattaki kişiyi yönetir |
| `POST /twilio/konferans` | Twilio konferans olayları (katıldı / ayrıldı) |

Sonuç `geri_bildirim_url`'e `{olay: katildi | ayrildi | gelemiyor | ulasilamadi, not, gorusme_id}` olarak POST edilir.
Kabul eden kişinin telefonu kapanmaz: SERA'nın ses akışı biter, Twilio TwiML'de sıradaki adım olan konferansa geçer.
