/* Shared prototype behaviour. Repo content lives in data.js (window.P). */
(function () {
  'use strict';
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); };
  var P = window.P || {};
  var KEY = P.key || 'proto';
  /* window.name survives page changes inside this tab, even where storage is blocked. */
  var store = {
    all: function () { try { var o = JSON.parse(window.name || '{}'); return o && o[KEY] ? o[KEY] : {}; } catch (e) { return {}; } },
    get: function (k) { var v = store.all()[k]; return v === undefined ? null : v; },
    set: function (k, v) { var a = store.all(); a[k] = v; var o = {}; try { o = JSON.parse(window.name || '{}') || {}; } catch (e) { o = {}; } o[KEY] = a; try { window.name = JSON.stringify(o); } catch (e) { /* ignore */ } }
  };
  var qs = new URLSearchParams(location.search);
  var TASKS = P.tasks || [];
  if (qs.get('task') && TASKS[+qs.get('task') - 1]) { store.set('task', +qs.get('task')); }

  function emit(ev) {
    var n = store.get('task'); if (!n) return;
    var t = TASKS[n - 1]; if (!t || t.event !== ev) return;
    var res = store.get('results') || {}; res[n] = 'pass'; store.set('results', res); store.set('task', null);
    var ban = $('#taskban'); if (ban) ban.remove();
    var el = document.createElement('div'); el.className = 'toast'; el.setAttribute('role', 'status');
    el.innerHTML = '<span>Task ' + n + ' complete.</span><a href="test.html">Back to the tasks</a>';
    document.body.appendChild(el);
  }
  window.PROTO = { emit: emit, store: store };

  function taskBanner() {
    var n = store.get('task'); var mp = document.querySelector('meta[name=proto-page]'); if (!n || (document.body.dataset.page || (mp && mp.content)) === 'test') return;
    var b = document.createElement('div'); b.className = 'notice ghostbox taskban'; b.id = 'taskban'; b.setAttribute('role', 'note');
    b.innerHTML = '<span><span class="mono" style="font-size:13px">TASK ' + n + ' · </span>' + esc(TASKS[n - 1].text) + '</span><a href="test.html">Leave task</a>';
    var m = $('main'); if (m) m.insertBefore(b, m.firstChild);
  }

  function chrome() {
    var btn = $('.menu-btn'), nav = $('#nav');
    if (btn && nav) btn.addEventListener('click', function () { var o = nav.classList.toggle('open'); btn.setAttribute('aria-expanded', String(o)); btn.textContent = o ? 'Close' : 'Menu'; });
    /* kit parts draw a few 12px labels; bump them to 13px so nothing renders under 13px, and draw at 1:1 */
    var up = function (svg) { return svg.replace(/font-size="12"/g, 'font-size="13"'); };
    function tbs() {
      $$('[data-tb]').forEach(function (el) {
        var d = el.dataset, avail = el.parentNode.clientWidth || 420, w = Math.max(280, Math.min(+d.w || 420, avail));
        el.innerHTML = up(Guide.svg('titleblock', { dwg: d.tb, rev: d.rev || 'A', scale: d.scale || 'NTS', status: d.status || 'PROTOTYPE', w: w }));
      });
    }
    tbs(); var rt; window.addEventListener('resize', function () { clearTimeout(rt); rt = setTimeout(tbs, 120); });
    $$('[data-draw]').forEach(function (el) { var o = JSON.parse(el.dataset.draw); el.innerHTML = up(Guide.svg(o.part, o)); });
    $$('form[data-nothing-sent]').forEach(function (f) { f.addEventListener('submit', function (e) { e.preventDefault(); }); });
    taskBanner();
  }

  /* ---------- home: signature toggle ---------- */
  function home() {
    var figs = $$('[data-modefig]'), btns = $$('[data-setmode]'), out = $('#modeout');
    function set(m, quiet) {
      figs.forEach(function (f) { f.setAttribute('data-mode', m); });
      btns.forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.setmode === m)); });
      if (out && P.modeText) out.innerHTML = P.modeText(m);
      if (!quiet) emit('mode:' + m);
    }
    btns.forEach(function (b) { b.addEventListener('click', function () { set(b.dataset.setmode); }); });
    if (btns.length) set(P.defaultMode || btns[0].dataset.setmode, true);
  }

  /* ---------- app screen: empty / loading / error / populated ---------- */
  function app() {
    var root = $('#console'); if (!root) return;
    var panes = { empty: $('#st-empty'), loading: $('#st-loading'), error: $('#st-error'), populated: $('#st-populated') };
    var live = $('#st-live'), rows = [], last = null, failNext = false;
    function show(s) {
      Object.keys(panes).forEach(function (k) { panes[k].hidden = k !== s; });
      root.setAttribute('data-state', s);
      $$('[data-showstate]').forEach(function (b) { b.setAttribute('aria-pressed', String(b.dataset.showstate === s)); });
      if (live) live.textContent = { empty: 'No runs yet.', loading: 'Loading.', error: 'Could not load. Retry is available.', populated: rows.length + ' result rows.' }[s];
    }
    function render() { $('#rows').innerHTML = rows.map(P.renderRow).join(''); }
    function run(input, cb) {
      show('loading');
      var delay = matchMedia('(prefers-reduced-motion: reduce)').matches ? 250 : 750;
      setTimeout(function () {
        var fail = failNext || ($('#simfail') && $('#simfail').checked);
        failNext = false;
        var em = $('#errmsg');
        if (fail) { last = input; if (em) em.textContent = 'Simulated failure.'; show('error'); return; }
        Promise.resolve().then(function () { return P.run(input); }).then(function (r) {
          rows.unshift(r); render(); show('populated'); if (cb) cb(r);
          emit(P.runEvent ? P.runEvent(r) : 'run');
        }, function (e) { last = input; if (em) em.textContent = (e && e.message) ? e.message : 'No response.'; show('error'); });
      }, delay);
    }
    var form = $('#runform');
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var input = P.readForm(form), err = P.validate ? P.validate(input) : null, fe = $('#formerr'), fld = $('#' + (P.mainField || 'utt'));
      if (err) { fe.textContent = err; fld.setAttribute('aria-invalid', 'true'); fld.focus(); return; }
      fe.textContent = ''; fld.removeAttribute('aria-invalid');
      run(input);
    });
    $$('[data-sample]').forEach(function (b) { b.addEventListener('click', function () { P.fillSample(form, b.dataset.sample); }); });
    $('#retry').addEventListener('click', function () {
      var sf = $('#simfail'); if (sf) sf.checked = false;
      var input = last || P.defaultInput;
      if (!input) { input = P.readForm(form); var er = P.validate ? P.validate(input) : null; if (er) { show(rows.length ? 'populated' : 'empty'); $('#formerr').textContent = er; return; } }
      run(input, function () { emit('retry:ok'); });
    });
    $$('[data-showstate]').forEach(function (b) {
      b.addEventListener('click', function () {
        var s = b.dataset.showstate;
        if (s === 'populated' && !rows.length) { rows = P.seedRows(); render(); }
        if (s === 'empty') { rows = []; render(); }
        if (s === 'error') last = P.defaultInput;
        show(s);
      });
    });
    var st = qs.get('state');
    if (st === 'error') { last = P.defaultInput; show('error'); }
    else if (st === 'loading') show('loading');
    else if (st === 'populated') { rows = P.seedRows(); render(); show('populated'); }
    else show('empty');
  }

  /* ---------- evidence: expandable source rows ---------- */
  function evidence() {
    $$('[data-ev]').forEach(function (b) {
      b.addEventListener('click', function () {
        var r = document.getElementById('src-' + b.dataset.ev), open = b.getAttribute('aria-expanded') === 'true';
        b.setAttribute('aria-expanded', String(!open)); r.hidden = open;
        if (!open) emit('ev:' + b.dataset.ev);
      });
    });
  }

  /* ---------- deck: 16:9 at every width, arrow keys ---------- */
  function deck() {
    var slides = $$('.slide'), i = 0, stage = $('.stage'), box = $('.stage-box'), dots = $('.dots'), label = $('#slidepos');
    var shell = $('.deck-shell'), notes = $('#slidetext'), fsb = $('#fsbtn');
    var inner = document.createElement('div'); inner.className = 'deck-inner';
    shell.insertBefore(inner, shell.firstChild); inner.appendChild($('.deck-wrap')); inner.appendChild($('.deck-bar'));
    if (notes) notes.innerHTML = slides.map(function (s, k) {
      return '<li value="' + (k + 1) + '" hidden><span class="mono">SLIDE ' + (k + 1) + ' OF ' + slides.length + '</span>' +
        Array.prototype.map.call(s.querySelectorAll('.eyebrow,h2,p,.huge,.src70'), function (el) { return '<span class="' + (el.matches('h2') ? 'h' : 't') + '">' + esc(el.textContent.replace(/\s+/g, ' ').trim()) + '</span>'; }).join('') + '</li>';
    }).join('');
    function setFs(on) {
      shell.classList.toggle('fs', on); fsb.setAttribute('aria-pressed', String(on)); fsb.textContent = on ? 'Exit full screen' : 'Full screen';
      fit();
    }
    if (fsb) fsb.addEventListener('click', function () {
      var on = !shell.classList.contains('fs');
      if (on) {
        try { var r = shell.requestFullscreen && shell.requestFullscreen(); if (r && r.then) r.then(function () { try { screen.orientation.lock('landscape').catch(function () {}); } catch (e) { /* no lock */ } }, function () {}); } catch (e) { /* sandbox: CSS full screen only */ }
      } else { try { if (document.fullscreenElement) document.exitFullscreen(); } catch (e) { /* ignore */ } }
      setFs(on);
    });
    document.addEventListener('fullscreenchange', function () { if (!document.fullscreenElement && shell.classList.contains('fs')) setFs(false); });
    dots.innerHTML = slides.map(function (s, k) { return '<button class="dot" type="button" aria-label="Slide ' + (k + 1) + '">' + (k + 1) + '</button>'; }).join('');
    function fit() {
      var fs = shell.classList.contains('fs'), vw = window.innerWidth, vh = window.innerHeight, rot = fs && vh > vw;
      shell.classList.toggle('rot', rot);
      var bar = $('.deck-bar').offsetHeight, hd = fs ? 0 : $('.hd').offsetHeight;
      var availW = rot ? vh - 16 : (fs ? vw : box.parentNode.clientWidth), availH = rot ? vw - bar - 8 : vh - bar - hd - 24;
      var w = Math.min(availW, Math.max(availH, 120) * 16 / 9);
      box.style.width = w + 'px'; box.style.height = (w * 9 / 16) + 'px';
      stage.style.transform = 'translate(-50%,-50%) scale(' + (w / 1920) + ')';
    }
    function go(n) {
      i = Math.max(0, Math.min(slides.length - 1, n));
      slides.forEach(function (s, k) { s.classList.toggle('on', k === i); s.setAttribute('aria-hidden', String(k !== i)); });
      $$('.dot', dots).forEach(function (d, k) { d.setAttribute('aria-current', String(k === i)); });
      if (notes) $$('li', notes).forEach(function (li, k) { li.hidden = k !== i; });
      label.textContent = 'Slide ' + (i + 1) + ' of ' + slides.length + ': ' + slides[i].dataset.title;
      try { history.replaceState(null, '', '#' + (i + 1)); } catch (e) { /* sandbox */ }
      emit('slide:' + (i + 1));
    }
    $$('.dot', dots).forEach(function (d, k) { d.addEventListener('click', function () { go(k); }); });
    $('#prev').addEventListener('click', function () { go(i - 1); });
    $('#next').addEventListener('click', function () { go(i + 1); });
    document.addEventListener('keydown', function (e) {
      if (e.target.closest && e.target.closest('input,textarea,select')) return;
      if (e.key === 'ArrowRight' || e.key === 'PageDown') { go(i + 1); e.preventDefault(); }
      if (e.key === 'ArrowLeft' || e.key === 'PageUp') { go(i - 1); e.preventDefault(); }
      if (e.key === 'Home') { go(0); e.preventDefault(); }
      if (e.key === 'End') { go(slides.length - 1); e.preventDefault(); }
      if (e.key === 'Escape' && shell.classList.contains('fs')) fsb.click();
    });
    window.addEventListener('resize', fit); fit();
    go((parseInt((location.hash || '#1').slice(1), 10) || 1) - 1);
  }

  /* ---------- test ---------- */
  function test() {
    var list = $('#tasks');
    function draw() {
      var res = store.get('results') || {}, cur = store.get('task');
      list.innerHTML = TASKS.map(function (t, k) {
        var n = k + 1, st = res[n] === 'pass' ? 'PASS' : (cur === n ? 'IN PROGRESS' : 'NOT TRIED');
        return '<li class="card task"><div class="meta mono"><span>TASK ' + n + '</span><span class="tstat' + (st === 'PASS' ? ' pass' : '') + '">' + st + '</span></div>' +
          '<p class="ttext">' + esc(t.text) + '</p><a class="cta" href="' + t.start + (t.start.indexOf('?') > -1 ? '&' : '?') + 'task=' + n + '">Start task ' + n + '</a></li>';
      }).join('');
      var passed = Object.keys(res).length;
      $('#score').textContent = passed + ' of ' + TASKS.length + ' passed';
    }
    $('#reset').addEventListener('click', function () { store.set('results', {}); store.set('task', null); draw(); });
    draw();
  }

  document.addEventListener('DOMContentLoaded', function () {
    chrome();
    var mp = document.querySelector('meta[name=proto-page]'); var pg = document.body.dataset.page || (mp && mp.content); document.body.dataset.page = pg;
    if (pg === 'home') home();
    if (pg === 'app') app();
    if (pg === 'evidence') evidence();
    if (pg === 'deck') deck();
    if (pg === 'test') test();
  });
})();
