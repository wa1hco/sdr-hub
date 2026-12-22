(function () {
  "use strict";
  var API = "/api/sdr/v1";
  var BANDS = [
    { name: "40m CW", center: 7.050, span: 2.0 },
    { name: "20m", center: 14.175, span: 2.0 },
    { name: "15m", center: 21.225, span: 2.0 },
    { name: "10m", center: 28.850, span: 2.0 },
    { name: "6m Weak Signal", center: 50.200, span: 2.0 },
    { name: "2m Weak Signal", center: 144.200, span: 2.0 },
    { name: "2m FM", center: 146.000, span: 5.0 },
    { name: "Custom", center: null, span: null }
  ];
  var USABLE = 0.8;

  function $(id) { return document.getElementById(id); }
  var els = {};
  ["radio", "refresh", "band", "antenna", "center", "span", "gain", "autogain", "startstop", "notice",
   "noise", "peak", "snr", "peakhz", "radioinfo", "spectrum", "spectrum-mark", "waterfall", "waterfall-mark",
   "ruler", "tuned", "mode", "listen", "volume", "range", "audiostat", "subs", "nosubs", "inv"].forEach(function (id) { els[id] = $(id); });

  var state = { running: false, radio: null, inv: [], frame: null, tuned: null, noiseSmooth: null };

  // ---------------------------------------------------------------- helpers
  function api(method, path, body) {
    var opt = { method: method, headers: {} };
    if (body !== undefined) { opt.headers["Content-Type"] = "application/json"; opt.body = JSON.stringify(body); }
    return fetch(API + path, opt).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { throw new Error(j.error || ("HTTP " + r.status)); }
        return j;
      });
    });
  }
  function say(msg, isError) {
    els.notice.textContent = msg || "";
    els.notice.className = "notice" + (isError ? " error" : "");
  }
  function mhz(hz, digits) { return (hz / 1e6).toFixed(digits === undefined ? 4 : digits); }
  function fmt1(v) { return (v === null || v === undefined) ? "--" : Number(v).toFixed(1); }

  // ---------------------------------------------------------------- viridis
  var STOPS = [[68, 1, 84], [72, 36, 117], [65, 68, 135], [53, 95, 141], [42, 120, 142], [34, 144, 140],
               [34, 168, 132], [68, 191, 112], [122, 209, 81], [189, 223, 38], [253, 231, 37]];
  var LUT = (function () {
    var out = new Uint8ClampedArray(256 * 3);
    for (var i = 0; i < 256; i++) {
      var p = i / 255 * (STOPS.length - 1);
      var a = Math.min(Math.floor(p), STOPS.length - 2);
      var f = p - a;
      for (var c = 0; c < 3; c++) { out[i * 3 + c] = STOPS[a][c] + (STOPS[a + 1][c] - STOPS[a][c]) * f; }
    }
    return out;
  })();

  // ---------------------------------------------------------------- canvases
  var DPR = window.devicePixelRatio || 1;
  function sizeCanvas(cv) {
    var w = Math.max(200, Math.round(cv.clientWidth * DPR));
    var h = Math.max(20, Math.round(cv.clientHeight * DPR));
    if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; return true; }
    return false;
  }
  function sizeAll() {
    ["spectrum", "spectrum-mark", "waterfall", "waterfall-mark", "ruler"].forEach(function (id) {
      var cv = els[id];
      if (id.indexOf("mark") >= 0) { cv.style.width = cv.parentNode.clientWidth + "px"; }
      sizeCanvas(cv);
    });
    drawRuler(); drawMarks();
    if (state.frame) { drawSpectrum(state.frame); }
  }
  window.addEventListener("resize", sizeAll);

  function niceStep(spanHz, pixels) {
    var target = spanHz / Math.max(2, pixels / (110 * DPR));
    var mag = Math.pow(10, Math.floor(Math.log(target) / Math.LN10));
    var steps = [1, 2, 5, 10];
    for (var i = 0; i < steps.length; i++) { if (steps[i] * mag >= target) { return steps[i] * mag; } }
    return 10 * mag;
  }
  function freqToX(f, w) {
    var fr = state.frame; if (!fr) { return null; }
    return (f - (fr.center_hz - fr.sample_rate_hz / 2)) / fr.sample_rate_hz * w;
  }
  function xToFreq(x, w) {
    var fr = state.frame; if (!fr) { return null; }
    return fr.center_hz - fr.sample_rate_hz / 2 + x / w * fr.sample_rate_hz;
  }

  function drawRuler() {
    var cv = els.ruler, ctx = cv.getContext("2d"), w = cv.width, h = cv.height;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#ffffff"; ctx.fillRect(0, 0, w, h);
    var fr = state.frame; if (!fr) { return; }
    var lo = fr.center_hz - fr.sample_rate_hz / 2, hi = fr.center_hz + fr.sample_rate_hz / 2;
    var step = niceStep(fr.sample_rate_hz, w);
    ctx.fillStyle = "#1a2330"; ctx.strokeStyle = "#5b6778";
    ctx.font = (12 * DPR) + "px system-ui, sans-serif"; ctx.textAlign = "center";
    var digits = step >= 1e6 ? 1 : (step >= 1e5 ? 2 : (step >= 1e4 ? 3 : 4));
    for (var f = Math.ceil(lo / step) * step; f <= hi; f += step) {
      var x = freqToX(f, w);
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, 6 * DPR); ctx.stroke();
      ctx.fillText(mhz(f, digits), Math.min(Math.max(x, 30 * DPR), w - 30 * DPR), 19 * DPR);
    }
  }

  function drawSpectrum(fr) {
    var cv = els.spectrum, ctx = cv.getContext("2d"), w = cv.width, h = cv.height;
    ctx.fillStyle = "#ffffff"; ctx.fillRect(0, 0, w, h);
    var bins = fr.bins, n = bins.length;
    var floor = fr.noise_db - 10, top = Math.max(fr.peak_db + 4, fr.noise_db + 30);
    var padL = 0;
    function yOf(db) { return h - (Math.min(Math.max(db, floor), top) - floor) / (top - floor) * (h - 8 * DPR) - 2 * DPR; }
    // unusable edges
    var edge = (1 - USABLE) / 2 * (w - padL);
    ctx.fillStyle = "#eef1f5"; ctx.fillRect(padL, 0, edge, h); ctx.fillRect(w - edge, 0, edge, h);
    // grid
    ctx.strokeStyle = "#e3e8ef"; ctx.fillStyle = "#5b6778"; ctx.lineWidth = 1;
    ctx.font = (11 * DPR) + "px system-ui, sans-serif"; ctx.textAlign = "left";
    var dstep = (top - floor) > 70 ? 20 : 10;
    for (var d = Math.ceil(floor / dstep) * dstep; d <= top; d += dstep) {
      var y = yOf(d);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w, y); ctx.stroke();
      ctx.fillText(d.toFixed(0) + " dB", padL + 4 * DPR, y - 3 * DPR);
    }
    var lo = fr.center_hz - fr.sample_rate_hz / 2, step = niceStep(fr.sample_rate_hz, w);
    for (var f = Math.ceil(lo / step) * step; f <= lo + fr.sample_rate_hz; f += step) {
      var x = padL + (f - lo) / fr.sample_rate_hz * (w - padL);
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, h); ctx.stroke();
    }
    // noise floor line
    ctx.strokeStyle = "#009e73"; ctx.setLineDash([6 * DPR, 4 * DPR]);
    ctx.beginPath(); ctx.moveTo(padL, yOf(fr.noise_db)); ctx.lineTo(w, yOf(fr.noise_db)); ctx.stroke();
    ctx.setLineDash([]);
    // trace
    ctx.beginPath();
    for (var i = 0; i < n; i++) {
      var xx = padL + i / (n - 1) * (w - padL), yy = yOf(bins[i]);
      if (i === 0) { ctx.moveTo(xx, yy); } else { ctx.lineTo(xx, yy); }
    }
    ctx.lineWidth = 1.4 * DPR; ctx.strokeStyle = "#0072b2"; ctx.stroke();
    ctx.lineTo(w, h); ctx.lineTo(padL, h); ctx.closePath();
    ctx.fillStyle = "rgba(0,114,178,0.12)"; ctx.fill();
  }

  var wfCtx = null;
  function drawWaterfallRow(fr) {
    var cv = els.waterfall, w = cv.width, h = cv.height;
    wfCtx = wfCtx || cv.getContext("2d");
    var rowH = Math.max(1, Math.round(DPR * 1.5));
    wfCtx.drawImage(cv, 0, 0, w, h - rowH, 0, rowH, w, h - rowH);
    var img = wfCtx.createImageData(w, rowH);
    var range = Number(els.range.value);
    var s = state.noiseSmooth === null ? fr.noise_db : state.noiseSmooth;
    var lo = s - 6, bins = fr.bins, n = bins.length, scale = 255 / range;
    for (var x = 0; x < w; x++) {
      var v = bins[Math.min(n - 1, Math.floor(x / w * n))];
      var idx = Math.max(0, Math.min(255, Math.round((v - lo) * scale))) * 3;
      for (var r = 0; r < rowH; r++) {
        var o = (r * w + x) * 4;
        img.data[o] = LUT[idx]; img.data[o + 1] = LUT[idx + 1]; img.data[o + 2] = LUT[idx + 2]; img.data[o + 3] = 255;
      }
    }
    wfCtx.putImageData(img, 0, 0);
  }

  function drawMarks() {
    ["spectrum-mark", "waterfall-mark"].forEach(function (id) {
      var cv = els[id], ctx = cv.getContext("2d");
      ctx.clearRect(0, 0, cv.width, cv.height);
      if (state.tuned === null || !state.frame) { return; }
      var padL = 0;
      var x = padL + freqToX(state.tuned, cv.width - padL);
      if (x < 0 || x > cv.width) { return; }
      ctx.lineWidth = 3 * DPR; ctx.strokeStyle = "rgba(255,255,255,0.9)";
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, cv.height); ctx.stroke();
      ctx.lineWidth = 1.5 * DPR; ctx.strokeStyle = "#e69f00";
      ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, cv.height); ctx.stroke();
    });
  }

  // ------------------------------------------------------------ frames (SSE)
  function onFrame(fr) {
    var newGeom = !state.frame || state.frame.center_hz !== fr.center_hz || state.frame.sample_rate_hz !== fr.sample_rate_hz;
    state.noiseSmooth = state.noiseSmooth === null ? fr.noise_db : state.noiseSmooth * 0.9 + fr.noise_db * 0.1;
    state.frame = fr;
    if (newGeom) { drawRuler(); drawMarks(); wfCtx = null; els.waterfall.getContext("2d").clearRect(0, 0, els.waterfall.width, els.waterfall.height); }
    drawSpectrum(fr); drawWaterfallRow(fr);
    els.noise.textContent = fmt1(fr.noise_db);
    els.peak.textContent = fmt1(fr.peak_db);
    els.snr.textContent = fmt1(fr.snr_db);
    els.peakhz.textContent = mhz(fr.peak_hz, 4);
  }
  function openEvents() {
    var es = new EventSource(API + "/waterfall");
    es.onmessage = function (ev) { try { onFrame(JSON.parse(ev.data)); } catch (e) { /* ignore a bad frame */ } };
  }

  // ------------------------------------------------------------ controls
  function fillBands() {
    BANDS.forEach(function (b, i) {
      var o = document.createElement("option"); o.value = i; o.textContent = b.name; els.band.appendChild(o);
    });
  }
  function selectedRadio() {
    for (var i = 0; i < state.inv.length; i++) { if (state.inv[i].id === els.radio.value) { return state.inv[i]; } }
    return null;
  }
  function fillAntennas(list, current) {
    els.antenna.innerHTML = "";
    (list || []).forEach(function (a) {
      var o = document.createElement("option"); o.value = a; o.textContent = a; els.antenna.appendChild(o);
    });
    if (current) { els.antenna.value = current; }
  }
  function renderInventory(inv) {
    state.inv = inv.radios || [];
    var keep = els.radio.value;
    els.radio.innerHTML = "";
    state.inv.forEach(function (r) {
      var o = document.createElement("option"); o.value = r.id;
      o.textContent = r.name + (r.state === "running" ? " (running)" : (r.state === "in_use" ? " (busy in another program)" : "")) + (r.ready ? "" : " (later)");
      o.disabled = !r.ready;
      els.radio.appendChild(o);
    });
    var pick = keep;
    if (!pick) { for (var i = 0; i < state.inv.length; i++) { if (state.inv[i].id !== "sim:demo" && state.inv[i].ready) { pick = state.inv[i].id; break; } } }
    if (!pick) { pick = "sim:demo"; }
    els.radio.value = pick;
    var tb = els.inv.querySelector("tbody"); tb.innerHTML = "";
    state.inv.forEach(function (r) {
      var tr = document.createElement("tr");
      [r.name, r.family, r.state, r.note || ""].forEach(function (t) {
        var td = document.createElement("td"); td.textContent = t; tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    if (!state.running) { var r0 = selectedRadio(); if (r0) { fillAntennas(r0.antennas); } }
  }
  function applyBand() {
    var b = BANDS[Number(els.band.value)];
    if (b && b.center !== null) { els.center.value = b.center.toFixed(3); els.span.value = b.span.toFixed(1); }
  }
  function syncBand(r) {
    var idx = BANDS.length - 1;
    for (var i = 0; i < BANDS.length - 1; i++) {
      if (Math.abs(BANDS[i].center * 1e6 - r.center_hz) < 1 && Math.abs(BANDS[i].span * 1e6 - r.sample_rate_hz) < 1) { idx = i; }
    }
    if (document.activeElement !== els.band) { els.band.value = String(idx); }
    if (document.activeElement !== els.center) { els.center.value = (r.center_hz / 1e6).toFixed(3); }
    if (document.activeElement !== els.span) { els.span.value = (r.sample_rate_hz / 1e6).toFixed(1); }
  }
  function renderStatus(st) {
    state.running = !!st.running;
    var r = st.radio;
    state.radio = r;
    els.startstop.textContent = state.running ? "Stop" : "Start";
    els.startstop.className = "primary" + (state.running ? " running" : "");
    if (r && state.running) {
      els.radioinfo.textContent = r.name + " | " + mhz(r.center_hz, 3) + " MHz | " + (r.sample_rate_hz / 1e6).toFixed(2) + " MS/s | " + (r.antenna || "");
      if (document.activeElement !== els.antenna) { fillAntennas(r.antennas, r.antenna); }
      els.radio.value = r.id;
      syncBand(r);
    } else {
      els.radioinfo.textContent = r && r.error ? ("stopped: " + r.error) : "not running";
    }
    if (st.notice && !els.notice.classList.contains("error")) { say(st.notice, false); }
    if (r && r.error) { say(r.error, true); }
    var tb = els.subs.querySelector("tbody"); tb.innerHTML = "";
    (st.subscribers || []).forEach(function (s) {
      var tr = document.createElement("tr");
      [s.client, mhz(s.center_hz, 4), (s.bandwidth_hz / 1000).toFixed(1), (s.rate_hz / 1000).toFixed(1),
       s.streaming ? "yes" : "waiting", String(s.dropped)].forEach(function (t) {
        var td = document.createElement("td"); td.textContent = t; tr.appendChild(td);
      });
      tb.appendChild(tr);
    });
    els.nosubs.style.display = (st.subscribers || []).length ? "none" : "block";
  }
  function pollStatus() {
    api("GET", "/status").then(renderStatus).catch(function () { say("SDR Hub is not answering.", true); });
  }

  function startStop() {
    say("");
    if (state.running) {
      stopListening();
      api("POST", "/radio/stop", {}).then(renderStatus).catch(function (e) { say(e.message, true); });
      return;
    }
    var body = {
      radio_id: els.radio.value,
      center_hz: Math.round(Number(els.center.value) * 1e6),
      sample_rate_hz: Math.round(Number(els.span.value) * 1e6),
      antenna: els.antenna.value,
      auto_gain: els.autogain.checked,
      gain_db: Number(els.gain.value)
    };
    state.noiseSmooth = null;
    api("POST", "/radio/start", body).then(function (st) { renderStatus(st); say(st.notice || ""); })
      .catch(function (e) { say(e.message, true); });
  }
  function retune() {
    if (!state.running) { return; }
    var body = {
      center_hz: Math.round(Number(els.center.value) * 1e6),
      sample_rate_hz: Math.round(Number(els.span.value) * 1e6),
      antenna: els.antenna.value,
      auto_gain: els.autogain.checked,
      gain_db: Number(els.gain.value)
    };
    api("POST", "/radio/tune", body).then(function (st) { say(""); renderStatus(st); }).catch(function (e) { say(e.message, true); });
  }

  // ------------------------------------------------------------ click to tune + audio
  function pickFreq(ev) {
    if (!state.frame) { return; }
    var cv = ev.currentTarget, rect = cv.getBoundingClientRect();
    var isSpec = cv === els.spectrum;
    var padL = 0;
    var fx = (ev.clientX - rect.left) / rect.width;
    fx = (fx - padL) / (1 - padL);
    var f = state.frame.center_hz - state.frame.sample_rate_hz / 2 + Math.min(1, Math.max(0, fx)) * state.frame.sample_rate_hz;
    state.tuned = Math.round(f / 10) * 10;
    els.tuned.textContent = mhz(state.tuned, 4) + " MHz";
    drawMarks();
    if (listening) { startListening(); }
  }

  var ctx = null, gainNode = null, ctl = null, listening = false, nextTime = 0, gen = 0;
  function stopListening() {
    gen++;
    listening = false;
    if (ctl) { ctl.abort(); ctl = null; }
    els.listen.classList.remove("on"); els.listen.textContent = "Listen";
    els.audiostat.textContent = "";
  }
  function startListening() {
    if (state.tuned === null) { say("Click the waterfall first to choose a frequency.", true); return; }
    if (!state.running) { say("Start a radio first.", true); return; }
    if (ctl) { ctl.abort(); ctl = null; }
    gen++;
    var myGen = gen;
    if (!ctx) {
      var AC = window.AudioContext || window.webkitAudioContext;
      ctx = new AC(); gainNode = ctx.createGain(); gainNode.connect(ctx.destination);
    }
    if (ctx.state === "suspended") { ctx.resume(); }
    gainNode.gain.value = Number(els.volume.value) / 100;
    listening = true; els.listen.classList.add("on"); els.listen.textContent = "Listening";
    ctl = new AbortController();
    var url = API + "/audio?freq_hz=" + Math.round(state.tuned) + "&mode=" + els.mode.value;
    fetch(url, { signal: ctl.signal }).then(function (resp) {
      if (!resp.ok) { return resp.json().then(function (j) { throw new Error(j.error || "audio refused"); }); }
      var rate = Number(resp.headers.get("X-Sample-Rate")) || 48000;
      els.audiostat.textContent = "audio " + (rate / 1000).toFixed(1) + " kHz";
      var reader = resp.body.getReader();
      var carry = new Uint8Array(0);
      nextTime = 0;
      function pump() {
        return reader.read().then(function (res) {
          if (res.done || myGen !== gen) { return; }
          var chunk = res.value, buf = new Uint8Array(carry.length + chunk.length);
          buf.set(carry, 0); buf.set(chunk, carry.length);
          var usable = buf.length - (buf.length % 2);
          carry = buf.slice(usable);
          var n = usable / 2;
          if (n > 0) {
            var pcm = new Int16Array(buf.buffer, 0, n), f32 = new Float32Array(n);
            for (var i = 0; i < n; i++) { f32[i] = pcm[i] / 32768; }
            var ab = ctx.createBuffer(1, n, rate);
            ab.copyToChannel(f32, 0);
            var now = ctx.currentTime;
            if (nextTime < now + 0.05) { nextTime = now + 0.12; }
            if (nextTime - now < 0.8) {
              var src = ctx.createBufferSource();
              src.buffer = ab; src.connect(gainNode); src.start(nextTime);
              nextTime += n / rate;
            }
          }
          return pump();
        });
      }
      return pump();
    }).catch(function (e) {
      if (e && e.name === "AbortError") { return; }
      if (myGen === gen) { say(e.message || String(e), true); stopListening(); }
    });
  }

  // ------------------------------------------------------------ wiring
  els.startstop.addEventListener("click", startStop);
  els.refresh.addEventListener("click", function () {
    say("Looking for radios...");
    api("POST", "/inventory/refresh", {}).then(function (inv) { renderInventory(inv); say("Inventory refreshed."); })
      .catch(function (e) { say(e.message, true); });
  });
  els.radio.addEventListener("change", function () { var r = selectedRadio(); if (r && !state.running) { fillAntennas(r.antennas); } });
  els.band.addEventListener("change", function () { applyBand(); retune(); });
  ["center", "span"].forEach(function (id) {
    els[id].addEventListener("change", function () { els.band.value = String(BANDS.length - 1); retune(); });
  });
  els.antenna.addEventListener("change", retune);
  els.gain.addEventListener("change", function () { els.autogain.checked = false; retune(); });
  els.autogain.addEventListener("change", retune);
  els.spectrum.addEventListener("click", pickFreq);
  els.waterfall.addEventListener("click", pickFreq);
  els.listen.addEventListener("click", function () { if (listening) { stopListening(); } else { startListening(); } });
  els.mode.addEventListener("change", function () { if (listening) { startListening(); } });
  els.volume.addEventListener("input", function () { if (gainNode) { gainNode.gain.value = Number(els.volume.value) / 100; } });

  fillBands(); applyBand(); sizeAll();
  api("GET", "/inventory").then(function (inv) {
    renderInventory(inv);
    return api("GET", "/status");
  }).then(function (st) {
    renderStatus(st);
    if (st.running && st.radio) {
      els.center.value = (st.radio.center_hz / 1e6).toFixed(3);
      els.span.value = (st.radio.sample_rate_hz / 1e6).toFixed(1);
    }
  }).catch(function () { say("SDR Hub is not answering.", true); });
  openEvents();
  setInterval(pollStatus, 2000);
})();
