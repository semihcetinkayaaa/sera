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
| `ASTERISK_ARI_URL` | SERA | Asterisk'in iç ağ adresi, ör. `http://<asterisk-container-adı>:8088` |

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
