"""Görüşme başına teknik log: görüşme sürerken o görüşmeye ait log satırlarını toplar.

Kalite analizi ("Analiz et" düğmesi) bu satırlara bakar: hatalar, gecikmeler, söz kesmeler, seslendirme.
Bir satır bir görüşmeye iki yoldan bağlanır: bot.run_bot içindeki logger.contextualize(gorusme=...) ya da
mesajda görüşme kimliğinin ilk 8 karakterinin geçmesi (Twilio / Asterisk geri çağrıları). Telefon numarası
gibi uzun rakam dizileri maskelenir.
"""

import re
from collections import deque
from collections.abc import Callable, Iterable

from loguru import logger

EN_COK_SATIR = 800  # görüşme başına
EN_COK_UZUNLUK = 400  # satır başına karakter
# Pipecat'in DEBUG satırlarından yalnızca görüşmenin akışını anlatanlar (diğerleri çok gürültülü)
DEBUG_ANAHTARLAR = (
    "started speaking", "stopped speaking", "interruption", "TTFB", "TTFA", "Generating TTS",
    "End of Turn", "forcing speech stop", "should_trigger", "rror", "empty user turn", "Empty user turn",
    "Disconnecting", "Connected", "Closing", "cancel",
)
_RAKAMLAR = re.compile(r"\+?\d[\d \-]{8,}\d")

TAMPON: dict[str, deque] = {}
_aktif: Callable[[], Iterable[str]] = lambda: ()  # noqa: E731


def _maskele(metin: str) -> str:
    return _RAKAMLAR.sub(lambda m: m.group(0)[:4] + "***", metin)


def _sink(mesaj) -> None:
    try:
        r = mesaj.record
        if r["level"].no < 20 and not any(k in r["message"] for k in DEBUG_ANAHTARLAR):
            return
        aktif = set(_aktif())
        if not aktif:
            return
        gid = r["extra"].get("gorusme")
        if gid not in aktif:
            gid = next((g for g in aktif if g[:8] in r["message"]), None)
            if gid is None:
                return
        satir = f"{r['time']:%H:%M:%S.%f}"[:12] + f" {r['level'].name:<7} {r['name']}: {r['message']}"
        TAMPON.setdefault(gid, deque(maxlen=EN_COK_SATIR)).append(_maskele(satir)[:EN_COK_UZUNLUK])
        if len(TAMPON) > 200:  # bitmeden düşen görüşmeler birikmesin
            for eski in [g for g in TAMPON if g not in aktif][:50]:
                TAMPON.pop(eski, None)
    except Exception:  # log toplama hiçbir zaman görüşmeyi bozmasın
        pass


def kur(aktif_idler: Callable[[], Iterable[str]]) -> None:
    """Sunucu açılışında bir kez: hangi görüşmelerin sürdüğünü veren işlevle log toplayıcıyı bağlar."""
    global _aktif
    _aktif = aktif_idler
    logger.add(_sink, level="DEBUG", format="{message}", enqueue=False, catch=True)


def al(gid: str) -> list[str] | None:
    """Görüşmenin toplanan satırlarını verir ve tamponu boşaltır."""
    t = TAMPON.pop(gid, None)
    return list(t) if t else None
