"""Agent yönetimi: panelden düzenlenebilen sesli agent'lar ve sürüm geçmişi.

- Herkes (panel kullanıcıları ve entegrasyonlar) agent'ları görür ve görüşmede seçebilir.
- Oluşturma / düzenleme / geri alma / varsayılan yapma yalnızca yöneticiye açık.
- Her kayıt yeni bir sürüm oluşturur; eski bir sürüme dönmek de yeni sürüm olarak kaydedilir (iz kaybolmaz).
- Kişilik (talimat) düzenlenebilir; sabit sistem kuralları (prompts.SISTEM_KURALLARI) her zaman sona eklenir.
"""

import os
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import kaynaklar
from alt_agentler import AltAgentBaglantisi
from db import Agent, AgentSurumu, McpSunucusu, oturum_al, simdi, utc
from guardlar import AKSIYON_ADLARI, GUARD_TURLERI, GuardAyari, varsayilan_guardlar
from kimlik import Kimlik, kimlik, yonetici
from maliyet import CLAUDE_FIYATLARI
from prompts import SELAMLAMA, SISTEM_KURALLARI, VARSAYILAN_ISIM, VARSAYILAN_KISILIK
from skiller import SkillBaglantisi

yonlendirici = APIRouter(prefix="/api/v1")

# gecikme_sn: ilk kelimenin gelmesine kadar yaklaşık süre (en hızlı efor ayarıyla; Haiku SERA'da ölçüldü,
# diğerleri tahmini). Fiyatlar maliyet.py'den (USD / 1 milyon token).
MODELLER = [
    {
        "id": "claude-haiku-5-5",
        "ad": "Claude Haiku 5.5",
        "aciklama": "En hızlı ve en ucuz; sesli sohbet için önerilen",
        "gecikme_sn": [0.6, 1.0],
    },
    {
        "id": "claude-sonnet-5-5",
        "ad": "Claude Sonnet 5.5",
        "aciklama": "Dengeli: daha akıllı, biraz daha yavaş",
        "gecikme_sn": [1.0, 1.8],
    },
    {
        "id": "claude-opus-5-5",
        "ad": "Claude Opus 5.5",
        "aciklama": "En akıllı; cevaplar daha geç gelir",
        "gecikme_sn": [1.5, 3.0],
    },
]
for _m in MODELLER:
    _m["fiyat"] = CLAUDE_FIYATLARI[_m["id"]]
EFORLAR = [
    {
        "id": None,
        "ad": "Otomatik (en hızlı)",
        "aciklama": "Modelin sesli görüşme için en hızlı ayarı (önerilen)",
    },
    {"id": "low", "ad": "Düşük", "aciklama": "Az düşünür, hızlı cevap verir"},
    {
        "id": "medium",
        "ad": "Orta",
        "aciklama": "Daha dikkatli; araç seçimi ve karmaşık sorularda daha iyi, daha yavaş",
    },
    {"id": "high", "ad": "Yüksek", "aciklama": "En dikkatli; sesli görüşmede belirgin bekleme yaratır"},
]
SESLER = [
    {"id": "tr-TR-EmelNeural", "ad": "Emel (Türkçe, kadın)"},
    {"id": "tr-TR-AhmetNeural", "ad": "Ahmet (Türkçe, erkek)"},
    {"id": "en-US-Ava:DragonHDLatestNeural", "ad": "Ava HD (kadın, duyguya göre ton)"},
    {"id": "de-DE-Seraphina:DragonHDLatestNeural", "ad": "Seraphina HD (kadın, duyguya göre ton)"},
    {"id": "it-IT-Isabella:DragonHDLatestNeural", "ad": "Isabella HD (kadın, duyguya göre ton)"},
    {"id": "en-US-Andrew:DragonHDLatestNeural", "ad": "Andrew HD (erkek, duyguya göre ton)"},
    {"id": "de-DE-Florian:DragonHDLatestNeural", "ad": "Florian HD (erkek, duyguya göre ton)"},
    # Google Gemini 3.8 Flash-Lite TTS (GEMINI_API_KEY gerekir; konuşma hızı ayarı uygulanmaz)
    {"id": "gemini:Charon", "ad": "Gemini Charon (erkek, terimleri en doğru okuyan)"},
    {"id": "gemini:Kore", "ad": "Gemini Kore (kadın)"},
    {"id": "gemini:Aoede", "ad": "Gemini Aoede (kadın)"},
    {"id": "gemini:Leda", "ad": "Gemini Leda (kadın)"},
    {"id": "gemini:Zephyr", "ad": "Gemini Zephyr (kadın)"},
    {"id": "gemini:Puck", "ad": "Gemini Puck (erkek)"},
]
# Konuşma tanıma (ses → yazı). Azure MAI önizlemededir; dil her zaman tr-TR sabitlenir.
STT_SECENEKLERI = [
    {"id": "deepgram", "ad": "Deepgram Nova-3 (önerilen, varsayılan)"},
    {
        "id": "azure_mai",
        "ad": "Azure MAI-Transcribe (önizleme)",
        "aciklama": "İngilizce terimleri (backend, deploy, Cloudflare) daha iyi tanır; AZURE_STT_KEY gerekir",
    },
]
_STT_IDLERI = {s["id"] for s in STT_SECENEKLERI}
_MODEL_IDLERI = {m["id"] for m in MODELLER}
_SES_IDLERI = {s["id"] for s in SESLER}

# Görüşmeye ve sürüm kaydına giren düzenlenebilir alanlar
ALANLAR = (
    "ad",
    "aciklama",
    "isim",
    "selamlama",
    "kisilik",
    "model",
    "ses",
    "hiz",
    "stt",
    "ses_yedek",
    "mcp_ops",
    "mcp_purpleline",
    "araclar",
    "llm",
    "guardlar",
    "mcp",
    "bilgi",
    "skiller",
    "alt_agentlar",
)


def anlik_goruntu(a: Agent) -> dict[str, Any]:
    """Agent'ın görüşmede kullanılacak hali (sürüm ve kimlik dahil)."""
    return {"id": a.id, "surum": a.surum, **{k: getattr(a, k) for k in ALANLAR}}


def kod_varsayilani() -> dict[str, Any]:
    """Veritabanında agent yoksa (ör. yerel deneme) kullanılan varsayılan agent."""
    return {
        "id": None,
        "surum": None,
        "ad": "SERA",
        "aciklama": None,
        "isim": VARSAYILAN_ISIM,
        "selamlama": SELAMLAMA,
        "kisilik": VARSAYILAN_KISILIK,
        "model": os.getenv("ANTHROPIC_MODEL") or "claude-haiku-5-5",
        "ses": os.getenv("AZURE_SPEECH_VOICE") or "tr-TR-EmelNeural",
        "hiz": os.getenv("AZURE_SPEECH_HIZ") or None,
        "stt": "deepgram",
        "ses_yedek": None,
        "mcp_ops": True,
        "mcp_purpleline": True,
        "araclar": None,
        "llm": None,
        "guardlar": None,
        "mcp": None,
        "bilgi": None,
        "skiller": None,
        "alt_agentlar": None,
    }


async def varsayilani_hazirla(s: AsyncSession) -> None:
    """Hiç agent yoksa bugünkü SERA ayarlarıyla varsayılan agent'ı oluşturur (ilk açılışta bir kez)."""
    if await s.scalar(select(func.count()).select_from(Agent)):
        return
    v = {
        **kod_varsayilani(),
        "aciklama": "Nöbet ve alarm asistanı.",
    }
    a = Agent(**{k: v[k] for k in ALANLAR})
    s.add(a)
    await s.flush()
    s.add(AgentSurumu(agent_id=a.id, surum=1, icerik={k: getattr(a, k) for k in ALANLAR}, not_="İlk sürüm"))
    await s.commit()


async def agent_sec(s: AsyncSession, agent_id: int) -> dict[str, Any]:
    """İstenen (aktif) agent'ın anlık görüntüsü. Varsayılan agent yoktur: her istek agent_id gönderir."""
    a = await s.get(Agent, agent_id)
    if not a or not a.aktif:
        raise HTTPException(status_code=404, detail=f"Agent bulunamadı ya da kapalı (agent_id={agent_id})")
    return anlik_goruntu(a)


# ---------------------------------------------------------------- şemalar


class LlmAyari(BaseModel):
    yedek_model: str | None = Field(default=None, description="Ana model hata verirse kullanılacak model")
    efor: Literal["low", "medium", "high"] | None = None  # None: modelin en hızlı ayarı
    max_token: int | None = Field(default=None, ge=512, le=8192)

    @field_validator("yedek_model")
    @classmethod
    def _yedek(cls, v: str | None) -> str | None:
        if v and v not in _MODEL_IDLERI:
            raise ValueError("Bilinmeyen yedek model")
        return v or None


class AgentGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    aciklama: str | None = Field(default=None, max_length=300)
    isim: str = Field(default=VARSAYILAN_ISIM, min_length=1, max_length=40)
    selamlama: str = Field(min_length=2, max_length=500)
    kisilik: str = Field(min_length=20, max_length=20000)
    model: str = "claude-haiku-5-5"
    ses: str = "tr-TR-EmelNeural"
    hiz: str | None = Field(default=None, max_length=10)
    stt: str = "deepgram"
    ses_yedek: str | None = Field(default=None, max_length=120)
    mcp_ops: bool = True
    mcp_purpleline: bool = True
    araclar: list[str] | None = Field(default=None, max_length=100)
    llm: LlmAyari | None = None
    mcp: list[int] | None = Field(
        default=None, max_length=50, description="MCP sunucu kimlikleri; None: hepsi"
    )
    bilgi: list[int] | None = Field(default=None, max_length=20, description="Bilgi tabanı kimlikleri")
    skiller: list[SkillBaglantisi] | None = Field(default=None, max_length=30)
    alt_agentlar: list[AltAgentBaglantisi] | None = Field(default=None, max_length=10)
    guardlar: list[GuardAyari] | None = Field(default=None, max_length=20)
    not_: str | None = Field(default=None, alias="not", max_length=300)

    def degerler(self) -> dict[str, Any]:
        """Veritabanına yazılacak düz değerler (iç içe ayarlar sözlüğe çevrilir)."""
        d = self.model_dump(include=set(ALANLAR))
        d["ad"] = d["ad"].strip()
        return {x: d.get(x) for x in ALANLAR}

    @field_validator("alt_agentlar")
    @classmethod
    def _alt(cls, v: list[AltAgentBaglantisi] | None) -> list[AltAgentBaglantisi] | None:
        if v is not None and len({b.id for b in v}) != len(v):
            raise ValueError("Bir agent alt agent olarak bir kez eklenebilir")
        return v

    @field_validator("skiller")
    @classmethod
    def _skiller(cls, v: list[SkillBaglantisi] | None) -> list[SkillBaglantisi] | None:
        if v is not None and len({b.id for b in v}) != len(v):
            raise ValueError("Bir skill agent'a bir kez eklenebilir")
        return v

    @field_validator("guardlar")
    @classmethod
    def _guardlar(cls, v: list[GuardAyari] | None) -> list[GuardAyari] | None:
        if v is not None and len({g.tur for g in v}) != len(v):
            raise ValueError("Her guard türü bir kez yer alabilir")
        return v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        if v not in _MODEL_IDLERI and not kaynaklar.deger_coz(v):
            raise ValueError("Bilinmeyen model")
        return v

    @field_validator("ses")
    @classmethod
    def _ses(cls, v: str) -> str:
        # Yeni biçim: k<kaynak>:<ses> (kataloğa göre uçta doğrulanır); eski biçim: sabit liste
        if v not in _SES_IDLERI and not kaynaklar.deger_coz(v):
            raise ValueError("Bilinmeyen ses")
        return v

    @field_validator("ses_yedek")
    @classmethod
    def _ses_yedek(cls, v: str | None) -> str | None:
        v = v or None
        if v and v not in _SES_IDLERI and not kaynaklar.deger_coz(v):
            raise ValueError("Bilinmeyen yedek ses")
        return v

    @field_validator("stt")
    @classmethod
    def _stt(cls, v: str) -> str:
        if v not in _STT_IDLERI and not kaynaklar.deger_coz(v):
            raise ValueError("Bilinmeyen konuşma tanıma servisi")
        return v

    @field_validator("hiz", mode="before")
    @classmethod
    def _hiz(cls, v: Any) -> Any:
        if v in (None, ""):
            return None
        try:
            sayi = float(str(v).replace(",", "."))
        except ValueError:
            raise ValueError("Konuşma hızı sayı olmalı (ör. 1.05)") from None
        if not 0.5 <= sayi <= 2.0:
            raise ValueError("Konuşma hızı 0.5 ile 2.0 arasında olmalı")
        return f"{sayi:g}"


def _cikti(a: Agent, ayrinti: bool = False) -> dict[str, Any]:
    d = {
        "id": a.id,
        **{k: getattr(a, k) for k in ALANLAR},
        "aktif": a.aktif,
        "surum": a.surum,
        "guncelleme": utc(a.guncelleme).isoformat(timespec="seconds") if a.guncelleme else None,
        "guncelleyen": a.guncelleyen.ad if a.guncelleyen else None,
    }
    if not ayrinti:
        d.pop("kisilik")
    return d


async def _getir(s: AsyncSession, agent_id: int) -> Agent:
    a = await s.get(Agent, agent_id)
    if not a:
        raise HTTPException(status_code=404, detail="Agent bulunamadı")
    return a


async def _ad_bos_mu(s: AsyncSession, ad: str, haric: int | None = None) -> None:
    q = select(Agent.id).where(func.lower(Agent.ad) == ad.strip().lower())
    if haric is not None:
        q = q.where(Agent.id != haric)
    if await s.scalar(q):
        raise HTTPException(status_code=409, detail="Bu adda bir agent zaten var")


async def _surum_kaydet(s: AsyncSession, a: Agent, k: Kimlik, not_: str | None) -> None:
    s.add(
        AgentSurumu(
            agent_id=a.id,
            surum=a.surum,
            icerik={x: getattr(a, x) for x in ALANLAR},
            not_=(not_ or "").strip()[:300] or None,
            olusturan_id=k.kullanici.id if k.kullanici else None,
        )
    )


# ---------------------------------------------------------------- uçlar


@yonlendirici.get("/agent-secenekleri")
async def secenekler(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> dict[str, Any]:
    """Panel düzenleyicisi için: modeller, sesler ve salt okunur sistem kuralları. Ses ve konuşma tanıma
    seçenekleri YZ Kaynakları kataloğundan gelir (kaynak yoksa sabit liste)."""
    from maliyet import azure_tts_fiyati, deepgram_dakika_fiyati

    katalog = await kaynaklar.agent_secenekleri(s)

    return {
        "modeller": MODELLER + (katalog["llm"] if katalog else []),
        "sesler": katalog["sesler"] if katalog else SESLER,
        "stt_secenekleri": katalog["stt"] if katalog else STT_SECENEKLERI,
        "kaynaklardan": bool(katalog),
        "eforlar": EFORLAR,
        "sistem_kurallari": SISTEM_KURALLARI,
        "guard_turleri": GUARD_TURLERI,
        "aksiyon_adlari": AKSIYON_ADLARI,
        "varsayilan_guardlar": varsayilan_guardlar(),
        "ses_fiyati": {"stt_dk": deepgram_dakika_fiyati(), "tts_1m_karakter": azure_tts_fiyati()},
    }


@yonlendirici.get("/agent-araclari")
async def araclar(k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)) -> list[dict[str, Any]]:
    """MCP sunucuları ve son senkronda gelen araçları (agent'a izin verirken seçmek için)."""
    from mcp_yonetimi import tahmini_etiket

    sonuc = []
    for sv in await s.scalars(select(McpSunucusu).order_by(McpSunucusu.sira, McpSunucusu.id)):
        ayarlar = sv.arac_ayarlari or {}
        araclar_ = []
        for a in sv.araclar or []:
            ayar = ayarlar.get(a["ad"]) or {}
            if ayar.get("acik", True):
                araclar_.append(
                    {
                        "ad": a["ad"],
                        "aciklama": (a.get("aciklama") or "").split("\n")[0][:200],
                        "etiket": ayar.get("etiket") or tahmini_etiket(a["ad"], a.get("parametreler")),
                    }
                )
        sonuc.append(
            {
                "id": sv.id,
                "ad": sv.ad,
                "aktif": sv.aktif,
                "anahtar": sv.anahtar,
                "durum": sv.durum,
                "araclar": araclar_,
            }
        )
    return sonuc


@yonlendirici.get("/agentlar")
async def agent_listesi(
    k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> list[dict[str, Any]]:
    satirlar = await s.scalars(select(Agent).order_by(Agent.aktif.desc(), Agent.ad))
    return [_cikti(a) for a in satirlar]


@yonlendirici.get("/agentlar/{agent_id}")
async def agent_ayrintisi(
    agent_id: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    a = await _getir(s, agent_id)
    surumler = await s.scalars(
        select(AgentSurumu).where(AgentSurumu.agent_id == a.id).order_by(AgentSurumu.surum.desc()).limit(50)
    )
    return {
        **_cikti(a, ayrinti=True),
        "surumler": [
            {
                "surum": v.surum,
                "not": v.not_,
                "olusturma": utc(v.olusturma).isoformat(timespec="seconds"),
                "olusturan": v.olusturan.ad if v.olusturan else None,
            }
            for v in surumler
        ],
    }


@yonlendirici.post("/agentlar", status_code=201)
async def agent_olustur(
    girdi: AgentGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    await _ad_bos_mu(s, girdi.ad)
    await kaynaklar.agent_dogrula(s, girdi.ses, girdi.ses_yedek, girdi.stt, girdi.model)
    a = Agent(**girdi.degerler(), guncelleyen_id=k.kullanici.id if k.kullanici else None)
    a.ad = a.ad.strip()
    s.add(a)
    await s.flush()
    await _surum_kaydet(s, a, k, girdi.not_ or "Oluşturuldu")
    await s.commit()
    return _cikti(await _getir(s, a.id), ayrinti=True)


@yonlendirici.put("/agentlar/{agent_id}")
async def agent_guncelle(
    agent_id: int, girdi: AgentGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    a = await _getir(s, agent_id)
    await _ad_bos_mu(s, girdi.ad, haric=a.id)
    if any(b.id == agent_id for b in girdi.alt_agentlar or []):
        raise HTTPException(status_code=422, detail="Agent kendisini alt agent olarak ekleyemez")
    await kaynaklar.agent_dogrula(s, girdi.ses, girdi.ses_yedek, girdi.stt, girdi.model)
    yeni = girdi.degerler()
    yeni["ad"] = yeni["ad"].strip()
    if all(getattr(a, x) == yeni[x] for x in ALANLAR):
        return _cikti(a, ayrinti=True)  # değişiklik yok: yeni sürüm açma
    for x, v in yeni.items():
        setattr(a, x, v)
    a.surum += 1
    a.guncelleme = simdi()
    a.guncelleyen_id = k.kullanici.id if k.kullanici else None
    await _surum_kaydet(s, a, k, girdi.not_)
    await s.commit()
    return _cikti(await _getir(s, a.id), ayrinti=True)


class GeriAl(BaseModel):
    surum: int = Field(ge=1)


@yonlendirici.post("/agentlar/{agent_id}/geri-al")
async def agent_geri_al(
    agent_id: int, girdi: GeriAl, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    a = await _getir(s, agent_id)
    eski = await s.scalar(
        select(AgentSurumu).where(AgentSurumu.agent_id == a.id, AgentSurumu.surum == girdi.surum)
    )
    if not eski:
        raise HTTPException(status_code=404, detail="Sürüm bulunamadı")
    icerik = {x: eski.icerik.get(x, getattr(a, x)) for x in ALANLAR}
    await _ad_bos_mu(s, icerik["ad"], haric=a.id)
    for x, v in icerik.items():
        setattr(a, x, v)
    a.surum += 1
    a.guncelleme = simdi()
    a.guncelleyen_id = k.kullanici.id if k.kullanici else None
    await _surum_kaydet(s, a, k, f"{girdi.surum}. sürüme geri dönüldü")
    await s.commit()
    return _cikti(await _getir(s, a.id), ayrinti=True)


class Durum(BaseModel):
    aktif: bool


@yonlendirici.post("/agentlar/{agent_id}/durum")
async def agent_durum(
    agent_id: int, girdi: Durum, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    a = await _getir(s, agent_id)
    a.aktif = girdi.aktif
    await s.commit()
    return _cikti(await _getir(s, a.id))
