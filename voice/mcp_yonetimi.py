"""MCP sunucuları: panelden ekleme, araç ayarları, senkronizasyon, test ve görüşmede kullanım.

Gizli değerler (token, API anahtarı, özel başlıklar) veritabanında şifreli tutulur. Anahtar:
SERA_GIZLI_ANAHTAR (uzun, rastgele bir metin). Ayarlı değilse geçici olarak SERA_API_TOKEN'dan türetilir;
SERA_GIZLI_ANAHTAR sonradan eklense de eski kayıtlar okunmaya devam eder (yeni kayıtlar yeni anahtarla).
"""

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from typing import Any, Literal

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from mcp.client.session_group import SseServerParameters, StreamableHttpParameters
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.frames.frames import TTSSpeakFrame
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.mcp_service import MCPClient
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db import Agent, McpSunucusu, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik, yonetici

yonlendirici = APIRouter(prefix="/api/v1")

# ---------------------------------------------------------------- şifreleme


def _anahtar(metin: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("sera-gizli:" + metin).encode()).digest()))


def _sifreleyici() -> MultiFernet:
    anahtarlar = [os.getenv("SERA_GIZLI_ANAHTAR", "").strip(), os.getenv("SERA_API_TOKEN", "").strip()]
    anahtarlar = [a for a in anahtarlar if len(a) >= 16]
    if not anahtarlar:
        raise HTTPException(
            status_code=503, detail="SERA_GIZLI_ANAHTAR ayarlı değil; gizli değerler saklanamıyor"
        )
    return MultiFernet([_anahtar(a) for a in anahtarlar])


def sifrele(deger: str | None) -> str | None:
    return _sifreleyici().encrypt(deger.encode()).decode() if deger else None


def coz(deger: str | None) -> str | None:
    if not deger:
        return None
    try:
        return _sifreleyici().decrypt(deger.encode()).decode()
    except InvalidToken:
        logger.error("MCP gizli değeri çözülemedi: SERA_GIZLI_ANAHTAR değişmiş olabilir")
        return None


def maske(deger: str | None) -> str | None:
    if not deger:
        return None
    return "••••" + deger[-4:] if len(deger) > 8 else "••••"


# ---------------------------------------------------------------- yardımcılar

_YAZMA_KOKLERI = {
    "ekle",
    "ac",
    "ara",
    "devret",
    "sil",
    "guncelle",
    "olustur",
    "degistir",
    "gonder",
    "cagir",
    "iptal",
    "ata",
}
_YAZMA_EN = re.compile(r"(create|update|delete|remove|send|cancel|assign|write|post|set)", re.IGNORECASE)


def tahmini_etiket(ad: str, parametreler: dict[str, Any] | None) -> str:
    """Araç değişiklik yapıyor mu? (adına ve onay parametresine bakarak tahmin)"""
    if "onaylandi" in (parametreler or {}):
        return "yazma"
    if set(ad.lower().split("_")) & _YAZMA_KOKLERI or _YAZMA_EN.search(ad):
        return "yazma"
    return "okuma"


def basliklar(s: McpSunucusu) -> dict[str, str]:
    """Bağlanırken gönderilecek tüm başlıklar (kimlik doğrulama dahil, çözülmüş)."""
    sonuc: dict[str, str] = {}
    if s.basliklar:
        try:
            sonuc.update(json.loads(coz(s.basliklar) or "{}"))
        except ValueError:
            pass
    gizli = coz(s.gizli)
    if gizli and s.kimlik == "bearer":
        sonuc["Authorization"] = f"Bearer {gizli}"
    elif gizli and s.kimlik == "anahtar":
        sonuc[s.anahtar_basligi or "X-API-Key"] = gizli
    return sonuc


def baglanti(url: str, tasima: str, basliklar_: dict[str, str]):
    if tasima == "sse":
        return SseServerParameters(url=url, headers=basliklar_, timeout=15)
    return StreamableHttpParameters(url=url, headers=basliklar_, timeout=15)


def _arac_listesi(semalar: list[FunctionSchema]) -> list[dict[str, Any]]:
    return [
        {
            "ad": f.name,
            "aciklama": f.description or "",
            "parametreler": f.properties or {},
            "zorunlu": f.required or [],
        }
        for f in semalar
    ]


async def senkronize(s: McpSunucusu) -> None:
    """Sunucuya bağlanıp araç listesini çeker; önceki listeyle farkı kaydeder."""
    try:
        async with MCPClient(server_params=baglanti(s.url, s.tasima, basliklar(s))) as istemci:
            semalar = list((await asyncio.wait_for(istemci.tools(), timeout=20)).standard_tools)
    except Exception as e:
        neden = _hata_metni(e)
        s.durum, s.hata, s.guncelleme = "hata", neden[:500], simdi()
        logger.warning("MCP {} senkronize edilemedi: {}", s.ad, neden)
        return
    yeni = _arac_listesi(semalar)
    if s.araclar is not None:
        eski_adlar, yeni_adlar = {a["ad"] for a in s.araclar}, {a["ad"] for a in yeni}
        eklenen, silinen = sorted(yeni_adlar - eski_adlar), sorted(eski_adlar - yeni_adlar)
        if eklenen or silinen:
            s.degisiklik = {
                "yeni": eklenen,
                "silinen": silinen,
                "zaman": simdi().isoformat(timespec="seconds"),
            }
    s.araclar = yeni
    s.durum, s.hata, s.son_senkron, s.guncelleme = "bagli", None, simdi(), simdi()
    logger.info("MCP {} senkronize edildi: {} araç", s.ad, len(yeni))


def _hata_metni(e: BaseException) -> str:
    # MCP istemcisi asıl hatayı iç içe istisna gruplarında taşır
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


async def ortamdan_icere_aktar(s: AsyncSession) -> None:
    """İlk açılışta: Coolify ortamındaki MCP sunucularını (MCP_URL, PURPLELINE_MCP_URL) panele taşır."""
    if await s.scalar(select(McpSunucusu.id).limit(1)):
        return
    for sira, (anahtar, ad, url_adi, token_adi) in enumerate(
        (
            ("ops", "Ops (bilet sistemi)", "MCP_URL", "MCP_TOKEN"),
            ("purpleline", "Purpleline", "PURPLELINE_MCP_URL", "PURPLELINE_MCP_TOKEN"),
        ),
        start=1,
    ):
        url, token = os.getenv(url_adi, "").strip(), os.getenv(token_adi, "").strip()
        if not url:
            continue
        try:
            gizli = sifrele(token) if token else None
        except HTTPException:
            logger.error("MCP {} içe aktarılamadı: şifreleme anahtarı yok", ad)
            continue
        sunucu = McpSunucusu(
            ad=ad, url=url, kimlik="bearer" if token else "yok", gizli=gizli, sira=sira, anahtar=anahtar
        )
        s.add(sunucu)
        await senkronize(sunucu)
        logger.info("MCP sunucusu ortamdan içe aktarıldı: {} ({})", ad, sunucu.durum)
    await s.commit()


# ---------------------------------------------------------------- görüşmede kullanım


async def calisma_sunuculari(s: AsyncSession, agent: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Agent'ın bu görüşmede kullanacağı MCP sunucuları (gizli değerler çözülmüş; yalnızca bellekte tutulur).
    Panelde hiç sunucu kaydı yoksa None: görüşme ortam değişkenlerindeki sunucuları kullanır (eski davranış)."""
    if not await s.scalar(select(McpSunucusu.id).limit(1)):
        return None
    satirlar = list(
        await s.scalars(
            select(McpSunucusu).where(McpSunucusu.aktif.is_(True)).order_by(McpSunucusu.sira, McpSunucusu.id)
        )
    )
    secili = agent.get("mcp")
    if secili is not None:
        satirlar = [x for x in satirlar if x.id in set(secili)]
    else:  # eski agent ayarı: ops / purpleline kutucukları
        satirlar = [
            x
            for x in satirlar
            if not (x.anahtar == "ops" and agent.get("mcp_ops") is False)
            and not (x.anahtar == "purpleline" and agent.get("mcp_purpleline") is False)
        ]
    return [
        {
            "id": x.id,
            "ad": x.ad,
            "url": x.url,
            "tasima": x.tasima,
            "basliklar": basliklar(x),
            "arac_ayarlari": x.arac_ayarlari or {},
        }
        for x in satirlar
    ]


class AracSarmalayici:
    """MCP aracını panel ayarlarıyla çalıştırır: sözlü onay, zaman aşımı ve uzun sürerse bekleme cümlesi.
    Pipecat'in bağlantı temizliği (_pipecat_cleanup) korunur."""

    def __init__(self, asil: Any, ad: str, ayar: dict[str, Any], onay: bool, olay: Any = None):
        self._asil = asil
        self._pipecat_cleanup = getattr(asil, "_pipecat_cleanup", None)
        self._ad = ad
        self._onay = onay
        self._sure = float(ayar.get("timeout_sn") or 20)
        self._dolgu = (ayar.get("dolgu") or "").strip()
        self._olay = olay

    async def __call__(self, params: FunctionCallParams) -> None:
        arguman = dict(params.arguments or {})
        if self._onay:
            if not arguman.pop("onaylandi", False):
                ozet = ", ".join(f"{k}: {v}" for k, v in arguman.items()) or "parametresiz"
                await params.result_callback(
                    f"ONAY GEREKİYOR: '{self._ad}' aracı değişiklik yapar ({ozet}). Kullanıcıya ne yapılacağını "
                    "kısaca söyle ve açık onay iste; onay verirse aynı aracı aynı değerlerle onaylandi=true ile "
                    "tekrar çağır."
                )
                return
            params.arguments = arguman

        async def bekleme_cumlesi():
            await asyncio.sleep(1.5)
            await params.llm.push_frame(TTSSpeakFrame(self._dolgu, append_to_context=False))

        dolgu = asyncio.create_task(bekleme_cumlesi()) if self._dolgu else None
        try:
            await asyncio.wait_for(self._asil(params), timeout=self._sure)
        except TimeoutError:
            logger.warning("MCP aracı {} {} sn içinde cevap vermedi", self._ad, self._sure)
            await params.result_callback(
                f"HATA: '{self._ad}' aracı {self._sure:g} saniyede cevap vermedi; veri alınamadı."
            )
        finally:
            if dolgu:
                dolgu.cancel()


async def gorusme_araclari(sunucular: list[dict[str, Any]], izinli: set[str] | None) -> list[FunctionSchema]:
    """Görüşme başında: sunuculara bağlanır, panel ayarlarına göre araçları süzer ve sarmalar.
    Aynı adlı araç birden çok sunucuda varsa sırası sonra olan kazanır."""
    birlesik: dict[str, FunctionSchema] = {}
    for sv in sunucular:
        try:
            istemci = MCPClient(server_params=baglanti(sv["url"], sv["tasima"], sv["basliklar"]))
            semalar = list((await istemci.tools()).standard_tools)
        except Exception as e:
            logger.error("MCP {} bağlanamadı, onsuz devam ediliyor: {}", sv["ad"], _hata_metni(e))
            continue
        alinan = []
        for f in semalar:
            ayar = sv["arac_ayarlari"].get(f.name) or {}
            if ayar.get("acik") is False or (izinli is not None and f.name not in izinli):
                continue
            sunucu_onayliyor = "onaylandi" in (f.properties or {})
            onay = bool(ayar.get("onay")) and not sunucu_onayliyor
            ozellikler = dict(f.properties or {})
            if onay:
                ozellikler["onaylandi"] = {
                    "type": "boolean",
                    "description": "Kullanıcı açıkça onayladıysa true. İlk çağrıda gönderme.",
                }
            ek = ayar.get("aciklama")
            birlesik[f.name] = FunctionSchema(
                name=f.name,
                description=(ek or f.description or "").strip(),
                properties=ozellikler,
                required=list(f.required or []),
                handler=AracSarmalayici(f.handler, f.name, ayar, onay) if f.handler else None,
            )
            alinan.append(f.name)
        if not alinan:  # hiçbir aracı kullanılmıyor: bağlantıyı açık bırakma
            await istemci.close()
        logger.info("MCP {} bağlandı: {} araç ({})", sv["ad"], len(alinan), ", ".join(alinan))
    return list(birlesik.values())


# ---------------------------------------------------------------- API


class SunucuGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    url: str = Field(min_length=8, max_length=500)
    tasima: Literal["http", "sse"] = "http"
    kimlik: Literal["yok", "bearer", "anahtar"] = "bearer"
    anahtar_basligi: str | None = Field(default=None, max_length=80)
    gizli: str | None = Field(
        default=None, max_length=4000, description="Boş bırakılırsa kayıtlı değer korunur"
    )
    gizli_sil: bool = False
    basliklar: dict[str, str] | None = Field(
        default=None, description="None: kayıtlılar korunur; {} : silinir"
    )
    aktif: bool = True
    sira: int = Field(default=10, ge=0, le=1000)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip()
        if not re.match(r"^https?://", v):
            raise ValueError("Adres http:// ya da https:// ile başlamalı")
        return v

    @field_validator("anahtar_basligi")
    @classmethod
    def _baslik(cls, v: str | None) -> str | None:
        if v and not re.match(r"^[A-Za-z0-9-]{1,80}$", v.strip()):
            raise ValueError("Başlık adı yalnızca harf, rakam ve tire içerebilir")
        return (v or "").strip() or None

    @field_validator("basliklar")
    @classmethod
    def _basliklar(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return None
        if len(v) > 20:
            raise ValueError("En fazla 20 özel başlık")
        for k in v:
            if not re.match(r"^[A-Za-z0-9-]{1,80}$", k):
                raise ValueError(f"Geçersiz başlık adı: {k}")
        return {k: str(x)[:2000] for k, x in v.items()}


class AracAyari(BaseModel):
    acik: bool = True
    aciklama: str | None = Field(default=None, max_length=2000)  # boş: sunucunun açıklaması
    onay: bool = False  # çalıştırmadan önce kullanıcıdan sözlü onay
    timeout_sn: float = Field(default=20, ge=2, le=120)
    dolgu: str | None = Field(default=None, max_length=200)  # araç uzun sürerse söylenecek cümle
    etiket: Literal["okuma", "yazma"] | None = None  # None: tahmin


class AracTesti(BaseModel):
    parametreler: dict[str, Any] = Field(default_factory=dict)


def _gorunum(s: McpSunucusu, kullanan: list[str] | None = None, ayrinti: bool = False) -> dict[str, Any]:
    ayarlar = s.arac_ayarlari or {}
    araclar = []
    for a in s.araclar or []:
        ay = ayarlar.get(a["ad"]) or {}
        araclar.append(
            {
                **(
                    {k: a[k] for k in ("ad", "aciklama", "parametreler", "zorunlu")}
                    if ayrinti
                    else {"ad": a["ad"], "aciklama": a["aciklama"][:200]}
                ),
                "acik": ay.get("acik", True),
                "etiket": ay.get("etiket") or tahmini_etiket(a["ad"], a.get("parametreler")),
                "etiket_tahmini": not ay.get("etiket"),
                "sunucu_onayliyor": "onaylandi" in (a.get("parametreler") or {}),
                **({"ayar": ay} if ayrinti else {"onay": bool(ay.get("onay"))}),
            }
        )
    ek_basliklar: dict[str, str] = {}
    if s.basliklar:
        try:
            ek_basliklar = {k: maske(v) or "" for k, v in json.loads(coz(s.basliklar) or "{}").items()}
        except ValueError:
            pass
    return {
        "id": s.id,
        "ad": s.ad,
        "url": s.url,
        "tasima": s.tasima,
        "kimlik": s.kimlik,
        "anahtar_basligi": s.anahtar_basligi,
        "gizli_maskeli": maske(coz(s.gizli)) if s.gizli else None,
        "basliklar_maskeli": ek_basliklar,
        "aktif": s.aktif,
        "sira": s.sira,
        "ortamdan": s.anahtar,
        "durum": s.durum,
        "hata": s.hata,
        "son_senkron": utc(s.son_senkron).isoformat(timespec="seconds") if s.son_senkron else None,
        "arac_sayisi": len(s.araclar or []),
        "acik_arac_sayisi": sum(1 for a in araclar if a["acik"]),
        "degisiklik": s.degisiklik,
        "araclar": araclar,
        "kullanan_agentlar": kullanan or [],
    }


async def _kullananlar(s: AsyncSession) -> dict[int, list[str]]:
    sonuc: dict[int, list[str]] = {}
    sunucular = list(await s.scalars(select(McpSunucusu)))
    for a in await s.scalars(select(Agent).where(Agent.aktif.is_(True))):
        for sv in sunucular:
            if a.mcp is not None:
                kullanir = sv.id in a.mcp
            else:
                kullanir = not (sv.anahtar == "ops" and not a.mcp_ops) and not (
                    sv.anahtar == "purpleline" and not a.mcp_purpleline
                )
            if kullanir and sv.aktif:
                sonuc.setdefault(sv.id, []).append(a.ad)
    return sonuc


async def _getir(s: AsyncSession, sid: int) -> McpSunucusu:
    if not (sv := await s.get(McpSunucusu, sid)):
        raise HTTPException(status_code=404, detail="MCP sunucusu bulunamadı")
    return sv


@yonlendirici.get("/mcp-sunuculari")
async def sunucu_listesi(
    k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> list[dict[str, Any]]:
    kullanan = await _kullananlar(s)
    satirlar = await s.scalars(select(McpSunucusu).order_by(McpSunucusu.sira, McpSunucusu.id))
    return [_gorunum(x, kullanan.get(x.id)) for x in satirlar]


@yonlendirici.get("/mcp-sunuculari/{sid}")
async def sunucu_ayrintisi(
    sid: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    return _gorunum(await _getir(s, sid), (await _kullananlar(s)).get(sid), ayrinti=True)


async def _ad_bos(s: AsyncSession, ad: str, haric: int | None = None) -> None:
    q = select(McpSunucusu.id).where(McpSunucusu.ad == ad.strip())
    if haric is not None:
        q = q.where(McpSunucusu.id != haric)
    if await s.scalar(q):
        raise HTTPException(status_code=409, detail="Bu adda bir MCP sunucusu zaten var")


def _uygula(sv: McpSunucusu, g: SunucuGirdi) -> None:
    sv.ad, sv.url, sv.tasima, sv.kimlik = g.ad.strip(), g.url, g.tasima, g.kimlik
    sv.anahtar_basligi = g.anahtar_basligi if g.kimlik == "anahtar" else None
    sv.aktif, sv.sira = g.aktif, g.sira
    if g.gizli_sil or g.kimlik == "yok":
        sv.gizli = None
    elif g.gizli:
        sv.gizli = sifrele(g.gizli.strip())
    if g.basliklar is not None:
        # Maskeli gösterilen eski değer geri gelirse ("••••…") kayıtlı değer korunur
        eski = json.loads(coz(sv.basliklar) or "{}") if sv.basliklar else {}
        yeni = {k: (eski.get(k, "") if v.startswith("••••") else v) for k, v in g.basliklar.items()}
        sv.basliklar = sifrele(json.dumps(yeni)) if yeni else None
    sv.guncelleme = simdi()


@yonlendirici.post("/mcp-sunuculari", status_code=201)
async def sunucu_ekle(
    g: SunucuGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    await _ad_bos(s, g.ad)
    sv = McpSunucusu(ad=g.ad.strip(), url=g.url)
    _uygula(sv, g)
    s.add(sv)
    await senkronize(sv)
    await s.commit()
    logger.info("MCP sunucusu eklendi: {} ({})", sv.ad, sv.durum)
    return _gorunum(sv, ayrinti=True)


@yonlendirici.put("/mcp-sunuculari/{sid}")
async def sunucu_guncelle(
    sid: int, g: SunucuGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sv = await _getir(s, sid)
    await _ad_bos(s, g.ad, haric=sid)
    baglanti_degisti = (
        (sv.url, sv.tasima, sv.kimlik) != (g.url, g.tasima, g.kimlik)
        or bool(g.gizli)
        or g.basliklar is not None
    )
    _uygula(sv, g)
    if baglanti_degisti and sv.aktif:
        await senkronize(sv)
    await s.commit()
    return _gorunum(sv, (await _kullananlar(s)).get(sid), ayrinti=True)


@yonlendirici.delete("/mcp-sunuculari/{sid}", status_code=204)
async def sunucu_sil(sid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> None:
    sv = await _getir(s, sid)
    # Agent'ların açık listelerinden çıkar (sürüm açmadan: sunucu artık yok)
    for a in await s.scalars(select(Agent)):
        if a.mcp and sid in a.mcp:
            a.mcp = [x for x in a.mcp if x != sid]
    await s.delete(sv)
    await s.commit()


@yonlendirici.post("/mcp-sunuculari/{sid}/senkron")
async def sunucu_senkron(
    sid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sv = await _getir(s, sid)
    await senkronize(sv)
    await s.commit()
    return _gorunum(sv, (await _kullananlar(s)).get(sid), ayrinti=True)


@yonlendirici.post("/mcp-sunuculari/{sid}/degisiklik-goruldu")
async def degisiklik_goruldu(
    sid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sv = await _getir(s, sid)
    sv.degisiklik = None
    await s.commit()
    return {"ok": True}


@yonlendirici.put("/mcp-sunuculari/{sid}/araclar/{ad}")
async def arac_ayari(
    sid: int, ad: str, g: AracAyari, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sv = await _getir(s, sid)
    if not any(a["ad"] == ad for a in sv.araclar or []):
        raise HTTPException(status_code=404, detail="Araç bulunamadı (önce senkronize edin)")
    ayar = g.model_dump()
    ayar["aciklama"] = (ayar["aciklama"] or "").strip() or None
    ayar["dolgu"] = (ayar["dolgu"] or "").strip() or None
    sv.arac_ayarlari = {**(sv.arac_ayarlari or {}), ad: ayar}
    sv.guncelleme = simdi()
    await s.commit()
    return _gorunum(sv, ayrinti=True)


@yonlendirici.post("/mcp-sunuculari/{sid}/araclar/{ad}/test")
async def arac_testi(
    sid: int, ad: str, g: AracTesti, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    """Aracı panelden verilen parametrelerle çalıştırır (değişiklik yapan araçlar gerçekten çalışır)."""
    sv = await _getir(s, sid)
    if not any(a["ad"] == ad for a in sv.araclar or []):
        raise HTTPException(status_code=404, detail="Araç bulunamadı (önce senkronize edin)")
    baslangic = time.time()
    try:
        async with MCPClient(server_params=baglanti(sv.url, sv.tasima, basliklar(sv))) as istemci:
            await asyncio.wait_for(istemci.tools(), timeout=20)
            sonuc = await asyncio.wait_for(istemci._call_tool_text(ad, g.parametreler), timeout=60)
        basarili = True
    except Exception as e:
        sonuc, basarili = _hata_metni(e), False
    logger.info(
        "MCP araç testi {}/{} ({}) {}",
        sv.ad,
        ad,
        k.kullanici.eposta if k.kullanici else "API",
        "ok" if basarili else "hata",
    )
    return {
        "basarili": basarili,
        "sonuc": str(sonuc)[:20000],
        "sure_ms": round((time.time() - baslangic) * 1000),
    }
