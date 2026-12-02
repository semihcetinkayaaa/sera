// SERA paneli — mikrofon ses işleyicisi (AudioWorklet).
// Mikrofonu tarayıcının örnekleme hızından 16 kHz, 16 bit PCM'e çevirir ve 20 ms'lik parçalar hâlinde
// ana sayfaya yollar (ana sayfa bunları WebSocket ile SERA'ya gönderir). Ses düzeyini de bildirir.
class MikrofonIsleyici extends AudioWorkletProcessor {
  constructor() {
    super();
    this.hedefHz = 16000;
    this.oran = sampleRate / this.hedefHz; // ör. 48000 / 16000 = 3
    this.konum = 0; // kaynak örnekler arasındaki kesirli okuma konumu (bloklar arasında korunur)
    this.onceki = 0; // önceki bloğun son örneği (enterpolasyon için)
    this.parca = new Int16Array(320); // 20 ms @ 16 kHz
    this.dolu = 0;
    this.duzeyToplam = 0;
    this.duzeySayi = 0;
  }

  process(girisler) {
    const kanal = girisler[0] && girisler[0][0];
    if (!kanal) return true;
    // Doğrusal enterpolasyonla yeniden örnekleme
    while (this.konum < kanal.length) {
      const i = Math.floor(this.konum);
      const kesir = this.konum - i;
      const a = i === 0 ? this.onceki : kanal[i - 1];
      const b = kanal[i];
      const deger = Math.max(-1, Math.min(1, a + (b - a) * kesir));
      this.parca[this.dolu++] = deger < 0 ? deger * 0x8000 : deger * 0x7fff;
      this.duzeyToplam += deger * deger;
      this.duzeySayi++;
      if (this.dolu === this.parca.length) {
        const gonder = this.parca.slice(0);
        this.port.postMessage({ ses: gonder.buffer, duzey: Math.sqrt(this.duzeyToplam / this.duzeySayi) }, [gonder.buffer]);
        this.dolu = 0;
        this.duzeyToplam = 0;
        this.duzeySayi = 0;
      }
      this.konum += this.oran;
    }
    this.konum -= kanal.length;
    this.onceki = kanal[kanal.length - 1];
    return true;
  }
}

registerProcessor("mikrofon-isleyici", MikrofonIsleyici);
