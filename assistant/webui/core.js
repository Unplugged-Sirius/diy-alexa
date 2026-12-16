// Shared runtime for the dashboard (app.js) and Show mode (show.js): API + PIN, live connection (SSE with a
// polling fallback), toasts, formatting, the blurred-art backdrop and the "Reduce effects" switch.
// Classic script, ES2018 only (no ?. ?? or optional catch binding) so old tablets (Chrome 70, iPad Safari 12) parse it.
// Untrusted strings (titles, transcripts...) only ever go into textContent or attributes.
(function () {
  'use strict';

  // ---------------------------------------------------------------- polyfills for old tablets
  if (!Element.prototype.replaceChildren) {
    Element.prototype.replaceChildren = function () {
      while (this.lastChild) this.removeChild(this.lastChild);
      this.append.apply(this, arguments);
    };
  }

  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.prototype.slice.call((r || document).querySelectorAll(s));
  const SVGNS = 'http://www.w3.org/2000/svg';

  function flat(list, out) {
    for (const x of list) {
      if (Array.isArray(x)) flat(x, out);
      else out.push(x);
    }
    return out;
  }
  function h(tag, props) {
    const el = document.createElement(tag);
    if (props) for (const k of Object.keys(props)) {
      const v = props[k];
      if (v == null || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k === 'text') el.textContent = v;
      else if (k.slice(0, 2) === 'on') el.addEventListener(k.slice(2), v);
      else el.setAttribute(k, v === true ? '' : v);
    }
    const kids = flat(Array.prototype.slice.call(arguments, 2), []);
    for (const c of kids) if (c != null && c !== false) el.append(c instanceof Node ? c : String(c));
    return el;
  }
  function icon(name, cls) {
    const s = document.createElementNS(SVGNS, 'svg');
    s.setAttribute('class', cls || 'ic');
    s.setAttribute('aria-hidden', 'true');
    const u = document.createElementNS(SVGNS, 'use');
    u.setAttribute('href', '#i-' + name);
    u.setAttributeNS('http://www.w3.org/1999/xlink', 'xlink:href', '#i-' + name); // Safari 12
    s.append(u);
    return s;
  }
  function setIcon(use, name) {
    use.setAttribute('href', '#i-' + name);
    use.setAttributeNS('http://www.w3.org/1999/xlink', 'xlink:href', '#i-' + name);
  }
  const tile = name => h('span', { class: 'tile' }, icon(name));
  function setText(el, t) { t = t == null ? '' : String(t); if (el && el.textContent !== t) el.textContent = t; }
  const cap = s => { s = String(s || ''); return s.charAt(0).toUpperCase() + s.slice(1); };
  const pad = n => String(n).padStart(2, '0');
  const arr = x => (Array.isArray(x) ? x : []);
  const obj = x => (x && typeof x === 'object' ? x : {});
  const safeUrl = u => (typeof u === 'string' && /^https?:\/\//i.test(u) ? u : '');
  const cssUrl = u => 'url("' + u.replace(/["\\\n\r]/g, c => encodeURIComponent(c)) + '")';
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { /* private mode */ } return null; }

  // ---------------------------------------------------------------- state shared with the pages
  const S = { snap: {}, pin: store('pin') || '', offset: 0, conn: 'connecting' };
  const now = () => Date.now() / 1000 + S.offset; // the speaker's clock

  // ---------------------------------------------------------------- toasts
  function toast(text, kind, ms) {
    const box = $('#toasts');
    if (!box) return;
    const el = h('div', { class: 'toast' + (kind === 'error' ? ' error' : ''), role: kind === 'error' ? 'alert' : 'status',
      text: String(text || '').slice(0, 300) });
    box.append(el);
    while (box.children.length > 3) box.removeChild(box.firstChild);
    setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 320); }, ms || (kind === 'error' ? 5000 : 2400));
  }

  // ---------------------------------------------------------------- api + PIN
  let pinPromise = null;
  const pinListeners = [];
  function askPin(msg) {
    if (pinPromise) return pinPromise;
    const ov = $('#pin'), input = $('#pin-input'), m = $('#pin-msg');
    if (msg) { m.textContent = msg; m.classList.add('err'); }
    ov.hidden = false;
    input.value = '';
    setTimeout(() => input.focus(), 50);
    pinPromise = new Promise(resolve => {
      $('#pin-form').onsubmit = e => {
        e.preventDefault();
        S.pin = input.value.trim();
        store('pin', S.pin);
        ov.hidden = true;
        pinPromise = null;
        resolve();
        pinListeners.forEach(f => f());
      };
    });
    return pinPromise;
  }
  async function api(path, body, type) {
    for (let tries = 0; tries < 5; tries++) {
      const headers = {};
      if (S.pin) headers['X-Pin'] = S.pin;
      const init = { method: body === undefined ? 'GET' : 'POST', headers, cache: 'no-store', credentials: 'same-origin' };
      if (typeof Blob !== 'undefined' && body instanceof Blob) { headers['Content-Type'] = type; init.body = body; }
      else if (body !== undefined) { headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(body); }
      const r = await fetch(path, init);
      if (r.status === 401 || r.status === 429) {
        await askPin(r.status === 429 ? 'Too many wrong tries. Wait a minute, then try again.'
          : S.pin ? 'That PIN didn’t work. Try again.' : '');
        continue;
      }
      let j = null;
      try { j = await r.json(); } catch (e) { /* not json */ }
      if (!r.ok || (j && j.ok === false)) {
        throw new Error((j && (j.error || j.message)) || (r.ok ? 'That didn’t work' : 'Request failed (' + r.status + ')'));
      }
      return j || {};
    }
    throw new Error('PIN required');
  }
  async function act(action, body, okMsg) {
    try {
      const r = await api('/api/' + action, body || {});
      if (okMsg) toast(r.message || okMsg); // e.g. timers/snooze reply with what the speaker would say
      return r;
    } catch (e) {
      toast(e.message || 'Something went wrong', 'error');
      return null;
    }
  }

  // ---------------------------------------------------------------- live connection
  // handlers: {snapshot, level, heard, sentence, turn_end, toast, conn}
  function live(handlers) {
    let es = null, esTimer = 0, pollTimer = 0, pollBusy = false, lastMsg = 0;
    const call = (name, d) => { const f = handlers[name]; if (f) { try { f(d); } catch (e) { console.error(name, e); } } };
    function setConn(c) {
      S.conn = c;
      const off = $('#offline');
      if (off) off.hidden = c !== 'offline';
      call('conn', c);
    }
    function onSnapshot(s) {
      if (!s || typeof s !== 'object') return;
      S.snap = s;
      if (typeof s.server_now === 'number') S.offset = s.server_now - Date.now() / 1000;
      call('snapshot', s);
    }
    function connect() {
      clearTimeout(esTimer);
      if (es) { es.close(); es = null; }
      if (document.hidden) return;
      if (!window.EventSource) { startPolling(); return; }
      const src = new EventSource('/api/events' + (S.pin ? '?pin=' + encodeURIComponent(S.pin) : ''));
      es = src;
      lastMsg = performance.now();
      src.onopen = () => { if (es === src) { setConn('live'); stopPolling(); } };
      src.onerror = () => {
        if (es !== src) return;
        if (S.conn === 'live') setConn('retry');
        startPolling();
        if (src.readyState === 2) { es = null; esTimer = setTimeout(connect, 4000); }
      };
      const on = (name, fn) => src.addEventListener(name, e => {
        lastMsg = performance.now();
        let d;
        try { d = JSON.parse(e.data); } catch (err) { return; }
        fn(d);
      });
      on('snapshot', onSnapshot);
      ['level', 'heard', 'sentence', 'turn_end', 'toast', 'follow_up'].forEach(n => on(n, d => call(n, d)));
      on('ping', () => {});
    }
    function startPolling() { if (!pollTimer) { pollTimer = setInterval(poll, 2000); poll(); } }
    function stopPolling() { clearInterval(pollTimer); pollTimer = 0; }
    async function poll() {
      if (pollBusy || pinPromise) return;
      pollBusy = true;
      try {
        onSnapshot(await api('/api/state'));
        if (S.conn !== 'live') setConn('poll');
      } catch (e) { setConn('offline'); }
      pollBusy = false;
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) { clearTimeout(esTimer); if (es) { es.close(); es = null; } stopPolling(); }
      else connect();
    });
    pinListeners.push(() => { if (!es) connect(); });
    setInterval(() => { // the stream can die silently (Wi-Fi drop, sleeping tablet): the server pings every 15 s
      if (es && es.readyState === 1 && performance.now() - lastMsg > 45000) connect();
    }, 5000);
    return {
      async start() {
        try { onSnapshot(await api('/api/state')); setConn('poll'); } catch (e) { setConn('offline'); }
        connect();
      },
      reconnect: connect,
      refresh: poll,
    };
  }

  // ---------------------------------------------------------------- talk through this phone / tablet
  // Tap-to-talk with this device's mic: records until you stop talking (or tap again), then the speaker
  // transcribes it and answers out loud. Browsers only allow the mic on https (or localhost).
  const canRecord = !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  let talking = null;
  function micError(e) {
    const n = e && e.name;
    return n === 'NotAllowedError' ? 'Microphone permission was denied. Allow it in your browser’s site settings.'
      : n === 'NotFoundError' ? 'No microphone found on this device.' : 'Can’t use the microphone: ' + ((e && e.message) || n);
  }
  // ui: { state(kind, text) with kind = listening | sending | idle | error, level(0..1) }. Resolves to what was heard.
  async function talkHere(ui) {
    if (talking) { talking.done(); return ''; }  // second tap: finished talking
    const AC = window.AudioContext || window.webkitAudioContext;
    const t = { chunks: [], spoke: false, over: false };
    t.done = () => { t.over = true; };           // (replaced once recording starts)
    talking = t;
    api('/api/hush', {}).catch(() => {});       // interrupt: STG stops talking, music goes quiet
    let ctx = null;
    try { ctx = AC ? new AC() : null; } catch (e) { ctx = null; } // made during the tap, so it's allowed to run
    const end = () => { if (talking === t) talking = null; if (ctx && ctx.close) ctx.close().catch(() => {}); };
    try {
      t.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
    } catch (e) {
      end();
      ui.state('error', micError(e));
      return '';
    }
    if (t.over) { // tapped again while the permission prompt was up
      t.stream.getTracks().forEach(x => x.stop());
      end();
      ui.state('idle', '');
      return '';
    }
    const types = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4', 'audio/webm', 'audio/ogg'];
    const type = types.filter(x => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(x))[0] || '';
    try { t.mr = new MediaRecorder(t.stream, type ? { mimeType: type, audioBitsPerSecond: 32000 } : undefined); }
    catch (e) { t.mr = new MediaRecorder(t.stream); }
    const stopped = new Promise(res => { t.mr.onstop = res; });
    t.mr.ondataavailable = e => { if (e.data && e.data.size) t.chunks.push(e.data); };
    t.done = () => { if (!t.over) { t.over = true; if (t.mr.state !== 'inactive') t.mr.stop(); } };
    t.mr.start(250);
    ui.state('listening', 'Listening… just stop talking when you’re done');
    // end of speech: the room's level = the quietest moment so far (not the first moment - people often start
    // talking the instant they tap); speech = clearly louder than that; then ~1.2 s of quiet = done
    const t0 = performance.now();
    let floor = 1, peak = 0, quietMs = 0, timer = 0;
    if (ctx && ctx.createMediaStreamSource) {
      if (ctx.resume) ctx.resume().catch(() => {});
      const an = ctx.createAnalyser();
      an.fftSize = 1024;
      ctx.createMediaStreamSource(t.stream).connect(an);
      const buf = new Uint8Array(an.fftSize);
      timer = setInterval(() => {
        an.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) { const v = (buf[i] - 128) / 128; sum += v * v; }
        const rms = Math.sqrt(sum / buf.length), el = performance.now() - t0;
        floor = Math.min(floor, Math.max(rms, 0.002));
        peak = Math.max(peak, rms);
        ui.level(Math.min(1, rms * 6));
        t.spoke = peak > Math.max(floor * 4, 0.03);
        quietMs = rms < Math.max(floor * 3, 0.015, peak * 0.12) ? quietMs + 50 : 0;
        if ((t.spoke && quietMs >= 1200 && el > 1000) || (!t.spoke && el > 7000) || el > 20000) t.done();
      }, 50);
    } else {
      timer = setTimeout(t.done, 6000); // no Web Audio (very old browser): fixed 6 s window
      t.spoke = true;
    }
    await stopped;
    clearInterval(timer); clearTimeout(timer);
    t.stream.getTracks().forEach(x => x.stop());
    end();
    ui.level(0);
    if (!t.spoke || performance.now() - t0 < 600) { S.convoAt = 0; ui.state('idle', ''); return ''; }
    const ctype = (t.mr.mimeType || (t.chunks[0] && t.chunks[0].type) || 'audio/webm').split(';')[0];
    ui.state('sending', 'Working out what you said…');
    try {
      const res = await api('/api/voice', new Blob(t.chunks, { type: ctype }), ctype);
      ui.state('idle', '');
      S.convoAt = res && res.heard ? Date.now() : 0; // our turn: keep the conversation going
      return (res && res.heard) || '';
    } catch (e) {
      ui.state('error', e.message || 'Upload failed');
      return '';
    }
  }

  function stopTalking() { if (talking) talking.done(); }
  // conversation mode: STG answered something this device asked -> listen again (it says when we're done)
  function followUp(d, talk) {
    const mine = S.convoAt && Date.now() - S.convoAt < 120000;
    if (d && d.listen && mine && !talking) talk(); else if (d && !d.listen) S.convoAt = 0;
  }

  // ---------------------------------------------------------------- formatting
  const fmtTime = s => {
    s = Math.max(0, Math.floor(s || 0));
    const hh = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60);
    return hh ? hh + ':' + pad(m) + ':' + pad(s % 60) : m + ':' + pad(s % 60);
  };
  const clock = ep => new Date(ep * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  function clockParts(d) { // "7:05" + "PM" (or "19:05" + "" in 24-hour locales)
    const s = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    const m = /^(.*?\d{1,2}[:.]\d{2})\s*(.*)$/.exec(s);
    return m ? [m[1], m[2]] : [s, ''];
  }
  function dayWord(ep) {
    const d = new Date(ep * 1000), t = new Date(now() * 1000);
    const days = Math.round((new Date(d.getFullYear(), d.getMonth(), d.getDate()) - new Date(t.getFullYear(), t.getMonth(), t.getDate())) / 864e5);
    if (days === 0) return 'Today';
    if (days === 1) return 'Tomorrow';
    if (days > 1 && days < 7) return d.toLocaleDateString([], { weekday: 'long' });
    return d.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });
  }
  function inWords(sec) {
    if (sec < 60) return 'in under a minute';
    const m = Math.round(sec / 60);
    if (m < 60) return 'in ' + m + ' min';
    const hh = Math.floor(m / 60), mm = m % 60;
    if (hh < 24) return mm ? 'in ' + hh + ' h ' + mm + ' min' : 'in ' + hh + ' h';
    const d = Math.round(hh / 24);
    return 'in ' + d + ' day' + (d > 1 ? 's' : '');
  }
  const KIND = { timer: ['hourglass', 'Timers'], sleep: ['moon', 'Sleep timer'], alarm: ['alarm', 'Alarms'], reminder: ['bell', 'Reminders'] };
  const REPEAT = { daily: 'Every day', weekdays: 'Weekdays', weekends: 'Weekends' };
  function repeatText(r) {
    r = String(r || '').trim().toLowerCase();
    return REPEAT[r] || r.split(/[ ,]+/).filter(Boolean).map(cap).join(', ');
  }
  const kindOf = t => (KIND[t.kind] ? t.kind : 'timer');
  // [big text, detail] for a timer / alarm / reminder at server time n
  function describe(t, n) {
    const left = Math.max(0, t.due - n), label = String(t.label || '').trim();
    const k = kindOf(t);
    if (k === 'timer' || k === 'sleep') {
      return [fmtTime(Math.ceil(left)), [label ? cap(label) : k === 'sleep' ? 'Music stops' : 'Timer', 'ends ' + clock(t.due)].join(' · ')];
    }
    const bits = [];
    if (k === 'reminder') bits.push(cap(label || t.text || 'Reminder'));
    else if (label) bits.push(cap(label));
    bits.push(t.repeat ? repeatText(t.repeat) : dayWord(t.due));
    bits.push(inWords(left));
    return [clock(t.due), bits.join(' · ')];
  }
  function upcoming(timers) {
    return arr(timers).filter(t => t && typeof t.due === 'number').sort((a, b) => a.due - b.due);
  }

  // ---------------------------------------------------------------- backdrop (blurred art <-> aurora)
  const backdrop = {
    cur: '', flip: false,
    set(url) {
      url = safeUrl(url);
      if (url === this.cur) return;
      this.cur = url;
      const a = $('#art-a'), b = $('#art-b');
      if (!a || !b) return;
      const clear = () => { a.classList.remove('on'); b.classList.remove('on'); document.body.classList.remove('has-art'); };
      if (!url) { clear(); return; }
      const img = new Image(); // preload, so the crossfade never shows a half-loaded image
      img.referrerPolicy = 'no-referrer';
      img.onload = () => {
        if (this.cur !== url) return;
        const next = this.flip ? a : b, prev = this.flip ? b : a;
        this.flip = !this.flip;
        next.style.backgroundImage = cssUrl(url);
        next.classList.add('on');
        prev.classList.remove('on');
        document.body.classList.add('has-art');
      };
      img.onerror = () => { if (this.cur === url) clear(); };
      img.src = url;
    },
  };

  // ---------------------------------------------------------------- "Reduce effects"
  const LITE = 'reduce-effects';
  function lite(on) {
    if (on !== undefined) store(LITE, on ? '1' : '0');
    const saved = store(LITE);
    let v = saved === '1';
    if (saved == null && window.matchMedia) v = matchMedia('(prefers-reduced-transparency: reduce)').matches;
    document.documentElement.classList.toggle('lite', v);
    return v;
  }
  lite();
  function onMedia(q, fn) { // Safari < 14 has no addEventListener on MediaQueryList
    const m = window.matchMedia ? matchMedia(q) : null;
    if (!m) return;
    if (m.addEventListener) m.addEventListener('change', fn);
    else if (m.addListener) m.addListener(fn);
  }

  function wxIcon(condition) {
    const c = String(condition || ''), hr = new Date(now() * 1000).getHours(), night = hr >= 19 || hr < 6;
    const ic = /thunder|storm/i.test(c) ? 'storm' : /rain|drizzle|shower/i.test(c) ? 'rain'
      : /partly|mainly clear|few cloud/i.test(c) ? 'partly' : /cloud|overcast|fog|mist|haze|snow/i.test(c) ? 'cloud' : 'sun';
    return ic === 'sun' && night ? 'moon' : ic;
  }

  // Safari 12 only understands xlink:href on <use>; copy href over for the static icons in the page
  $$('use').forEach(u => { const v = u.getAttribute('href'); if (v && !u.getAttribute('xlink:href')) setIcon(u, v.replace('#i-', '')); });

  window.Core = {
    $, $$, h, icon, setIcon, tile, setText, cap, pad, arr, obj, safeUrl, store, S, now, toast, api, act, askPin, live,
    canRecord, talkHere, stopTalking, followUp,
    fmtTime, clock, clockParts, dayWord, inWords, KIND, REPEAT, repeatText, kindOf, describe, upcoming, backdrop, lite, onMedia, wxIcon,
  };
})();
