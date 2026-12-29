"""SERA metrikleri (Prometheus): görüşmeler, kararlar, süreler, maliyet, araçlar, guard'lar, gecikme ve
bağlantı durumları (Asterisk / SIP kayıtları / Slack). GET /metrics yalnızca iç ağdan okunur:
Prometheus doğrudan container'a bağlanır; internetten (Cloudflare → Traefik) gelen istekler reddedilir.

Etiketlerde kişisel veri (telefon, isim, mesaj) YOKTUR; yalnızca kanal türü, karar, agent adı gibi sınırlı değerler.
"""

import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from prometheus_client.core import REGISTRY, GaugeMetricFamily

GORUSME = Counter(
    "sera_gorusme",
    "Biten görüşmeler",
    ["kanal_turu", "kaynak", "tur", "sonuc", "karar", "agent"],
)
GORUSME_SURESI = Histogram(
    "sera_gorusme_suresi_saniye",
    "Konuşma süresi (açıldıktan bitene)",
    ["kanal_turu", "tur"],
    buckets=(10, 30, 60, 90, 120, 180, 300, 600, 900),
)
MALIYET = Counter("sera_maliyet_usd", "Tahmini maliyet (USD)", ["kalem", "kanal_turu"])
ARAC = Counter("sera_arac_kullanim", "Görüşmelerde kullanılan araçlar", ["arac", "kanal_turu"])
GUARD = Counter("sera_guard_olay", "Guard olayları", ["tur", "aksiyon", "yon"])
GECIKME = Histogram(
    "sera_cevap_gecikmesi_saniye",
    "Kullanıcı sustuktan SERA konuşmaya başlayana kadar",
    ["kanal"],
    buckets=(0.5, 0.75, 1, 1.25, 1.5, 2, 2.5, 3, 4, 6, 10),
)
SLACK_MESAJ = Counter("sera_slack_mesaj", "Slack mesajları", ["kanal", "sonuc"])
SLACK_SURE = Histogram(
    "sera_slack_cevap_suresi_saniye", "Slack mesajına cevap süresi", buckets=(1, 2, 4, 6, 10, 15, 20, 30, 60)
)
TEAMS_MESAJ = Counter("sera_teams_mesaj", "Teams mesajları", ["kanal", "sonuc"])
TEAMS_SURE = Histogram(
    "sera_teams_cevap_suresi_saniye", "Teams mesajına cevap süresi", buckets=(1, 2, 4, 6, 10, 15, 20, 30, 60)
)
WIDGET_MESAJ = Counter("sera_widget_mesaj", "Web widget mesajları", ["kanal", "sonuc"])
WIDGET_SURE = Histogram(
    "sera_widget_cevap_suresi_saniye",
    "Widget mesajına cevap süresi",
    buckets=(1, 2, 4, 6, 10, 15, 20, 30, 60),
)
BASLANGIC = Gauge("sera_baslangic_zamani_saniye", "SERA'nın açıldığı an (unix)")
BASLANGIC.set(time.time())

_KARARLAR = {
    "ustlendi",
    "yedek_istendi",
    "ustlenmedi",
    "alarm_yok",
    "konusulmadi",
    "ulasilamadi",
    "katildi",
    "gelemiyor",
}


def gorusme_bitti(a: Any, kanal_turu: str, maliyet: dict | None) -> None:
    """sonuclandir'dan çağrılır: biten görüşmenin metrikleri."""
    try:
        agent = (a.agent.ad if getattr(a, "agent", None) else None) or "yok"
        karar = a.karar if a.karar in _KARARLAR else (a.karar or "yok")[:20]
        GORUSME.labels(
            kanal_turu, a.kaynak or "?", a.tur or "?", a.arama_sonucu or "yok", karar, agent[:40]
        ).inc()
        if a.sure_sn:
            GORUSME_SURESI.labels(kanal_turu, a.tur or "?").observe(float(a.sure_sn))
        for kalem, tutar in ((maliyet or {}).get("kalemler") or {}).items():
            if isinstance(tutar, (int, float)) and tutar > 0:
                MALIYET.labels(_kalem(kalem), kanal_turu).inc(tutar)
        for ad in a.kullanilan_araclar or []:
            ARAC.labels(str(ad)[:60], kanal_turu).inc()
        for o in a.denetim or []:
            GUARD.labels(
                str(o.get("tur", "?")), str(o.get("aksiyon", "?"))[:20], str(o.get("yon", "?"))
            ).inc()
    except Exception:  # metrik hatası görüşmeyi asla bozmasın
        pass


def _kalem(ad: str) -> str:
    """'konusma_llm (claude-haiku-5-5)' gibi kalemleri sınırlı etiketlere indirger."""
    ad = ad.lower()
    for anahtar in (
        "telefon",
        "seslendirme",
        "konusma_yaziya",
        "analiz",
        "denetim",
        "alt_agent",
        "slack",
        "teams",
        "widget",
        "konusma_llm",
    ):
        if anahtar in ad:
            return anahtar
    return "diger"


def cevap_gecikmesi(kanal: str, saniye: float) -> None:
    try:
        GECIKME.labels(kanal).observe(saniye)
    except Exception:
        pass


def slack_mesaji(kanal: str, sonuc: str, sure: float | None = None) -> None:
    try:
        SLACK_MESAJ.labels(kanal[:60], sonuc).inc()
        if sure is not None:
            SLACK_SURE.observe(sure)
    except Exception:
        pass


def slack_ozeti(ozet: dict | None) -> None:
    """Slack cevabının maliyeti, araçları ve guard olayları."""
    yazili_ozet("slack", ozet)


def yazili_mesaj(kaynak: str, kanal: str, sonuc: str, sure: float | None = None) -> None:
    """Yazılı kanal (slack | teams) mesajı: sonuç sayacı ve cevap süresi."""
    if kaynak == "slack":
        slack_mesaji(kanal, sonuc, sure)
        return
    sayac, sure_ol = (WIDGET_MESAJ, WIDGET_SURE) if kaynak == "widget" else (TEAMS_MESAJ, TEAMS_SURE)
    try:
        sayac.labels(kanal[:60], sonuc).inc()
        if sure is not None:
            sure_ol.observe(sure)
    except Exception:
        pass


def yazili_ozet(kaynak: str, ozet: dict | None) -> None:
    """Yazılı kanal cevabının maliyeti, araçları ve guard olayları."""
    if not ozet:
        return
    try:
        if ozet.get("maliyet"):
            MALIYET.labels(kaynak, kaynak).inc(ozet["maliyet"])
        for ad in ozet.get("araclar") or []:
            ARAC.labels(str(ad)[:60], kaynak).inc()
        for o in ozet.get("denetim") or []:
            GUARD.labels(
                str(o.get("tur", "?")), str(o.get("aksiyon", "?"))[:20], str(o.get("yon", "?"))
            ).inc()
    except Exception:
        pass


AKTIF_GORUSME: Any = (
    len  # server.py, süren görüşme sayısını veren işlevle değiştirir (döngüsel içe aktarma olmasın)
)


class _Anlik:
    """Kazıma anında okunan durumlar: süren görüşmeler, Asterisk, SIP kayıtları, Slack bağlantıları."""

    def describe(self):
        return []  # kayıt sırasında collect çağrılmasın

    def collect(self):
        import asterisk_sip
        import slack_kanali

        g = GaugeMetricFamily("sera_aktif_gorusme", "Şu an süren görüşmeler")
        g.add_metric([], AKTIF_GORUSME() if AKTIF_GORUSME is not len else 0)
        yield g
        g = GaugeMetricFamily("sera_asterisk_bagli", "SERA Asterisk'e (ARI) bağlı mı (ayarlıysa)")
        g.add_metric([], 1.0 if asterisk_sip.ARI.bagli else 0.0)
        yield g
        durum = asterisk_sip.DURUM
        g = GaugeMetricFamily(
            "sera_esitleyici_rapor_yasi_saniye", "Asterisk eşitleyicisinin son raporundan beri"
        )
        g.add_metric([], time.time() - durum["zaman"] if durum.get("zaman") else -1)
        yield g
        g = GaugeMetricFamily(
            "sera_sip_kayit", "SIP trunk operatöre kayıtlı mı (1)", labels=["trunk", "durum"]
        )
        for trunk, k in (durum.get("kayitlar") or {}).items():
            g.add_metric([trunk, k], 1.0 if k.lower() == "registered" else 0.0)
        yield g
        g = GaugeMetricFamily(
            "sera_sip_erisim", "SIP trunk operatör sunucusu erişilebilir mi (1)", labels=["trunk"]
        )
        for trunk, e in (durum.get("erisim") or {}).items():
            g.add_metric([trunk], 1.0 if e.lower().startswith("avail") else 0.0)
        yield g
        g = GaugeMetricFamily("sera_slack_bagli", "Slack kanalı bağlı mı (1)", labels=["kanal"])
        for b in slack_kanali.BAGLANTILAR.values():
            g.add_metric([b.ad[:60]], 1.0 if b.durum == "bagli" else 0.0)
        yield g


REGISTRY.register(_Anlik())

yonlendirici = APIRouter()


@yonlendirici.get("/metrics", include_in_schema=False)
async def metrikler(request: Request) -> Response:
    # İnternetten gelen her istek Traefik'ten geçer ve X-Forwarded-For taşır; Prometheus iç ağdan doğrudan gelir
    if "x-forwarded-for" in request.headers or "cf-connecting-ip" in request.headers:
        raise HTTPException(status_code=404)
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
