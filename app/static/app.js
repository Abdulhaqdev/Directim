/* Sotuv agenti paneli: kichik yordamchilar (nusxa olish, tasdiqlash, xabarlar, chat) */
(function () {
  "use strict";

  // 1) «Nusxa olish» tugmalari
  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy") ? resolve() : reject(); } catch (e) { reject(e); } finally { ta.remove(); }
    });
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    var label = btn.querySelector("span");
    copyText(btn.dataset.copy).then(function () {
      if (!label) return;
      var old = label.textContent;
      label.textContent = "Nusxalandi";
      btn.setAttribute("aria-live", "polite");
      setTimeout(function () { label.textContent = old; }, 1600);
    });
  });

  // 2) O'chirish kabi qaytarib bo'lmas amallar uchun tasdiq: <button data-confirm="Matn">
  document.addEventListener("click", function (e) {
    var el = e.target.closest("[data-confirm]");
    if (el && !window.confirm(el.dataset.confirm)) e.preventDefault();
  });

  // 3) Yuborilayotgan forma tugmasi: ikki marta bosilishidan saqlaydi (qiymati yo'qolmasligi uchun disabled qo'yilmaydi)
  document.addEventListener("submit", function (e) {
    if (e.defaultPrevented) return;
    var sub = e.submitter || e.target.querySelector("button:not([type=button])");
    if (sub) setTimeout(function () { sub.classList.add("busy"); }, 0);
  });
  window.addEventListener("pageshow", function () {
    document.querySelectorAll(".btn.busy").forEach(function (b) { b.classList.remove("busy"); });
  });

  // 4) Xabar (alert): yopish tugmasi, muvaffaqiyat xabari o'zi yo'qoladi, URL tozalanadi
  document.querySelectorAll(".alert[data-flash]").forEach(function (al) {
    function close() {
      al.classList.add("leaving");
      setTimeout(function () { al.remove(); }, 260);
    }
    var x = al.querySelector(".x");
    if (x) x.addEventListener("click", close);
    if (al.classList.contains("ok")) setTimeout(close, 7000);
  });
  try {
    var u = new URL(window.location.href);
    if (u.searchParams.has("ok") || u.searchParams.has("xato")) {
      u.searchParams.delete("ok"); u.searchParams.delete("xato");
      history.replaceState(null, "", u.pathname + (u.search || "") + u.hash);
    }
  } catch (e) { /* eski brauzer */ }

  // 5) Chat oynasini oxirgi xabarga tushirish
  document.querySelectorAll("[data-chat]").forEach(function (c) { c.scrollTop = c.scrollHeight; });

  // 6) Jadval qatori — butun qator bosiladi (ichida havola bo'lsa, o'sha ishlaydi)
  document.addEventListener("click", function (e) {
    var tr = e.target.closest("tr[data-href]");
    if (!tr || e.target.closest("a,button,input,select,label")) return;
    window.location.href = tr.dataset.href;
  });

  // 7) Telefonda faol bo'lim ko'rinib turishi uchun menyuni siljitish
  var cur = document.querySelector(".nav a[aria-current=page]");
  if (cur && cur.scrollIntoView && window.matchMedia("(max-width:860px)").matches) {
    cur.scrollIntoView({ inline: "center", block: "nearest" });
  }
})();
