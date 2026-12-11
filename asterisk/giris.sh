#!/bin/sh
# Asterisk container'ının girişi: ayarları ortam değişkenlerinden üretir, SERA'dan operatör ayarlarını çeker,
# Asterisk'i ve eşitleyiciyi başlatır.
set -eu

: "${SERA_URL:?SERA_URL gerekli (ör. https://sera.semihcetinkaya.tech)}"
: "${SERA_ASTERISK_TOKEN:?SERA_ASTERISK_TOKEN gerekli (SERA ile aynı değer)}"
: "${ASTERISK_ARI_SIFRE:?ASTERISK_ARI_SIFRE gerekli (SERA ile aynı değer)}"
: "${GENEL_IP:?GENEL_IP gerekli (sunucunun internetten görünen IP adresi)}"

case "$ASTERISK_ARI_SIFRE$SERA_ASTERISK_TOKEN" in
  *";"*|*" "*|*"#"*) echo "HATA: ASTERISK_ARI_SIFRE / SERA_ASTERISK_TOKEN ';', '#' ya da boşluk içeremez" >&2; exit 1 ;;
esac

export ASTERISK_ARI_KULLANICI="${ASTERISK_ARI_KULLANICI:-sera}"
SERA_URL="${SERA_URL%/}"
export SERA_URL
# Ses bağlantısı: Asterisk → SERA (WebSocket). Varsayılan: SERA'nın genel adresi (https → wss)
export SERA_MEDYA_URL="${SERA_MEDYA_URL:-$(printf '%s' "$SERA_URL" | sed 's#^http#ws#')/asterisk/ses}"
case "$SERA_MEDYA_URL" in
  wss://*) export SERA_MEDYA_TLS=yes ;;
  *) export SERA_MEDYA_TLS=no ;;
esac

DEGISKENLER='$ASTERISK_ARI_KULLANICI $ASTERISK_ARI_SIFRE $GENEL_IP $SERA_MEDYA_URL $SERA_MEDYA_TLS $SERA_ASTERISK_TOKEN'
for f in /etc/asterisk-sablon/*.conf; do
  envsubst "$DEGISKENLER" < "$f" > "/etc/asterisk/$(basename "$f")"
done
touch /etc/asterisk/pjsip_sera.conf
chmod 640 /etc/asterisk/*.conf
chown -R asterisk:asterisk /etc/asterisk /var/run/asterisk /var/log/asterisk /var/spool/asterisk /var/lib/asterisk

# İlk operatör ayarları (SERA'ya ulaşılamazsa boş başlar, eşitleyici sonra tamamlar)
python3 /usr/local/bin/sera_esitle.py --ilk || echo "Uyarı: SERA'dan ilk ayarlar alınamadı; eşitleyici tekrar deneyecek"
chown asterisk:asterisk /etc/asterisk/pjsip_sera.conf

/usr/sbin/asterisk -f -U asterisk -G asterisk &
AST=$!
trap 'kill -TERM $AST 2>/dev/null; wait $AST; exit 0' TERM INT

python3 /usr/local/bin/sera_esitle.py &
wait $AST
