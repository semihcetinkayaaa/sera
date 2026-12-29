/* SERA widget yükleyicisi. Kullanım:
   <script src="https://SERA-ADRESI/widget.js" data-sera="sw_…" async></script>
   İsteğe bağlı: data-konum="sol" (sol alt köşe), data-renk="#4F46E5" (balon rengi, ilk açılıştan önce).
   Sohbet SERA'nın adresindeki bir iframe'de çalışır; bu sayfa sohbete ya da oturuma erişemez.
   Sayfa okuma (panelde açıksa): başlık, düğme, bağlantı, uyarı ve metinler özetlenir; form alanlarına
   yazılanlar hiç okunmaz, e-posta ve uzun numaralar maskelenir. SERA'nın görmemesi gereken bölümlere
   data-sera-gizle ekleyin. SERA sayfada yalnızca öğe gösterir (çerçeve), hiçbir şeye tıklamaz. */
(function () {
  "use strict";
  var betik = document.currentScript;
  if (!betik || window.__seraWidget) return;
  window.__seraWidget = true;
  var anahtar = betik.getAttribute("data-sera");
  if (!anahtar) { console.warn("SERA widget: data-sera anahtarı yok"); return; }
  var kok = new URL(betik.src, location.href).origin;
  var sol = betik.getAttribute("data-konum") === "sol";
  var renk = betik.getAttribute("data-renk") || "#4F46E5";

  var kap = document.createElement("div");
  kap.setAttribute("data-sera-widget", "");
  var golge = kap.attachShadow ? kap.attachShadow({ mode: "open" }) : kap;
  var yan = sol ? "left" : "right";
  var stil = document.createElement("style");
  stil.textContent =
    ":host{all:initial}" +
    ".balon{position:fixed;bottom:20px;" + yan + ":20px;width:56px;height:56px;border-radius:50%;border:0;cursor:pointer;" +
    "box-shadow:0 6px 20px rgba(0,0,0,.18);display:flex;align-items:center;justify-content:center;z-index:2147483646;" +
    "transition:transform .15s ease}" +
    ".balon:hover{transform:scale(1.06)}.balon:focus-visible{outline:3px solid #93c5fd;outline-offset:2px}" +
    ".balon svg{width:26px;height:26px;fill:#fff}" +
    ".rozet{position:absolute;top:2px;right:2px;width:12px;height:12px;border-radius:50%;background:#ef4444;border:2px solid #fff;display:none}" +
    ".pencere{position:fixed;bottom:88px;" + yan + ":20px;width:380px;height:min(620px,calc(100vh - 110px));border:0;" +
    "border-radius:16px;box-shadow:0 12px 40px rgba(0,0,0,.22);background:#fff;z-index:2147483647;display:none;color-scheme:normal}" +
    "@media (max-width:480px){.pencere{inset:0;width:100%;height:100%;border-radius:0}}" +
    ".isaret{position:fixed;border:3px solid #f59e0b;border-radius:10px;pointer-events:none;z-index:2147483645;" +
    "background:rgba(245,158,11,.08);animation:nabiz 1.1s ease-out 4}" +
    ".isaret span{position:absolute;top:-12px;left:-12px;width:22px;height:22px;border-radius:50%;background:#f59e0b;" +
    "color:#fff;font:700 12px/22px system-ui,sans-serif;text-align:center}" +
    "@keyframes nabiz{0%{box-shadow:0 0 0 0 rgba(245,158,11,.55)}100%{box-shadow:0 0 0 16px rgba(245,158,11,0)}}" +
    "@media (prefers-reduced-motion:reduce){.isaret{animation:none}}";
  golge.appendChild(stil);

  var balon = document.createElement("button");
  balon.className = "balon";
  balon.type = "button";
  balon.setAttribute("aria-label", "SERA sohbetini aç");
  balon.style.background = renk;
  balon.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"/></svg><span class="rozet"></span>';
  golge.appendChild(balon);

  var pencere = null, acik = false, yapiIzni = false;

  // ------------------------------------------------ sayfa yapısı (yalnızca metin; form içerikleri asla)
  var ogeler = [];
  var EPOSTA = /[^\s@<>]{1,64}@[^\s@<>]{1,190}\.[a-z]{2,}/gi, NUMARA = /\+?\d[\d .-]{8,}\d/g;
  var ATLA = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, SVG: 1, CANVAS: 1, VIDEO: 1, AUDIO: 1, OPTION: 1, OPTGROUP: 1, HEAD: 1 };
  var SATIR_ICI = { B: 1, I: 1, STRONG: 1, EM: 1, SPAN: 1, SMALL: 1, CODE: 1, BR: 1, SUP: 1, SUB: 1, MARK: 1, ABBR: 1, TIME: 1, U: 1, S: 1, KBD: 1, Q: 1, CITE: 1, DFN: 1, DATA: 1, BDI: 1, BDO: 1, WBR: 1 };
  var ETKILESIMLI = "a[href],button,input,select,textarea,h1,h2,h3,h4,h5,h6,[role=button],[role=alert],[data-sera-gizle],[contenteditable],iframe,img[alt]";
  var UYARI = /(^|[\s_-])(error|hata|alert|uyari|warning|danger|invalid|toast|notice)([\s_-]|$)/i;
  function maskele(t) { // e-posta ve en az 10 rakamlı diziler (telefon, kart, kimlik no); tarihler kalır
    return String(t || "").replace(EPOSTA, "[e-posta]").replace(NUMARA, function (s) { return s.replace(/\D/g, "").length >= 10 ? "[numara]" : s; });
  }
  function kisalt(t, n) { t = maskele(t).replace(/\s+/g, " ").trim(); return t.length > n ? t.slice(0, n - 1) + "…" : t; }
  function kendiMetni(el) { // form denetimlerinin içi hariç görünen metin
    var s = "";
    el.childNodes.forEach(function (c) {
      if (c.nodeType === 3) s += c.nodeValue;
      else if (c.nodeType === 1 && !/^(INPUT|SELECT|TEXTAREA|SCRIPT|STYLE|OPTION)$/.test(c.tagName) && !c.hasAttribute("data-sera-gizle")) s += " " + kendiMetni(c);
    });
    return s;
  }
  function etiket(el) {
    var t = el.getAttribute("aria-label") || "";
    if (!t && el.id) { try { var l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t = kendiMetni(l); } catch (e) {} }
    if (!t && el.closest("label")) t = kendiMetni(el.closest("label"));
    return t || el.getAttribute("placeholder") || el.name || el.title || "";
  }
  function yapiCikar() {
    ogeler = [];
    var satirlar = ["Sayfa başlığı: " + kisalt(document.title, 150)], boy = 0, SINIR = 11000;
    var yukseklik = innerHeight, genislik = innerWidth;
    function ekle(el, tur, metin) {
      if (boy > SINIR || ogeler.length >= 350) return;
      var r = el.getBoundingClientRect();
      var gorunur = r.bottom > 0 && r.right > 0 && r.top < yukseklik && r.left < genislik;
      var no = ogeler.push(el);
      var s = "[s" + no + "] " + tur + (metin ? ': "' + metin + '"' : "") + (gorunur ? " (ekranda)" : " (ekran dışı)");
      satirlar.push(s); boy += s.length + 1;
    }
    function gez(el) {
      if (boy > SINIR || el === kap || ATLA[el.tagName.toUpperCase()]) return;
      if (el.hasAttribute("data-sera-gizle") || el.getAttribute("aria-hidden") === "true") return;
      var st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || st.visibility === "collapse") return;
      var ad = el.tagName, rol = el.getAttribute("role") || "", tip = (el.type || "").toLowerCase();
      if (el.getClientRects().length === 0 && st.display !== "contents") return;
      if (/^H[1-6]$/.test(ad)) return ekle(el, "başlık", kisalt(el.innerText, 150));
      if (ad === "BUTTON" || rol === "button" || (ad === "INPUT" && /^(submit|button|reset)$/.test(tip)))
        return ekle(el, "düğme" + (el.disabled ? " (pasif)" : ""), kisalt(ad === "INPUT" ? el.value : (kendiMetni(el) || el.getAttribute("aria-label") || el.title), 80));
      if (ad === "A" && el.hasAttribute("href")) return ekle(el, "bağlantı", kisalt(kendiMetni(el) || el.getAttribute("aria-label") || el.title, 80));
      if (ad === "INPUT" || ad === "TEXTAREA" || ad === "SELECT") {
        if (tip === "hidden") return;
        var tur;
        if (tip === "checkbox" || tip === "radio") tur = (tip === "checkbox" ? "onay kutusu" : "seçenek") + (el.checked ? " (işaretli)" : " (işaretsiz)");
        else tur = (ad === "SELECT" ? "seçim kutusu" : ad === "TEXTAREA" ? "metin alanı" : "alan (" + (tip || "text") + ")") + (el.value ? " — dolu" : " — boş");
        if (el.disabled) tur += " (pasif)";
        if (el.required) tur += " (zorunlu)";
        if (el.getAttribute("aria-invalid") === "true") tur += " (hatalı)";
        return ekle(el, tur, kisalt(etiket(el), 80));
      }
      if (ad === "LABEL" && el.querySelector("input,select,textarea")) { // etiket metni alanın adı olarak zaten yazılır
        el.querySelectorAll("input,select,textarea").forEach(gez); return;
      }
      if (el.isContentEditable) return ekle(el, "düzenlenebilir alan", "");
      if (ad === "IFRAME") return ekle(el, "gömülü çerçeve", "");
      if (ad === "IMG") { if (el.alt) ekle(el, "görsel", kisalt(el.alt, 80)); return; }
      var sinif = typeof el.className === "string" ? el.className : "";
      if (rol === "alert" || rol === "status" || UYARI.test(sinif) || UYARI.test(el.id || "")) {
        if (!el.querySelector("a[href],button,input,select,textarea")) return ekle(el, "uyarı", kisalt(kendiMetni(el), 300));
        satirlar.push("— uyarı kutusu: " + kisalt(kendiMetni(el), 200)); boy += 220;
      }
      var yaprak = !el.querySelector(ETKILESIMLI);
      if (yaprak) {
        var tumu = true;
        for (var i = 0; i < el.children.length; i++) if (!SATIR_ICI[el.children[i].tagName]) { tumu = false; break; }
        if (tumu) { var m = kisalt(kendiMetni(el), 300); if (m.length > 1) ekle(el, "metin", m); return; }
      }
      var bekleyen = "";
      el.childNodes.forEach(function (c) {
        if (c.nodeType === 3) { bekleyen += c.nodeValue; return; }
        if (c.nodeType !== 1) return;
        if (SATIR_ICI[c.tagName] && !c.querySelector(ETKILESIMLI)) { bekleyen += " " + kendiMetni(c); return; }
        if (bekleyen.trim().length > 1) ekle(el, "metin", kisalt(bekleyen, 300));
        bekleyen = "";
        gez(c);
      });
      if (bekleyen.trim().length > 1) ekle(el, "metin", kisalt(bekleyen, 300));
    }
    if (document.body) gez(document.body);
    if (boy > SINIR) satirlar.push("(sayfa uzun: özetin geri kalanı kesildi)");
    return satirlar.join("\n");
  }

  // ------------------------------------------------ öğeyi sayfada göster (yalnızca çerçeve; tıklama yok)
  var katman = null, isaretSayaci = null, isaretKaresi = null;
  function isaretTemizle() {
    if (isaretKaresi) cancelAnimationFrame(isaretKaresi);
    if (isaretSayaci) clearTimeout(isaretSayaci);
    if (katman) katman.remove();
    katman = isaretKaresi = isaretSayaci = null;
  }
  function isaretle(liste) {
    isaretTemizle();
    var hedefler = [];
    (liste || []).slice(0, 3).forEach(function (k) {
      var m = /^s(\d{1,4})$/.exec(String(k)); var el = m && ogeler[Number(m[1]) - 1];
      if (el && el.isConnected) hedefler.push(el);
    });
    if (!hedefler.length) return;
    if (innerWidth <= 480 && acik) kapat(); // mobilde pencere sayfanın tamamını kaplıyor
    var az = matchMedia("(prefers-reduced-motion: reduce)").matches;
    hedefler[0].scrollIntoView({ block: "center", inline: "nearest", behavior: az ? "auto" : "smooth" });
    katman = document.createElement("div");
    hedefler.forEach(function (_, i) {
      var c = document.createElement("div"); c.className = "isaret";
      if (hedefler.length > 1) { var n = document.createElement("span"); n.textContent = String(i + 1); c.appendChild(n); }
      katman.appendChild(c);
    });
    golge.appendChild(katman);
    (function yerlestir() {
      hedefler.forEach(function (el, i) {
        var r = el.getBoundingClientRect(), c = katman.children[i];
        c.style.top = r.top - 6 + "px"; c.style.left = r.left - 6 + "px";
        c.style.width = r.width + 12 + "px"; c.style.height = r.height + 12 + "px";
      });
      isaretKaresi = requestAnimationFrame(yerlestir);
    })();
    isaretSayaci = setTimeout(isaretTemizle, 12000);
  }
  document.addEventListener("pointerdown", function (e) { if (katman && e.target !== kap) isaretTemizle(); }, true);

  function sayfaBilgisi() {
    return { tur: "sayfa", url: location.origin + location.pathname, baslik: document.title || "" };
  }
  function gonder(m) { if (pencere && pencere.contentWindow) pencere.contentWindow.postMessage(m, kok); }

  function ac() {
    if (!pencere) {
      pencere = document.createElement("iframe");
      pencere.className = "pencere";
      pencere.title = "SERA sohbet";
      pencere.allow = "display-capture; clipboard-write; microphone; autoplay";
      pencere.src = kok + "/widget/" + encodeURIComponent(anahtar);
      golge.appendChild(pencere);
    }
    pencere.style.display = "block";
    acik = true;
    balon.setAttribute("aria-label", "SERA sohbetini kapat");
    balon.querySelector(".rozet").style.display = "none";
    gonder(sayfaBilgisi());
    gonder({ tur: "acildi" });
  }
  function kapat() {
    if (pencere) pencere.style.display = "none";
    acik = false;
    balon.setAttribute("aria-label", "SERA sohbetini aç");
    balon.focus();
  }
  balon.addEventListener("click", function () { acik ? kapat() : ac(); });

  window.addEventListener("message", function (e) {
    if (!pencere || e.source !== pencere.contentWindow || e.origin !== kok) return;
    var m = e.data || {};
    if (m.tur === "hazir") {
      if (m.renk) balon.style.background = m.renk;
      yapiIzni = m.yapi === true;
      gonder(sayfaBilgisi());
    } else if (m.tur === "kapat") {
      kapat();
    } else if (m.tur === "gizlen") { // ekran görüntüsü alınırken widget görünmesin
      pencere.style.visibility = "hidden"; balon.style.visibility = "hidden";
      if (katman) katman.style.visibility = "hidden";
    } else if (m.tur === "goster") {
      pencere.style.visibility = ""; balon.style.visibility = "";
      if (katman) katman.style.visibility = "";
    } else if (m.tur === "yapi_iste") {
      var metin = null;
      if (yapiIzni) { try { metin = yapiCikar(); } catch (h) { metin = null; } }
      gonder({ tur: "yapi", no: m.no, metin: metin });
    } else if (m.tur === "isaretle" && yapiIzni) {
      isaretle(m.ogeler);
    } else if (m.tur === "yeni_mesaj" && !acik) {
      balon.querySelector(".rozet").style.display = "block";
    }
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && acik) kapat(); });

  (document.body || document.documentElement).appendChild(kap);
})();
