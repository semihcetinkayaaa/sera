"""SERA izleme panosu (Grafana): uygulama metrikleri (Prometheus), container kaynakları (cAdvisor) ve loglar (Loki).

Çalıştırma (sera deposunun kökünde):
    python izleme/build_dashboard.py
Çıktı: izleme/sera-dashboard.json → Grafana > Dashboards > New > Import (prometheus ve loki veri kaynaklarını seçin)

Veri:
- sera_* metrikleri: SERA'nın /metrics ucu (Prometheus job "sera")
- asterisk_* metrikleri: Asterisk res_prometheus (job "asterisk")
- container_*: cAdvisor (job "cadvisor"); container adları üstteki değişkenlerden
- loglar: Loki (Alloy tüm container loglarını topluyor)
"""

import json
from pathlib import Path

PROM = {"type": "prometheus", "uid": "${DS_PROM}"}  # SERA'nın kendi Prometheus'u (izleme/docker-compose.yml)
SUNUCU = {"type": "prometheus", "uid": "${DS_SUNUCU}"}  # sunucunun genel Prometheus'u (cAdvisor), yalnızca okunur
LOKI = {"type": "loki", "uid": "${DS_LOKI}"}
GERCEK = 'kaynak!="test"'  # test görüşmeleri sayılmaz
_ids = iter(range(1, 1000))


def hedef(expr, legend="", *, ds=PROM, instant=False):
    t = {"refId": "A", "datasource": ds, "editorMode": "code", "expr": expr, "legendFormat": legend}
    if ds is not LOKI:
        t |= {"instant": instant, "range": not instant}
    else:
        t |= {"queryType": "range"}
    return t


def panel(tur, baslik, hedefler, grid, *, ds=PROM, birim=None, aciklama="", secenekler=None, alan=None, override=None):
    x, y, w, h = grid
    varsayilan = {"unit": birim} if birim else {}
    varsayilan.update(alan or {})
    for i, t in enumerate(hedefler):
        t["refId"] = chr(ord("A") + i)
    return {
        "id": next(_ids), "type": tur, "title": baslik, "description": aciklama, "datasource": ds,
        "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": hedefler,
        "fieldConfig": {"defaults": varsayilan, "overrides": override or []}, "options": secenekler or {},
    }


def stat(baslik, expr, grid, *, birim="none", renk="blue", ondalik=0, aciklama="", esik=None):
    alan = {"decimals": ondalik, "color": {"mode": "fixed", "fixedColor": renk}}
    if esik:
        alan = {"decimals": ondalik, "color": {"mode": "thresholds"},
                "thresholds": {"mode": "absolute", "steps": esik}}
    return panel("stat", baslik, [hedef(expr, instant=True)], grid, birim=birim, aciklama=aciklama, alan=alan,
                 secenekler={"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value",
                             "graphMode": "none", "textMode": "value"})


def durum(baslik, expr, grid, *, aciklama="", legend=""):
    """1 = iyi (yeşil), 0 = sorun (kırmızı)."""
    return panel("stat", baslik, [hedef(expr, legend, instant=True)], grid, aciklama=aciklama,
                 alan={"mappings": [{"type": "value", "options": {
                     "1": {"text": "Bağlı", "color": "green"}, "0": {"text": "Yok", "color": "red"}}}],
                     "color": {"mode": "thresholds"}, "noValue": "Tanımlı değil",
                     "thresholds": {"mode": "absolute", "steps": [{"color": "red", "value": None},
                                                                  {"color": "green", "value": 1}]}},
                 secenekler={"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background",
                             "graphMode": "none", "textMode": "auto"})


TS = {"legend": {"showLegend": True, "placement": "bottom", "displayMode": "list"},
      "tooltip": {"mode": "multi", "sort": "desc"}}


def zaman(baslik, hedefler, grid, *, birim=None, aciklama="", cubuk=False, ds=PROM):
    alan = {"custom": {"drawStyle": "bars" if cubuk else "line", "fillOpacity": 60 if cubuk else 15,
                       "lineWidth": 2, "stacking": {"mode": "normal" if cubuk else "none"}}}
    return panel("timeseries", baslik, hedefler, grid, ds=ds, birim=birim, aciklama=aciklama, alan=alan,
                 secenekler=TS)


def pasta(baslik, expr, legend, grid, *, birim=None, aciklama=""):
    return panel("piechart", baslik, [hedef(expr, legend, instant=True)], grid, birim=birim, aciklama=aciklama,
                 secenekler={"reduceOptions": {"calcs": ["lastNotNull"]}, "pieType": "donut",
                             "legend": {"showLegend": True, "placement": "right", "displayMode": "table",
                                        "values": ["value", "percent"]}})


def cubuk(baslik, expr, legend, grid, *, birim=None, aciklama=""):
    return panel("bargauge", baslik, [hedef(expr, legend, instant=True)], grid, birim=birim, aciklama=aciklama,
                 secenekler={"reduceOptions": {"calcs": ["lastNotNull"]}, "orientation": "horizontal",
                             "displayMode": "gradient", "showUnfilled": True})


def satir(baslik, y):
    return {"id": next(_ids), "type": "row", "title": baslik, "collapsed": False,
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}, "panels": []}


def loglar(baslik, expr, grid, *, aciklama=""):
    return panel("logs", baslik, [hedef(expr, ds=LOKI)], grid, ds=LOKI, aciklama=aciklama,
                 secenekler={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                             "enableLogDetails": True, "dedupStrategy": "none"})


def ar(metrik, ek=""):
    """Seçili aralıktaki artış (test görüşmeleri hariç)."""
    secici = ", ".join(x for x in (GERCEK, ek) if x)
    return f"increase({metrik}{{{secici}}}[$__range])"


SERA_C = 'name=~"$sera_container"'
AST_C = 'name=~"$asterisk_container"'
SERA_LOG = '{container=~"$sera_container"}'
AST_LOG = '{container=~"$asterisk_container"}'

p = []
y = 0
# ---------------------------------------------------------------- genel
p.append(satir("Genel bakış", y)); y += 1
p += [
    stat("Şu an süren görüşme", "sum(sera_aktif_gorusme)", (0, y, 4, 4), renk="purple"),
    stat("Görüşme (aralık)", f"sum({ar('sera_gorusme_total', 'kanal_turu!=\"slack\"')}) or vector(0)", (4, y, 4, 4)),
    stat("Üstlenilen", f"sum({ar('sera_gorusme_total', 'karar=\"ustlendi\"')}) or vector(0)", (8, y, 4, 4), renk="green"),
    stat("Ulaşılamayan", f"sum({ar('sera_gorusme_total', 'karar=\"ulasilamadi\"')}) or vector(0)", (12, y, 4, 4), renk="orange"),
    stat("Maliyet (aralık)", "sum(increase(sera_maliyet_usd_total[$__range])) or vector(0)", (16, y, 4, 4), birim="currencyUSD", ondalik=3, renk="yellow"),
    stat("Cevap gecikmesi p95", "histogram_quantile(0.95, sum by (le) (rate(sera_cevap_gecikmesi_saniye_bucket[$__range])))",
         (20, y, 4, 4), birim="s", ondalik=2, aciklama="Kişi sustuktan SERA konuşmaya başlayana kadar (telefon ve tarayıcı)",
         esik=[{"color": "green", "value": None}, {"color": "orange", "value": 2}, {"color": "red", "value": 3.5}]),
]
y += 4
# ---------------------------------------------------------------- sağlık
p.append(satir("Sağlık", y)); y += 1
p += [
    durum("SERA", 'max(up{job="sera"})', (0, y, 4, 4), aciklama="Prometheus SERA'nın /metrics ucuna ulaşabiliyor mu"),
    durum("Asterisk (ARI)", "max(sera_asterisk_bagli)", (4, y, 4, 4), aciklama="SERA Asterisk'e bağlı mı (SIP kanalı için)"),
    durum("Asterisk metrikleri", 'max(up{job="asterisk"})', (8, y, 4, 4)),
    durum("SIP trunk", "max by (trunk) (sera_sip_kayit) or max by (trunk) (sera_sip_erisim)", (12, y, 4, 4), legend="{{trunk}}",
          aciklama="Kayıtlı trunk'larda operatöre kayıt; kayıtsız (IP tabanlı / Twilio) trunk'larda operatör sunucusuna erişim"),
    durum("Slack", "sera_slack_bagli", (16, y, 4, 4), legend="{{kanal}}"),
    stat("Eşitleyici son rapor", "max(sera_esitleyici_rapor_yasi_saniye)", (20, y, 4, 4), birim="s",
         aciklama="Asterisk eşitleyicisi 15 sn'de bir rapor verir; 90 sn üstü sorun",
         esik=[{"color": "green", "value": None}, {"color": "red", "value": 90}]),
]
y += 4
# ---------------------------------------------------------------- görüşmeler
p.append(satir("Görüşmeler", y)); y += 1
p += [
    zaman("Görüşmeler (kanal türüne göre)", [hedef(f'sum by (kanal_turu) (increase(sera_gorusme_total{{{GERCEK}}}[$__interval]))', "{{kanal_turu}}")],
          (0, y, 12, 8), cubuk=True),
    pasta("Karar", f'sum by (karar) ({ar("sera_gorusme_total", "kanal_turu!=\"slack\"")}) > 0', "{{karar}}", (12, y, 6, 8)),
    pasta("Arama sonucu", f'sum by (sonuc) ({ar("sera_gorusme_total", "kanal_turu!=\"slack\"")}) > 0', "{{sonuc}}", (18, y, 6, 8)),
]
y += 8
p += [
    cubuk("Agent'a göre", f'sort_desc(sum by (agent) ({ar("sera_gorusme_total")}) > 0)', "{{agent}}", (0, y, 8, 8)),
    zaman("Görüşme süresi (p50 / p95)", [
        hedef("histogram_quantile(0.5, sum by (le) (rate(sera_gorusme_suresi_saniye_bucket[$__rate_interval])))", "p50"),
        hedef("histogram_quantile(0.95, sum by (le) (rate(sera_gorusme_suresi_saniye_bucket[$__rate_interval])))", "p95"),
    ], (8, y, 8, 8), birim="s"),
    zaman("Cevap gecikmesi (p50 / p95)", [
        hedef("histogram_quantile(0.5, sum by (le) (rate(sera_cevap_gecikmesi_saniye_bucket[$__rate_interval])))", "p50"),
        hedef("histogram_quantile(0.95, sum by (le) (rate(sera_cevap_gecikmesi_saniye_bucket[$__rate_interval])))", "p95"),
    ], (16, y, 8, 8), birim="s"),
]
y += 8
# ---------------------------------------------------------------- maliyet
p.append(satir("Maliyet", y)); y += 1
p += [
    zaman("Maliyet (kaleme göre)", [hedef("sum by (kalem) (increase(sera_maliyet_usd_total[$__interval]))", "{{kalem}}")],
          (0, y, 12, 8), birim="currencyUSD", cubuk=True),
    pasta("Maliyet dağılımı (kalem)", "sum by (kalem) (increase(sera_maliyet_usd_total[$__range])) > 0", "{{kalem}}", (12, y, 6, 8), birim="currencyUSD"),
    pasta("Maliyet dağılımı (kanal)", "sum by (kanal_turu) (increase(sera_maliyet_usd_total[$__range])) > 0", "{{kanal_turu}}", (18, y, 6, 8), birim="currencyUSD"),
]
y += 8
# ---------------------------------------------------------------- araçlar, guard, Slack
p.append(satir("Araçlar, guard'lar ve Slack", y)); y += 1
p += [
    cubuk("En çok kullanılan araçlar", "topk(12, sum by (arac) (increase(sera_arac_kullanim_total[$__range])) > 0)", "{{arac}}", (0, y, 8, 9)),
    cubuk("Guard olayları", "sum by (tur, aksiyon) (increase(sera_guard_olay_total[$__range])) > 0", "{{tur}} · {{aksiyon}}", (8, y, 8, 9)),
    zaman("Slack mesajları", [hedef("sum by (sonuc) (increase(sera_slack_mesaj_total[$__interval]))", "{{sonuc}}")], (16, y, 8, 9), cubuk=True),
]
y += 9
# ---------------------------------------------------------------- Asterisk ve kaynaklar
p.append(satir("Asterisk ve kaynak kullanımı", y)); y += 1
p += [
    zaman("Asterisk kanalları / köprüleri", [
        hedef("sum(asterisk_channels_count)", "kanal"),
        hedef("sum(asterisk_bridges_count)", "köprü"),
    ], (0, y, 8, 8), aciklama="Asterisk res_prometheus (job asterisk). Boşsa Asterisk metrikleri kazınmıyor"),
    zaman("CPU (çekirdek)", [
        hedef(f"sum(rate(container_cpu_usage_seconds_total{{{SERA_C}}}[$__rate_interval]))", "SERA", ds=SUNUCU),
        hedef(f"sum(rate(container_cpu_usage_seconds_total{{{AST_C}}}[$__rate_interval]))", "Asterisk", ds=SUNUCU),
    ], (8, y, 8, 8), ds=SUNUCU, aciklama="Sunucunun genel Prometheus'u (cAdvisor), yalnızca okunur"),
    zaman("Bellek", [
        hedef(f"sum(container_memory_working_set_bytes{{{SERA_C}}})", "SERA", ds=SUNUCU),
        hedef(f"sum(container_memory_working_set_bytes{{{AST_C}}})", "Asterisk", ds=SUNUCU),
    ], (16, y, 8, 8), birim="bytes", ds=SUNUCU),
]
y += 8
# ---------------------------------------------------------------- loglar
p.append(satir("Loglar", y)); y += 1
p += [
    zaman("Uyarı ve hata logları", [
        hedef(f'sum(count_over_time({SERA_LOG} |~ "\\\\| (ERROR|CRITICAL) " [$__interval]))', "SERA hata", ds=LOKI),
        hedef(f'sum(count_over_time({SERA_LOG} |~ "\\\\| WARNING " [$__interval]))', "SERA uyarı", ds=LOKI),
        hedef(f'sum(count_over_time({AST_LOG} |~ "(ERROR|WARNING)\\\\[" [$__interval]))', "Asterisk uyarı/hata", ds=LOKI),
    ], (0, y, 24, 6), ds=LOKI, cubuk=True),
]
y += 6
p += [
    loglar("SERA: hata ve uyarılar", f'{SERA_LOG} |~ "\\\\| (ERROR|CRITICAL|WARNING) "', (0, y, 12, 12)),
    loglar("SERA: görüşme olayları", f'{SERA_LOG} |~ "Arama .* bitti|başlatıldı|SIP araması|Kriz hattı|Slack olayı|Slack kanalı|ARI|kapandı"',
           (12, y, 12, 12)),
]
y += 12
p += [
    loglar("Asterisk: uyarı ve hatalar", f'{AST_LOG} |~ "(ERROR|WARNING|NOTICE)\\\\[|sera-esitle"', (0, y, 12, 10)),
    loglar("SERA: tüm loglar (arama kutusuyla)", f'{SERA_LOG} |~ "(?i)$ara" != "GET /api/v1/aramalar" != "/asterisk/durum" != "/asterisk/yapilandirma" != "GET /api/v1/ozet"',
           (12, y, 12, 10), aciklama="Üstteki 'Log ara' kutusuna kelime yazın; panel isteklerinin gürültüsü gizlenir"),
]

pano = {
    "__inputs": [
        {"name": "DS_PROM", "label": "sera-prometheus", "description": "SERA'nın kendi Prometheus'u", "type": "datasource", "pluginId": "prometheus", "pluginName": "Prometheus"},
        {"name": "DS_SUNUCU", "label": "prometheus (sunucu / cAdvisor)", "description": "CPU ve bellek grafikleri için sunucunun genel Prometheus'u", "type": "datasource", "pluginId": "prometheus", "pluginName": "Prometheus"},
        {"name": "DS_LOKI", "label": "loki (loglar)", "type": "datasource", "pluginId": "loki", "pluginName": "Loki"},
    ],
    "__requires": [
        {"type": "datasource", "id": "prometheus", "name": "Prometheus", "version": "1.0.0"},
        {"type": "datasource", "id": "loki", "name": "Loki", "version": "1.0.0"},
    ],
    "uid": "sera-izleme",
    "title": "SERA izleme",
    "tags": ["sera"],
    "timezone": "browser",
    "refresh": "30s",
    "time": {"from": "now-24h", "to": "now"},
    "schemaVersion": 39,
    "editable": True,
    "templating": {"list": [
        {"name": "sera_container", "label": "SERA container", "type": "textbox",
         "query": "oefh9wov9yetdcdu8zc2g35n.*", "current": {"text": "oefh9wov9yetdcdu8zc2g35n.*", "value": "oefh9wov9yetdcdu8zc2g35n.*"},
         "description": "SERA'nın Coolify kaynak kimliği + .* (container adı her deploy'da tarih eki alır)"},
        {"name": "asterisk_container", "label": "Asterisk container", "type": "textbox",
         "query": "asterisk-izdug5m9kbylgb5mbuigokxs.*", "current": {"text": "asterisk-izdug5m9kbylgb5mbuigokxs.*", "value": "asterisk-izdug5m9kbylgb5mbuigokxs.*"}},
        {"name": "ara", "label": "Log ara", "type": "textbox", "query": "", "current": {"text": "", "value": ""}},
    ]},
    "panels": p,
}

cikti = Path(__file__).with_name("sera-dashboard.json")
cikti.write_text(json.dumps(pano, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"{cikti} yazıldı ({len(p)} panel/satır)")
