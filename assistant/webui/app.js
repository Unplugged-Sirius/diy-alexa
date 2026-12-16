// Dashboard (phone / laptop). Classic script on top of core.js; ES2018 only so older browsers still parse it.
(function () {
  'use strict';
  const C = window.Core;
  const { $, $$, h, icon, setIcon, setText, cap, arr, safeUrl, now, toast, act, api } = C;
  const S = C.S;
  Object.assign(S, {
    route: 'home', live: null, np: null, memo: {}, countdowns: [], listSel: null, newList: null,
    busy: {}, levels: [], lastLevelAt: 0, uptime: null, seeking: false, name: '',
  });
  const recent = (k, ms) => !!S.busy[k] && performance.now() - S.busy[k] < (ms || 2500); // user just touched it

  // ---------------------------------------------------------------- snapshot -> DOM (only parts that changed)
  function part(key, data, fn) {
    const sig = JSON.stringify(data);
    if (S.memo[key] === sig) return;
    S.memo[key] = sig;
    try { fn(data); } catch (e) { console.error('render ' + key, e); }
  }
  function render() {
    const s = S.snap;
    const np = s.now_playing && typeof s.now_playing === 'object' ? s.now_playing : null;
    part('state', [s.state, !!s.ringing, s.ringing_label || '', s.name, s.quiet_now], renderState);
    part('np', np && [np.title, np.artist, np.thumbnail, !!np.radio, np.song, !!np.paused, np.duration], () => renderNP(np));
    syncProgress(np);
    part('queue', arr(s.queue), renderQueue);
    part('timers', arr(s.timers), renderTimers);
    part('lists', [s.lists, S.listSel, S.newList], renderLists);
    part('memory', arr(s.memory), renderMemory);
    part('turns', arr(s.turns), renderTurns);
    part('routines', arr(s.routines), renderRoutines);
    part('weather', s.weather || null, renderWeather);
    part('settings', s.settings || {}, renderSettings);
    part('volume', s.volume, renderVolume);
    const sys = s.system || {};
    if (typeof sys.uptime_s === 'number') S.uptime = { base: sys.uptime_s, at: performance.now() };
    part('system', [Object.assign({}, sys, { uptime_s: 0 }), s.name], renderSystem);
  }

  // ---------------------------------------------------------------- state / header
  const STATE_TEXT = { idle: 'Ready', listening: 'Listening…', thinking: 'Thinking…', speaking: 'Speaking', ringing: 'Alarm ringing' };
  function renderState([state, ringing, label, name]) {
    const st = ringing ? 'ringing' : STATE_TEXT[state] ? state : 'idle';
    document.body.setAttribute('data-state', st);
    for (const el of $$('[data-statetext]')) setText(el, STATE_TEXT[st]);
    $('#ringing').hidden = !ringing;
    setText($('#ringing-text'), label || 'Alarm ringing');
    $('#live-stop').hidden = !(st === 'thinking' || st === 'speaking');
    if (st !== 'listening') $('#orb').style.transform = '';
    if (name) {
      for (const el of $$('.brand-name')) setText(el, name);
      S.name = String(name);
      setTitle();
    }
    greet();
    renderLive();
  }
  const TITLES = { home: '', music: 'Music', alarms: 'Alarms & timers', lists: 'Lists', more: 'More', activity: 'Activity',
    routines: 'Routines', memory: 'Memory', announce: 'Announce', settings: 'Settings', device: 'Device' };
  function setTitle() {
    const n = S.name || document.title.split(' · ')[0];
    document.title = TITLES[S.route] ? n + ' · ' + TITLES[S.route] : n;
  }
  function greet() {
    const d = new Date(now() * 1000), hr = d.getHours();
    setText($('#greet'), hr < 5 ? 'Good night' : hr < 12 ? 'Good morning' : hr < 17 ? 'Good afternoon' : 'Good evening');
    const date = d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' });
    setText($('#today'), S.snap.quiet_now ? date + ' · Quiet hours' : date);
  }
  function wxIcon(c) {
    const hr = new Date(now() * 1000).getHours(), night = hr >= 19 || hr < 6;
    const ic = /thunder|storm/i.test(c) ? 'storm' : /rain|drizzle|shower/i.test(c) ? 'rain'
      : /partly|mainly clear|few cloud/i.test(c) ? 'partly' : /cloud|overcast|fog|mist|haze|snow/i.test(c) ? 'cloud' : 'sun';
    return ic === 'sun' && night ? 'moon' : ic;
  }
  function renderWeather(w) {
    const box = $('#wx');
    if (!w || typeof w.temp_c !== 'number') { box.hidden = true; return; }
    box.hidden = false;
    const c = String(w.condition || '');
    setText($('#wx-temp'), Math.round(w.temp_c) + '°');
    setText($('#wx-text'), cap(c));
    setIcon($('#wx-icon'), wxIcon(c));
    const range = typeof w.max_c === 'number' ? ', high ' + Math.round(w.max_c) + '°, low ' + Math.round(w.min_c) + '°' : '';
    box.title = (w.place || 'Weather') + ': ' + cap(c) + range;
  }

  // ---------------------------------------------------------------- live turn
  const SRC = { voice: ['mic', 'Voice'], dashboard: ['monitor', 'Dashboard'], browser: ['phone', 'Phone'], text: ['keyboard', 'Typed'] };
  function onHeard(d) {
    if (!d) return;
    S.live = { turn: d.turn, heard: String(d.text || ''), source: d.source, sentences: [], reply: '', done: false, ts: now() };
    renderLive();
  }
  function onSentence(d) {
    if (!d || !d.text) return;
    const L = S.live;
    if (!L || (L.turn !== d.turn && L.turn !== -1) || L.done) {
      S.live = { turn: d.turn, heard: '', source: '', sentences: [String(d.text)], reply: '', done: false, ts: now() };
      renderLive();
      return;
    }
    L.turn = d.turn;
    L.sentences.push(String(d.text));
    const reply = $('#live-reply');
    reply.classList.add('streaming');
    $('#live').classList.remove('old');
    reply.append(h('span', { text: (L.sentences.length > 1 ? ' ' : '') + d.text }));
  }
  function onTurnEnd(d) {
    if (!d) return;
    const L = S.live;
    if (L && (L.turn === d.turn || L.turn === -1)) {
      L.turn = d.turn;
      L.done = true;
      L.reply = String(d.reply || '');
    } else {
      S.live = { turn: d.turn, heard: '', source: '', sentences: [], reply: String(d.reply || ''), done: true, ts: now() };
    }
    renderLive();
  }
  function pendingHeard(text, source) {
    if (S.live && !S.live.done && S.live.turn !== -1) return; // the real "heard" event already arrived
    S.live = { turn: -1, heard: text, source, sentences: [], reply: '', done: false, ts: now() };
    renderLive();
  }
  function syncLiveFromTurns(turns) {
    const last = turns[turns.length - 1];
    if (!last || typeof last.turn !== 'number') return;
    const L = S.live;
    if (L && last.turn < L.turn) return;
    if (L && last.turn === L.turn && L.done) return;
    if (L && !L.done && L.turn !== last.turn && L.turn !== -1) return;
    S.live = { turn: last.turn, heard: String(last.heard || ''), source: last.source, sentences: [], reply: String(last.reply || ''),
      done: true, ts: typeof last.ts === 'number' ? last.ts : now(), fromHistory: !L || L.turn !== last.turn };
    renderLive();
  }
  function wakeName() {
    const w = arr((S.snap.system || {}).wake_words)[0];
    if (w) return String(w).replace(/\.(onnx|tflite)$/i, '').replace(/_v?\d+(\.\d+)*$/i, '').replace(/[_-]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());
    return S.name || 'the wake word';
  }
  function renderLive() {
    const L = S.live, live = $('#live'), heard = $('#live-heard'), reply = $('#live-reply'), meta = $('#live-meta');
    reply.classList.remove('streaming');
    if (!L) {
      live.classList.add('old');
      setText(heard, '');
      reply.replaceChildren('Say “' + wakeName() + '” or tap the mic to talk.');
      setText(meta, '');
      return;
    }
    const st = document.body.getAttribute('data-state');
    live.classList.toggle('old', L.done && (L.fromHistory || now() - L.ts > 90));
    setText(heard, L.heard);
    if (L.sentences.length && !L.done) {
      reply.classList.add('streaming');
      if (reply.childElementCount !== L.sentences.length) { // don't replay the fade-in on a mere state change
        reply.replaceChildren.apply(reply, L.sentences.map((s, i) => h('span', { text: (i ? ' ' : '') + s })));
      }
    } else if (L.done) {
      reply.replaceChildren(L.reply || (L.sentences.length ? L.sentences.join(' ') : 'Done.'));
    } else {
      reply.replaceChildren();
    }
    const bits = [];
    if (L.done) {
      const src = SRC[L.source];
      if (src) bits.push(src[1]);
      bits.push(new Date(L.ts * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }));
    } else if (st === 'idle' && !L.sentences.length) bits.push('Sending…');
    setText(meta, bits.join(' · '));
  }

  // ---------------------------------------------------------------- now playing
  let npBoxes, npTitles, npSubs, npArts, npToggles, npBars;
  function npRefs() {
    npBoxes = $$('[data-np-box]'); npTitles = $$('[data-np=title]'); npSubs = $$('[data-np=sub]');
    npArts = $$('[data-np=art]'); npToggles = $$('[data-np=toggle]'); npBars = $$('[data-np=bar]');
  }
  function setArt(box, url, radio) {
    let img = box.querySelector('img');
    const ph = box.querySelector('use');
    if (ph) setIcon(ph, radio ? 'radio' : 'music');
    url = safeUrl(url);
    if (!url) { if (img) img.hidden = true; return; }
    if (!img) {
      img = h('img', { alt: '', decoding: 'async', referrerpolicy: 'no-referrer' });
      img.addEventListener('error', () => { img.hidden = true; });
      img.addEventListener('load', () => { img.hidden = false; });
      box.append(img);
    }
    if (img.getAttribute('src') !== url) { img.hidden = true; img.src = url; } // shown on load
  }
  function renderNP(np) {
    for (const b of npBoxes) b.hidden = !np;
    const title = np ? (np.title || (np.radio ? 'Radio' : 'Unknown track')) : 'Nothing playing';
    const sub = np ? (np.radio ? (np.song || 'Live radio') : (np.artist || '')) : 'Search above, or say “play something relaxing”.';
    for (const el of npTitles) setText(el, title);
    for (const el of npSubs) setText(el, sub);
    for (const el of npArts) setArt(el, np && np.thumbnail, np && np.radio);
    C.backdrop.set(np && np.thumbnail);
    setToggle(np && !np.paused);
    $('#player').classList.toggle('idle', !np);
    $('#np-live').hidden = !(np && np.radio);
    $('#seek-wrap').hidden = !!(np && np.radio);
  }
  function setToggle(playing) {
    for (const u of npToggles) setIcon(u, playing ? 'pause' : 'play');
    for (const b of $$('[data-ctl=toggle]')) b.setAttribute('aria-label', playing ? 'Pause' : 'Play');
  }
  function syncProgress(np) {
    if (!np || np.radio || typeof np.position !== 'number') { S.np = null; tickProgress(); return; }
    const dur = typeof np.duration === 'number' && np.duration > 0 ? np.duration : 0;
    const prev = S.np, paused = !!np.paused;
    // keep the smooth local clock unless the speaker disagrees by more than a second (seek, new track, pause)
    if (!prev || prev.paused !== paused || prev.dur !== dur || Math.abs(curPos() - np.position) > 1.2) {
      S.np = { pos: np.position, dur, paused, at: performance.now() };
    }
    tickProgress();
  }
  function curPos() {
    const p = S.np;
    if (!p) return 0;
    const x = p.pos + (p.paused ? 0 : (performance.now() - p.at) / 1000);
    return p.dur ? Math.min(x, p.dur) : x;
  }
  let lastFrac = -1;
  function tickProgress() {
    const p = S.np, pos = curPos(), frac = p && p.dur ? pos / p.dur : 0;
    if (Math.abs(frac - lastFrac) > 0.0005) {
      lastFrac = frac;
      for (const b of npBars) b.style.transform = 'scaleX(' + frac.toFixed(4) + ')';
    }
    if (S.route !== 'music' || S.seeking) return;
    const seek = $('#seek');
    const max = p && p.dur ? Math.round(p.dur) : 100;
    if (+seek.max !== max) seek.max = max;
    seek.value = p ? Math.floor(pos) : 0;
    seek.disabled = !(p && p.dur);
    fill(seek);
    setText($('#np-pos'), C.fmtTime(p ? pos : 0));
    setText($('#np-dur'), p && p.dur ? C.fmtTime(p.dur) : '0:00');
  }
  function renderQueue(q) {
    $('#queue-card').hidden = !q.length;
    setText($('#queue-count'), q.length ? q.length + ' track' + (q.length > 1 ? 's' : '') : '');
    $('#queue').replaceChildren.apply($('#queue'), q.slice(0, 60).map((t, i) => {
      const art = h('span', { class: 'art xs' }, icon('music'));
      if (safeUrl(t.thumbnail)) {
        const img = h('img', { alt: '', loading: 'lazy', decoding: 'async', referrerpolicy: 'no-referrer', src: safeUrl(t.thumbnail) });
        img.addEventListener('error', () => img.remove());
        art.append(img);
      }
      return h('li', null, h('button', { type: 'button', title: 'Play this now', onclick: () => {
        act('control', { action: 'jump', value: t.index });
        toast('Playing “' + (t.title || 'track') + '”');
      } }, art, h('span', { class: 'row-main' }, h('b', { text: t.title || 'Unknown track' }), h('small', { text: t.artist || '' })),
      h('span', { class: 'num', text: String(i + 1) })));
    }));
  }
  let volTimer = 0;
  function renderVolume(v) {
    if (typeof v !== 'number' || recent('vol', 2000)) return;
    const el = $('#vol');
    el.value = v;
    fill(el);
    setText($('#vol-val'), v);
  }
  function fill(el) {
    const min = +el.min || 0, max = +el.max || 100;
    const p = max > min ? ((+el.value - min) / (max - min)) * 100 : 0;
    el.style.setProperty('--p', Math.max(0, Math.min(100, p)).toFixed(1) + '%');
  }
  function playQuery(q) {
    q = String(q || '').trim();
    if (!q) return;
    const text = /^play\b/i.test(q) ? q : 'play ' + q;
    act('ask', { text }, 'Asking for “' + q + '”');
    pendingHeard(text, 'dashboard');
  }

  // ---------------------------------------------------------------- timers / alarms / reminders
  function timerRow(t, cls) {
    const cd = h('span', { class: 'countdown' }), sub = h('small');
    const li = h(cls ? 'div' : 'li', { class: (cls || '') + ' timer-row' }, h('span', { class: 'tile' }, icon(C.KIND[C.kindOf(t)][0])),
      h('div', { class: 'row-main' }, cd, sub),
      h('button', { class: 'icon-btn quiet', type: 'button', 'aria-label': 'Cancel', title: 'Cancel', onclick: () => cancelTimer(t) }, icon('x')));
    S.countdowns.push({ t, cd, sub, li });
    return li;
  }
  function cancelTimer(t) {
    optimistic(s => { s.timers = arr(s.timers).filter(x => x.id !== t.id); });
    act('timers', { action: 'cancel', id: t.id, kind: t.kind }, cap(t.kind || 'timer') + ' cancelled');
  }
  function renderTimers(list) {
    list = C.upcoming(list);
    S.countdowns = [];
    const cards = [];
    for (const kind of Object.keys(C.KIND)) {
      const items = list.filter(t => C.kindOf(t) === kind);
      if (items.length) cards.push(h('section', { class: 'card' }, h('div', { class: 'card-head' }, h('h2', { text: C.KIND[kind][1] })),
        h('ul', { class: 'rows' }, items.map(t => timerRow(t)))));
    }
    if (!cards.length) cards.push(h('div', { class: 'card empty' }, h('span', { class: 'tile' }, icon('alarm')),
      h('p', { text: 'No alarms, timers or reminders.' }), h('p', { class: 'sub', text: 'Add one here, or say “set a timer for ten minutes”.' })));
    $('#timer-groups').replaceChildren.apply($('#timer-groups'), cards);
    const box = $('#home-next');
    if (!list.length) {
      box.replaceChildren(h('p', { class: 'sub', text: 'Nothing scheduled.' }),
        h('div', { class: 'chips' }, [5, 10].map(m => h('button', { class: 'chip', type: 'button', onclick: () => addTimer(m * 60, '') },
          icon('hourglass'), m + ' min')), h('a', { class: 'chip', href: '#/alarms' }, icon('alarm'), 'Alarm')));
    } else {
      box.replaceChildren(timerRow(list[0], 'next-item'));
      if (list.length > 1) box.append(h('p', { class: 'sub', text: '+ ' + (list.length - 1) + ' more' }));
    }
    tickCountdowns();
  }
  function tickCountdowns() {
    const n = now();
    for (const c of S.countdowns) {
      const d = C.describe(c.t, n);
      setText(c.cd, d[0]);
      setText(c.sub, d[1]);
      const left = c.t.due - n;
      c.li.classList.toggle('soon', left < 60 && left > -5);
    }
  }
  function addTimer(seconds, label) {
    act('timers', { action: 'add', kind: 'timer', seconds, label: label || '' }, 'Timer set for ' + Math.round(seconds / 60) + ' min');
  }

  // ---------------------------------------------------------------- lists
  function optimistic(fn) { try { fn(S.snap); } catch (e) { /* ignore */ } render(); }
  function renderLists([lists]) {
    lists = lists && typeof lists === 'object' ? lists : {};
    const names = Object.keys(lists);
    if (S.newList && names.indexOf(S.newList) < 0) names.push(S.newList);
    if (!names.length) names.push('shopping');
    if (!S.listSel || names.indexOf(S.listSel) < 0) S.listSel = names.indexOf('shopping') >= 0 ? 'shopping' : names[0];
    const sel = S.listSel, items = arr(lists[sel]);
    $('#list-chips').replaceChildren.apply($('#list-chips'), names.map(n => h('button', { class: 'chip' + (n === sel ? ' on' : ''), type: 'button',
      role: 'tab', 'aria-selected': n === sel ? 'true' : 'false', onclick: () => { S.listSel = n; render(); } },
    cap(n), h('span', { class: 'count', text: String(arr(lists[n]).length) }))));
    $('#list-item').placeholder = 'Add to ' + sel;
    const ul = $('#list-items');
    if (!items.length) {
      ul.replaceChildren(h('li', { class: 'empty' }, h('span', null, 'Your ' + sel + ' list is empty.'),
        h('small', { text: 'Add something above, or say “add milk to my ' + sel + ' list”.' })));
    } else {
      ul.replaceChildren.apply(ul, items.map(item => {
        const li = h('li');
        li.append(h('button', { class: 'check', type: 'button', onclick: () => tickItem(li, sel, item) },
          h('span', { class: 'box' }, icon('check')), h('span', { text: String(item) })));
        return li;
      }));
    }
    setText($('#list-count'), items.length ? items.length + ' item' + (items.length > 1 ? 's' : '') : '');
    $('#list-foot').hidden = !items.length;
    resetClear();
  }
  function tickItem(li, list, item) {
    if (li.classList.contains('done')) return;
    li.classList.add('done');
    act('lists', { action: 'remove', list, item }).then(r => {
      if (!r) { li.classList.remove('done'); return; }
      setTimeout(() => li.isConnected && optimistic(s => {
        const l = arr(s.lists && s.lists[list]);
        const i = l.indexOf(item);
        if (i >= 0) l.splice(i, 1);
      }), 450);
    });
  }
  let clearArmed = 0;
  function resetClear() { clearTimeout(clearArmed); clearArmed = 0; setText($('#list-clear'), 'Clear list'); }

  // ---------------------------------------------------------------- memory / routines / activity
  function renderMemory(mem) {
    const ul = $('#memory');
    if (!mem.length) {
      ul.replaceChildren(h('li', { class: 'empty' }, h('span', { class: 'tile' }, icon('bulb')), h('span', { text: 'Nothing remembered yet.' }),
        h('small', { text: 'Add a fact above, or say “remember that my sister’s birthday is on 4 March”.' })));
      return;
    }
    ul.replaceChildren.apply(ul, mem.map(f => h('li', null, h('span', { class: 'row-main', text: String(f) }),
      h('button', { class: 'icon-btn quiet', type: 'button', 'aria-label': 'Forget', title: 'Forget', onclick: () => {
        optimistic(s => { s.memory = arr(s.memory).filter(x => x !== f); });
        act('memory', { action: 'forget', text: String(f) }, 'Forgotten');
      } }, icon('trash')))));
  }
  function renderRoutines(list) {
    const box = $('#routines');
    if (!list.length) {
      box.replaceChildren(h('div', { class: 'card empty' }, h('span', { class: 'tile' }, icon('bolt')), h('p', { text: 'No routines yet.' })));
      return;
    }
    box.replaceChildren.apply(box, list.map(r => h('div', { class: 'card routine' }, C.tile('bolt'), h('b', { text: cap(r.name) }),
      h('p', { class: 'clamp3', text: r.instructions || '' }),
      h('button', { class: 'btn solid sm', type: 'button', onclick: () => {
        act('routine', { name: r.name }, 'Running “' + cap(r.name) + '”');
        pendingHeard(String(r.name), 'dashboard');
      } }, icon('play'), 'Run'))));
  }
  function turnTime(t) {
    if (typeof t.ts === 'number') return new Date(t.ts * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    return String(t.time || '').slice(0, 5);
  }
  function turnRow(t, compact) {
    const src = SRC[t.source] || SRC.voice;
    const meta = [src[1]];
    if (typeof t.first_audio === 'number') meta.push(t.first_audio.toFixed(1) + ' s to first word');
    if (t.model) meta.push(t.model === 'instant' ? 'answered on-device' : String(t.model));
    const tools = arr(t.tools).map(String);
    if (tools.length) meta.push(tools.join(', '));
    return h('li', { class: 'turn-row' }, h('span', { class: 'src', title: src[1] }, icon(src[0])),
      h('div', { class: 'row-main' }, h('span', { class: 'heard' + (compact ? ' clamp1' : ''), text: t.heard || '(no words)' }),
        h('span', { class: 'reply' + (compact ? ' clamp2' : ''), text: t.reply || '–' }),
        compact ? null : h('span', { class: 'meta', text: meta.join(' · ') })),
      h('span', { class: 'row-time', text: turnTime(t) }));
  }
  function renderTurns(turns) {
    turns = turns.filter(t => t && typeof t === 'object');
    syncLiveFromTurns(turns);
    const recentTurns = turns.slice(-3).reverse();
    const ha = $('#home-activity');
    ha.replaceChildren.apply(ha, recentTurns.length ? recentTurns.map(t => turnRow(t, true))
      : [h('li', { class: 'empty' }, h('span', { text: 'Nothing yet. What you ask shows up here.' }))]);
    const box = $('#activity');
    if (!turns.length) {
      box.replaceChildren(h('div', { class: 'card empty' }, h('span', { class: 'tile' }, icon('history')),
        h('p', { text: 'No activity yet.' }), h('p', { class: 'sub', text: 'Everything you ask, by voice or from here, is listed with what it answered.' })));
      return;
    }
    const groups = [], byDay = {};
    for (const t of turns.slice().reverse()) {
      const key = typeof t.ts === 'number' ? C.dayWord(t.ts) : 'Recent';
      if (!byDay[key]) { byDay[key] = []; groups.push(key); }
      byDay[key].push(t);
    }
    const out = [];
    for (const day of groups) {
      out.push(h('h3', { class: 'day-label', text: day }));
      out.push(h('div', { class: 'card' }, h('ul', { class: 'rows' }, byDay[day].map(t => turnRow(t, false)))));
    }
    box.replaceChildren.apply(box, out);
  }

  // ---------------------------------------------------------------- settings
  function renderSettings(st) {
    for (const el of $$('[data-set]')) {
      const k = el.getAttribute('data-set');
      if (!(k in st) || recent(k)) continue;
      if (document.activeElement === el && el.type !== 'checkbox') continue;
      if (el.type === 'checkbox') el.checked = !!st[k];
      else if (el.tagName === 'SELECT') continue; // below
      else el.value = st[k];
      out(el);
    }
    const sel = $('#voice-select');
    const want = arr(st.voices).map(v => [String(v.name), String(v.label || v.name)]);
    if (st.voice && !want.some(v => v[0] === st.voice)) want.unshift([String(st.voice), String(st.voice)]);
    const sig = JSON.stringify(want);
    if (sel.getAttribute('data-sig') !== sig) {
      sel.setAttribute('data-sig', sig);
      sel.replaceChildren.apply(sel, want.map(v => h('option', { value: v[0], text: v[1] })));
    }
    if (st.voice && !recent('voice')) sel.value = st.voice;
    for (const b of $$('#effort-seg button')) b.setAttribute('aria-selected', b.getAttribute('data-effort') === st.effort ? 'true' : 'false');
    if (typeof st.wake_threshold === 'number' && performance.now() - S.lastLevelAt > 3000) {
      $('#wake-thr').style.left = (st.wake_threshold * 100).toFixed(1) + '%';
    }
    if (!recent('quiet_hours') && 'quiet_hours' in st) {
      const m = /^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$/.exec(String(st.quiet_hours || ''));
      $('#quiet-on').checked = !!m;
      if (m) { $('#quiet-from').value = m[1].padStart(5, '0'); $('#quiet-to').value = m[2].padStart(5, '0'); }
      else {
        if (!$('#quiet-from').value) $('#quiet-from').value = '22:30';
        if (!$('#quiet-to').value) $('#quiet-to').value = '07:00';
      }
      $('#quiet-times').classList.toggle('off', !m);
    }
  }
  function out(el) {
    if (el.type !== 'range') return;
    fill(el);
    const o = (el.parentElement && el.parentElement.querySelector('[data-out]')) || $('[data-out="' + el.getAttribute('data-set') + '"]');
    if (o) setText(o, el.getAttribute('data-num') ? (+el.value).toFixed(+el.getAttribute('data-num')) : el.value);
  }
  function saveSetting(k, v) {
    S.busy[k] = performance.now();
    act('settings', { [k]: v }, 'Saved');
  }
  function saveQuiet() {
    const on = $('#quiet-on').checked, from = $('#quiet-from').value, to = $('#quiet-to').value;
    $('#quiet-times').classList.toggle('off', !on);
    if (on && (!from || !to)) return;
    saveSetting('quiet_hours', on ? from + '-' + to : '');
  }

  // ---------------------------------------------------------------- device: live mic + wake meter
  const HIST_MS = 15000;
  let levelQueued = false, chartColors = null;
  function onLevel(d) {
    if (!d || typeof d.rms !== 'number') return;
    const t = performance.now();
    S.lastLevelAt = t;
    S.levels.push({ t, rms: d.rms, wake: +d.wake || 0, thr: typeof d.threshold === 'number' ? d.threshold : null });
    while (S.levels.length && t - S.levels[0].t > HIST_MS + 1000) S.levels.shift();
    if (!levelQueued) { levelQueued = true; requestAnimationFrame(applyLevel); }
  }
  const rmsNorm = r => Math.min(1, Math.sqrt(Math.max(0, r) / 4000));
  function applyLevel() {
    levelQueued = false;
    const last = S.levels[S.levels.length - 1];
    if (!last) return;
    if (document.body.getAttribute('data-state') === 'listening' && S.route === 'home') {
      $('#orb').style.transform = 'scale(' + (1 + rmsNorm(last.rms) * 0.07).toFixed(3) + ')';
    }
    if (S.route !== 'device') return;
    $('#wake-chart').hidden = false;
    if (S.meterHint) setText($('#meter-hint'), S.meterHint);
    $('#rms-bar').style.transform = 'scaleX(' + rmsNorm(last.rms).toFixed(3) + ')';
    setText($('#rms-val'), Math.round(last.rms));
    $('#wake-bar').style.transform = 'scaleX(' + Math.min(1, last.wake).toFixed(3) + ')';
    setText($('#wake-val'), last.wake.toFixed(2));
    const peak = Math.max.apply(null, S.levels.filter(x => last.t - x.t < 3000).map(x => x.wake));
    $('#wake-peak').style.left = (Math.min(1, peak) * 100).toFixed(1) + '%';
    if (last.thr != null) $('#wake-thr').style.left = (last.thr * 100).toFixed(1) + '%';
    const hit = last.thr != null && peak >= last.thr;
    const status = $('#meter-status');
    setText(status, hit ? 'Wake word heard' : last.rms > 250 ? 'Hearing sound' : 'Quiet');
    status.classList.toggle('hot', hit);
    drawChart();
  }
  function readChartColors() {
    const cs = getComputedStyle(document.documentElement);
    chartColors = { accent: cs.getPropertyValue('--accent').trim(), text: cs.getPropertyValue('--text-2').trim(),
      fill: 'rgba(255, 159, 10, .18)' };
  }
  function drawChart() {
    const c = $('#wake-chart');
    const w = c.clientWidth, ht = c.clientHeight;
    if (!w || !ht) return;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    if (c.width !== Math.round(w * dpr) || c.height !== Math.round(ht * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(ht * dpr); }
    if (!chartColors) readChartColors();
    const g = c.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, ht);
    const t1 = performance.now(), padY = 10;
    const X = t => w * (1 - (t1 - t) / HIST_MS), Y = v => padY + (1 - Math.min(1, Math.max(0, v))) * (ht - 2 * padY);
    const pts = S.levels.filter(p => t1 - p.t <= HIST_MS);
    if (pts.length < 2) return;
    g.beginPath(); // mic level: faint area behind
    g.moveTo(X(pts[0].t), ht);
    for (const p of pts) g.lineTo(X(p.t), Y(rmsNorm(p.rms)));
    g.lineTo(X(pts[pts.length - 1].t), ht);
    g.closePath();
    g.fillStyle = chartColors.fill;
    g.fill();
    g.setLineDash([5, 5]); // threshold
    g.lineWidth = 1.5;
    g.strokeStyle = chartColors.text;
    g.beginPath();
    let started = false;
    for (const p of pts) { if (p.thr == null) continue; const x = X(p.t), y = Y(p.thr); if (started) g.lineTo(x, y); else g.moveTo(x, y); started = true; }
    g.stroke();
    g.setLineDash([]);
    g.lineWidth = 2; // wake score: the series that matters
    g.lineJoin = 'round';
    g.strokeStyle = chartColors.accent;
    g.beginPath();
    pts.forEach((p, i) => (i ? g.lineTo(X(p.t), Y(p.wake)) : g.moveTo(X(p.t), Y(p.wake))));
    g.stroke();
  }
  C.onMedia('(prefers-color-scheme: dark)', () => { chartColors = null; });

  function renderSystem([sys]) {
    const rows = [
      ['Model', sys.model], ['Fallback model', sys.fallback], ['Sign-in', sys.auth], ['Microphone', sys.mic],
      ['Echo cancellation', sys.aec === true ? 'On' : ''], ['Wake word', arr(sys.wake_words).join(', ')],
      ['Tap to talk', sys.listen_available === false ? (sys.mic_missing ? 'No mic plugged in' : 'Not available (text mode)')
        : sys.listen_available ? 'Available' : ''],
      ['Platform', sys.platform], ['Version', sys.version],
    ].filter(r => r[1] != null && r[1] !== '');
    const dl = $('#sysinfo'), kids = [];
    for (const r of rows) kids.push(h('dt', { text: r[0] }), h('dd', { text: String(r[1]) }));
    kids.push(h('dt', { text: 'Uptime' }), h('dd', { id: 'uptime-val' }));
    kids.push(h('dt', { text: 'Connection' }), h('dd', { id: 'conn-val' }));
    dl.replaceChildren.apply(dl, kids);
    showConn(S.conn);
    tickUptime();
  }
  function showConn(c) {
    const el = $('#conn-val');
    if (el) setText(el, { live: 'Live', poll: 'Polling every 2 s', retry: 'Reconnecting…', offline: 'Offline' }[c] || c);
  }
  function tickUptime() {
    const el = $('#uptime-val');
    if (!el || !S.uptime) return;
    const s = Math.floor(S.uptime.base + (performance.now() - S.uptime.at) / 1000);
    const d = Math.floor(s / 86400), hh = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
    setText(el, d ? d + ' d ' + hh + ' h ' + m + ' min' : hh ? hh + ' h ' + m + ' min' : m + ' min ' + (s % 60) + ' s');
  }

  // ---------------------------------------------------------------- tap to talk (device) + hold to talk (this phone)
  const canRecord = !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  function deviceListen() {
    const sys = S.snap.system || {};
    if (sys.listen_available === false) {
      if (canRecord) { phoneTalk(); return; } // the speaker can't hear: this phone/tablet listens instead
      toast(sys.mic_missing ? 'No microphone is plugged into the speaker, and this page needs https to use yours. Type instead.'
        : 'The speaker’s mic is off (text mode). Type your request instead.', 'error');
      location.hash = '#/home';
      setTimeout(() => $('#ask-input').focus(), 50);
      return;
    }
    document.body.setAttribute('data-state', 'listening');
    setText($('.orb-state'), STATE_TEXT.listening);
    act('listen').then(r => { if (!r) S.memo.state = ''; render(); });
  }

  // tap-to-talk through this phone/tablet: stops by itself when you stop talking (or tap again)
  function phoneTalk() {
    $('#fab').classList.add('recording');
    Core.talkHere({
      state(kind, text) {
        if (kind === 'listening') recUI('Listening on this device', 'Stop talking when you’re done, or tap here');
        else if (kind === 'sending') recUI('Sending…', 'Working out what you said', true);
        else { hideRec(); if (kind === 'error') toast(text, 'error', 5000); }
      },
      level(v) { $('#fab').style.transform = v ? 'scale(' + (1 + v * 0.12).toFixed(3) + ')' : ''; },
    }).then(heard => {
      if (heard) { pendingHeard(heard, 'browser'); location.hash = '#/home'; }
    });
  }

  let rec = null;
  function recUI(title, sub, busy) {
    $('#rec').hidden = false;
    setText($('#rec-title'), title);
    setText($('#rec-sub'), sub);
    $('.rec-card').classList.toggle('busy', !!busy);
  }
  function hideRec() { $('#rec').hidden = true; $('#fab').classList.remove('recording'); }
  async function startRec() {
    if (rec) return;
    const r = { chunks: [], stopWanted: false, cancelled: false, t0: 0 };
    rec = r;
    $('#fab').classList.add('recording');
    recUI('Listening on this phone', 'Release to send');
    try {
      r.stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } });
    } catch (e) {
      rec = null;
      hideRec();
      const n = e && e.name;
      toast(n === 'NotAllowedError' ? 'Microphone permission was denied. Allow it in your browser’s site settings.'
        : n === 'NotFoundError' ? 'No microphone found on this device.' : 'Can’t use the microphone: ' + (e.message || n), 'error', 6000);
      return;
    }
    if (r.stopWanted) { // released while the permission prompt was up
      r.stream.getTracks().forEach(t => t.stop());
      rec = null;
      hideRec();
      toast('Microphone ready. Now hold the button while you talk.');
      return;
    }
    const types = ['audio/webm;codecs=opus', 'audio/ogg;codecs=opus', 'audio/mp4', 'audio/webm', 'audio/ogg'];
    const type = types.filter(t => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t))[0] || '';
    try {
      r.mr = new MediaRecorder(r.stream, type ? { mimeType: type, audioBitsPerSecond: 32000 } : undefined);
    } catch (e) {
      r.mr = new MediaRecorder(r.stream);
    }
    r.mr.ondataavailable = e => { if (e.data && e.data.size) r.chunks.push(e.data); };
    r.mr.onstop = () => finishRec(r);
    r.mr.start(250);
    r.t0 = performance.now();
    r.limit = setTimeout(stopRec, 15000);
  }
  function stopRec(cancel) {
    const r = rec;
    if (!r) return;
    if (cancel) r.cancelled = true;
    if (!r.mr) { r.stopWanted = true; return; }
    clearTimeout(r.limit);
    if (r.mr.state !== 'inactive') r.mr.stop();
  }
  async function finishRec(r) {
    rec = null;
    r.stream.getTracks().forEach(t => t.stop());
    $('#fab').classList.remove('recording');
    const ms = performance.now() - r.t0;
    if (r.cancelled || ms < 600) { hideRec(); if (!r.cancelled) toast('Hold the button while you talk, then let go.'); return; }
    const ctype = (r.mr.mimeType || (r.chunks[0] && r.chunks[0].type) || 'audio/webm').split(';')[0];
    const blob = new Blob(r.chunks, { type: ctype });
    recUI('Sending…', 'Working out what you said', true);
    try {
      const res = await api('/api/voice', blob, ctype);
      hideRec();
      if (res.heard) pendingHeard(String(res.heard), 'browser');
      else toast('Didn’t catch that. Try again a little closer to the phone.', 'error');
      location.hash = '#/home';
    } catch (e) {
      hideRec();
      toast(e.message || 'Upload failed', 'error');
    }
  }
  function holdButton(btn, opts) {
    const tap = opts.tap, holdDelay = opts.holdDelay;
    if (!window.PointerEvent) { // iPad Safari 12: plain taps only
      btn.addEventListener('click', () => { if (tap) tap(); });
      return;
    }
    let timer = 0, held = false, down = false;
    btn.addEventListener('pointerdown', e => {
      if (e.button > 0) return;
      e.preventDefault();
      down = true;
      held = false;
      try { btn.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      if (canRecord) timer = setTimeout(() => { held = true; startRec(); }, holdDelay);
    });
    const up = cancel => () => {
      if (!down) return;
      down = false;
      clearTimeout(timer);
      if (held) stopRec(cancel);
      else if (!cancel && tap) tap();
    };
    btn.addEventListener('pointerup', up(false));
    btn.addEventListener('pointercancel', up(true));
    btn.addEventListener('contextmenu', e => e.preventDefault());
    btn.addEventListener('click', e => { if (e.detail === 0 && tap) tap(); }); // keyboard
  }

  // ---------------------------------------------------------------- routing
  const ROUTES = ['home', 'music', 'alarms', 'lists', 'more', 'activity', 'routines', 'memory', 'announce', 'settings', 'device'];
  const TAB_OF = { activity: 'more', routines: 'more', memory: 'more', announce: 'more', settings: 'more', device: 'more' };
  function route() {
    let r = location.hash.replace(/^#\/?/, '').split('/')[0] || 'home';
    if (ROUTES.indexOf(r) < 0) r = 'home';
    const changed = r !== S.route;
    S.route = r;
    document.body.setAttribute('data-route', r);
    for (const s of $$('[data-screen]')) s.hidden = s.getAttribute('data-screen') !== r;
    for (const a of $$('[data-tab]')) a.classList.toggle('on', a.getAttribute('data-tab') === (TAB_OF[r] || r));
    for (const a of $$('[data-nav]')) a.classList.toggle('on', a.getAttribute('data-nav') === r);
    if (changed) window.scrollTo(0, 0);
    setTitle();
    if (r === 'music') tickProgress();
    if (r === 'device') {
      chartColors = null;
      setTimeout(() => {
        if (S.route !== 'device' || performance.now() - S.lastLevelAt < 2500) return;
        setText($('#meter-status'), 'No mic data');
        const off = (S.snap.system || {}).listen_available === false;
        $('#wake-chart').hidden = off;
        setText($('#meter-hint'), off ? ((S.snap.system || {}).mic_missing
          ? 'No microphone is plugged into the speaker. Plug in a USB mic and it is picked up automatically.'
          : 'The speaker is running in text mode, so there is no microphone to measure.')
          : 'No live mic data yet. The meter fills in while the speaker is listening for its wake word.');
      }, 3000);
    }
  }

  // ---------------------------------------------------------------- wiring
  function bind() {
    npRefs();
    S.meterHint = $('#meter-hint').textContent;
    window.addEventListener('hashchange', route);

    document.addEventListener('click', e => { // transport buttons anywhere
      const b = e.target.closest('[data-ctl]');
      if (!b) return;
      const a = b.getAttribute('data-ctl');
      if (a === 'toggle' && S.np) {
        S.np = { pos: curPos(), dur: S.np.dur, paused: !S.np.paused, at: performance.now() };
        setToggle(!S.np.paused);
      }
      act('control', { action: a });
    });

    // home
    $('#orb').addEventListener('click', deviceListen);
    holdButton($('#fab'), { tap: deviceListen, holdDelay: 350 });
    $('#rec').addEventListener('click', Core.stopTalking); // tap the card = done talking
    $('#fab').title = canRecord ? 'Tap: the speaker listens. Hold: talk through this phone.' : 'Tap: the speaker listens';
    const pt = $('#phone-talk');
    if (canRecord) {
      const b = h('button', { class: 'btn', type: 'button' }, icon('phone'), 'Hold to talk from this phone');
      holdButton(b, { holdDelay: 0 });
      pt.replaceChildren(b);
    } else {
      pt.replaceChildren(icon('info'), h('span', { text: 'Talking through this phone needs HTTPS (or localhost). The mic button makes the speaker listen instead.' }));
    }
    $('#ask-form').addEventListener('submit', e => {
      e.preventDefault();
      const inp = $('#ask-input'), text = inp.value.trim();
      if (!text) return;
      inp.value = '';
      pendingHeard(text, 'dashboard');
      act('ask', { text });
    });
    $('#live-stop').addEventListener('click', () => act('stop'));
    $('#ring-stop').addEventListener('click', () => { $('#ringing').hidden = true; act('stop'); });
    $('#ring-snooze').addEventListener('click', () => { $('#ringing').hidden = true; act('snooze', {}, 'Snoozed'); });

    // music
    $('#play-form').addEventListener('submit', e => {
      e.preventDefault();
      const inp = $('#play-input');
      playQuery(inp.value);
      inp.value = '';
      inp.blur();
    });
    const ideas = $('#music-ideas');
    ideas.replaceChildren.apply(ideas, ['Something relaxing', 'Arijit Singh', '90s Bollywood hits', 'Lo-fi beats', 'Jazz radio', 'Morning acoustic']
      .map(q => h('button', { class: 'chip', type: 'button', onclick: () => playQuery(q) }, q)));
    const seek = $('#seek');
    seek.addEventListener('input', () => { S.seeking = true; fill(seek); setText($('#np-pos'), C.fmtTime(+seek.value)); });
    seek.addEventListener('change', () => {
      S.seeking = false;
      const v = +seek.value;
      if (S.np) S.np = Object.assign({}, S.np, { pos: v, at: performance.now() });
      act('control', { action: 'seek', value: v });
    });
    const vol = $('#vol');
    vol.addEventListener('input', () => {
      S.busy.vol = performance.now();
      fill(vol);
      setText($('#vol-val'), vol.value);
      clearTimeout(volTimer);
      volTimer = setTimeout(() => act('control', { action: 'volume', value: +vol.value }), 180);
    });

    // alarms
    for (const b of $$('#add-seg button')) b.addEventListener('click', () => {
      for (const x of $$('#add-seg button')) x.setAttribute('aria-selected', x === b ? 'true' : 'false');
      for (const f of $$('.add-card form')) f.hidden = f.getAttribute('data-pane') !== b.getAttribute('data-kind');
    });
    const presets = $('#timer-presets');
    presets.replaceChildren.apply(presets, [1, 3, 5, 10, 15, 30, 60].map(m => h('button', { class: 'chip', type: 'button',
      onclick: () => addTimer(m * 60, $('#t-label').value.trim()) }, m === 60 ? '1 hour' : m + ' min')));
    $('#add-timer').addEventListener('submit', e => {
      e.preventDefault();
      const m = parseFloat($('#t-min').value);
      if (!(m > 0)) { toast('Enter the number of minutes', 'error'); return; }
      addTimer(Math.round(m * 60), $('#t-label').value.trim());
      $('#t-min').value = '';
      $('#t-label').value = '';
    });
    $('#add-alarm').addEventListener('submit', e => {
      e.preventDefault();
      const time = $('#a-time').value, repeat = $('#a-repeat').value;
      act('timers', { action: 'add', kind: 'alarm', time, repeat, label: $('#a-label').value.trim() },
        'Alarm set for ' + time + (repeat ? ', ' + C.REPEAT[repeat].toLowerCase() : ''));
      $('#a-label').value = '';
    });
    $('#add-reminder').addEventListener('submit', e => {
      e.preventDefault();
      const text = $('#r-text').value.trim(), time = $('#r-time').value;
      act('timers', { action: 'add', kind: 'reminder', time, label: text, text }, 'Reminder set for ' + time);
      $('#r-text').value = '';
    });

    // lists
    $('#list-add').addEventListener('submit', e => {
      e.preventDefault();
      const inp = $('#list-item'), item = inp.value.trim(), list = S.listSel || 'shopping';
      if (!item) return;
      inp.value = '';
      optimistic(s => { s.lists = s.lists && typeof s.lists === 'object' ? s.lists : {}; (s.lists[list] = arr(s.lists[list])).push(item); });
      act('lists', { action: 'add', list, item });
    });
    $('#list-clear').addEventListener('click', () => {
      if (!clearArmed) {
        setText($('#list-clear'), 'Tap again to clear');
        clearArmed = setTimeout(resetClear, 3000);
        return;
      }
      const list = S.listSel;
      resetClear();
      optimistic(s => { if (s.lists) s.lists[list] = []; });
      act('lists', { action: 'clear', list }, 'Cleared ' + list);
    });
    $('#list-new').addEventListener('click', () => {
      const chips = $('#list-chips');
      if (chips.querySelector('form')) return;
      const inp = h('input', { type: 'text', maxlength: '30', placeholder: 'List name', 'aria-label': 'New list name' });
      const f = h('form', { class: 'add-row' }, inp, h('button', { class: 'icon-btn solid', 'aria-label': 'Create' }, icon('check')));
      f.addEventListener('submit', e => {
        e.preventDefault();
        const n = inp.value.trim().toLowerCase();
        if (!n) return;
        S.newList = n;
        S.listSel = n;
        render();
        $('#list-item').focus();
      });
      chips.append(f);
      inp.focus();
    });

    // memory, announce
    $('#mem-add').addEventListener('submit', e => {
      e.preventDefault();
      const inp = $('#mem-input'), text = inp.value.trim();
      if (!text) return;
      inp.value = '';
      optimistic(s => { s.memory = arr(s.memory).concat([text]); });
      act('memory', { action: 'add', text }, 'Remembered');
    });
    const ann = $('#announce-ideas');
    ann.replaceChildren.apply(ann, ['Dinner is ready!', 'Time to leave in five minutes', 'Please come downstairs', 'Lights out in ten minutes']
      .map(t => h('button', { class: 'chip', type: 'button', onclick: () => { $('#announce-text').value = t; } }, t)));
    $('#announce-form').addEventListener('submit', e => {
      e.preventDefault();
      const ta = $('#announce-text'), text = ta.value.trim();
      if (!text) return;
      act('announce', { text }, 'Announced').then(r => { if (r) ta.value = ''; });
    });

    // settings
    for (const el of $$('[data-set]')) {
      const k = el.getAttribute('data-set');
      if (el.type === 'range') {
        el.addEventListener('input', () => { S.busy[k] = performance.now(); out(el); });
        el.addEventListener('change', () => saveSetting(k, +el.value));
      } else if (el.type === 'checkbox') el.addEventListener('change', () => saveSetting(k, el.checked));
      else el.addEventListener('change', () => saveSetting(k, el.value));
    }
    for (const b of $$('#effort-seg button')) b.addEventListener('click', () => {
      for (const x of $$('#effort-seg button')) x.setAttribute('aria-selected', x === b ? 'true' : 'false');
      saveSetting('effort', b.getAttribute('data-effort'));
    });
    for (const id of ['#quiet-on', '#quiet-from', '#quiet-to']) $(id).addEventListener('change', saveQuiet);
    const lt = $('#lite-toggle');
    lt.checked = document.documentElement.classList.contains('lite');
    lt.addEventListener('change', () => { C.lite(lt.checked); toast(lt.checked ? 'Effects reduced on this device' : 'Glass effects on'); });

    for (const el of $$('input[type=range]')) fill(el);
  }

  // one cheap timer for everything that ticks (progress bars, countdowns, uptime, greeting)
  let ticks = 0;
  function tick() {
    if (document.hidden) return;
    tickProgress();
    if (++ticks % 2) return; // the rest twice a second is plenty
    tickCountdowns();
    if (S.route === 'device') tickUptime();
    if (ticks % 120 === 0) { greet(); renderLive(); }
    if (rec && rec.t0) setText($('#rec-sub'), 'Release to send · ' + C.fmtTime((performance.now() - rec.t0) / 1000));
  }

  bind();
  route();
  greet();
  renderLive();
  setInterval(tick, 250);
  C.live({
    snapshot: render, level: onLevel, heard: onHeard, sentence: onSentence, turn_end: onTurnEnd,
    toast: d => { if (d && d.text) toast(d.text, d.kind); }, conn: showConn,
    follow_up: d => { if (canRecord) C.followUp(d, phoneTalk); },
  }).start();
})();
