/* SERA widget yükleyicisi. Kullanım:
   <script src="https://SERA-ADRESI/widget.js" data-sera="sw_…" async></script>
   İsteğe bağlı: data-konum="sol" (sol alt köşe), data-renk="#4F46E5" (balon rengi, ilk açılıştan önce).
   Sohbet SERA'nın adresindeki bir iframe'de çalışır; bu sayfa sohbete ya da oturuma erişemez. */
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
    "@media (max-width:480px){.pencere{inset:0;width:100%;height:100%;border-radius:0}}";
  golge.appendChild(stil);

  var balon = document.createElement("button");
  balon.className = "balon";
  balon.type = "button";
  balon.setAttribute("aria-label", "SERA sohbetini aç");
  balon.style.background = renk;
  balon.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 4v-4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"/></svg><span class="rozet"></span>';
  golge.appendChild(balon);

  var pencere = null, acik = false;

  function sayfaBilgisi() {
    return { tur: "sayfa", url: location.origin + location.pathname, baslik: document.title || "" };
  }
  function gonder(m) { if (pencere && pencere.contentWindow) pencere.contentWindow.postMessage(m, kok); }

  function ac() {
    if (!pencere) {
      pencere = document.createElement("iframe");
      pencere.className = "pencere";
      pencere.title = "SERA sohbet";
      pencere.allow = "display-capture; clipboard-write";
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
      gonder(sayfaBilgisi());
    } else if (m.tur === "kapat") {
      kapat();
    } else if (m.tur === "gizlen") { // ekran görüntüsü alınırken widget görünmesin
      pencere.style.visibility = "hidden"; balon.style.visibility = "hidden";
    } else if (m.tur === "goster") {
      pencere.style.visibility = ""; balon.style.visibility = "";
    } else if (m.tur === "yeni_mesaj" && !acik) {
      balon.querySelector(".rozet").style.display = "block";
    }
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && acik) kapat(); });

  (document.body || document.documentElement).appendChild(kap);
})();
