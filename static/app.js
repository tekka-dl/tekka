(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };

  var form = $("form"), input = $("url"), go = $("go"), goLabel = $("go-label"), spin = $("spin");
  var msg = $("msg");
  var result = $("result"), thumb = $("thumb"), thumbSkel = $("thumb-skel"), platBadge = $("plat-badge");
  var rtitle = $("rtitle"), rmeta = $("rmeta");
  var progressWrap = $("progress-wrap"), bar = $("bar"), pct = $("pct"), speed = $("speed"), eta = $("eta");
  var dl = $("dl"), dlLabel = $("dl-label"), dlHint = $("dl-hint");
  var quals = $("quals"), chipsBox = $("chips");

  var state = { url: "", quality: "best", job: null, timer: null, busy: false, best: 0 };

  var QUALITIES = [
    { v: "best", label: "أعلى جودة" },
    { v: "2160", label: "4K", h: 2160 },
    { v: "1440", label: "2K", h: 1440 },
    { v: "1080", label: "1080p", h: 1080 },
    { v: "720", label: "720p", h: 720 },
    { v: "480", label: "480p", h: 480 },
    { v: "audio", label: "صوت MP3" }
  ];

  function showMsg(text, ok) {
    msg.hidden = false;
    msg.textContent = text;
    msg.className = ok ? "msg ok" : "msg";
  }
  function clearMsg() { msg.hidden = true; msg.textContent = ""; }

  function setBusy(on, label) {
    state.busy = on;
    go.disabled = on;
    spin.hidden = !on;
    goLabel.textContent = label || "نزّل الفيديو";
  }

  function dur(sec) {
    if (!sec) return "";
    sec = Math.round(sec);
    var m = Math.floor(sec / 60), s = sec % 60, h = Math.floor(m / 60);
    if (h) return h + ":" + String(m % 60).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    return m + ":" + String(s).padStart(2, "0");
  }

  function sizeText(n) {
    if (!n) return "";
    var u = ["B", "KB", "MB", "GB"], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return "\u200E" + (i === 0 ? Math.round(n) : n.toFixed(1)) + " " + u[i];
  }

  function api(path, body) {
    return fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (r) {
      return r.json().then(function (j) { return { ok: r.ok, body: j }; });
    });
  }

  /* ---------------- quality chips (optional, shown after the info lands) ---------------- */

  function buildChips() {
    chipsBox.innerHTML = "";
    var best = state.best || 0;

    QUALITIES.forEach(function (q) {
      if (q.h && (!best || q.h > best)) return;
      var b = document.createElement("button");
      b.type = "button";
      b.className = "chip" + (q.v === state.quality ? " on" : "");
      b.textContent = q.label;
      b.dataset.q = q.v;
      b.addEventListener("click", function () {
        if (q.v === state.quality) return;
        state.quality = q.v;
        Array.prototype.forEach.call(chipsBox.children, function (c) {
          c.classList.toggle("on", c.dataset.q === q.v);
        });
        startDownload();
      });
      chipsBox.appendChild(b);
    });

    quals.hidden = chipsBox.children.length < 2;
  }

  /* ---------------- download ---------------- */

  function poll() {
    if (!state.job) return;
    fetch("/api/job/" + state.job).then(function (r) { return r.json(); }).then(function (res) {
      if (!res.ok || !res.job) return;
      var job = res.job;

      if (job.title && rtitle.textContent !== job.title) {
        rtitle.textContent = job.title;
      }
      if (job.platform) platBadge.textContent = job.platform;

      if (job.status === "downloading" || job.status === "processing" || job.status === "queued") {
        var p = job.status === "processing" ? 99 : (job.progress || 0);
        bar.style.width = Math.max(p, 3) + "%";
        pct.textContent = job.status === "processing" ? "بنجهّز الملف…"
          : (job.status === "queued" ? "بنجهّز…" : Math.round(p) + "%");
        speed.textContent = job.speed ? sizeText(job.speed) + "/ث" : "";
        eta.textContent = job.eta ? "باقي " + dur(job.eta) : "";
        setBusy(true, "جاري التنزيل…");
      }

      if (job.status === "done") {
        clearInterval(state.timer);
        state.timer = null;
        bar.style.width = "100%";
        pct.textContent = "100%";
        speed.textContent = job.size ? sizeText(job.size) : "";
        eta.textContent = "";
        dl.href = job.url;
        dl.setAttribute("download", job.filename || "");
        dlLabel.textContent = "تنزيل الملف" + (job.size ? " · " + sizeText(job.size) : "");
        dl.hidden = false;
        dlHint.hidden = false;
        dlHint.textContent = job.no_audio
          ? "الفيديو نزل من غير صوت، لأن المنصة مش باعتة الصوت للسيرفر."
          : "لو مش بيتنزل لوحده، اضغط مطوّل على الزرار واختار «تنزيل الرابط».";
        setBusy(false, "فيديو تاني");
        clearMsg();
        dl.scrollIntoView({ behavior: "smooth", block: "center" });
      }

      if (job.status === "error") {
        clearInterval(state.timer);
        state.timer = null;
        setBusy(false, "جرب تاني");
        showMsg(job.error || "حصلت مشكلة في التنزيل.", false);
      }
    }).catch(function () { /* keep polling through blips */ });
  }

  function loadInfo() {
    api("/api/info", { url: state.url }).then(function (res) {
      if (!res.ok || !res.body.ok) return;
      var info = res.body.info;
      state.best = info.best_height || 0;
      if (info.title) rtitle.textContent = info.title;
      if (info.thumbnail) {
        thumb.src = info.thumbnail;
        thumb.hidden = false;
        thumbSkel.hidden = true;
      }
      if (info.platform) platBadge.textContent = info.platform;
      var bits = [];
      if (info.platform) bits.push(info.platform);
      if (info.duration) bits.push(dur(info.duration));
      if (info.best_height) bits.push("حتى " + info.best_height + "p");
      rmeta.textContent = bits.join(" · ");
      buildChips();
    }).catch(function () { /* the download itself still works */ });
  }

  function startDownload() {
    clearMsg();
    result.hidden = false;
    dl.hidden = true;
    dlHint.hidden = true;
    progressWrap.hidden = false;
    bar.style.width = "4%";
    pct.textContent = "0%";
    speed.textContent = "";
    eta.textContent = "";
    setBusy(true, "جاري التنزيل…");
    result.scrollIntoView({ behavior: "smooth", block: "nearest" });

    api("/api/download", { url: state.url, quality: state.quality }).then(function (res) {
      if (!res.ok || !res.body.ok) {
        setBusy(false, "جرب تاني");
        showMsg(res.body.error || "مش عارف أبدأ التنزيل.", false);
        return;
      }
      state.job = res.body.job_id;
      if (state.timer) clearInterval(state.timer);
      state.timer = setInterval(poll, 700);
      poll();
    }).catch(function () {
      setBusy(false, "جرب تاني");
      showMsg("الموقع مش بيرد. اتأكد من النت وجرب تاني.", false);
    });
  }

  /* ---------------- events ---------------- */

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    if (state.busy) return;

    var raw = (input.value || "").trim();
    var m = raw.match(/https?:\/\/[^\s<>"']+/);
    if (!m) { showMsg("الصق لينك الفيديو الأول.", false); input.focus(); return; }

    state.url = m[0];
    state.quality = "best";
    state.job = null;
    thumb.hidden = true;
    thumbSkel.hidden = false;
    thumb.removeAttribute("src");
    rtitle.textContent = "بنجهّز الفيديو…";
    rmeta.textContent = "";
    quals.hidden = true;
    chipsBox.innerHTML = "";
    startDownload();
    loadInfo();
  });

  $("paste").addEventListener("click", function () {
    if (!navigator.clipboard || !navigator.clipboard.readText) { input.focus(); return; }
    navigator.clipboard.readText().then(function (t) {
      if (!t) { input.focus(); return; }
      input.value = t.trim();
      form.dispatchEvent(new Event("submit", { cancelable: true }));
    }).catch(function () { input.focus(); });
  });

  input.addEventListener("input", function () {
    if (state.busy) return;
    if (state.url && input.value.trim() !== state.url) {
      result.hidden = true;
      clearMsg();
      setBusy(false, "نزّل الفيديو");
    }
  });
})();
