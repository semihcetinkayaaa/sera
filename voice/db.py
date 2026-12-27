"""Veritabanı: kullanıcılar, oturumlar ve aramalar.

Üretimde PostgreSQL (DATABASE_URL), yerelde ayar yoksa voice/sera_yerel.db (SQLite) kullanılır.
Şema değişiklikleri Alembic ile yapılır:  uv run alembic upgrade head
"""

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def simdi() -> datetime:
    return datetime.now(UTC)


def utc(dt: datetime | None) -> datetime | None:
    """SQLite saat dilimini saklamaz: saat dilimsiz değerleri UTC kabul et."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def veritabani_adresi() -> str:
    """DATABASE_URL'i SQLAlchemy'nin async sürücüsüne uyarlar (Coolify postgres:// verir)."""
    adres = (os.getenv("DATABASE_URL") or "").strip()
    if not adres:
        return f"sqlite+aiosqlite:///{Path(__file__).with_name('sera_yerel.db').as_posix()}"
    for onek in ("postgres://", "postgresql://", "postgresql+psycopg2://"):
        if adres.startswith(onek):
            return "postgresql+psycopg://" + adres[len(onek) :]
    return adres


class Taban(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), dict[str, Any]: JSON, list[Any]: JSON}


class Kullanici(Taban):
    __tablename__ = "kullanicilar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    eposta: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    ad: Mapped[str] = mapped_column(String(120))
    sifre_hash: Mapped[str] = mapped_column(String(255))
    rol: Mapped[str] = mapped_column(String(20), default="kullanici")  # yonetici | kullanici
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    son_giris: Mapped[datetime | None] = mapped_column(default=None)


class Oturum(Taban):
    __tablename__ = "oturumlar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kullanici_id: Mapped[int] = mapped_column(ForeignKey("kullanicilar.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)  # yalnızca SHA-256 özeti saklanır
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    son_kullanma: Mapped[datetime] = mapped_column()

    kullanici: Mapped[Kullanici] = relationship(lazy="joined")


class Agent(Taban):
    """Sesli agent: kişilik (düzenlenebilir talimat), açılış cümlesi, ses, model ve araç izinleri.
    Her kayıt bir sürüm oluşturur (AgentSurumu); eski sürüme dönülebilir."""

    __tablename__ = "agentlar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)  # panelde görünen ad
    aciklama: Mapped[str | None] = mapped_column(String(300), default=None)
    isim: Mapped[str] = mapped_column(String(40), default="SERA")  # kendini tanıtırken söylediği ad
    selamlama: Mapped[str] = mapped_column(Text)  # alarmsız görüşmenin açılış cümlesi
    kisilik: Mapped[str] = mapped_column(Text)  # düzenlenebilir talimat (sistem kuralları ayrıca eklenir)
    model: Mapped[str] = mapped_column(String(60), default="claude-haiku-5-5")
    ses: Mapped[str] = mapped_column(String(120), default="tr-TR-EmelNeural")  # k<kaynak>:<ses> ya da eski biçim
    hiz: Mapped[str | None] = mapped_column(String(10), default=None)  # ör. "1.05"
    stt: Mapped[str] = mapped_column(String(120), default="deepgram", server_default="deepgram")  # konuşma tanıma
    ses_yedek: Mapped[str | None] = mapped_column(String(120), default=None)  # ana ses hata verirse okuyan ses
    mcp_ops: Mapped[bool] = mapped_column(Boolean, default=True)
    mcp_purpleline: Mapped[bool] = mapped_column(Boolean, default=True)
    araclar: Mapped[list[Any] | None] = mapped_column(default=None)  # izinli araç adları; None = hepsi
    llm: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # yedek model, efor, azami token
    bilgi: Mapped[list[Any] | None] = mapped_column(default=None)  # kullandığı bilgi tabanları
    skiller: Mapped[list[Any] | None] = mapped_column(default=None)  # [{id, surum|None, yukleme}]
    alt_agentlar: Mapped[list[Any] | None] = mapped_column(default=None)  # devret / araç olarak agent'lar
    mcp: Mapped[list[Any] | None] = mapped_column(
        default=None
    )  # kullanılan MCP sunucu kimlikleri; None = hepsi
    guardlar: Mapped[list[Any] | None] = mapped_column(default=None)  # None = varsayılan guardlar
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    surum: Mapped[int] = mapped_column(Integer, default=1)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)
    guncelleyen_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))

    guncelleyen: Mapped[Kullanici | None] = relationship(lazy="joined")


class McpSunucusu(Taban):
    """Agent'ların araç aldığı MCP sunucusu. Gizli değerler (token, başlıklar) şifreli saklanır."""

    __tablename__ = "mcp_sunuculari"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)
    url: Mapped[str] = mapped_column(String(500))
    tasima: Mapped[str] = mapped_column(String(10), default="http")  # http (Streamable HTTP) | sse
    kimlik: Mapped[str] = mapped_column(String(10), default="bearer")  # yok | bearer | anahtar
    anahtar_basligi: Mapped[str | None] = mapped_column(String(80), default=None)  # API anahtarı başlığı
    gizli: Mapped[str | None] = mapped_column(Text, default=None)  # şifreli token / API anahtarı
    basliklar: Mapped[str | None] = mapped_column(Text, default=None)  # şifreli JSON: özel başlıklar
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    sira: Mapped[int] = mapped_column(Integer, default=10)  # aynı adlı araçta sonraki kazanır
    anahtar: Mapped[str | None] = mapped_column(String(20), default=None)  # ortamdan gelen: ops | purpleline
    araclar: Mapped[list[Any] | None] = mapped_column(default=None)  # son senkronda gelen araçlar
    arac_ayarlari: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # araç adı → ayarlar
    degisiklik: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # son senkronda yeni/silinen
    durum: Mapped[str] = mapped_column(String(12), default="bilinmiyor")  # bagli | hata | bilinmiyor
    hata: Mapped[str | None] = mapped_column(String(500), default=None)
    son_senkron: Mapped[datetime | None] = mapped_column(default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)


class Kanal(Taban):
    """SERA'nın görüşme yaptığı dış hat (şimdilik telefon: Twilio). Auth Token şifreli saklanır."""

    __tablename__ = "kanallar"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)
    tur: Mapped[str] = mapped_column(String(20), default="twilio")
    ayarlar: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # account_sid, numara, ...
    gizli: Mapped[str | None] = mapped_column(Text, default=None)  # şifreli Auth Token
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    anahtar: Mapped[str | None] = mapped_column(String(20), default=None)  # ortam: Coolify'dan aktarıldı
    durum: Mapped[str] = mapped_column(String(12), default="bilinmiyor")  # bagli | hata | bilinmiyor
    hata: Mapped[str | None] = mapped_column(String(500), default=None)
    bilgi: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # son testte hesap ve numaralar
    son_test: Mapped[datetime | None] = mapped_column(default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)


class YzKaynagi(Taban):
    """Yapay zekâ sağlayıcı hesabı (Azure Speech, Google Gemini, Deepgram, Anthropic). API anahtarı şifreli
    saklanır. katalog: agent'larda seçilebilir modeller / sesler; sozluk: seslendirme telaffuzu;
    terimler: konuşma tanımada öne çıkarılacak kelimeler."""

    __tablename__ = "yz_kaynaklari"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)
    tur: Mapped[str] = mapped_column(String(30))  # azure_speech | google_gemini | deepgram | anthropic
    ayarlar: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # bolge, tts_model, ...
    gizli: Mapped[str | None] = mapped_column(Text, default=None)  # şifreli API anahtarı
    katalog: Mapped[list[Any] | None] = mapped_column(default=None)  # [{tip, id, ad, stil?}]
    sozluk: Mapped[list[Any] | None] = mapped_column(default=None)  # [{yazim, okunus}]
    terimler: Mapped[list[Any] | None] = mapped_column(default=None)  # ["backend", ...]
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    anahtar: Mapped[str | None] = mapped_column(String(30), default=None)  # ortamdan aktarıldıysa değişken adı
    durum: Mapped[str] = mapped_column(String(12), default="bilinmiyor")  # bagli | hata | bilinmiyor
    hata: Mapped[str | None] = mapped_column(String(500), default=None)
    son_test: Mapped[datetime | None] = mapped_column(default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)
    guncelleyen_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))


class BilgiTabani(Taban):
    """Agent'ların aradığı bilgi tabanı (SSS, belgeler, web sayfaları); agent'lar arasında paylaşılır."""

    __tablename__ = "bilgi_tabanlari"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)
    aciklama: Mapped[str | None] = mapped_column(
        String(500), default=None
    )  # model "ne zaman kullanılır" diye okur
    sonuc_sayisi: Mapped[int] = mapped_column(Integer, default=4)
    claude_sirala: Mapped[bool] = mapped_column(Boolean, default=False)
    bulunamazsa: Mapped[str | None] = mapped_column(String(300), default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)


class BilgiKaynagi(Taban):
    """Bilgi tabanına eklenen tek bir kaynak: SSS maddesi, dosya, web sayfası ya da düz metin."""

    __tablename__ = "bilgi_kaynaklari"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    taban_id: Mapped[int] = mapped_column(ForeignKey("bilgi_tabanlari.id", ondelete="CASCADE"), index=True)
    tur: Mapped[str] = mapped_column(String(10))  # sss | dosya | url | metin
    ad: Mapped[str] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(1000), default=None)
    derinlik: Mapped[int] = mapped_column(
        Integer, default=0
    )  # web: aynı sitedeki bağlantılar kaç adım izlensin
    soru: Mapped[str | None] = mapped_column(Text, default=None)
    cevap: Mapped[str | None] = mapped_column(Text, default=None)
    ham_metin: Mapped[str | None] = mapped_column(
        Text, default=None
    )  # çıkarılan metin (yeniden işlemek için)
    sesli: Mapped[bool] = mapped_column(Boolean, default=False)  # seslendirmeye uygun hale getir (Claude)
    durum: Mapped[str] = mapped_column(String(12), default="isleniyor")  # isleniyor | hazir | hata
    hata: Mapped[str | None] = mapped_column(String(500), default=None)
    parca_sayisi: Mapped[int] = mapped_column(Integer, default=0)
    karakter: Mapped[int] = mapped_column(Integer, default=0)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)


class BilgiParcasi(Taban):
    """Aranabilir metin parçası. Postgres'te ayrıca `arama` (tsvector, GIN dizinli) sütunu vardır."""

    __tablename__ = "bilgi_parcalari"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kaynak_id: Mapped[int] = mapped_column(ForeignKey("bilgi_kaynaklari.id", ondelete="CASCADE"), index=True)
    taban_id: Mapped[int] = mapped_column(Integer, index=True)
    sira: Mapped[int] = mapped_column(Integer, default=0)
    baslik: Mapped[str | None] = mapped_column(String(300), default=None)
    metin: Mapped[str] = mapped_column(Text)
    sesli: Mapped[str | None] = mapped_column(Text, default=None)  # seslendirmeye uygun hali
    arama_metni: Mapped[str] = mapped_column(Text)  # Türkçe küçük harfe çevrilmiş başlık + metin


class Skill(Taban):
    """Yeniden kullanılabilir yetenek: talimat + gereken araçlar; her kayıt bir sürümdür."""

    __tablename__ = "skiller"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ad: Mapped[str] = mapped_column(String(80), unique=True)
    aciklama: Mapped[str] = mapped_column(String(500))  # model "ne zaman kullanılır" diye okur
    talimat: Mapped[str] = mapped_column(Text)
    araclar: Mapped[list[Any] | None] = mapped_column(default=None)  # gereken MCP araç adları
    girdiler: Mapped[list[Any] | None] = mapped_column(default=None)  # [{ad, aciklama}]
    ciktilar: Mapped[list[Any] | None] = mapped_column(default=None)  # [{ad, aciklama}]
    aktif: Mapped[bool] = mapped_column(Boolean, default=True)
    surum: Mapped[int] = mapped_column(Integer, default=1)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    guncelleme: Mapped[datetime] = mapped_column(default=simdi)
    guncelleyen_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))

    guncelleyen: Mapped[Kullanici | None] = relationship(lazy="joined")


class SkillSurumu(Taban):
    __tablename__ = "skill_surumleri"
    __table_args__ = (Index("ix_skill_surumleri_skill_surum", "skill_id", "surum", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    skill_id: Mapped[int] = mapped_column(ForeignKey("skiller.id", ondelete="CASCADE"))
    surum: Mapped[int] = mapped_column(Integer)
    icerik: Mapped[dict[str, Any]] = mapped_column()
    not_: Mapped[str | None] = mapped_column("not", String(300), default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    olusturan_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))

    olusturan: Mapped[Kullanici | None] = relationship(lazy="joined")


class AgentSurumu(Taban):
    """Bir agent'ın kaydedilmiş hali (geri almak ve hangi görüşmede ne konuştuğunu bilmek için)."""

    __tablename__ = "agent_surumleri"
    __table_args__ = (Index("ix_agent_surumleri_agent_surum", "agent_id", "surum", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agentlar.id", ondelete="CASCADE"))
    surum: Mapped[int] = mapped_column(Integer)
    icerik: Mapped[dict[str, Any]] = mapped_column()  # o anki düzenlenebilir alanlar
    not_: Mapped[str | None] = mapped_column("not", String(300), default=None)  # değişiklik notu
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    olusturan_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))

    olusturan: Mapped[Kullanici | None] = relationship(lazy="joined")


class Arama(Taban):
    __tablename__ = "aramalar"
    __table_args__ = (Index("ix_aramalar_olusturma", "olusturma"), Index("ix_aramalar_durum", "durum"))

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    kaynak: Mapped[str] = mapped_column(String(20))  # panel | api
    baslatan_id: Mapped[int | None] = mapped_column(ForeignKey("kullanicilar.id", ondelete="SET NULL"))
    telefon_maskeli: Mapped[str] = mapped_column(String(32))  # tam numara saklanmaz
    alarm: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    durum: Mapped[str] = mapped_column(String(24), default="araniyor")
    arama_sonucu: Mapped[str | None] = mapped_column(String(24), default=None)
    karar: Mapped[str | None] = mapped_column(String(24), default=None)
    twilio_sid: Mapped[str | None] = mapped_column(String(64), default=None)
    twilio_sure_sn: Mapped[int | None] = mapped_column(Integer, default=None)
    cevaplayan: Mapped[str | None] = mapped_column(String(32), default=None)
    olusturma: Mapped[datetime] = mapped_column(default=simdi)
    gorusme_baslangic: Mapped[datetime | None] = mapped_column(default=None)
    bitis: Mapped[datetime | None] = mapped_column(default=None)
    sure_sn: Mapped[int | None] = mapped_column(Integer, default=None)
    analiz: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    kullanilan_araclar: Mapped[list[Any] | None] = mapped_column(default=None)
    kullanim: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    maliyet: Mapped[dict[str, Any] | None] = mapped_column(default=None)
    dokum: Mapped[list[Any] | None] = mapped_column(default=None)
    hata: Mapped[str | None] = mapped_column(Text, default=None)
    # Kriz hattı (arıza toplantısı) daveti: SERA kişiyi arar, kabul ederse Twilio konferansına bağlar
    tur: Mapped[str] = mapped_column(String(20), default="alarm", server_default="alarm")  # alarm | kriz
    oda: Mapped[str | None] = mapped_column(String(80), default=None)  # konferans odası adı
    kriz: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # başlık, önem, özet, yönetici, rol
    # katılım durumu buraya bildirilir
    geri_bildirim_url: Mapped[str | None] = mapped_column(Text, default=None)
    # katildi | ayrildi | gelemiyor | ulasilamadi
    katilim: Mapped[str | None] = mapped_column(String(20), default=None)
    konferans_sid: Mapped[str | None] = mapped_column(String(64), default=None)
    # Görüşmeyi yapan agent ve o anki sürümü
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agentlar.id", ondelete="SET NULL"), default=None)
    agent_surum: Mapped[int | None] = mapped_column(Integer, default=None)
    denetim: Mapped[list[Any] | None] = mapped_column(default=None)  # guard olayları
    teknik_log: Mapped[list[Any] | None] = mapped_column(default=None)  # görüşmenin log satırları (cagri_log)
    kalite: Mapped[dict[str, Any] | None] = mapped_column(default=None)  # "Analiz et" sonucu (kalite.py)
    # Aramanın yapıldığı telefon kanalı (silinse de adı kalır)
    kanal_id: Mapped[int | None] = mapped_column(ForeignKey("kanallar.id", ondelete="SET NULL"), default=None)
    kanal_adi: Mapped[str | None] = mapped_column(String(80), default=None)

    baslatan: Mapped[Kullanici | None] = relationship(lazy="joined")
    agent: Mapped[Agent | None] = relationship(lazy="joined")


motor = create_async_engine(veritabani_adresi(), pool_pre_ping=True)
OturumYapici = async_sessionmaker(motor, expire_on_commit=False)


async def oturum_al() -> AsyncIterator[AsyncSession]:
    """FastAPI bağımlılığı: istek başına bir veritabanı oturumu."""
    async with OturumYapici() as s:
        yield s
