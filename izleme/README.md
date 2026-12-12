# SERA izleme (Grafana)

SERA'ya özel izleme: kendi Prometheus'u (bu klasördeki `docker-compose.yml`) yalnızca SERA ve Asterisk'i toplar;
bilet altyapısına dokunmaz. Pano ortak Grafana'da "SERA" klasöründe durur.

| Kaynak | Ne | Nereden |
|---|---|---|
| `sera_*` | Görüşme, karar, süre, gecikme, maliyet, araç, guard, Slack, Asterisk / SIP / Slack bağlantısı | SERA `GET /metrics` → **sera-prometheus** |
| `asterisk_*` | Kanal / köprü sayıları, SIP kayıtları | Asterisk `res_prometheus` (8088) → **sera-prometheus** |
| `container_*` | SERA ve Asterisk CPU / bellek | sunucunun genel Prometheus'u (cAdvisor), **yalnızca okunur** |
| Loglar | SERA ve Asterisk logları | mevcut Loki (Alloy zaten tüm container'ları topluyor) |

`/metrics` yalnızca iç ağdan okunur (internetten gelen istekler 404). Metrik etiketlerinde kişisel veri yoktur.

## Kurulum

1. **SERA'yı deploy et** (yeni `/metrics` ucu). SERA'nın iç ağ takma adı `sera-ic` olmalı (SERA → Access → Network aliases).
2. **Asterisk'i Redeploy et** (Reload Compose → Redeploy; `prometheus.conf` ile metrik modülü açılır).
3. **sera-prometheus'u kur** (Coolify):
   - Projede **+ New → Docker Compose** (aynı GitHub deposu, `main`).
   - Base Directory `/izleme`, compose dosyası `/docker-compose.yml`. Domain verme.
   - Advanced: **Predefined network → "Connect to predefined network"**, **Container naming → rolling olmayan seçenek**, **Auto deploy → kapalı**.
   - Deploy. Deploy logundaki `Container sera-prometheus-<kimlik> Started` satırından adı al.
4. **Grafana → Connections → Data sources → Add → Prometheus**:
   - Name: `sera-prometheus`, URL: `http://sera-prometheus-<kimlik>:9090` → Save & test.
5. **Grafana → Dashboards → New → New folder** `SERA` → **Import** → `izleme/sera-dashboard.json` içeriği →
   veri kaynakları: `sera-prometheus`, sunucunun `prometheus`'u, `loki` → klasör `SERA` → Import.
6. Panodaki **SERA container** değişkeni SERA'nın Coolify kimliği + `.*` olmalı (ör. `oefh9wov9yetdcdu8zc2g35n.*`).

## Kontrol

Grafana → Explore → `sera-prometheus` → `up` → `job="sera"` ve `job="asterisk"` 1 olmalı.

Panoyu yeniden üretmek için: `python izleme/build_dashboard.py`.
