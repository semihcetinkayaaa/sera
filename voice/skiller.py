"""Skiller: agent'lara eklenen, yeniden kullanılabilir talimat + araç paketleri.

Bir agent'ta skill iki şekilde yüklenir:
- hep: talimatı her görüşmede sistem talimatına eklenir.
- gerektiginde: sistem talimatında yalnızca adı ve "ne zaman" açıklaması durur; agent ihtiyaç duyunca
  skill_yukle aracıyla talimatı çeker (prompt kısa kalır, talimat yalnızca gerektiğinde bağlama girer).
Agent bir skill'i belirli bir sürüme sabitleyebilir (surum) ya da her zaman en son sürümü kullanır (None).
Skill'in gerektirdiği MCP araçları, skill eklenen agent'a görüşmede otomatik açılır.
"""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.services.llm_service import FunctionCallParams
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from db import Agent, McpSunucusu, Skill, SkillSurumu, oturum_al, simdi, utc
from kimlik import Kimlik, kimlik, yonetici

yonlendirici = APIRouter(prefix="/api/v1")
ALANLAR = ("ad", "aciklama", "talimat", "araclar", "girdiler", "ciktilar")


class Degisken(BaseModel):
    ad: str = Field(min_length=1, max_length=60)
    aciklama: str | None = Field(default=None, max_length=300)


class SkillGirdi(BaseModel):
    ad: str = Field(min_length=2, max_length=80)
    aciklama: str = Field(min_length=5, max_length=500)
    talimat: str = Field(min_length=10, max_length=20000)
    araclar: list[str] = Field(default_factory=list, max_length=50)
    girdiler: list[Degisken] = Field(default_factory=list, max_length=20)
    ciktilar: list[Degisken] = Field(default_factory=list, max_length=20)
    not_: str | None = Field(default=None, alias="not", max_length=300)

    @field_validator("araclar")
    @classmethod
    def _araclar(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(a.strip() for a in v if a.strip()))

    def degerler(self) -> dict[str, Any]:
        d = self.model_dump(include=set(ALANLAR))
        d["ad"] = d["ad"].strip()
        return d


class SkillBaglantisi(BaseModel):
    """Agent'taki skill kaydı."""

    id: int
    surum: int | None = Field(default=None, ge=1, description="None: her zaman en son sürüm")
    yukleme: Literal["hep", "gerektiginde"] = "gerektiginde"


# ---------------------------------------------------------------- görüşmede kullanım


async def calisma_skilleri(s: AsyncSession, agent: dict[str, Any]) -> list[dict[str, Any]]:
    """Agent'ın skill'lerini (sabitlenen sürümler dahil) görüşme için çözer. Kapalı skill'ler atlanır."""
    sonuc = []
    for b in agent.get("skiller") or []:
        sk = await s.get(Skill, b["id"])
        if not sk or not sk.aktif:
            continue
        icerik: dict[str, Any] = {x: getattr(sk, x) for x in ALANLAR}
        surum = sk.surum
        if b.get("surum") and b["surum"] != sk.surum:
            eski = await s.scalar(
                select(SkillSurumu).where(SkillSurumu.skill_id == sk.id, SkillSurumu.surum == b["surum"])
            )
            if eski:
                icerik, surum = {x: eski.icerik.get(x) for x in ALANLAR}, eski.surum
        sonuc.append({**icerik, "id": sk.id, "surum": surum, "yukleme": b.get("yukleme", "gerektiginde")})
    return sonuc


async def skill_araclarini_ac(
    s: AsyncSession, agent: dict[str, Any], skiller: list[dict[str, Any]]
) -> dict[str, Any]:
    """Skill'lerin gerektirdiği araçları agent'ın araç izinlerine ve MCP sunucularına ekler."""
    gereken = {a for sk in skiller for a in sk.get("araclar") or []}
    if not gereken:
        return agent
    agent = dict(agent)
    if agent.get("araclar") is not None:
        agent["araclar"] = sorted(set(agent["araclar"]) | gereken)
    if agent.get("mcp") is not None:
        ekle = set()
        for sv in await s.scalars(select(McpSunucusu).where(McpSunucusu.aktif.is_(True))):
            if {a["ad"] for a in sv.araclar or []} & gereken:
                ekle.add(sv.id)
        agent["mcp"] = sorted(set(agent["mcp"]) | ekle)
    return agent


def _degiskenler(baslik: str, liste: list[dict[str, Any]] | None) -> str:
    if not liste:
        return ""
    return f"\n{baslik}: " + "; ".join(
        d["ad"] + (f" ({d['aciklama']})" if d.get("aciklama") else "") for d in liste
    )


def skill_metni(sk: dict[str, Any]) -> str:
    return (
        f"### Skill: {sk['ad']} (sürüm {sk['surum']})\n{sk['talimat'].strip()}"
        + _degiskenler("Gerekenler (yoksa kullanıcıdan öğren)", sk.get("girdiler"))
        + _degiskenler("Sonunda belirlemen gerekenler", sk.get("ciktilar"))
        + (f"\nBu skill'de kullanılacak araçlar: {', '.join(sk['araclar'])}" if sk.get("araclar") else "")
    )


def sistem_bolumu(skiller: list[dict[str, Any]]) -> str:
    """Sistem talimatına eklenecek skill bölümü."""
    if not skiller:
        return ""
    hep = [sk for sk in skiller if sk["yukleme"] == "hep"]
    gerek = [sk for sk in skiller if sk["yukleme"] != "hep"]
    parcalar = ["\n\nSKİLLER (yetenekler):"]
    if hep:
        parcalar.append("Aşağıdaki skill'ler her zaman geçerlidir; ilgili durumda adımlarını izle.\n")
        parcalar.extend(skill_metni(sk) for sk in hep)
    if gerek:
        parcalar.append(
            "\nAşağıdaki skill'lerin ayrıntılı talimatı ihtiyaç olunca yüklenir. İlgili durum oluşunca önce "
            "skill_yukle aracını skill'in adıyla çağır, sonra gelen adımları izle. Bunu kullanıcıya söyleme:"
        )
        parcalar.extend(f"- {sk['ad']}: {sk['aciklama']}" for sk in gerek)
    return "\n".join(parcalar)


def yukleme_araci(skiller: list[dict[str, Any]], olay: Any = None) -> FunctionSchema | None:
    gerek = {sk["ad"]: sk for sk in skiller if sk["yukleme"] != "hep"}
    if not gerek:
        return None

    async def calistir(params: FunctionCallParams) -> None:
        ad = str((params.arguments or {}).get("ad") or "").strip()
        sk = gerek.get(ad) or next((v for k, v in gerek.items() if k.lower() == ad.lower()), None)
        if not sk:
            await params.result_callback(f"'{ad}' adında skill yok. Mevcut: {', '.join(gerek)}")
            return
        if olay:
            olay("skill", "Skill", f"{sk['ad']} yüklendi (sürüm {sk['surum']})")
        await params.result_callback(skill_metni(sk))

    return FunctionSchema(
        name="skill_yukle",
        description="Bir skill'in ayrıntılı talimatını yükler. Sistem talimatındaki skill listesinden ilgili olanın adını ver.",
        properties={"ad": {"type": "string", "enum": list(gerek), "description": "Skill adı"}},
        required=["ad"],
        handler=calistir,
    )


# ---------------------------------------------------------------- API


async def _kullananlar(s: AsyncSession) -> dict[int, list[dict[str, Any]]]:
    sonuc: dict[int, list[dict[str, Any]]] = {}
    for a in await s.scalars(select(Agent).where(Agent.aktif.is_(True))):
        for b in a.skiller or []:
            sonuc.setdefault(b["id"], []).append(
                {"agent": a.ad, "surum": b.get("surum"), "yukleme": b.get("yukleme")}
            )
    return sonuc


def _gorunum(
    sk: Skill, kullanan: list[dict[str, Any]] | None = None, ayrinti: bool = False
) -> dict[str, Any]:
    d = {
        "id": sk.id,
        "ad": sk.ad,
        "aciklama": sk.aciklama,
        "araclar": sk.araclar or [],
        "aktif": sk.aktif,
        "surum": sk.surum,
        "guncelleme": utc(sk.guncelleme).isoformat(timespec="seconds"),
        "guncelleyen": sk.guncelleyen.ad if sk.guncelleyen else None,
        "kullanan": kullanan or [],
    }
    if ayrinti:
        d.update(talimat=sk.talimat, girdiler=sk.girdiler or [], ciktilar=sk.ciktilar or [])
    return d


async def _getir(s: AsyncSession, sid: int) -> Skill:
    if not (sk := await s.get(Skill, sid)):
        raise HTTPException(status_code=404, detail="Skill bulunamadı")
    return sk


async def _ad_bos(s: AsyncSession, ad: str, haric: int | None = None) -> None:
    q = select(Skill.id).where(func.lower(Skill.ad) == ad.strip().lower())
    if haric is not None:
        q = q.where(Skill.id != haric)
    if await s.scalar(q):
        raise HTTPException(status_code=409, detail="Bu adda bir skill zaten var")


def _surum_kaydet(s: AsyncSession, sk: Skill, k: Kimlik, not_: str | None) -> None:
    s.add(
        SkillSurumu(
            skill_id=sk.id,
            surum=sk.surum,
            icerik={x: getattr(sk, x) for x in ALANLAR},
            not_=(not_ or "").strip()[:300] or None,
            olusturan_id=k.kullanici.id if k.kullanici else None,
        )
    )


@yonlendirici.get("/skiller")
async def skill_listesi(
    k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> list[dict[str, Any]]:
    kullanan = await _kullananlar(s)
    return [
        _gorunum(sk, kullanan.get(sk.id))
        for sk in await s.scalars(select(Skill).order_by(Skill.aktif.desc(), Skill.ad))
    ]


@yonlendirici.get("/skiller/{sid}")
async def skill_ayrintisi(
    sid: int, k: Kimlik = Depends(kimlik), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sk = await _getir(s, sid)
    surumler = await s.scalars(
        select(SkillSurumu).where(SkillSurumu.skill_id == sid).order_by(SkillSurumu.surum.desc()).limit(50)
    )
    return {
        **_gorunum(sk, (await _kullananlar(s)).get(sid), ayrinti=True),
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


@yonlendirici.post("/skiller", status_code=201)
async def skill_ekle(
    g: SkillGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    await _ad_bos(s, g.ad)
    sk = Skill(**g.degerler(), guncelleyen_id=k.kullanici.id if k.kullanici else None)
    s.add(sk)
    await s.flush()
    _surum_kaydet(s, sk, k, g.not_ or "Oluşturuldu")
    await s.commit()
    return _gorunum(await _getir(s, sk.id), ayrinti=True)


@yonlendirici.put("/skiller/{sid}")
async def skill_guncelle(
    sid: int, g: SkillGirdi, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sk = await _getir(s, sid)
    await _ad_bos(s, g.ad, haric=sid)
    yeni = g.degerler()
    if all(
        (getattr(sk, x) or []) == (yeni[x] or [])
        if x in ("araclar", "girdiler", "ciktilar")
        else getattr(sk, x) == yeni[x]
        for x in ALANLAR
    ):
        return _gorunum(sk, ayrinti=True)
    for x, v in yeni.items():
        setattr(sk, x, v)
    sk.surum += 1
    sk.guncelleme = simdi()
    sk.guncelleyen_id = k.kullanici.id if k.kullanici else None
    _surum_kaydet(s, sk, k, g.not_)
    await s.commit()
    return _gorunum(await _getir(s, sid), ayrinti=True)


class GeriAl(BaseModel):
    surum: int = Field(ge=1)


@yonlendirici.post("/skiller/{sid}/geri-al")
async def skill_geri_al(
    sid: int, g: GeriAl, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sk = await _getir(s, sid)
    eski = await s.scalar(
        select(SkillSurumu).where(SkillSurumu.skill_id == sid, SkillSurumu.surum == g.surum)
    )
    if not eski:
        raise HTTPException(status_code=404, detail="Sürüm bulunamadı")
    icerik = {x: eski.icerik.get(x, getattr(sk, x)) for x in ALANLAR}
    await _ad_bos(s, icerik["ad"], haric=sid)
    for x, v in icerik.items():
        setattr(sk, x, v)
    sk.surum += 1
    sk.guncelleme = simdi()
    sk.guncelleyen_id = k.kullanici.id if k.kullanici else None
    _surum_kaydet(s, sk, k, f"{g.surum}. sürüme geri dönüldü")
    await s.commit()
    return _gorunum(await _getir(s, sid), ayrinti=True)


class Durum(BaseModel):
    aktif: bool


@yonlendirici.post("/skiller/{sid}/durum")
async def skill_durum(
    sid: int, g: Durum, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)
) -> dict[str, Any]:
    sk = await _getir(s, sid)
    sk.aktif = g.aktif
    await s.commit()
    return _gorunum(sk)


@yonlendirici.delete("/skiller/{sid}", status_code=204)
async def skill_sil(sid: int, k: Kimlik = Depends(yonetici), s: AsyncSession = Depends(oturum_al)) -> None:
    sk = await _getir(s, sid)
    if kullanan := (await _kullananlar(s)).get(sid):
        raise HTTPException(
            status_code=409,
            detail="Bu skill şu agent'larda kullanılıyor: "
            + ", ".join(x["agent"] for x in kullanan)
            + ". Önce agent'lardan kaldırın ya da skill'i kapatın.",
        )
    await s.delete(sk)
    await s.commit()
