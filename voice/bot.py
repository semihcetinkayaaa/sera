"""SERA ses motoru — Türkçe sesli görüşme (tarayıcı ya da telefon).

Zincir:  ses → Deepgram (konuşma → yazı) → Claude (cevap) → Azure (yazı → ses) → ses

Tarayıcıdan denemek için (voice/ klasöründe):

    uv run bot.py -t webrtc

Sonra tarayıcıda http://localhost:7860 adresini açıp "Connect" butonuna basın.
Telefon (Twilio) görüşmeleri server.py üzerinden yürür; ikisi de buradaki run_bot'u kullanır.
"""

import asyncio
import os
import sys
import time
import wave
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import anthropic
from dotenv import load_dotenv
from loguru import logger
from mcp.client.session_group import StreamableHttpParameters
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    EndFrame,
    EndTaskFrame,
    ErrorFrame,
    Frame,
    FunctionCallResultProperties,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    OutputTransportMessageFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    AssistantTurnStoppedMessage,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
    UserTurnStoppedMessage,
)
from pipecat.processors.audio.audio_buffer_processor import AudioBufferProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.azure.tts import AzureHttpTTSService, AzureTTSService
from pipecat.services.google.tts import GeminiTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openai.stt import OpenAISTTService
from pipecat.services.openai.tts import OpenAITTSService
from pipecat.services.azure.stt import AzureSTTService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.mcp_service import MCPClient
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.turns.user_start import MinWordsUserTurnStartStrategy
from pipecat.turns.empty_user_turn import EmptyUserTurnConfig
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

import metrikler
from alt_agentler import Devirci
from analiz import gorusmeyi_degerlendir
from bilgi import arama_araci
from guardlar import CikisDenetimi, Denetci, GirisDenetimi
from maliyet import KullanimSayaci
from prompts import (
    TEST_ALARMI,
    alarm_selamlamasi,
    alarm_talimati,
    kriz_selamlamasi,
    kriz_talimati,
    sistem_talimati,
)
from skiller import sistem_bolumu, yukleme_araci

load_dotenv(override=True)


def windows_zamanlayicisini_hassaslastir() -> None:
    """Windows'ta zamanlayıcı varsayılan olarak ~15 ms adımlarla çalışır; 10 ms'lik ses paketleri
    düzensiz gönderilir ve ses cızırtılı/kesik duyulur. 1 ms hassasiyet bunu giderir (Linux'ta gerekmez)."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)


windows_zamanlayicisini_hassaslastir()

GEREKLI = ("DEEPGRAM_API_KEY", "ANTHROPIC_API_KEY", "AZURE_SPEECH_API_KEY")
MAI_MODELI = "mai-transcribe-2-streaming"


class MaiSTTService(AzureSTTService):
    """Azure MAI-Transcribe-2-Streaming (önizleme). Model 16 kHz ister (telefonun 8 kHz sesi yükseltilir);
    dil tr-TR sabitlenir, yoksa İngilizce terimleri duyunca cümlenin ortasında İngilizceye geçebiliyor."""

    def __init__(self, **kwargs):
        super().__init__(sample_rate=16000, settings=AzureSTTService.Settings(language=Language.TR_TR), **kwargs)
        self._speech_config.model = MAI_MODELI


GEMINI_TTS_MODELI = "gemini-3.8-flash-lite-tts"
YEDEK_SES = "tr-TR-EmelNeural"


def ses_sec(ses: str) -> str:
    """Kullanılacak ses. Gemini sesi seçili ama GEMINI_API_KEY yoksa görüşme Azure Emel ile sürer."""
    if ses.startswith("gemini:") and not ayar("GEMINI_API_KEY"):
        logger.warning("Gemini sesi seçili ama GEMINI_API_KEY ayarlı değil: Azure {} kullanılıyor", YEDEK_SES)
        return YEDEK_SES
    return ses


BOS_KESINTI_TALIMATI = (
    "Konuşman bir sesle kesildi ama kullanıcı bir kelime söylemedi; büyük ihtimalle hat gürültüsü ya da yankı. "
    "Özür dileme, duyamadığını söyleme, tekrar etmesini isteme. Yarım kalan cevabına kaldığın yerden kısaca devam et."
)


def soz_kesme_kelime(telefon: bool) -> int:
    """SERA'nın sözünü kesmek için gereken en az kelime. SOZ_KESME_KELIME boşsa telefonda 1, tarayıcıda 0."""
    deger = ayar("SOZ_KESME_KELIME")
    try:
        return max(0, int(deger)) if deger else (1 if telefon else 0)
    except ValueError:
        return 1 if telefon else 0


class YedekliGeminiTTS(GeminiTTSService):
    """Gemini bir cümlede hata verirse (ses gelmeden) o cümle Azure yedek sesiyle okunur; kişi sessizlik duymaz."""

    def __init__(self, *, yedek: dict | None = None, **kwargs):
        super().__init__(**kwargs)
        self._yedek = yedek

    async def _run_genai_tts(self, text: str, context_id: str):
        ses_geldi = False
        async for f in super()._run_genai_tts(text, context_id):
            if isinstance(f, ErrorFrame) and not ses_geldi and self._yedek:
                logger.warning("Gemini seslendirme hatası, cümle yedek sesle ({}) okunuyor: {}", self._yedek["ses"], f.error)
                try:
                    import kaynaklar

                    pcm = await kaynaklar.azure_sentezle(
                        self._yedek["anahtar"], self._yedek["bolge"], self._yedek["ses"],
                        kaynaklar.sozluk_uygula(text, self._yedek.get("sozluk")), self.sample_rate,
                    )
                    adim = self.sample_rate // 50 * 2  # 20 ms
                    for i in range(0, len(pcm), adim):
                        yield TTSAudioRawFrame(audio=pcm[i : i + adim], sample_rate=self.sample_rate, num_channels=1, context_id=context_id)
                    return
                except Exception as e:
                    logger.error("Yedek ses de okunamadı: {}", e)
            if isinstance(f, TTSAudioRawFrame):
                ses_geldi = True
            yield f


class OzelTTSService(OpenAITTSService):
    """OpenAI uyumlu kendi sunucumuzdaki seslendirme (/audio/speech, 24 kHz PCM). Pipecat'in OpenAI servisi yalnızca
    OpenAI'nin ses adlarını kabul eder; burada sunucunun kendi ses adları kullanılır ve ses hattın hızına çevrilir."""

    async def run_tts(self, text: str, context_id: str):
        from pipecat.audio.utils import create_stream_resampler

        yeniden = create_stream_resampler()
        try:
            async with self._client.audio.speech.with_streaming_response.create(
                input=text, model=self._settings.model, voice=self._settings.voice, response_format="pcm"
            ) as r:
                if r.status_code != 200:
                    yield ErrorFrame(error=f"Özel sunucu seslendirme hatası (HTTP {r.status_code}): {(await r.text())[:200]}")
                    return
                await self.start_tts_usage_metrics(text)
                kalan = b""
                async for parca in r.iter_bytes(self.chunk_size):
                    parca = kalan + parca
                    kalan = parca[len(parca) // 2 * 2 :]  # 16 bit örnek ortadan bölünmesin
                    parca = parca[: len(parca) // 2 * 2]
                    if parca[:4] == b"RIFF":
                        parca = parca[44:]
                    if not parca:
                        continue
                    await self.stop_ttfb_metrics()
                    ses = await yeniden.resample(parca, 24000, self.sample_rate)
                    if ses:
                        yield TTSAudioRawFrame(ses, self.sample_rate, 1, context_id=context_id)
        except Exception as e:
            yield ErrorFrame(error=f"Özel sunucu seslendirme hatası: {e}")


def tts_ayari_coz(agent: dict) -> dict:
    """Görüşmenin seslendirme ayarı: YZ Kaynakları'ndan (agent["_kaynak"]) ya da eski ortam değişkenlerinden."""
    if tk := (agent.get("_kaynak") or {}).get("tts"):
        return tk
    ses = agent.get("ses") or YEDEK_SES
    if ses.startswith("k") and ":" in ses:  # kaynak biçimi ama kaynak çözülemedi (ör. yerel deneme)
        logger.warning("Ses kaynağı çözülemedi ({}): Azure {} kullanılıyor", ses, YEDEK_SES)
        ses = YEDEK_SES
    ses = ses_sec(ses)
    if ses.startswith("gemini:"):
        return {"tur": "gemini", "anahtar": ayar("GEMINI_API_KEY"), "model": GEMINI_TTS_MODELI,
                "ses": ses.split(":", 1)[1], "sozluk": []}
    return {"tur": "azure", "anahtar": ayar("AZURE_SPEECH_API_KEY"),
            "bolge": ayar("AZURE_SPEECH_REGION", "germanywestcentral"), "ses": ses, "sozluk": []}


def stt_ayari_coz(agent: dict) -> dict:
    """Görüşmenin konuşma tanıma ayarı: YZ Kaynakları'ndan ya da eski ortam değişkenlerinden."""
    if sk := (agent.get("_kaynak") or {}).get("stt"):
        return sk
    if stt_sec(agent) == "azure_mai":
        return {"tur": "azure_mai", "anahtar": ayar("AZURE_STT_KEY"), "bolge": ayar("AZURE_STT_REGION"),
                "model": MAI_MODELI, "terimler": []}
    return {"tur": "deepgram", "anahtar": ayar("DEEPGRAM_API_KEY"),
            "model": ayar("DEEPGRAM_MODEL", "nova-3-general"), "terimler": []}


def stt_sec(agent: dict) -> str:
    """Agent'ın konuşma tanıma servisi. Azure MAI seçili ama anahtarı yoksa görüşme Deepgram ile sürer."""
    if agent.get("stt") == "azure_mai":
        if ayar("AZURE_STT_KEY") and ayar("AZURE_STT_REGION"):
            return "azure_mai"
        logger.warning("Azure MAI seçili ama AZURE_STT_KEY / AZURE_STT_REGION ayarlı değil: Deepgram kullanılıyor")
    return "deepgram"


def ayar(ad: str, varsayilan: str | None = None) -> str:
    deger = (os.getenv(ad) or "").strip()
    return deger or (varsayilan or "")


def anahtarlari_kontrol_et() -> None:
    eksik = [ad for ad in GEREKLI if not ayar(ad)]
    if eksik:
        logger.error(
            "Eksik ayar: {}. voice/.env dosyasını .env.example'dan kopyalayıp doldurun.", ", ".join(eksik)
        )
        sys.exit(1)


async def _mcp_araclari(ad: str, url: str, token: str) -> list:
    """Bir MCP sunucusunun araçları; bağlanamazsa boş liste (görüşme düşmez)."""
    try:
        mcp = MCPClient(
            server_params=StreamableHttpParameters(
                url=url, headers={"Authorization": f"Bearer {token}"}, timeout=15
            )
        )
        araclar = (await mcp.tools()).standard_tools
        logger.info("MCP {} bağlandı: {} araç ({})", ad, len(araclar), ", ".join(f.name for f in araclar))
        return list(araclar)
    except Exception as e:
        logger.error("MCP {} bağlanamadı, onsuz devam ediliyor: {}", ad, e)
        return []


async def araclari_baglan(agent: dict | None = None) -> ToolsSchema | None:
    """MCP sunucularının araçlarını toplar:
    - ops-mcp (MCP_URL / MCP_TOKEN): satış, ödeme, sistem sağlığı, hatalar...
    - Purpleline MCP (PURPLELINE_MCP_URL / PURPLELINE_MCP_TOKEN): nöbet, alarm geçmişi, arıza süreçleri;
      anahtarın izni varsa nöbet devretme, arıza açma, kriz hattına çağırma.
    Aynı adlı araç iki sunucuda varsa Purpleline'ınki kullanılır (nöbetin asıl kaynağı)."""
    agent = agent or {}
    izinli = set(agent["araclar"]) if agent.get("araclar") is not None else None  # None: hepsi
    if "_mcp" in agent:  # panelde tanımlı MCP sunucuları (sunucu görüşme başında çözer)
        from mcp_yonetimi import gorusme_araclari

        semalar = await gorusme_araclari(agent["_mcp"], izinli)
        if not semalar:
            logger.warning("Bu agent için kullanılabilir MCP aracı yok: araçsız konuşulacak")
            return None
        return ToolsSchema(standard_tools=semalar)
    # Panel kaydı yoksa (yerel geliştirme): ortam değişkenlerindeki sunucular
    sunucular = [
        ("ops", ayar("MCP_URL"), ayar("MCP_TOKEN"), agent.get("mcp_ops", True)),
        (
            "purpleline",
            ayar("PURPLELINE_MCP_URL"),
            ayar("PURPLELINE_MCP_TOKEN"),
            agent.get("mcp_purpleline", True),
        ),
    ]
    birlesik: dict[str, Any] = {}
    for ad, url, token, acik in sunucular:
        if url and token and acik:
            for arac in await _mcp_araclari(ad, url, token):
                if izinli is None or arac.name in izinli:
                    birlesik[arac.name] = arac  # sonraki (Purpleline) aynı adı ezer
    if not birlesik:
        logger.warning("Hiçbir MCP sunucusu ayarlı/erişilebilir değil: SERA araçsız konuşacak")
        return None
    return ToolsSchema(standard_tools=list(birlesik.values()))


REDDE_YEDEKLI = ("claude-opus-5-5", "claude-sonnet-5-5")  # güvenlik reddinde sunucu tarafı yedek
REDDE_YEDEK_BETA = "server-side-fallback-2026-07-01"
BAGLAM_BETA = "thinking-binding-controls-2026-08-01"


class YedekliAnthropicLLM(AnthropicLLMService):
    """Ana model hata verirse (aşırı yük, sunucu hatası, bağlantı) isteği yedek modelle yeniden gönderir.
    Opus/Sonnet 5.5'te güvenlik sınıflandırıcısı nadiren reddederse API isteği kendisi uygun modelle
    yeniden çalıştırır (server-side fallback)."""

    def __init__(self, *args, yedek_model: str | None = None, denetci: Denetci | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self._yedek = yedek_model
        self._denetci = denetci
        self._ana_bozuk = False  # ana model bir kez hata verdiyse görüşmenin geri kalanı yedekle sürer
        self.esnek_baglam = False  # devirde sistem talimatı değişti: eski düşünme blokları atılabilir

    @staticmethod
    def _baglami_esnet(params: dict) -> dict:
        """Düşünme blokları sistem talimatına bağlı: talimat değişince (devir) uyuşmayanları API atar."""
        dusunme = params.get("thinking") or {"type": "adaptive"}
        if dusunme.get("type") not in ("adaptive", "enabled"):
            return params  # between_tools / disabled: ek alan kabul etmez
        return {
            **params,
            "thinking": {**dusunme, "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
            "betas": [*params.get("betas", []), BAGLAM_BETA],
        }

    def _yedege_cevir(self, params: dict) -> dict:
        # Ana modele özgü düşünme ayarı yedekte geçersiz olabilir: yalnızca efor taşınır
        yedek = {k: v for k, v in params.items() if k not in ("thinking", "fallbacks")}
        yedek["model"] = self._yedek
        yedek["betas"] = [b for b in params.get("betas", []) if b != REDDE_YEDEK_BETA]
        yedek["output_config"] = {**params.get("output_config", {})}
        yedek["output_config"].setdefault("effort", "low")
        return self._redde_yedek(yedek)

    @staticmethod
    def _redde_yedek(params: dict) -> dict:
        if params.get("model") in REDDE_YEDEKLI:
            params = {**params, "betas": [*params.get("betas", []), REDDE_YEDEK_BETA], "fallbacks": "default"}
        return params

    async def _create_message_stream(self, api_call, params):
        params = self._redde_yedek(params)
        if self.esnek_baglam:
            params = self._baglami_esnet(params)
        if self._ana_bozuk and self._yedek:
            return await super()._create_message_stream(api_call, self._yedege_cevir(params))
        try:
            return await super()._create_message_stream(api_call, params)
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            durum = getattr(e, "status_code", None)
            gecici = durum is None or durum >= 500 or durum == 429
            if not self._yedek or self._yedek == params.get("model") or not gecici:
                raise
            logger.warning(
                "Model {} hata verdi ({}), yedek {} deneniyor", params.get("model"), durum or e, self._yedek
            )
            if self._denetci:
                self._denetci.sistem_olayi(
                    "yedek_model",
                    "Yedek model",
                    f"{params.get('model')} hata verdi ({durum or type(e).__name__}); "
                    f"{self._yedek} kullanıldı",
                )
            self._ana_bozuk = True
            return await super()._create_message_stream(api_call, self._yedege_cevir(params))


class KonusanIzleyici(FrameProcessor):
    """Devirli görüşmelerde: her cevabın metnini, cevap başladığı anda konuşan agent'ın adıyla kaydeder."""

    def __init__(self, aktif_ad: Callable[[], str], kayit: list):
        super().__init__()
        self._aktif_ad, self._kayit = aktif_ad, kayit
        self._ad, self._metin = None, ""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMFullResponseStartFrame):
            self._ad, self._metin = self._aktif_ad(), ""
        elif isinstance(frame, LLMTextFrame):
            self._metin += frame.text
        elif isinstance(frame, LLMFullResponseEndFrame) and self._metin.strip():
            self._kayit.append([self._metin.strip(), self._ad or self._aktif_ad(), False])
            self._metin = ""
        elif isinstance(frame, TTSSpeakFrame) and getattr(frame, "_konusan", None):
            self._kayit.append([frame.text.strip(), frame._konusan, False])
        await self.push_frame(frame, direction)


class MetinYayini(FrameProcessor):
    """Yazılı testte cevabı akarken istemciye gönderir ve biten cevabı canlı dökümüne yazar."""

    def __init__(self, yaz: Callable[[str, str], None]):
        super().__init__()
        self._yaz = yaz
        self._metin = ""

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, LLMTextFrame) and frame.text:
            self._metin += frame.text
            await self.push_frame(OutputTransportMessageFrame(message={"tur": "parca", "metin": frame.text}))
        elif isinstance(frame, LLMFullResponseEndFrame):
            if self._metin.strip():
                self._yaz("SERA", self._metin)
            self._metin = ""
            await self.push_frame(OutputTransportMessageFrame(message={"tur": "son"}))
        elif isinstance(frame, TTSSpeakFrame) and frame.text.strip():
            self._yaz("SERA", frame.text)
            await self.push_frame(OutputTransportMessageFrame(message={"tur": "parca", "metin": frame.text}))
            await self.push_frame(OutputTransportMessageFrame(message={"tur": "son"}))


async def gorusmeyi_bitir(params: FunctionCallParams) -> None:
    """SERA veda ettikten sonra görüşmeyi kapatır (telefonda hat da kapanır). Kuyruktaki ses önce çalınır."""
    logger.info("📴 SERA görüşmeyi kapatıyor")
    await params.result_callback(
        {"durum": "görüşme kapatılıyor"}, properties=FunctionCallResultProperties(run_llm=False)
    )
    await params.llm.push_frame(EndTaskFrame(), FrameDirection.UPSTREAM)


BITIR_ARACI = FunctionSchema(
    name="gorusmeyi_bitir",
    description=(
        "Görüşmeyi sonlandırır ve hattı kapatır. Yalnızca veda cümleni söyledikten sonra çağır: "
        "kullanıcı yedeğin aranmasını istediğinde, vedalaştığında ya da konuşacak bir şey kalmadığında. "
        "Alarm üstlenildi diye hemen çağırma: önce önerilerini ver ve başka isteği olup olmadığını sor."
    ),
    properties={},
    required=[],
    handler=gorusmeyi_bitir,
)


def kriz_araclari(durum: dict) -> list[FunctionSchema]:
    """Kriz hattı daveti araçları. Sonuç `durum` sözlüğüne yazılır; sunucu çağrıyı buna göre
    konferansa bağlar."""

    async def hatta_bagla(params: FunctionCallParams) -> None:
        logger.info("🔗 Kişi kriz hattına bağlanıyor")
        durum["baglan"] = True
        await params.result_callback(
            {"durum": "bağlanıyor"}, properties=FunctionCallResultProperties(run_llm=False)
        )
        # Söylenen son cümle çalındıktan sonra görüşme biter; telefon kapanmaz, Twilio kişiyi konferansa alır
        await params.llm.push_frame(EndTaskFrame(), FrameDirection.UPSTREAM)

    async def katilamiyor(params: FunctionCallParams) -> None:
        durum["neden"] = str(params.arguments.get("neden") or "").strip()[:300] or "katılamıyor"
        logger.info("🚫 Kriz hattına katılamıyor: {}", durum["neden"])
        await params.result_callback({"kaydedildi": True})

    return [
        FunctionSchema(
            name="kriz_hattina_bagla",
            description="Kişi kabul ettiğinde onu kriz hattına (arıza ekibinin telefon konferansına) bağlar.",
            properties={},
            required=[],
            handler=hatta_bagla,
        ),
        FunctionSchema(
            name="katilamiyor",
            description="Kişi kriz hattına katılamıyorsa nedenini ve ne zaman katılabileceğini kaydeder.",
            properties={
                "neden": {
                    "type": "string",
                    "description": "Kısa gerekçe, ör. 'yolda, 20 dakika sonra katılabilir'",
                }
            },
            required=["neden"],
            handler=katilamiyor,
        ),
    ]


def gorusme_alarmi(runner_args: RunnerArguments) -> dict | None:
    """Görüşmenin alarmı: istek gövdesindeki "alarm" alanı ya da SERA_TEST_ALARM=1 ile test alarmı."""
    govde = runner_args.body if isinstance(runner_args.body, dict) else {}
    alarm = govde.get("alarm")
    if isinstance(alarm, dict) and alarm.get("ad"):
        return alarm
    return dict(TEST_ALARMI) if ayar("SERA_TEST_ALARM") == "1" else None


async def run_bot(transport: BaseTransport, **kwargs: Any) -> dict | None:
    """Görüşmeyi yürütür; görüşmenin bütün log satırları kimliğiyle etiketlenir (cagri_log, kalite analizi)."""
    with logger.contextualize(gorusme=kwargs.get("oturum")):
        return await _run_bot(transport, **kwargs)


async def _run_bot(
    transport: BaseTransport,
    *,
    alarm: dict | None,
    oturum: str | None,
    kanal: str = "webrtc",
    handle_sigint: bool = False,
    webhook: bool = True,
    olay: Callable[[str, str], None] | None = None,
    kriz: dict | None = None,
    kriz_durum: dict | None = None,
    agent: dict | None = None,
    denetim_olay: Callable[[dict], None] | None = None,
) -> dict | None:
    """Bir görüşmeyi baştan sona yürütür; bitince analiz kaydını döndürür.

    kanal: "webrtc" (tarayıcı; selamlama istemci hazır olunca), "telefon" (Twilio; 8 kHz ses,
    selamlama hat bağlanınca), "web" (panelden tarayıcı sesi) ya da "metin" (yazılı test: ses yok).
    olay: görüşme sürerken her konuşma satırı için çağrılır (konusan, metin) — canlı döküm için.
    """

    etiketler: list[tuple[str, str]] = []  # (metin, agent adı): dökümde hangi satırı hangi agent söyledi
    konusma_etiketleri: list[list] = []  # [metin, agent adı, kullanıldı]: cevap başladığında kim konuşuyordu

    def konusan_bul(metin: str) -> str:
        m = metin.strip()
        for e in konusma_etiketleri:
            if not e[2] and e[0] and (e[0] == m or e[0] in m or m in e[0]):
                e[2] = True
                return e[1]
        return devirci.aktif_ad if devirci else agent["ad"]

    def yaz(konusan: str, metin: str) -> None:
        if olay and (metin or "").strip():
            try:
                if konusan == "SERA":
                    ad = konusan_bul(metin) if devirci else agent["ad"]
                    etiketler.append((metin.strip(), ad))
                    olay(konusan, metin.strip(), ad)
                    return
                olay(konusan, metin.strip())
            except Exception as e:  # canlı döküm görüşmeyi asla bozmasın
                logger.warning("Canlı döküm yazılamadı: {}", e)

    if agent is None:
        from agentler import kod_varsayilani

        agent = kod_varsayilani()
    devirci: Devirci | None = None
    telefon = kanal == "telefon"
    metin_modu = kanal == "metin"  # yazılı test: konuşma tanıma ve seslendirme yok
    # Tarayıcı paneli (RTVI istemcisi yok) ve telefon: selamlama bağlantı kurulunca yapılır
    baglaninca_selamla = kanal in ("telefon", "web", "metin")
    logger.info(
        "Görüşme başlıyor (agent: {} s{}, kanal: {}, model: {}, {})",
        agent["ad"],
        agent.get("surum") or "-",
        kanal,
        agent["model"],
        f"alarm: {alarm['ad']}" if alarm else "alarm yok",
    )
    baslangic: float | None = None

    sk = stt_ayari_coz(agent)
    stt_turu = sk["tur"]
    if metin_modu:
        stt = None
    elif stt_turu == "openai":
        logger.info("Konuşma tanıma: özel sunucu {} · {} (cümle cümle)", sk["model"], sk.get("kaynak"))
        stt = OpenAISTTService(
            api_key=sk["anahtar"], base_url=sk["base_url"], model=sk["model"], language=Language.TR,
            **({"prompt": ", ".join(sk["terimler"])} if sk.get("terimler") else {}),
        )
    elif stt_turu == "azure_mai":
        logger.info("Konuşma tanıma: Azure {} ({}){}", MAI_MODELI, sk["bolge"], f" · {sk['kaynak']}" if sk.get("kaynak") else "")
        stt = MaiSTTService(api_key=sk["anahtar"], region=sk["bolge"])
    else:
        logger.info("Konuşma tanıma: Deepgram {}{}{}", sk["model"], f" · {sk['kaynak']}" if sk.get("kaynak") else "",
                    f" · {len(sk['terimler'])} terim" if sk.get("terimler") else "")
        stt = DeepgramSTTService(
            api_key=sk["anahtar"],
            settings=DeepgramSTTService.Settings(
                model=sk["model"],
                language=Language.TR,
                # Öne çıkarılacak terimler (YZ Kaynakları → Deepgram → Terimler): "backend", "deploy" ...
                **({"keyterm": sk["terimler"]} if sk.get("terimler") else {}),
            ),
        )

    # Guardlar ve model ayarları (agent ekranından)
    denetci = Denetci(agent.get("guardlar"), olay=denetim_olay)
    llm_ayari = agent.get("llm") or {}
    ek_ayarlar: dict[str, Any] = {}
    if llm_ayari.get("efor"):
        ek_ayarlar["effort"] = llm_ayari["efor"]
    if llm_ayari.get("max_token"):
        ek_ayarlar["max_tokens"] = int(llm_ayari["max_token"])

    def agent_talimati(ag: dict) -> str:
        return (
            sistem_talimati(ag["kisilik"])
            + sistem_bolumu(ag.get("_skiller") or [])
            + (kriz_talimati(kriz) if kriz else alarm_talimati(alarm) if alarm else "")
        )

    ozel_llm = (agent.get("_kaynak") or {}).get("llm_ozel")

    def devir_llm_ayari(ag: dict, talimat: str) -> AnthropicLLMService.Settings:
        """Devirde LLM'e uygulanacak ayar farkı: model, talimat ve (varsa) efor / azami token."""
        if ozel_llm:  # özel sunucu: alt agent aynı sunucunun modeliyle konuşur; yalnızca talimat değişir
            o2 = (ag.get("_kaynak") or {}).get("llm_ozel")
            ayni = o2 and o2["base_url"] == ozel_llm["base_url"]
            return OpenAILLMService.Settings(system_instruction=talimat, **({"model": o2["model"]} if ayni else {}))
        la = ag.get("llm") or {}
        return AnthropicLLMService.Settings(
            model=ag["model"],
            system_instruction=talimat,
            **({"effort": la["efor"]} if la.get("efor") else {}),
            **({"max_tokens": int(la["max_token"])} if la.get("max_token") else {}),
        )

    if ozel_llm:
        logger.info("Dil modeli: özel sunucu {} · {}", ozel_llm["model"], ozel_llm["kaynak"])
    llm = OpenAILLMService(
        api_key=ozel_llm["anahtar"], base_url=ozel_llm["base_url"],
        settings=OpenAILLMService.Settings(
            model=ozel_llm["model"], system_instruction=agent_talimati(agent),
            **({"max_tokens": int(llm_ayari["max_token"])} if llm_ayari.get("max_token") else {}),
        ),
    ) if ozel_llm else YedekliAnthropicLLM(
        api_key=(agent.get("_kaynak") or {}).get("llm_anahtar") or ayar("ANTHROPIC_API_KEY"),
        settings=AnthropicLLMService.Settings(
            model=agent["model"],
            system_instruction=agent_talimati(agent),
            **ek_ayarlar,
        ),
        yedek_model=llm_ayari.get("yedek_model"),
        denetci=denetci,
    )
    if denetci.guardlar:
        logger.info("Guardlar: {}", ", ".join(g["tur"] + "/" + g["aksiyon"] for g in denetci.guardlar))

    # akis: ses üretilirken çalınmaya başlar, cümleler arasında boşluk kalmaz (önerilen)
    # http: her cümle ayrı ayrı, tamamı üretildikten sonra çalınır (cümle aralarında kısa duraklar olur)
    tts_modu = ayar("AZURE_TTS_MODU", "akis").lower()
    tts_sinifi = AzureHttpTTSService if tts_modu == "http" else AzureTTSService
    tk = tts_ayari_coz(agent)
    ses, gemini, ozel_tts = tk["ses"], tk["tur"] == "gemini", tk["tur"] == "openai"
    tts_yedek = (agent.get("_kaynak") or {}).get("tts_yedek") if gemini else None
    if gemini:
        logger.info("Seslendirme: Google {} / {}{}{}", tk["model"], ses, f" · {tk['kaynak']}" if tk.get("kaynak") else "",
                    f" · yedek: {tts_yedek['ses']}" if tts_yedek else "")
    elif not ozel_tts:
        logger.info("Seslendirme: {} ({}){}", ses, "http, cümle cümle" if tts_modu == "http" else "akış",
                    f" · {tk['kaynak']}" if tk.get("kaynak") else "")

    async def telaffuz(metin: str, _tur: Any) -> str:
        # Yalnızca sese uygulanır; döküm ve bağlam yazıldığı gibi kalır (YZ Kaynakları → Telaffuz sözlüğü)
        import kaynaklar

        return kaynaklar.sozluk_uygula(metin, tk.get("sozluk"))

    donusumler = {"text_transforms": [("*", telaffuz)]} if tk.get("sozluk") else {}
    if ozel_tts:
        logger.info("Seslendirme: özel sunucu {} / {} · {}", tk["model"], ses, tk.get("kaynak"))
    tts = (
        None
        if metin_modu
        else OzelTTSService(
            api_key=tk["anahtar"], base_url=tk["base_url"],
            settings=OpenAITTSService.Settings(model=tk["model"], voice=ses), **donusumler,
        )
        if ozel_tts
        else YedekliGeminiTTS(
            api_key=tk["anahtar"],
            yedek=tts_yedek,
            settings=GeminiTTSService.Settings(
                model=tk["model"], voice=ses, language=Language.TR_TR
            ),
            **donusumler,
        )
        if gemini
        else tts_sinifi(
            api_key=tk["anahtar"],
            region=tk["bolge"],
            **donusumler,
            settings=tts_sinifi.Settings(
                voice=ses,
                language=Language.TR_TR,
                # Çok dilli HD sesler (ör. en-US-Ava:DragonHDLatestNeural) dili metinden tahmin eder:
                # Türkçe konuşmaları için dil sabitlenir. tr-TR sesleri için gerekmez.
                force_locale=not ses.startswith("tr-TR"),
                # Konuşma hızı (ör. "1.05" ya da "+5%"); boşsa sesin kendi hızı
                rate=agent.get("hiz") or None,
            ),
        )
    )

    async def agent_araclari(ag: dict) -> list:
        mcp = await araclari_baglan(ag)
        liste = [
            *(mcp.standard_tools if mcp else []),
            BITIR_ARACI,
            *(kriz_araclari(kriz_durum if kriz_durum is not None else {}) if kriz else []),
        ]
        if ag.get("_bilgi"):
            liste.append(
                arama_araci(
                    ag["_bilgi"], olay=lambda t, a, ay: denetci.sistem_olayi(t, a, ay, "arama", "arandı")
                )
            )
        skill_araci = yukleme_araci(
            ag.get("_skiller") or [],
            olay=lambda t, a, ay: denetci.sistem_olayi(t, a, ay, "skill", "yüklendi"),
        )
        if skill_araci:
            liste.append(skill_araci)
        return liste

    alt = agent.get("_alt") or []
    # Ana agent ve alt agent'ların araçları birlikte hazırlanır: devir anında bağlantı beklenmez
    hazirlanan = await asyncio.gather(agent_araclari(agent), *(agent_araclari(h["agent"]) for h in alt))
    ana_araclari, hedef_araclari = hazirlanan[0], hazirlanan[1:]
    tum_semalar = [f for liste in hazirlanan for f in liste]
    context = LLMContext()
    if alt:
        devirci = Devirci(
            ana=agent,
            hedefler=[{**h, "araclar": a} for h, a in zip(alt, hedef_araclari, strict=True)],
            llm=llm,
            llm_ayari=devir_llm_ayari,
            tts=tts,
            tts_ayari=lambda ag: (
                # Ses yalnızca aynı sağlayıcı hesabı içinde değiştirilebilir (Azure ↔ Gemini geçişi yok)
                None
                if (t2 := tts_ayari_coz(ag))["tur"] != tk["tur"] or t2.get("anahtar") != tk.get("anahtar")
                else OpenAITTSService.Settings(voice=t2["ses"])
                if ozel_tts
                else GeminiTTSService.Settings(voice=t2["ses"])
                if gemini
                else tts_sinifi.Settings(voice=t2["ses"], force_locale=not t2["ses"].startswith("tr-TR"))
            ),
            context=context,
            talimat=agent_talimati,
            olay=lambda t, a, ay: denetci.sistem_olayi(t, a, ay, "agent", "devreye girdi"),
        )
        ana_araclari = ana_araclari + devirci.araclar()
        devirci.ana_araclari = ana_araclari
        logger.info(
            "Alt agent'lar: {}", ", ".join(f"{h['agent']['ad']} ({h['baglanti']['mod']})" for h in alt)
        )
    araclar = ToolsSchema(standard_tools=ana_araclari)
    context.set_tools(araclar)

    @llm.event_handler("on_function_calls_started")
    async def on_function_calls_started(service, function_calls):
        for cagri in function_calls:
            logger.info("🔧 Araç: {} {}", cagri.function_name, cagri.arguments or "")
            yaz("Araç çağrısı", cagri.function_name)

    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=None if metin_modu else SileroVADAnalyzer(),
            # SERA konuşurken sözünü kesmek için en az bu kadar tanınmış kelime gerekir (SOZ_KESME_KELIME).
            # Telefonda varsayılan 1: gürültü, nefes, hoparlör yankısı kelimeye dönüşmediği için SERA'yı kesmez
            # (yalnızca ses algılama bunları konuşma sanıp SERA'yı susturuyordu). Tarayıcıda varsayılan 0 (kapalı).
            # Açılış cümlesi zaten kesilemez (aşağıda selamla()).
            **(
                {"user_turn_strategies": UserTurnStrategies(start=[MinWordsUserTurnStartStrategy(min_words=soz_kesme)])}
                if (soz_kesme := soz_kesme_kelime(telefon)) > 0
                else {}
            ),
            # Kesinti olup kelime çıkmadıysa (gürültü) özür dileyip tekrar sordurmasın: kaldığı yerden sürsün
            empty_user_turn=EmptyUserTurnConfig(interrupted_prompt=BOS_KESINTI_TALIMATI),
            # Sıra kullanıcıdayken bu kadar saniye sessiz kalırsa on_user_turn_idle tetiklenir
            user_idle_timeout=0 if metin_modu else float(ayar("SESSIZLIK_SN", "12")),
        ),
    )

    # İsteğe bağlı ses kaydı (SES_KAYDI=1): SERA'nın ürettiği ses ve kullanıcının sesi ayrı WAV dosyalarına.
    # Teşhis için: kayıttaki SERA sesi temizse cızırtı üretimde değil, iletimde/çalmada demektir.
    kayit = AudioBufferProcessor(auto_start_recording=True) if ayar("SES_KAYDI") == "1" else None
    if kayit:

        @kayit.event_handler("on_track_audio_data")
        async def on_track_audio_data(processor, kullanici: bytes, sera: bytes, sample_rate: int, kanal: int):
            klasor = Path(__file__).parent / "recordings"
            klasor.mkdir(exist_ok=True)
            zaman = datetime.now().strftime("%Y%m%d-%H%M%S")
            for ad, ses in (("sera", sera), ("kullanici", kullanici)):
                if ses:
                    dosya = klasor / f"{zaman}-{ad}.wav"
                    with wave.open(str(dosya), "wb") as wf:
                        wf.setnchannels(1)
                        wf.setsampwidth(2)
                        wf.setframerate(sample_rate)
                        wf.writeframes(ses)
                    logger.info("Ses kaydı: {}", dosya)

    pipeline = Pipeline(
        [
            transport.input(),
            *([] if metin_modu else [stt]),
            GirisDenetimi(denetci, yaz=yaz, metin_modu=metin_modu, baglam=context),
            user_aggregator,
            llm,
            CikisDenetimi(denetci),
            *(
                [KonusanIzleyici(lambda: devirci.aktif_ad if devirci else agent["ad"], konusma_etiketleri)]
                if agent.get("_alt")
                else []
            ),
            *([MetinYayini(yaz)] if metin_modu else [tts]),
            transport.output(),
            *([kayit] if kayit else []),
            assistant_aggregator,
        ]
    )

    # Gecikme ölçümü: kullanıcı sustuktan SERA konuşmaya başlayana kadar geçen süre
    gecikme = UserBotLatencyObserver()
    sayac = KullanimSayaci()  # token, ses süresi, karakter → maliyet
    sayac.stt_turu = None if metin_modu else stt_turu
    sayac.tts_turu = "gemini" if gemini else "ozel" if ozel_tts else "azure"

    @gecikme.event_handler("on_latency_measured")
    async def on_latency_measured(observer, saniye: float):
        logger.info("⏱  Cevap gecikmesi: {:.0f} ms", saniye * 1000)
        metrikler.cevap_gecikmesi(kanal, saniye)

    @gecikme.event_handler("on_latency_breakdown")
    async def on_latency_breakdown(observer, breakdown):
        for satir in breakdown.turn_contribution_lines():
            logger.info("   {}", satir)

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
            # Telefon hattı 8 kHz taşır; baştan 8 kHz üretmek gereksiz dönüştürmeyi önler
            **({"audio_in_sample_rate": 8000, "audio_out_sample_rate": 8000} if telefon else {}),
        ),
        observers=[gecikme, sayac],
    )
    runner = WorkerRunner(handle_sigint=handle_sigint)
    await runner.add_workers(worker)

    async def selamla():
        # Metin bağlama doğrudan eklenir: kullanıcı selamlamanın sözünü kesse de (alarm okunurken
        # "tamam bakıyorum" demek gibi) döküm ve model alarmın okunduğunu bilir
        if kriz:
            metin = kriz_selamlamasi(kriz, (alarm or {}).get("kisi_adi"), agent["isim"])
        else:
            metin = alarm_selamlamasi(alarm, agent["isim"]) if alarm else agent["selamlama"]
        context.add_message({"role": "assistant", "content": metin})
        yaz("SERA", metin)
        if metin_modu:
            return
        # Açılış (alarm / arıza okuması) kesilemez: telefonu açarken söylenen "alo?" ya da bir gürültü
        # okumayı yarıda bırakmasın. Bu sırada söylenenler kaybolmaz; okuma bitince cevaplanır.
        acilis = TTSSpeakFrame(metin, append_to_context=False)
        acilis.interruptible = False
        await worker.queue_frames([acilis])

    @worker.rtvi.event_handler("on_client_ready")
    async def on_client_ready(rtvi):
        if not baglaninca_selamla:
            await selamla()

    async def sure_siniri():
        # Unutulan / takılan görüşmeler sonsuza kadar açık kalmasın (telefonda dakika ücreti işler)
        await asyncio.sleep(int(ayar("MAKS_GORUSME_SN", "600")))
        logger.warning("Görüşme azami süreye ulaştı, kapatılıyor")
        await worker.queue_frames([EndFrame()])

    sinir_gorevi: asyncio.Task | None = None

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        nonlocal baslangic, sinir_gorevi
        baslangic = time.time()
        sinir_gorevi = asyncio.create_task(sure_siniri())
        logger.info("{} bağlandı", "Telefon hattı" if telefon else "Tarayıcı")
        if baglaninca_selamla:
            await selamla()

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("{} ayrıldı, görüşme kapanıyor", "Telefon hattı" if telefon else "Tarayıcı")
        await runner.cancel()

    sessizlik_sayisi = 0

    @user_aggregator.event_handler("on_user_turn_started")
    async def on_user_turn_started(aggregator, strategy):
        nonlocal sessizlik_sayisi
        sessizlik_sayisi = 0

    @user_aggregator.event_handler("on_user_turn_idle")
    async def on_user_turn_idle(aggregator):
        # Önce bir kez sor; yine ses yoksa (hat düştü, telefon cepte açıldı...) veda edip kapat
        nonlocal sessizlik_sayisi
        sessizlik_sayisi += 1
        if sessizlik_sayisi == 1:
            await worker.queue_frames([TTSSpeakFrame("Sizi duyamıyorum, orada mısınız?")])
        else:
            logger.info("Kullanıcı sessiz kaldı, görüşme kapatılıyor")
            await worker.queue_frames(
                [TTSSpeakFrame("Sizi duyamadığım için görüşmeyi sonlandırıyorum. İyi günler."), EndFrame()]
            )

    @user_aggregator.event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(aggregator, strategy, message: UserTurnStoppedMessage):
        logger.info("🗣  Kullanıcı: {}", message.content)
        engellendi = (message.content or "").startswith("[Otomatik denetim notu")
        yaz("Kullanıcı", "(mesaj denetime takıldı)" if engellendi else message.content)

    @assistant_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(aggregator, message: AssistantTurnStoppedMessage):
        logger.info("🤖 SERA: {}", message.content)
        yaz("SERA", message.content)

    try:
        await runner.run()
    finally:
        if sinir_gorevi:
            sinir_gorevi.cancel()
        await denetci.bitir()
        # Kullanılmayan (önceden hazırlanmış) araçların MCP bağlantılarını kapat; temizlik tekrar edilebilir
        temizlenen = set()
        for f in tum_semalar:
            temizle = getattr(f.handler, "_pipecat_cleanup", None)
            if temizle and id(temizle) not in temizlenen:
                temizlenen.add(id(temizle))
                try:
                    await temizle()
                except Exception as e:
                    logger.debug("Araç bağlantısı kapatılamadı: {}", e)
        # Görüşme bitti: özet + karar. Görev iptal edilse bile analiz tamamlansın diye ayrı görevde.
        analiz = asyncio.ensure_future(
            gorusmeyi_degerlendir(
                (devirci.arsiv if devirci else []) + list(context.get_messages()),
                baslangic=baslangic,
                alarm=alarm,
                oturum=oturum,
                sayac=sayac,
                webhook=webhook,
            )
        )
        try:
            kayit = await asyncio.shield(analiz)
        except Exception as e:
            logger.exception("Görüşme sonu analizi çalışmadı: {}", e)
            return None
        if kayit is not None:
            kayit["denetim"] = denetci.olaylar
            if devirci:
                # Dökümdeki her asistan satırına onu söyleyen agent'ın adı
                kalan = list(etiketler)
                for satir in kayit.get("dokum") or []:
                    if satir.get("konusan") == "SERA":
                        i = next((j for j, (m, _) in enumerate(kalan) if m == satir["metin"]), None)
                        if i is not None:
                            satir["agent"] = kalan.pop(i)[1]
                if alt_maliyet := devirci.maliyet():
                    m = kayit.setdefault("maliyet", {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
                    m.setdefault("kalemler", {})["alt_agent_llm"] = round(alt_maliyet, 6)
                    m["toplam"] = round(m.get("toplam", 0.0) + alt_maliyet, 6)
            if denetim_maliyeti := denetci.maliyet():
                m = kayit.setdefault("maliyet", {"para_birimi": "USD", "kalemler": {}, "toplam": 0.0})
                m.setdefault("kalemler", {})["denetim_llm (claude-haiku-5-5)"] = round(denetim_maliyeti, 6)
                m["toplam"] = round(m.get("toplam", 0.0) + denetim_maliyeti, 6)
        return kayit


async def bot(runner_args: RunnerArguments):
    """Pipecat geliştirme sunucusunun her yeni bağlantıda çağırdığı giriş noktası."""
    transport_params = {
        "webrtc": lambda: TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            # Sesi 100 ms'lik parçalarla gönder (varsayılan 40 ms): gönderim kuyruğu boşalıp
            # araya sessizlik girmesin
            audio_out_10ms_chunks=int(ayar("SES_PARCA_10MS", "10")),
        ),
    }
    transport = await create_transport(runner_args, transport_params)
    await run_bot(
        transport,
        alarm=gorusme_alarmi(runner_args),
        oturum=runner_args.session_id,
        handle_sigint=runner_args.handle_sigint,
    )


if __name__ == "__main__":
    anahtarlari_kontrol_et()
    from pipecat.runner.run import main

    main()
