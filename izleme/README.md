# SERA izleme (Grafana)

Tek panoda: görüşmeler, kararlar, süreler, cevap gecikmesi, maliyet, araçlar, guard'lar, Slack, Asterisk / SIP /
Slack bağlantı durumu, SERA ve Asterisk'in CPU / bellek kullanımı ve loglar.

| Kaynak | Ne | Nasıl toplanır |
|---|---|---|
| `sera_*` metrikleri | Görüşme, karar, maliyet, gecikme, bağlantılar | SERA `GET /metrics` → Prometheus (job `sera`, hedef `sera-ic:8000`) |
| `asterisk_*` metrikleri | Kanal / köprü sayıları, SIP kayıtları | Asterisk `res_prometheus` (`/metrics`, 8088) → Prometheus (job `asterisk`) |
| `container_*` | CPU, bellek | cAdvisor (zaten çalışıyor) |
| Loglar | SERA ve Asterisk logları | Alloy → Loki (zaten tüm container'ları topluyor) |

`/metrics` yalnızca iç ağdan okunur: internetten gelen (Traefik / Cloudflare üzerinden, `X-Forwarded-For` taşıyan)
istekler 404 alır. Metrik etiketlerinde kişisel veri (telefon, isim, mesaj) yoktur.

## Kurulum

1. **SERA'yı deploy et** (yeni `/metrics` ucu).
2. **Asterisk'i Redeploy et** (Reload Compose sonra Redeploy; `prometheus.conf` ile metrik modülü açılır).
3. **Prometheus** (Coolify'da `metrikler` compose kaynağı): bilet deposundaki `infra/metrics/docker-compose.yml`
   güncellendi (`sera` ve `asterisk` job'ları). Compose içeriğini güncelleyip **Redeploy** et.
   - Prometheus'un da `coolify` ağında olması gerekir ("Connect To Predefined Network" açık; zaten açık).
4. **Grafana → Dashboards → New → Import** → `izleme/sera-dashboard.json` içeriğini yapıştır →
   `prometheus` ve `loki` veri kaynaklarını seç → Import.
5. Panodaki **SERA container** değişkeni SERA'nın Coolify kimliği + `.*` olmalı (ör. `oefh9wov9yetdcdu8zc2g35n.*`).
   Doğrulamak için Grafana → Explore → Loki → `{container=~"oefh9wov9yetdcdu8zc2g35n.*"}` SERA loglarını getirmeli.

## Kontrol

Grafana → Explore → Prometheus:
- `up{job="sera"}` → 1
- `up{job="asterisk"}` → 1
- `sera_aktif_gorusme` → bir sayı

Pano yeniden üretmek için: `python izleme/build_dashboard.py`.
