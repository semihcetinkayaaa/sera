"""Tarayıcı (web) görüşmesi için WebSocket ses protokolü.

Basit ve bağımlılıksız bir protokol (panel.html + panel_ses.js ile konuşur):
  tarayıcı → sunucu : ikili mesaj = 16 kHz, 16 bit, tek kanal PCM (mikrofon)
  sunucu → tarayıcı : ikili mesaj = 24 kHz, 16 bit, tek kanal PCM (SERA'nın sesi)
                      metin mesajı {"tur": "kes"} = kullanıcı SERA'nın sözünü kesti, çalınan sesi durdur

WebRTC yerine WebSocket: sunucu bir vekil (Traefik) arkasında ve ek UDP/TURN ayarı gerektirmeden
aynı HTTPS adresinden çalışır.
"""

import json

from pipecat.frames.frames import AudioRawFrame, Frame, InputAudioRawFrame, InterruptionFrame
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
