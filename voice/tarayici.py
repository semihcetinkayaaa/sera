"""Tarayıcı (web) görüşmesi için WebSocket ses protokolü.

Basit ve bağımlılıksız bir protokol (panel.html + panel_ses.js ile konuşur):
  tarayıcı → sunucu : ikili mesaj = 16 kHz, 16 bit, tek kanal PCM (mikrofon)
  sunucu → tarayıcı : ikili mesaj = 24 kHz, 16 bit, tek kanal PCM (SERA'nın sesi)
                      metin mesajı {"tur": "kes"} = kullanıcı SERA'nın sözünü kesti, çalınan sesi durdur

WebRTC yerine WebSocket: sunucu bir vekil (Traefik) arkasında ve ek UDP/TURN ayarı gerektirmeden
aynı HTTPS adresinden çalışır.
"""

import json
from collections.abc import Callable

from pipecat.frames.frames import (
    AudioRawFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMMessagesAppendFrame,
    OutputTransportMessageFrame,
    OutputTransportMessageUrgentFrame,
)
from pipecat.serializers.base_serializer import FrameSerializer

GIRIS_HZ = 16000
CIKIS_HZ = 24000


class TarayiciSerializer(FrameSerializer):
    def __init__(self):
        super().__init__(
            FrameSerializer.InputParams(audio_in_sample_rate=GIRIS_HZ, audio_out_sample_rate=CIKIS_HZ)
        )

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, InterruptionFrame):
            await self._reset_audio_out()
            return json.dumps({"tur": "kes"})
        if isinstance(frame, AudioRawFrame):
            return (await self._resample_audio_out(frame)) or None
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if isinstance(data, (bytes, bytearray)) and len(data) >= 2:
            ses = await self._resample_audio_in(bytes(data[: len(data) // 2 * 2]))
            if ses:
                return InputAudioRawFrame(audio=ses, num_channels=1, sample_rate=self._sample_rate)
        return None  # metin mesajları (ör. ping) yok sayılır


class MetinSerializer(FrameSerializer):
    """Yazılı test görüşmesi (sesi yok):
    tarayıcı → sunucu : {"tur": "mesaj", "metin": "..."} = kullanıcının yazdığı
    sunucu → tarayıcı : {"tur": "parca", "metin": "..."} cevap akarken, {"tur": "son"} cevap bitince
    """

    def __init__(self, gelen: Callable[[str], None] | None = None):
        super().__init__()
        self._gelen = gelen

    async def serialize(self, frame: Frame) -> str | bytes | None:
        if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
            return json.dumps(frame.message, ensure_ascii=False)
        return None

    async def deserialize(self, data: str | bytes) -> Frame | None:
        if not isinstance(data, str):
            return None
        try:
            mesaj = json.loads(data)
        except ValueError:
            return None
        metin = str(mesaj.get("metin") or "").strip()[:2000] if isinstance(mesaj, dict) else ""
        if mesaj.get("tur") != "mesaj" or not metin:
            return None
        if self._gelen:
            self._gelen(metin)
        return LLMMessagesAppendFrame(messages=[{"role": "user", "content": metin}], run_llm=True)
