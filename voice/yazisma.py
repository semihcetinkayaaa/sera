"""Yazılı kanalların (Slack, Teams) ortak kısmı: agent'ın bir mesaja cevabını üretmek ve Geçmiş kaydı.

- yazili_cevap: guard'lar → Claude (agent'ın araçlarıyla, en çok TUR_SINIRI tur) → guard'lar.
- gorusme_kaydet: bir yazışmanın (thread / sohbet) Geçmiş kaydını oluşturur ya da günceller.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anthropic

from db import Arama, OturumYapici, simdi, utc
from maliyet import claude_maliyeti

TUR_SINIRI = 8  # bir mesaj için en fazla araç turu


@dataclass
class Geri:
    agent_hazirla: Callable[[int], Awaitable[dict[str, Any]]]  # agent_id → çalışma agent'ı (_mcp, _bilgi…)
    araclar: Callable[..., Awaitable[list]]  # (agent, denetci, mcp=True) → FunctionSchema listesi
    talimat: Callable[[dict[str, Any]], str]  # agent → sistem talimatı (kişilik + kurallar + skill'ler)


GERI: Geri | None = None


def kur(geri: Geri) -> None:
    global GERI
    GERI = geri


class _SessizLLM:
    """Araç sarmalayıcıları bekleme cümlesini seslendirmek için llm.push_frame çağırır; yazışmada ses yok."""

    async def push_frame(self, *a: Any, **k: Any) -> None:
        return None

    async def queue_frame(self, *a: Any, **k: Any) -> None:
        return None


async def _arac(f: Any, cagri: Any) -> str:
    """Agent aracını (Pipecat FunctionSchema) telefon dışında çalıştırır."""
    from types import SimpleNamespace

    if not f or not f.handler:
        return f"HATA: '{cagri.name}' aracı yok."
    kutu: dict[str, Any] = {}

    async def sonuc_al(sonuc: Any, *, properties: Any = None) -> None:
        kutu["sonuc"] = sonuc

    p = SimpleNamespace(
        function_name=cagri.name,
        tool_call_id=cagri.id,
        arguments=dict(cagri.input or {}),
        llm=_SessizLLM(),
        context=None,
        result_callback=sonuc_al,
    )
    try:
        await f.handler(p)
    except Exception as e:
        return f"HATA: {type(e).__name__}: {e}"
    return str(kutu.get("sonuc", "(sonuç yok)"))[:8000]


async def yazili_cevap(
    agent_id: int,
    gecmis: list[dict[str, Any]],
    metin: str,
    kanal_notu: str,
    kalem: str,
    kanal_adi: str,
    *,
    gorsel: tuple[str, str] | None = None,
    baglam: str | None = None,
    mcp: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Bir yazılı mesajın cevabı. gecmis: önceki mesajlar (Claude biçiminde, user ile başlar).
    kalem: maliyet kaleminin öneki (slack_llm, teams_llm); kanal_adi: talimatta geçen ad (Slack, Teams).
    gorsel: (media_type, base64) ekran görüntüsü, yalnızca bu mesajla gönderilir (geçmişe girmez).
    baglam: kullanıcının bulunduğu sayfanın metin özeti gibi veri; yalnızca bu mesajla gider, guard'dan
    geçmez (kullanıcının yazdığı değil) ve talimat olarak değil veri olarak işaretlenir.
    mcp=False: agent'ın MCP (ops) araçları verilmez; yalnızca bilgi tabanı ve skill'ler (müşteri sohbeti)."""
    from guardlar import Denetci, hazir_cumle

    agent = await GERI.agent_hazirla(agent_id)
    denetim: list[dict[str, Any]] = []
    denetci = Denetci(agent.get("guardlar"), olay=denetim.append)
    temiz, engel = await denetci.denetle(metin, "giris")
    ozet: dict[str, Any] = {"agent": agent, "araclar": [], "maliyet": 0.0, "kalemler": {}, "denetim": denetim}
    if engel:
        return hazir_cumle(engel), ozet
    semalar = await GERI.araclar(agent, denetci, mcp=mcp)
    araclar = {f.name: f for f in semalar}
    try:
        tanimlar = [
            {
                "name": f.name,
                "description": f.description or "",
                "input_schema": {
                    "type": "object",
                    "properties": f.properties or {},
                    "required": f.required or [],
                },
            }
            for f in semalar
        ]
        icerik: Any = temiz
        if gorsel or baglam:
            icerik = []
            if gorsel:
                icerik.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": gorsel[0], "data": gorsel[1]},
                    }
                )
            if baglam:
                icerik.append({"type": "text", "text": baglam})
            icerik.append({"type": "text", "text": temiz})
        mesajlar = list(gecmis) + [{"role": "user", "content": icerik}]
        if mesajlar[0]["role"] != "user":
            mesajlar = [{"role": "user", "content": icerik}]
        la = agent.get("llm") or {}
        ozel_model = str(agent.get("model") or "").startswith(
            "k"
        )  # özel sunucu modeli: şimdilik yalnızca Claude
        istemci = anthropic.AsyncAnthropic()
        sonuc = "Bu isteği tamamlayamadım (çok fazla adım). Daha dar bir soru sorar mısınız?"
        if ozel_model:
            sonuc = (
                f"Bu agent özel sunucu modeli kullanıyor; {kanal_adi}'te şimdilik yalnızca Claude modelli "
                "agent'lar cevap verebilir."
            )
        for _ in range(0 if ozel_model else TUR_SINIRI):
            y = await istemci.messages.create(
                model=agent["model"],
                max_tokens=int(la.get("max_token") or 2000),
                system=GERI.talimat(agent) + kanal_notu,
                messages=mesajlar,
                **({"output_config": {"effort": la["efor"]}} if la.get("efor") else {}),
                **({"tools": tanimlar} if tanimlar else {}),
            )
            tutar = claude_maliyeti(
                agent["model"],
                y.usage.input_tokens,
                y.usage.output_tokens,
                getattr(y.usage, "cache_read_input_tokens", 0) or 0,
                getattr(y.usage, "cache_creation_input_tokens", 0) or 0,
            )
            if tutar:
                ozet["maliyet"] += tutar
                k = f"{kalem} ({agent['model']})"
                ozet["kalemler"][k] = round(ozet["kalemler"].get(k, 0.0) + tutar, 6)
            if y.stop_reason == "refusal":
                sonuc = "Bu isteğe yardımcı olamam."
                break
            cagrilar = [b for b in y.content if b.type == "tool_use"]
            if not cagrilar:
                sonuc = "".join(b.text for b in y.content if b.type == "text").strip() or "(boş cevap)"
                break
            mesajlar.append({"role": "assistant", "content": y.content})
            sonuclar = []
            for c in cagrilar:
                ozet["araclar"].append(c.name)
                sonuclar.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": c.id,
                        "content": await _arac(araclar.get(c.name), c),
                    }
                )
            mesajlar.append({"role": "user", "content": sonuclar})
    finally:
        for f in semalar:
            temizle = getattr(f.handler, "_pipecat_cleanup", None)
            if temizle:
                try:
                    await temizle()
                except Exception:
                    pass
    sonuc, engel = await denetci.denetle(sonuc, "cikis")
    if engel:
        sonuc = hazir_cumle(engel)
    return sonuc, ozet


async def gorusme_kaydet(
    arama_id: str | None,
    *,
    kaynak: str,
    etiket: str,
    kanal_id: int,
    kanal_adi: str,
    soru: str,
    cevap: str,
    ozet: dict[str, Any],
    oda: str | None = None,
    soru_ek: dict[str, Any] | None = None,
) -> str:
    """Yazışmanın Geçmiş kaydını oluşturur (arama_id yoksa) ya da günceller; kaydın id'sini döner.
    etiket: Geçmiş'te numara yerine görünen kısa ad (ör. "Slack · DM"). oda: kanalın konuşma anahtarı."""
    agent = ozet["agent"]
    async with OturumYapici() as s:
        a = await s.get(Arama, arama_id) if arama_id else None
        if a is None:
            a = Arama(
                kaynak=kaynak,
                tur="sohbet",
                telefon_maskeli=etiket[:32],
                durum="bitti",
                arama_sonucu="cevaplandi",
                agent_id=agent.get("id"),
                agent_surum=agent.get("surum"),
                kanal_id=kanal_id,
                kanal_adi=kanal_adi,
                oda=oda,
                gorusme_baslangic=simdi(),
                dokum=[],
                kullanilan_araclar=[],
                denetim=[],
                maliyet={"para_birimi": "USD", "kalemler": {}, "toplam": 0.0},
            )
            s.add(a)
            await s.flush()
        sn = round((simdi() - utc(a.gorusme_baslangic or simdi())).total_seconds(), 1)
        ad = agent.get("ad")
        a.dokum = [
            *(a.dokum or []),
            {"konusan": "Kullanıcı", "metin": soru, "sn": sn, **(soru_ek or {})},
            {"konusan": "SERA", "metin": cevap, "sn": sn, "agent": ad},
        ]
        a.kullanilan_araclar = sorted(set((a.kullanilan_araclar or []) + ozet["araclar"]))
        a.denetim = (a.denetim or []) + ozet["denetim"]
        m = dict(a.maliyet or {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
        kalemler = dict(m.get("kalemler") or {})
        for k, v in ozet["kalemler"].items():
            kalemler[k] = round(kalemler.get(k, 0.0) + v, 6)
        m["kalemler"], m["toplam"] = kalemler, round(m.get("toplam", 0.0) + ozet["maliyet"], 6)
        a.maliyet = m
        a.sure_sn = int(sn)
        a.bitis = simdi()
        ad_kanal = {"slack": "Slack", "teams": "Teams", "widget": "Widget"}.get(kaynak, kaynak)
        a.analiz = {"ozet": f"{ad_kanal} yazışması ({len(a.dokum) // 2} mesaj): {soru[:150]}"}
        await s.commit()
        return a.id
