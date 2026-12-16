// Show mode: an always-on screen for a tablet (Echo-Show-like). Classic script on top of core.js, ES2018 only.
(function () {
  'use strict';
  const C = window.Core;
  const { $, setText, setIcon, safeUrl, now, toast, act } = C;
  const S = C.S;
  Object.assign(S, { memo: {}, np: null, cap: null, capHideAt: 0, wakeUntil: 0, night: false, timers: [], menu: false });

  function part(key, data, fn) {
    const sig = JSON.stringify(data);
    if (S.memo[key] === sig) return;
    S.memo[key] = sig;
    try { fn(data); } catch (e) { console.error('render ' + key, e); }
  }

  // ---------------------------------------------------------------- clock
  function tickClock() {
    const d = new Date(now() * 1000), parts = C.clockParts(d);
    setText($('#clock-hm'), parts[0]);
    setText($('#clock-ampm'), parts[1]);
    setText($('#date'), d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' }));
    setText($('#night-clock'), parts[0]);
    if (S.snap.ringing) setText($('#ring-time'), parts[0] + (parts[1] ? ' ' + parts[1] : ''));
  }

  // ---------------------------------------------------------------- snapshot
  function render(s) {
    const ringing = !!s.ringing;
    const st = ringing ? 'ringing' : ['listening', 'thinking', 'speaking'].indexOf(s.state) >= 0 ? s.state : 'idle';
    document.body.setAttribute('data-state', st);
    if (st !== 'listening') $('#mic').style.transform = '';
    if (typeof s.volume === 'number' && !(S.volAt && performance.now() - S.volAt < 1500)) setText($('#vol-num'), s.volume);
    $('#ring').hidden = !ringing;
    setText($('#ring-label'), s.ringing_label || 'Alarm');
    if (s.name) document.title = s.name;
    const np = s.now_playing && typeof s.now_playing === 'object' ? s.now_playing : null;
    part('np', np && [np.title, np.artist, np.thumbnail, !!np.radio, np.song, !!np.paused, np.duration], () => renderNP(np));
    syncProgress(np);
    part('wx', s.weather || null, renderWeather);
    part('timers', C.arr(s.timers), list => { S.timers = C.upcoming(list); tickNext(); });
    if (st === 'listening' && !S.cap) showCap({ turn: -1, heard: '', reply: 'Listening…', pending: true });
    if (st === 'idle' && S.cap && S.cap.pending && !S.cap.heard) S.capHideAt = Math.min(S.capHideAt || Infinity, Date.now() + 1500);
    tickClock();
    evalNight();
  }

  function renderWeather(w) {
    const box = $('#wx');
    if (!w || typeof w.temp_c !== 'number') { box.hidden = true; return; }
    box.hidden = false;
    setIcon($('#wx-icon'), C.wxIcon(w.condition));
    setText($('#wx-temp'), Math.round(w.temp_c) + '°');
    setText($('#wx-text'), C.cap(w.condition || ''));
    setText($('#wx-range'), typeof w.max_c === 'number' ? 'H ' + Math.round(w.max_c) + '°  L ' + Math.round(w.min_c) + '°' : '');
  }

  function tickNext() {
    const t = S.timers[0], box = $('#next');
    box.hidden = !t;
    if (t) {
      const d = C.describe(t, now()), left = t.due - now();
      setIcon($('#next-icon'), C.KIND[C.kindOf(t)][0]);
      setText($('#next-big'), d[0]);
      const k = C.kindOf(t), label = C.cap(String(t.label || t.text || '').trim());
      setText($('#next-sub'), k === 'timer' || k === 'sleep' ? (label || (k === 'sleep' ? 'Music stops' : 'Timer'))
        : (label || C.cap(k)) + ' · ' + C.inWords(Math.max(0, left)));
      box.classList.toggle('soon', left < 60 && left > -5);
    }
    const alarm = S.timers.filter(x => x.kind === 'alarm')[0];
    const d = new Date(now() * 1000);
    setText($('#night-sub'), alarm ? 'Alarm ' + C.clock(alarm.due) + ' · ' + C.dayWord(alarm.due)
      : d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' }));
  }

  // ---------------------------------------------------------------- now playing
  function renderNP(np) {
    document.body.classList.toggle('playing', !!np);
    $('#np').hidden = !np;
    C.backdrop.set(np && np.thumbnail);
    if (!np) return;
    setText($('#np-title'), np.title || (np.radio ? 'Radio' : 'Unknown track'));
    setText($('#np-sub'), np.radio ? (np.song || 'Live radio') : (np.artist || ''));
    setIcon($('#np-ph'), np.radio ? 'radio' : 'music');
    setIcon($('#np-toggle'), np.paused ? 'play' : 'pause');
    $('#np-progress').hidden = !!np.radio;
    const box = $('#np-art'), url = safeUrl(np.thumbnail);
    let img = box.querySelector('img');
    if (!url) { if (img) img.hidden = true; return; }
    if (!img) {
      img = C.h('img', { alt: '', referrerpolicy: 'no-referrer' });
      img.addEventListener('error', () => { img.hidden = true; });
      img.addEventListener('load', () => { img.hidden = false; });
      box.append(img);
    }
    if (img.getAttribute('src') !== url) { img.hidden = true; img.src = url; }
  }
  function syncProgress(np) {
    if (!np || np.radio || typeof np.position !== 'number') { S.np = null; return; }
    const dur = typeof np.duration === 'number' && np.duration > 0 ? np.duration : 0, paused = !!np.paused, prev = S.np;
    if (!prev || prev.paused !== paused || prev.dur !== dur || Math.abs(curPos() - np.position) > 1.2) {
      S.np = { pos: np.position, dur, paused, at: performance.now() };
    }
  }
  function curPos() {
    const p = S.np;
    if (!p) return 0;
    const x = p.pos + (p.paused ? 0 : (performance.now() - p.at) / 1000);
    return p.dur ? Math.min(x, p.dur) : x;
  }
  function tickProgress() {
    const p = S.np;
    if (!p || S.night) return;
    const pos = curPos();
    $('#np-fill').style.transform = 'scaleX(' + (p.dur ? pos / p.dur : 0).toFixed(4) + ')';
    setText($('#np-pos'), C.fmtTime(pos));
    setText($('#np-dur'), p.dur ? C.fmtTime(p.dur) : '');
  }

  // ---------------------------------------------------------------- live captions
  function showCap(c) {
    S.cap = c;
    S.capHideAt = 0;
    const box = $('#captions');
    setText($('#cap-heard'), c.heard);
    setText($('#cap-reply'), c.reply);
    $('#cap-reply').classList.toggle('pending', !!c.pending);
    box.hidden = false;
    document.body.classList.add('captioning');
    evalNight();
  }
  function onHeard(d) {
    if (!d) return;
    showCap({ turn: d.turn, heard: String(d.text || ''), reply: 'Thinking…', pending: true });
  }
  function onSentence(d) {
    if (!d || !d.text) return;
    const c = S.cap;
    const heard = c && (c.turn === d.turn || c.turn === -1) ? c.heard : '';
    showCap({ turn: d.turn, heard, reply: String(d.text), said: true }); // the sentence being spoken right now
  }
  function onTurnEnd(d) {
    if (!d) return;
    const c = S.cap;
    if (c && (c.turn === d.turn || c.turn === -1)) {
      if (!c.said && d.reply) showCap({ turn: d.turn, heard: c.heard, reply: String(d.reply), said: true });
      S.capHideAt = Date.now() + 9000;
    }
  }
  function tickCaptions() {
    if (S.cap && S.capHideAt && Date.now() > S.capHideAt) {
      S.cap = null;
      S.capHideAt = 0;
      $('#captions').hidden = true;
      document.body.classList.remove('captioning');
      evalNight();
    }
  }

  // ---------------------------------------------------------------- talk
  // the tablet's own mic: tap, talk, stop talking (or tap again) - the speaker answers out loud
  function tabletTalk() {
    const clear = () => {
      S.cap = null;
      $('#captions').hidden = true;
      document.body.classList.remove('captioning');
      render(S.snap);
    };
    C.talkHere({
      state(kind, text) {
        if (kind === 'listening') {
          document.body.setAttribute('data-state', 'listening');
          showCap({ turn: -1, heard: '', reply: 'Listening…', pending: true });
        } else if (kind === 'sending') {
          showCap({ turn: -1, heard: '', reply: 'One sec…', pending: true });
        } else {
          if (kind === 'error') toast(text, 'error');
          if (S.cap && S.cap.turn === -1) clear(); // (a real turn's captions take over by themselves)
        }
      },
      level(v) { $('#mic').style.transform = v ? 'scale(' + (1 + v * 0.1).toFixed(3) + ')' : ''; },
    });
  }
  function listen() {
    const sys = S.snap.system || {};
    if (sys.listen_available === false) {
      if (C.canRecord) { tabletTalk(); return; } // the speaker can't hear: the tablet listens instead
      toast(sys.mic_missing ? 'No microphone is plugged into the speaker yet.' : 'The speaker’s mic is off (text mode).', 'error');
      return;
    }
    document.body.setAttribute('data-state', 'listening');
    showCap({ turn: -1, heard: '', reply: 'Listening…', pending: true });
    act('listen').then(r => {
      if (r) return;
      S.cap = null;
      $('#captions').hidden = true;
      document.body.classList.remove('captioning');
      render(S.snap);
    });
  }
  function onLevel(d) {
    if (!d || typeof d.rms !== 'number' || document.body.getAttribute('data-state') !== 'listening') return;
    const v = Math.min(1, Math.sqrt(Math.max(0, d.rms) / 4000));
    $('#mic').style.transform = 'scale(' + (1 + v * 0.1).toFixed(3) + ')';
  }

  // ---------------------------------------------------------------- night mode + burn-in protection
  function evalNight() {
    const s = S.snap;
    const night = !!s.quiet_now && !s.now_playing && !s.ringing && !S.cap && (!s.state || s.state === 'idle') && Date.now() > S.wakeUntil;
    if (night === S.night) return;
    S.night = night;
    document.body.classList.toggle('is-night', night);
    $('#night').hidden = !night;
    if (night) { closeMenu(); setTimeout(drift, 50); }
  }
  function drift() {
    if (S.night) { // move the dim clock somewhere new
      const el = $('#night-pos');
      const x = Math.random() * Math.max(0, window.innerWidth - el.offsetWidth);
      const y = Math.random() * Math.max(0, window.innerHeight - el.offsetHeight);
      el.style.transform = 'translate(' + Math.round(x) + 'px,' + Math.round(y) + 'px)';
    } else { // nudge the whole layout a few pixels
      const dx = Math.round(Math.random() * 16 - 8), dy = Math.round(Math.random() * 12 - 6);
      $('#stage').style.transform = 'translate(' + dx + 'px,' + dy + 'px)';
    }
  }

  // ---------------------------------------------------------------- keep the screen awake
  let lock = null;
  function wakeStatus(ok, transient) {
    setText($('#wake-status'), ok ? 'On: this page keeps the screen awake'
      : 'This browser can’t (it needs HTTPS and a recent browser). Use the tablet’s own setting');
    if (!ok && !transient && C.store('show-tip') !== '1') $('#tip').hidden = false;
  }
  async function keepAwake() {
    if (!('wakeLock' in navigator) || !window.isSecureContext) { wakeStatus(false); return; }
    if (lock || document.hidden) return;
    try {
      lock = await navigator.wakeLock.request('screen');
      wakeStatus(true);
      lock.addEventListener('release', () => { lock = null; });
    } catch (e) {
      wakeStatus(false);
    }
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) keepAwake(); });

  // ---------------------------------------------------------------- menu
  function closeMenu() { S.menu = false; $('#menu').hidden = true; }
  function bind() {
    const root = document.documentElement;
    const reqFs = root.requestFullscreen || root.webkitRequestFullscreen;
    if (!reqFs) $('#fs-btn').hidden = true;
    $('#fs-btn').addEventListener('click', () => { try { reqFs.call(root); } catch (e) { /* not allowed */ } closeMenu(); });
    $('#menu-btn').addEventListener('click', () => { S.menu = !S.menu; $('#menu').hidden = !S.menu; });
    const lt = $('#lite-toggle');
    lt.checked = root.classList.contains('lite');
    lt.addEventListener('change', () => C.lite(lt.checked));
    $('#tip-ok').addEventListener('click', () => { C.store('show-tip', '1'); $('#tip').hidden = true; });
    $('#ring-snooze').addEventListener('click', () => { $('#ring').hidden = true; act('snooze', {}, 'Snoozed'); });
    $('#ring-stop').addEventListener('click', () => { $('#ring').hidden = true; act('stop'); });
    // tap: the speaker listens (or this tablet, if the speaker has no mic); hold: always this tablet's mic
    for (const b of C.$$('#show-vol [data-vol]')) b.addEventListener('click', () => {
      const v = Math.max(0, Math.min(10, (+S.snap.volume || 0) + +b.getAttribute('data-vol')));
      S.snap.volume = v; S.volAt = performance.now(); setText($('#vol-num'), v);
      act('control', { action: 'volume', value: v });
    });
    const mic = $('#mic');
    let holdTimer = 0, held = false;
    if (window.PointerEvent && C.canRecord) {
      mic.addEventListener('pointerdown', () => { held = false; holdTimer = setTimeout(() => { held = true; tabletTalk(); }, 450); });
      ['pointerup', 'pointercancel', 'pointerleave'].forEach(ev => mic.addEventListener(ev, () => clearTimeout(holdTimer)));
      mic.addEventListener('contextmenu', e => e.preventDefault());
    }
    mic.addEventListener('click', () => { if (held) { held = false; return; } listen(); });
    $('#captions').addEventListener('click', C.stopTalking); // tap the captions = done talking

    document.addEventListener('click', e => {
      const ctl = e.target.closest('[data-ctl]');
      if (ctl) {
        const a = ctl.getAttribute('data-ctl');
        if (a === 'toggle' && S.np) {
          S.np = { pos: curPos(), dur: S.np.dur, paused: !S.np.paused, at: performance.now() };
          setIcon($('#np-toggle'), S.np.paused ? 'play' : 'pause');
        }
        act('control', { action: a });
        return;
      }
      keepAwake(); // some browsers only grant the wake lock after a tap
      if (S.night) { S.wakeUntil = Date.now() + 20000; evalNight(); return; } // first tap just wakes the screen
      if (S.menu && !e.target.closest('.menu, #menu-btn')) { closeMenu(); return; }
      if (e.target.closest('button, a, input, label, .np, .captions, .menu, .tip, .overlay, .ring-overlay, .next')) return;
      listen(); // tapping anywhere empty talks to the speaker
    });
  }

  // ---------------------------------------------------------------- go
  bind();
  tickClock();
  let ticks = 0;
  setInterval(() => {
    if (document.hidden) return;
    ticks++;
    tickProgress();
    if (ticks % 2) return; // once a second from here
    tickClock();
    tickNext();
    tickCaptions();
    if (S.wakeUntil && Date.now() > S.wakeUntil) { S.wakeUntil = 0; evalNight(); }
    if (ticks % (S.night ? 120 : 480) === 0) drift(); // night clock moves every minute, the layout every 4 minutes
  }, 500);
  keepAwake();
  C.live({
    snapshot: render, level: onLevel, heard: onHeard, sentence: onSentence, turn_end: onTurnEnd,
    toast: d => { if (d && d.text) toast(d.text, d.kind); },
    follow_up: d => { if (C.canRecord) C.followUp(d, tabletTalk); },
  }).start();
})();
