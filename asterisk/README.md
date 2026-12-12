# SERA — Asterisk (SIP trunk kanalı)

Twilio olmadan, bir telefon operatörünün SIP trunk'ı üzerinden arama yapmak için.

```
Operatör (SIP trunk) ⇄ Asterisk (bu klasör) ⇄ SERA
   SIP 5060 + ses (RTP)     ARI 8088 (iç ağ): SERA aramayı başlatır, köprü / konferans yönetir
                            WebSocket: Asterisk her görüşmede sesi SERA'ya aktarır (chan_websocket)
```

- Operatör bilgileri (sunucu, kullanıcı adı, şifre, numara) **SERA panelinde** girilir: Kanallar → Kanal ekle →
  "Telefon — SIP trunk". Bu container'daki eşitleyici (`sera_esitle.py`) ayarları her 15 sn'de SERA'dan çeker
  ve kayıt durumunu SERA'ya bildirir. Panelde "Bağlantıyı test et" bu durumu gösterir.
- Asterisk yalnızca dışarıyı arar; gelen çağrılar reddedilir.
- Asterisk kaynaktan derlenir (22.x, chan_websocket için 22.6+). İlk derleme 10–20 dakika sürebilir.

## Ortam değişkenleri

| Değişken | Nerede | Değer |
|---|---|---|
| `SERA_ASTERISK_TOKEN` | **SERA ve Asterisk** (aynı) | En az 32 karakter rastgele: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ASTERISK_ARI_SIFRE` | **SERA ve Asterisk** (aynı) | Rastgele şifre (aynı komutla). `;`, `#`, boşluk içermesin |
| `SERA_URL` | Asterisk | SERA'nın adresi, ör. `https://sera.semihcetinkaya.tech` |
| `GENEL_IP` | Asterisk | Sunucunun internetten görünen IP'si (operatör sesi buraya gönderir) |
| `SERA_MEDYA_URL` | Asterisk (önerilen) | Ses bağlantısı için SERA'nın **iç ağ** adresi: `ws://<SERA iç adı>:8000/asterisk/ses`. Boşsa `SERA_URL` (wss, internet + Cloudflare üzerinden) kullanılır |
| `ASTERISK_ARI_URL` | SERA | Asterisk'in iç ağ adresi: `http://<asterisk container adı>:8088` (aşağıya bakın) |

## Coolify ayarları (Asterisk kaynağı)

- Kaynak türü: **Docker Compose**, Base Directory `/asterisk`, compose dosyası `/docker-compose.yml`
- **Advanced → Predefined network:** "Connect to predefined network" (SERA ile aynı ağ)
- **Advanced → Container naming:** "rolling updates" olmayan seçenek. Böylece container adı her deploy'da aynı
  kalır (ör. `asterisk-<uuid>`) ve deploy sırasında iki Asterisk aynı anda 5060 portunu almaya çalışmaz.
- **Auto deploy:** kapalı (aynı depoya her push'ta Asterisk yeniden başlamasın, süren görüşmeler kesilmesin)
- Container adını deploy logundaki `Container … Started` satırından alın; SERA'nın terminalinde
  `getent hosts <ad>` bir IP döndürmeli.
- **SERA tarafı:** SERA uygulamasına Access → Edit Networking → Network aliases: `sera-ic` verin ve Asterisk'te
  `SERA_MEDYA_URL=ws://sera-ic:8000/asterisk/ses` kullanın. Ses internete (Cloudflare'e) çıkmaz; genel adres
  üzerinden (wss) bağlantı Cloudflare'de takılıyordu.
- Asterisk ses adresini açılışta çözüp tutar; SERA yeniden deploy edilip yeni IP alınca eşitleyici bunu fark
  eder ve `res_websocket_client` modülünü yeniden yükler (elle: `asterisk -rx "module reload res_websocket_client.so"`).
- Container'da ad çözümlemede IPv4 önceliklidir (`/etc/gai.conf`): Coolify ağı IPv6 adres de verir ve
  chan_websocket IPv6 adrese bağlanamıyordu (`Client start error`).

## Portlar

- **UDP 5060** (ve TCP 5060 kullanılıyorsa): SIP
- **UDP 10000–10099**: ses (RTP)
- **8088 dışarı açılmaz** (yalnızca SERA iç ağdan bağlanır)

Sunucunun güvenlik duvarında SIP portunu mümkünse **yalnızca operatörün IP adreslerine** açın. İnternete açık SIP
portları otomatik dolandırıcılık taramalarına maruz kalır; Asterisk tanımadığı kaynaklardan gelen çağrıları zaten
reddeder, ama güvenlik duvarı ilk savunmadır.

## Sorun giderme

- **Panel "eşitleyici rapor vermiyor" diyor:** Asterisk container loglarında `[sera-esitle]` satırlarına bakın;
  `SERA_URL` ve `SERA_ASTERISK_TOKEN` doğru mu?
- **Kayıt "Rejected" / "Unregistered":** kullanıcı adı, şifre, SIP sunucusu ve taşıma (UDP/TCP) operatörün
  verdiğiyle aynı mı?
- **Arama açılıyor ama ses yok / SERA konuşmuyor:** SERA logunda "Asterisk ses bağlantısı gelmedi" varsa
  Asterisk SERA'ya WebSocket açamıyor (`SERA_URL`, `SERA_ASTERISK_TOKEN`). Karşı taraf SERA'yı duymuyorsa
  `GENEL_IP` ve UDP 10000–10099 portlarını kontrol edin.
