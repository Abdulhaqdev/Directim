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
    if (e.defaultPrevented || e.target.hasAttribute("data-live-form")) return;
    var sub = e.submitter || e.target.querySelector("button:not([type=button])");
    if (sub) setTimeout(function () { sub.classList.add("busy"); }, 0);
  });
  window.addEventListener("pageshow", function () {
    document.querySelectorAll(".btn.busy").forEach(function (b) { b.classList.remove("busy"); });
  });

  // 4) Xabar (alert): yopish tugmasi, muvaffaqiyat xabari o'zi yo'qoladi, URL tozalanadi
  function closeAlert(al) {
    al.classList.add("leaving");
    setTimeout(function () { al.remove(); }, 260);
  }
  document.addEventListener("click", function (e) {
    var x = e.target.closest(".alert[data-flash] .x");
    if (x) closeAlert(x.closest(".alert"));
  });
  document.querySelectorAll(".alert.ok[data-flash]").forEach(function (al) { setTimeout(closeAlert, 7000, al); });
  try {
    var u = new URL(window.location.href);
    if (u.searchParams.has("ok") || u.searchParams.has("xato")) {
      u.searchParams.delete("ok"); u.searchParams.delete("xato");
      history.replaceState(null, "", u.pathname + (u.search || "") + u.hash);
    }
  } catch (e) { /* eski brauzer */ }

  // 5) Jonli bo'laklar: [data-live] qismlari sahifani qayta yuklamasdan yangilanadi
  var chat = document.querySelector("[data-chat]");
  function toBottom() { if (chat) chat.scrollTop = chat.scrollHeight; }
  toBottom();

  var shown = {};  // serverdan oxirgi kelgan holat: o'zgarmagan qismga tegmaymiz (fokus va aylantirish joyi saqlanadi)
  document.querySelectorAll("[data-live]").forEach(function (el) { shown[el.dataset.live] = el.innerHTML; });

  function swap(html, force) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    if (!doc.querySelector("main")) { window.location.reload(); return; }  // sessiya tugagan — kirish sahifasi
    var atEnd = chat && chat.scrollHeight - chat.scrollTop - chat.clientHeight < 80;
    document.querySelectorAll("[data-live]").forEach(function (el) {
      var name = el.dataset.live, next = doc.querySelector('[data-live="' + name + '"]');
      if (!next || (!force && (next.innerHTML === shown[name] || name === "flash"))) return;
      if (!force && el !== chat && el.contains(document.activeElement)) return;
      shown[name] = next.innerHTML;
      el.innerHTML = next.innerHTML;
    });
    if (force || atEnd) toBottom();
  }
  function load(url, opts) {
    return fetch(url, Object.assign({ credentials: "same-origin" }, opts)).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.text();
    });
  }

  // 6) Chatda yozish: xabar darhol ko'rinadi, keyin serverdagi holat bilan almashtiriladi
  var sending = 0;
  function bubble(kind, text, note) {
    var grp = document.createElement("div"), col = document.createElement("div"), msg = document.createElement("div");
    grp.className = "grp pending " + kind; col.className = "col"; msg.className = "msg";
    if (text === null) { msg.classList.add("typing"); msg.innerHTML = "<i></i><i></i><i></i>"; msg.setAttribute("aria-label", "Agent yozmoqda"); }
    else msg.textContent = text;
    col.appendChild(msg);
    if (note) { var by = document.createElement("div"); by.className = "by"; by.textContent = note; col.appendChild(by); }
    grp.appendChild(col); chat.appendChild(grp); toBottom();
    return grp;
  }
  document.addEventListener("submit", function (e) {
    var form = e.target.closest("form[data-live-form]");
    if (!form || !window.fetch) return;
    e.preventDefault();
    if (sending) return;
    var field = form.querySelector("textarea,input[name=matn]"), text = field ? field.value.trim() : "";
    if (field && !text) return;
    var body = new URLSearchParams(new FormData(form)), kind = form.dataset.bubble, mine = null, typing = null;
    if (kind && chat) {
      var hello = chat.querySelector(".empty"); if (hello) hello.remove();
      mine = bubble(kind, text, kind === "operator" ? "Yuborilmoqda" : "");
      if (form.hasAttribute("data-typing")) typing = bubble("assistant sim-assistant", null);
    }
    if (field && field.tagName === "TEXTAREA") { field.value = ""; grow(field); }
    var btn = form.querySelector("button"); if (btn) btn.classList.add("busy");
    function restore() { if (field && field.tagName === "TEXTAREA" && !field.value) { field.value = text; grow(field); } }
    sending++;
    load(form.action, { method: "POST", body: body }).then(function (html) {
      swap(html, true);
      if (mine && document.querySelector('[data-live="flash"] .alert.err[data-flash]')) restore();  // server yubora olmadi
    }).catch(function () {
      if (typing) typing.remove();
      if (mine) {
        mine.classList.remove("pending"); mine.classList.add("failed");
        var by = mine.querySelector(".by") || mine.firstChild.appendChild(document.createElement("div"));
        by.className = "by"; by.textContent = "Yuborilmadi. Internetni tekshirib, qayta yuboring.";
      }
      restore();
    }).finally(function () {
      sending--;
      if (btn) btn.classList.remove("busy");
      if (field && field.tagName === "TEXTAREA" && window.matchMedia("(hover:hover)").matches) field.focus();
    });
  });
  function grow(t) {
    if (window.CSS && CSS.supports("field-sizing", "content")) return;
    t.style.height = "auto"; t.style.height = Math.min(t.scrollHeight, 160) + "px";
  }
  document.addEventListener("input", function (e) { if (e.target.matches("[data-enter-send]")) grow(e.target); });
  document.addEventListener("keydown", function (e) {
    // Telefonda Enter yangi qator ochadi, kompyuterda yuboradi (Shift+Enter — yangi qator)
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.target.matches("[data-enter-send]") && window.matchMedia("(hover:hover)").matches) {
      e.preventDefault(); e.target.form.requestSubmit();
    }
    if (e.key === "Escape") info(false);
  });

  // 7) Suhbatlar ro'yxati: yozish bilan qidiradi; ochiq sahifa har 8 soniyada yangilanadi
  var search = document.querySelector("[data-live-search]"), pollUrl = window.location.pathname + window.location.search, timer;
  if (search) {
    search.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        var u = new URL(pollUrl, window.location.origin);
        u.searchParams.set("q", search.elements.q.value);
        if (search.elements.filtr) u.searchParams.set("filtr", search.elements.filtr.value);
        pollUrl = u.pathname + u.search;
        refresh();
      }, 250);
    });
    setInterval(function () { if (!document.hidden && !sending) refresh(); }, 8000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) refresh(); });
  }
  function refresh() {
    var asked = pollUrl;
    load(asked).then(function (html) { if (asked === pollUrl && !sending) swap(html, false); }).catch(function () { /* keyingi safar */ });
  }

  // 8) Mijoz haqida paneli (kichik ekranda)
  function info(open) {
    var box = document.querySelector(".inbox"), btn = document.querySelector("[data-toggle-info]");
    if (!box || !btn) return;
    box.classList.toggle("info", open); btn.setAttribute("aria-expanded", String(open));
  }
  document.addEventListener("click", function (e) {
    var box = document.querySelector(".inbox.info");
    if (e.target.closest("[data-toggle-info]")) info(!box);
    else if (box && !e.target.closest(".about")) info(false);
  });

  // 8b) Rasmni kattalashtirish: rasmga bosilsa ochiladi, istalgan joyga bosilsa yoki Esc bilan yopiladi
  document.addEventListener("click", function (e) {
    var box = document.getElementById("rasm"), btn = e.target.closest("[data-zoom]");
    if (!box) return;
    if (btn) { box.querySelector("img").src = btn.dataset.zoom; box.showModal(); }
    else if (box.open && e.target.tagName !== "IMG") box.close();
  });

  // 8c) CPA saytga yuborish oynasi: lid ma'lumoti tugmadan olinadi (tugma jonli yangilanadi, oyna ichidagi tahrir esa buzilmaydi)
  var sheet = document.getElementById("cpa-oyna"), cpaForm = sheet && sheet.querySelector("form");
  function showStream() {
    var sel = cpaForm.elements.mahsulot, opt = sel && sel.selectedOptions[0], a = cpaForm.querySelector("[data-cpa-link]");
    if (!sel) return;
    var link = opt && opt.dataset.link, nokey = !!(opt && opt.dataset.nokey);
    a.hidden = !link;
    if (link) { a.href = link; a.textContent = link.replace("https://", ""); }
    cpaForm.querySelector("[data-cpa-nokey]").hidden = !nokey;
    cpaForm.querySelector("[data-cpa-send]").disabled = nokey;
    cpaForm.querySelector("[data-cpa-send] span").textContent = opt && opt.dataset.site ? opt.dataset.site + "'ga yuborish" : "Yuborish";
  }
  function openSheet(btn) {
    ["lid", "qayta", "ism", "telefon", "mahsulot"].forEach(function (n) { if (cpaForm.elements[n]) cpaForm.elements[n].value = btn.dataset[n] || ""; });
    var again = cpaForm.querySelector("[data-cpa-again]"); if (again) again.hidden = !btn.dataset.qayta;
    showStream(); sheet.showModal();
  }
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-cpa-open]");
    if (btn && !sheet) window.location.search = "?yubor=1";  // lid sahifa ochiq turganda kelgan
    else if (btn) openSheet(btn);
    else if (sheet && (e.target === sheet || e.target.closest("[data-sheet-close]"))) sheet.close();
  });
  if (sheet) {
    sheet.addEventListener("change", showStream);
    if (/[?&]yubor=1/.test(window.location.search)) {
      history.replaceState(null, "", window.location.pathname);
      openSheet(document.querySelector("[data-cpa-open]"));
    }
  }

  // 9) Saqlanmagan o'zgarishlar yo'qolib ketmasin
  var dirty = null;
  document.querySelectorAll("form[data-guard]").forEach(function (f) {
    f.addEventListener("input", function () { dirty = f; });
    f.addEventListener("submit", function () { if (dirty === f) dirty = null; });
  });
  window.addEventListener("beforeunload", function (e) { if (dirty) e.preventDefault(); });

  // 10) Uzun mahsulot ro'yxati faqat kerak bo'lganda to'ldiriladi (xotira sahifasi)
  function fillProducts(sel) {
    var src = document.getElementById("mahsulotlar-royxati");
    if (!src || sel.dataset.full) return;
    sel.dataset.full = "1";
    var value = sel.value;
    sel.replaceChildren(sel.options[0], src.content.cloneNode(true));
    sel.value = value;
  }
  ["focusin", "pointerdown"].forEach(function (ev) {
    document.addEventListener(ev, function (e) { var s = e.target.closest && e.target.closest("select[data-products]"); if (s) fillProducts(s); });
  });

  // 11) Jadval qatori — butun qator bosiladi (ichida havola bo'lsa, o'sha ishlaydi)
  document.addEventListener("click", function (e) {
    var tr = e.target.closest("tr[data-href]");
    if (!tr || e.target.closest("a,button,input,select,label")) return;
    window.location.href = tr.dataset.href;
  });

  // 12) Profil mahsulotlarini belgilash: kategoriya va «Hammasi» belgilari, sanoq, qidiruv
  var picker = document.querySelector("[data-picker]"), pickSearch = picker && picker.querySelector("[data-pick-search]");
  function boxes(root, shownOnly) { return Array.from(root.querySelectorAll((shownOnly ? ".pick-row:not([hidden]) " : "") + "[name=tanlandi]")); }
  function mark(head, list) {
    var n = list.filter(function (b) { return b.checked; }).length;
    head.checked = n > 0 && n === list.length; head.indeterminate = n > 0 && n < list.length;
    return n;
  }
  function recount() {
    picker.querySelectorAll(".pick-cat").forEach(function (cat) {
      var n = cat.querySelector("[data-pick-n]");  // CPA sayt ro'yxatida «hammasi» tugmasi yo'q
      if (n) n.textContent = mark(cat.querySelector("[data-pick-all]"), boxes(cat));
    });
    picker.querySelector("[data-pick-count]").textContent = mark(picker.querySelector("[data-pick-master]") || {}, boxes(picker));
  }
  if (pickSearch) {
    recount();
    picker.addEventListener("change", function (e) {
      var cat = e.target.closest(".pick-cat"), root = e.target.matches("[data-pick-master]") ? picker : e.target.matches("[data-pick-all]") ? cat : null;
      if (root) boxes(root, true).forEach(function (b) { b.checked = e.target.checked; });  // qidiruv yoqiq bo'lsa, faqat ko'ringanlari
      recount();
    });
    pickSearch.addEventListener("input", function (e) {
      e.stopPropagation();  // qidirish — o'zgarish emas
      var q = pickSearch.value.trim().toLowerCase(), any = false;
      picker.querySelectorAll(".pick-cat").forEach(function (cat) {
        var hit = false;
        if (cat.dataset.was === undefined) cat.dataset.was = cat.open ? "1" : "";
        cat.querySelectorAll(".pick-row").forEach(function (row) { row.hidden = row.dataset.name.indexOf(q) < 0; hit = hit || !row.hidden; });
        cat.hidden = !hit; any = any || hit;
        cat.open = q ? hit : !!cat.dataset.was;
        if (!q) delete cat.dataset.was;
      });
      picker.querySelector("[data-pick-none]").hidden = any;
    });
    pickSearch.addEventListener("keydown", function (e) { if (e.key === "Enter") e.preventDefault(); });
  }
})();
