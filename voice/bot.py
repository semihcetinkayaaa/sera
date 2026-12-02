"""SERA ses motoru — tarayıcıdan (WebRTC) Türkçe sesli konuşma.

Zincir:  mikrofon → Deepgram (konuşma → yazı) → Claude (cevap) → Azure (yazı → ses) → hoparlör

Çalıştırma (voice/ klasöründe):

    uv run bot.py -t webrtc

Sonra tarayıcıda http://localhost:7860 adresini açıp "Connect" butonuna basın.
"""

import asyncio
import os
import sys
import time
import wave
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from loguru import logger
from mcp.client.session_group import StreamableHttpParameters
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import TTSSpeakFrame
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
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.azure.tts import AzureHttpTTSService, AzureTTSService
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.mcp_service import MCPClient
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.workers.runner import WorkerRunner

from analiz import gorusmeyi_degerlendir
from maliyet import KullanimSayaci
from prompts import SELAMLAMA, SISTEM_TALIMATI, TEST_ALARMI, alarm_selamlamasi, alarm_talimati

load_dotenv(override=True)


def windows_zamanlayicisini_hassaslastir() -> None:
    """Windows'ta zamanlayıcı varsayılan olarak ~15 ms adımlarla çalışır; 10 ms'lik ses paketleri
    düzensiz gönderilir ve ses cızırtılı/kesik duyulur. 1 ms hassasiyet bunu giderir (Linux'ta gerekmez)."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)


windows_zamanlayicisini_hassaslastir()

GEREKLI = ("DEEPGRAM_API_KEY", "ANTHROPIC_API_KEY", "AZURE_SPEECH_API_KEY")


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


async def araclari_baglan() -> ToolsSchema | None:
    """ops-mcp (MCP sunucusu) araçlarını alır. Ayar yoksa ya da bağlanamazsa SERA araçsız devam eder."""
    url, token = ayar("MCP_URL"), ayar("MCP_TOKEN")
    if not (url and token):
        logger.warning("MCP_URL / MCP_TOKEN boş: SERA araçsız (canlı veri olmadan) konuşacak")
        return None
    try:
        mcp = MCPClient(
            server_params=StreamableHttpParameters(
                url=url, headers={"Authorization": f"Bearer {token}"}, timeout=15
            )
        )
        araclar = await mcp.tools()
        adlar = [f.name for f in araclar.standard_tools]
        logger.info("MCP bağlandı: {} araç ({})", len(adlar), ", ".join(adlar))
        return araclar
    except Exception as e:  # bağlantı hatası görüşmeyi düşürmesin
        logger.error("MCP'ye bağlanılamadı, SERA araçsız devam ediyor: {}", e)
        return None


def gorusme_alarmi(runner_args: RunnerArguments) -> dict | None:
    """Görüşmenin alarmı: istek gövdesindeki "alarm" alanı ya da SERA_TEST_ALARM=1 ile test alarmı."""
    govde = runner_args.body if isinstance(runner_args.body, dict) else {}
    alarm = govde.get("alarm")
    if isinstance(alarm, dict) and alarm.get("ad"):
        return alarm
    return dict(TEST_ALARMI) if ayar("SERA_TEST_ALARM") == "1" else None


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments) -> None:
    alarm = gorusme_alarmi(runner_args)
    logger.info(
        "SERA görüşmesi başlıyor (model: {}, {})",
        ayar("ANTHROPIC_MODEL", "claude-haiku-5-5"),
        f"alarm: {alarm['ad']}" if alarm else "alarm yok",
    )
    baslangic: float | None = None

    stt = DeepgramSTTService(
        api_key=ayar("DEEPGRAM_API_KEY"),
        settings=DeepgramSTTService.Settings(
            model=ayar("DEEPGRAM_MODEL", "nova-3-general"),
            language=Language.TR,
        ),
    )

    llm = AnthropicLLMService(
        api_key=ayar("ANTHROPIC_API_KEY"),
        settings=AnthropicLLMService.Settings(
            model=ayar("ANTHROPIC_MODEL", "claude-haiku-5-5"),
            system_instruction=SISTEM_TALIMATI + (alarm_talimati(alarm) if alarm else ""),
        ),
    )

    # akis: ses parça parça gelir (ilk ses daha erken, ağ dalgalanırsa kesik kesik duyulabilir)
    # http: her cümle tek parça hâlinde üretilir (daha akıcı, ilk ses biraz daha geç)
    tts_modu = ayar("AZURE_TTS_MODU", "http").lower()
    tts_sinifi = AzureHttpTTSService if tts_modu == "http" else AzureTTSService
    logger.info("Seslendirme modu: {}", "http (cümle cümle)" if tts_modu == "http" else "akış")
    tts = tts_sinifi(
        api_key=ayar("AZURE_SPEECH_API_KEY"),
        region=ayar("AZURE_SPEECH_REGION", "germanywestcentral"),
        settings=tts_sinifi.Settings(
            voice=ayar("AZURE_SPEECH_VOICE", "tr-TR-EmelNeural"),
            language=Language.TR_TR,
        ),
    )

    araclar = await araclari_baglan()
    context = LLMContext(tools=araclar) if araclar else LLMContext()

    @llm.event_handler("on_function_calls_started")
    async def on_function_calls_started(service, function_calls):
        for cagri in function_calls:
            logger.info("🔧 Araç: {} {}", cagri.function_name, cagri.arguments or "")

    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()),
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
            stt,
            user_aggregator,
            llm,
            tts,
            transport.output(),
            *([kayit] if kayit else []),
            assistant_aggregator,
        ]
    )

    # Gecikme ölçümü: kullanıcı sustuktan SERA konuşmaya başlayana kadar geçen süre
    gecikme = UserBotLatencyObserver()
    sayac = KullanimSayaci()  # token, ses süresi, karakter → maliyet

    @gecikme.event_handler("on_latency_measured")
    async def on_latency_measured(observer, saniye: float):
        logger.info("⏱  Cevap gecikmesi: {:.0f} ms", saniye * 1000)

    @gecikme.event_handler("on_latency_breakdown")
    async def on_latency_breakdown(observer, breakdown):
        for satir in breakdown.turn_contribution_lines():
            logger.info("   {}", satir)

    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(enable_metrics=True, enable_usage_metrics=True),
        observers=[gecikme, sayac],
    )
    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)

    @worker.rtvi.event_handler("on_client_ready")
    async def on_client_ready(rtvi):
        # Sabit selamlama: modeli beklemeden hemen konuşur, metin bağlama da eklenir
        # Metin bağlama doğrudan eklenir: kullanıcı selamlamanın sözünü kesse de (alarm okunurken
        # "tamam bakıyorum" demek gibi) döküm ve model alarmın okunduğunu bilir
        metin = alarm_selamlamasi(alarm) if alarm else SELAMLAMA
        context.add_message({"role": "assistant", "content": metin})
        await worker.queue_frames([TTSSpeakFrame(metin, append_to_context=False)])

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        nonlocal baslangic
        baslangic = time.time()
        logger.info("Tarayıcı bağlandı")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        logger.info("Tarayıcı ayrıldı, görüşme kapanıyor")
        await runner.cancel()

    @user_aggregator.event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(aggregator, strategy, message: UserTurnStoppedMessage):
        logger.info("🗣  Kullanıcı: {}", message.content)

    @assistant_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(aggregator, message: AssistantTurnStoppedMessage):
        logger.info("🤖 SERA: {}", message.content)

    try:
        await runner.run()
    finally:
        # Görüşme bitti: özet + karar. Görev iptal edilse bile analiz tamamlansın diye ayrı görevde.
        analiz = asyncio.ensure_future(
            gorusmeyi_degerlendir(
                context.get_messages(),
                baslangic=baslangic,
                alarm=alarm,
                oturum=runner_args.session_id,
                sayac=sayac,
            )
        )
        try:
            await asyncio.shield(analiz)
        except Exception as e:
            logger.exception("Görüşme sonu analizi çalışmadı: {}", e)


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
    await run_bot(transport, runner_args)


if __name__ == "__main__":
    anahtarlari_kontrol_et()
    from pipecat.runner.run import main

    main()
