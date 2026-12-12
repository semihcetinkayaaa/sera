# SERA için Asterisk: operatöre SIP trunk ile bağlanır, sesi SERA'ya WebSocket (chan_websocket) ile aktarır.
# Asterisk kaynaktan derlenir (chan_websocket 22.6+, JSON kontrol mesajları 22.8+ gerektirir).
FROM debian:bookworm-slim

ARG ASTERISK_SURUM=22-current

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential wget ca-certificates pkg-config bzip2 patch xz-utils \
      libedit-dev libjansson-dev libsqlite3-dev uuid-dev libxml2-dev libssl-dev libsrtp2-dev libcurl4-openssl-dev \
      python3 gettext-base procps \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /usr/src/asterisk
RUN wget -q "https://downloads.asterisk.org/pub/telephony/asterisk/asterisk-${ASTERISK_SURUM}.tar.gz" -O /tmp/asterisk.tar.gz \
 && tar xzf /tmp/asterisk.tar.gz --strip-components=1 \
 && rm /tmp/asterisk.tar.gz \
 && ./configure --with-pjproject-bundled > /tmp/configure.log \
 && make menuselect.makeopts \
 && menuselect/menuselect --disable BUILD_NATIVE menuselect.makeopts \
 && make -j"$(nproc)" > /tmp/make.log \
 && make install > /tmp/install.log \
 && test -f /usr/lib/asterisk/modules/chan_websocket.so \
 && test -f /usr/lib/asterisk/modules/res_websocket_client.so \
 && test -f /usr/lib/asterisk/modules/res_ari.so \
 && /usr/sbin/asterisk -V \
 && cd / && rm -rf /usr/src/asterisk

RUN useradd --system --home /var/lib/asterisk --shell /usr/sbin/nologin asterisk \
 && mkdir -p /etc/asterisk /etc/asterisk-sablon /var/run/asterisk /var/log/asterisk /var/spool/asterisk /var/lib/asterisk \
 && chown -R asterisk:asterisk /etc/asterisk /var/run/asterisk /var/log/asterisk /var/spool/asterisk /var/lib/asterisk

# Coolify ağı IPv6 + IPv4: Asterisk'in WebSocket istemcisi IPv6'da bağlanamıyor; ad çözümlemede IPv4 öncelikli
RUN echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf

COPY sabit/ /etc/asterisk/
# Kriz hattı sessizlik akışı (musiconhold.conf: sera-sessiz) için ses dosyaları
RUN ls /var/lib/asterisk/sounds/en/silence/ | head -3 || echo "UYARI: sessizlik ses dosyaları yok"
COPY sablon/ /etc/asterisk-sablon/
COPY giris.sh /usr/local/bin/giris.sh
COPY sera_esitle.py /usr/local/bin/sera_esitle.py
RUN chmod +x /usr/local/bin/giris.sh

# SIP (5060) ve ses (RTP 10000-10099). ARI (8088) yalnızca iç ağdan, SERA için.
EXPOSE 5060/udp 5060/tcp 10000-10099/udp 8088/tcp
ENTRYPOINT ["/usr/local/bin/giris.sh"]
