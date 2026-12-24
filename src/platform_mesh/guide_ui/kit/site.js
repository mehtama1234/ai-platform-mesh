/* Startup factory prototype — behaviour. Pages declare <body data-page="…">. */
(function () {
  'use strict';
  var $ = function (s, r) { return (r || document).querySelector(s); };
  var $$ = function (s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); };
  /* Test state lives in window.name: it survives page changes in this tab, even where storage is blocked. */
  var store = {
    all: function () { try { var o = JSON.parse(window.name || '{}'); return o && o.sf ? o.sf : {}; } catch (e) { return {}; } },
    get: function (k) { var v = store.all()[k]; return v === undefined ? null : v; },
    set: function (k, v) { var a = store.all(); a[k] = v; try { window.name = JSON.stringify({ sf: a }); } catch (e) { /* ignore */ } }
  };
  var qs = new URLSearchParams(location.search);
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); };
  var V = (window.SF && SF.ventures) || [];
  var wingName = function (id) { var w = SF.wings.filter(function (x) { return x.id === id; })[0]; return w ? w.name : '—'; };

  /* ---------- test tasks ---------- */
  var TASKS = {
    1: 'Open the detail page of the venture that checks building systems against the code.',
    2: 'Show only Paper-born ventures and open the one that balances mixtures to within 0.05%.',
    3: 'Find out why the number of ventures is shown as a conflict.',
    4: 'Ask for a 30-day pilot. Fix any field the form flags, then send.',
    5: 'Open the deck and go to the slide on what is not proven yet.',
    6: 'In the whitepaper, jump to the limits page from the contents.',
    7: 'The venture list failed to load. Get it back.'
  };
  if (qs.get('task') && TASKS[qs.get('task')]) store.set('task', +qs.get('task'));
  function done(n) {
    if (store.get('task') !== n) return;
    var res = store.get('results') || {}; res[n] = 'pass'; store.set('results', res); store.set('task', null);
    var t = document.createElement('div'); t.className = 'toast'; t.setAttribute('role', 'status');
    t.innerHTML = '<span>Task ' + n + ' complete.</span><a href="test.html">Back to the tasks</a>';
    document.body.appendChild(t);
  }
  function taskBanner() {
    var n = store.get('task'); if (!n || document.body.dataset.page === 'test') return;
    var b = document.createElement('div'); b.className = 'notice ghostbox'; b.setAttribute('role', 'note');
    b.style.cssText = 'margin:12px auto;max-width:1312px;border-radius:6px';
    b.innerHTML = '<span><span class="mono" style="font-size:12px">TASK ' + n + ' · </span>' + esc(TASKS[n]) + '</span><a href="test.html">Leave task</a>';
    var m = $('main'); if (m) m.insertBefore(b, m.firstChild);
  }

  /* ---------- chrome ---------- */
  function chrome() {
    var btn = $('.menu-btn'), nav = $('#nav');
    if (btn && nav) btn.addEventListener('click', function () { var o = nav.classList.toggle('open'); btn.setAttribute('aria-expanded', o); btn.textContent = o ? 'Close' : 'Menu'; });
    $$('[data-tb]').forEach(function (el) { var d = el.dataset; el.innerHTML = Guide.svg('titleblock', { dwg: d.tb, rev: d.rev || 'A', scale: d.scale || 'NTS', status: d.status || 'PROPOSED', w: +d.w || 420 }); });
    $$('[data-draw]').forEach(function (el) { var o = JSON.parse(el.dataset.draw); el.classList.add('part-' + o.part); el.innerHTML = Guide.svg(o.part, o); });
    $$('[data-toggle-ghost]').forEach(function (b) {
      var tgt = document.getElementById(b.dataset.toggleGhost);
      b.addEventListener('click', function () { var off = tgt.classList.toggle('no-ghosts'); b.setAttribute('aria-pressed', String(!off)); b.textContent = '[ unknowns : ' + (off ? 'off' : 'on') + ' ]'; });
    });
    taskBanner();
  }

  /* ---------- floor (landing, one-pager, whitepaper cover, og) ---------- */
  function floorRows(focusSlug, cols) {
    var rows = SF.wings.map(function (w) { return V.filter(function (v) { return v.wing === w.id && v.slug !== focusSlug; }).map(function (v) { return { variant: v.v, tag: String(v.n).padStart(2, '0'), name: v.name, href: 'venture.html?v=' + v.slug }; }); });
    var f = V.filter(function (v) { return v.slug === focusSlug; })[0];
    rows[0].push({ ghost: true, tag: '··', name: 'Next venture (ghost, 0 measured yet)' });
    rows[0].push({ variant: f.v, tag: String(f.n).padStart(2, '0'), name: f.name + ' (in focus)', focus: true, href: 'venture.html?v=' + f.slug });
    return rows;
  }
  var FOCUS_LEADERS = [
    { n: '01', label: 'Sizing vs safety codes', value: 'heating, cooling, electrical, plumbing', x: 23, y: 24, z: 68, dx: 60, dy: -104, len: 14 },
    { n: '02', label: '3D part collisions', value: 'detected', x: 56, y: 20, z: 80, dx: 56, dy: -50, len: 14 },
    { n: '03', label: 'Licensed engineers', value: 'exceptions routed to them', x: 74, y: 54, z: 12, dx: 70, dy: -22, len: 14 },
    { n: '04', label: 'Field install data', value: '— · 0 measured yet', x: 72, y: 24, z: 28, dx: 110, dy: 64, len: 14 }
  ];
  var MOB_LEADERS = FOCUS_LEADERS.map(function (l, i) { return { n: l.n, label: '', value: '', x: l.x, y: l.y, z: l.z, dx: [26, 30, 34, 40][i], dy: [-60, -30, 30, 20][i], len: 8 }; });
  function drawMobile(ov, cr) {
    var base = { cols: 8, G: 88, rows: floorRows('atlas-mep'), padL: 16, padR: 16, padTop: 120 };
    var box = { l: 170, t: 150, w: 330, h: 250 };
    ov.innerHTML = Guide.floor(Object.assign({}, base, { leaders: null, detailBox: box, alt: 'Overview of the floor: 23 stations. A dashed box marks detail A around AtlasMEP.' }));
    cr.innerHTML = Guide.floor(Object.assign({}, base, { leaders: MOB_LEADERS, crop: box, cls: 'guide-crop', alt: 'Detail A at 2 times: AtlasMEP in rust with its two neighbours, four numbered leaders.' }));
  }
  function drawFloor(el, opts) {
    opts = opts || {};
    if (opts.detail) opts.detailAt = [1104, -16];
    el.innerHTML = Guide.floor({ detailAt: opts.detailAt, cols: 8, G: 88, rows: floorRows('atlas-mep'), leaders: opts.leaders === false ? null : FOCUS_LEADERS, padL: 16, padR: 16, padTop: opts.detail ? 70 : 120, extraR: opts.leaders === false ? 0 : 300, alt: 'Scale model of the factory floor: 23 ventures as stations in three rows on one plate, joined by the shared core. AtlasMEP is in focus.' });
  }
  function legend(el) {
    el.innerHTML = V.map(function (v) { var f = v.slug === 'atlas-mep'; return '<li><a href="venture.html?v=' + v.slug + '"' + (f ? ' class="focus"' : '') + '><span class="tg">' + String(v.n).padStart(2, '0') + '</span><span><span class="nm">' + esc(v.name) + '</span><span class="tm">' + esc(v.term) + '</span></span></a></li>'; }).join('') +
      '<li><span style="display:flex;gap:10px;align-items:baseline;padding:4px 0;color:#54493f"><span class="tg mono" style="font-size:13px">··</span><span>Next venture<span class="tm">ghost · 0 measured yet</span></span></span></li>';
  }

  /* ---------- ventures list ---------- */
  function venturesPage() {
    var grid = $('#vgrid'), status = $('#vstatus'), q = $('#vq'), state = qs.get('state') || 'ok', wing = qs.get('wing') || 'all';
    function setChip() { $$('.chip[data-wing]').forEach(function (c) { c.setAttribute('aria-pressed', String(c.dataset.wing === wing)); }); }
    function card(v) {
      return '<article class="card vcard"><div class="pic" aria-hidden="true">' + Guide.svg('station', { variant: v.v, focus: false }) + '</div>' +
        '<div class="meta"><span>#' + v.n + ' · ' + esc(wingName(v.wing)) + '</span><span>MODELLED</span></div>' +
        '<h3 class="nm"><a class="stretch" href="venture.html?v=' + v.slug + '" style="text-decoration:none">' + esc(v.name) + '</a></h3>' +
        '<p class="tm" style="color:#211a16">' + esc(v.term) + '</p><p>' + esc(v.desc) + '</p></article>';
    }
    function render() {
      setChip();
      if (state === 'loading') { status.textContent = 'Loading ventures…'; grid.innerHTML = new Array(9).join('<div class="skel" aria-hidden="true"></div>') ; return; }
      if (state === 'error') {
        status.textContent = '';
        grid.innerHTML = '<div class="notice" role="alert" style="grid-column:1/-1"><span><strong>The venture list did not load.</strong> The catalog request failed (prototype: simulated). Nothing is lost.</span><button class="cta" type="button" id="retry">Try again</button></div>';
        $('#retry').addEventListener('click', function () { state = 'loading'; render(); setTimeout(function () { state = 'ok'; render(); done(7); $('#vq').focus(); }, 700); });
        return;
      }
      var term = (q.value || '').trim().toLowerCase();
      var list = V.filter(function (v) { return (wing === 'all' || v.wing === wing) && (!term || (v.name + ' ' + v.term + ' ' + v.desc).toLowerCase().indexOf(term) > -1); });
      status.textContent = list.length + ' of ' + V.length + ' ventures shown';
      if (!list.length) {
        grid.innerHTML = '<div class="notice ghostbox" style="grid-column:1/-1;flex-direction:column;align-items:flex-start"><div data-ghost></div><p style="margin:0"><strong>No venture matches “' + esc(q.value) + '”.</strong> Try a plain word such as <em>lab</em>, <em>audit</em> or <em>3D</em>.</p><button class="cta ghost" type="button" id="clear">Clear the search</button></div>';
        $('[data-ghost]', grid).innerHTML = Guide.svg('ghost', { a: 60, b: 48, h: 36, label: 'No match', source: 'search: ' + q.value.slice(0, 24) });
        $('#clear').addEventListener('click', function () { q.value = ''; wing = 'all'; render(); q.focus(); });
        return;
      }
      grid.innerHTML = list.map(card).join('');
    }
    $$('.chip[data-wing]').forEach(function (c) { c.addEventListener('click', function () { wing = c.dataset.wing; render(); }); });
    q.addEventListener('input', render);
    $('#vstate').addEventListener('change', function (e) { state = e.target.value; render(); });
    $('#vstate').value = state;
    render();
    $('#vgrid').addEventListener('click', function (e) { var a = e.target.closest('a'); if (!a) return; if (store.get('task') === 2 && a.href.indexOf('mixcraft') > -1 && wing === 'paper') store.set('t2ok', true); });
  }

  /* ---------- venture detail ---------- */
  function venturePage() {
    var v = V.filter(function (x) { return x.slug === qs.get('v'); })[0];
    if (!v) { $('#vd').innerHTML = '<div class="notice" role="alert"><span><strong>We could not find that venture.</strong> The link may be old.</span><a class="cta" href="ventures.html">See all ventures</a></div>'; document.title = 'Venture not found · Startup factory'; return; }
    document.title = v.name + ' · Startup factory';
    var md = $('meta[name=description]'); if (md) md.setAttribute('content', v.term + '. ' + v.desc);
    $$('[data-v]').forEach(function (el) { el.textContent = v[el.dataset.v]; });
    $('#vnum').textContent = '#' + v.n + ' · ' + wingName(v.wing);
    $('#vmodel').style.width = '340px'; $('#vmodel').innerHTML = Guide.svg('station', { variant: v.v, focus: true, tag: String(v.n).padStart(2, '0'), alt: v.name + ' station, in focus' });
    $('#vshared').innerHTML = Guide.svg('block', { a: 300, b: 36, h: 8, tone: 'esp', sx: 16, shadow: false, alt: 'Shared core spine' });
    $('#vghost').innerHTML = Guide.svg('ghost', { a: 64, b: 48, h: 36, label: 'Measured time saved', source: 'source: 30-day pilot, not run' });
    $('#vtb').innerHTML = Guide.svg('titleblock', { dwg: 'Guide-' + String(v.n).padStart(3, '0') + ' ' + v.slug.split('-')[0].toUpperCase().slice(0, 9), rev: 'A', scale: 'NTS', status: 'MODELLED', w: 420 });
    var i = V.indexOf(v), prev = V[(i - 1 + V.length) % V.length], next = V[(i + 1) % V.length];
    $('#vprev').href = 'venture.html?v=' + prev.slug; $('#vprev').textContent = '← ' + prev.name;
    $('#vnext').href = 'venture.html?v=' + next.slug; $('#vnext').textContent = next.name + ' →';
    if (v.slug === 'atlas-mep') done(1);
    if (v.slug === 'mixcraft-materials' && store.get('t2ok')) { store.set('t2ok', null); done(2); }
  }

  /* ---------- evidence ---------- */
  function evidencePage() {
    var body = $('#cbody'), sel = qs.get('c') || 'C-02';
    var counts = {}; SF.claims.forEach(function (c) { counts[c.ev] = (counts[c.ev] || 0) + 1; });
    $('#evbars').innerHTML = ['sourced', 'worked out', 'typed in', 'conflict', 'unknown'].map(function (k) { return Guide.svg('bar', { label: k[0].toUpperCase() + k.slice(1), value: counts[k] || 0, max: 10, evidence: k, focus: k === 'conflict', unit: 'claims', w: 220, note: 'line style: ' + k }); }).join('');
    function render() {
      body.innerHTML = SF.claims.map(function (c) {
        return '<tr' + (c.id === sel ? ' class="sel"' : '') + '><td class="mono"><button class="rowbtn" type="button" data-id="' + c.id + '" aria-pressed="' + (c.id === sel) + '">' + c.id + '</button></td><td>' + esc(c.claim) + '</td><td class="n">' + (c.value == null ? '—' : esc(c.value)) + '</td><td>' + Guide.svg('evidence', { kind: c.ev }) + '</td></tr>';
      }).join('');
      var c = SF.claims.filter(function (x) { return x.id === sel; })[0];
      $('#ins').innerHTML = '<p class="eyebrow">Number inspector · ' + c.id + '</p><div class="num" style="font:400 48px/1 Fraunces,serif;margin-top:8px">' + (c.value == null ? '—' : esc(c.value)) + '</div><p style="font-weight:500;margin:8px 0 0">' + esc(c.claim) + '</p>' +
        '<dl style="display:grid;grid-template-columns:96px minmax(0,1fr);gap:8px 12px;font-size:14px;margin:16px 0 0"><dt class="mono" style="font-size:12px;color:#54493f">HOW</dt><dd style="margin:0">' + esc(c.ev) + '</dd><dt class="mono" style="font-size:12px;color:#54493f">SOURCE</dt><dd style="margin:0">' + esc(c.src) + '</dd><dt class="mono" style="font-size:12px;color:#54493f">NOTE</dt><dd style="margin:0">' + esc(c.note) + '</dd></dl>';
      $$('.rowbtn', body).forEach(function (b) { b.addEventListener('click', function () { sel = b.dataset.id; render(); $('#ins').focus(); if (sel === 'C-02') done(3); }); });
    }
    render();
  }

  /* ---------- pilot form ---------- */
  function pilotPage() {
    var f = $('#pform');
    var rules = {
      org: function (v) { return v.trim().length >= 2 ? '' : 'Give the team or lab name (2 characters or more).'; },
      email: function (v) { return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v.trim()) ? '' : 'Enter an email like name@example.org.'; },
      workflow: function (v) { return v ? '' : 'Pick the one workflow to connect first.'; },
      why: function (v) { return v.trim().length >= 20 ? '' : 'Say in a sentence or two what the pilot should show (20 characters or more).'; },
      ro: function (v, el) { return el.checked ? '' : 'The pilot connects read-only. Please confirm.'; }
    };
    function check(el) { var r = rules[el.name]; if (!r) return true; var m = r(el.value, el); el.setAttribute('aria-invalid', m ? 'true' : 'false'); var e = $('#' + el.name + '-err'); if (e) e.textContent = m; return !m; }
    $$('input,select,textarea', f).forEach(function (el) { el.addEventListener('blur', function () { check(el); }); el.addEventListener('input', function () { if (el.getAttribute('aria-invalid') === 'true') check(el); }); el.addEventListener('change', function () { check(el); }); });
    f.addEventListener('submit', function (e) {
      e.preventDefault();
      var bad = $$('input,select,textarea', f).filter(function (el) { return !check(el); });
      var sum = $('#psum');
      if (bad.length) { sum.hidden = false; sum.innerHTML = '<strong>' + bad.length + ' field' + (bad.length > 1 ? 's need' : ' needs') + ' a fix.</strong> ' + bad.map(function (el) { return '<a href="#' + el.id + '">' + esc($('label[for=' + el.id + ']').textContent) + '</a>'; }).join(' · '); sum.focus(); return; }
      sum.hidden = true; f.hidden = true; var ok = $('#pdone'); ok.hidden = false; ok.focus(); done(4);
    });
    $('#pagain').addEventListener('click', function () { f.reset(); $$('[aria-invalid]', f).forEach(function (el) { el.removeAttribute('aria-invalid'); }); $$('.err', f).forEach(function (el) { el.textContent = ''; }); f.hidden = false; $('#pdone').hidden = true; $('#org').focus(); });
  }

  /* ---------- deck ---------- */
  function deckPage() {
    var shell = $('.deck-shell'), stage = $('.stage'), slides = $$('.slide'), dots = $('.dots'), i = Math.max(0, Math.min(slides.length - 1, (parseInt(location.hash.slice(2), 10) || 1) - 1));
    dots.innerHTML = slides.map(function (s, k) { return '<button class="dot" type="button" aria-label="Slide ' + (k + 1) + ': ' + esc(s.dataset.title) + '">' + (k + 1) + '</button>'; }).join('');
    function fit() {
      var flow = window.innerWidth < 900; shell.classList.toggle('flow', flow);
      if (flow) { slides.forEach(function (s) { s.classList.add('on'); }); return; }
      var box = $('.stage-box').getBoundingClientRect(), s = Math.min((box.width - 32) / 1920, (box.height - 32) / 1080);
      stage.style.transform = 'translate(-50%,-50%) scale(' + Math.max(0.1, s) + ')';
      go(i, true);
    }
    function go(k, quiet) {
      i = Math.max(0, Math.min(slides.length - 1, k));
      if (!shell.classList.contains('flow')) slides.forEach(function (s, n) { s.classList.toggle('on', n === i); s.setAttribute('aria-hidden', String(n !== i)); });
      $$('.dot', dots).forEach(function (d, n) { d.setAttribute('aria-current', String(n === i)); });
      $('#dcount').textContent = (i + 1) + ' / ' + slides.length;
      if (!quiet) history.replaceState(null, '', '#s' + (i + 1));
      if (slides[i].dataset.title === 'What is not proven') done(5);
      if (shell.classList.contains('flow') && !quiet) slides[i].scrollIntoView({ behavior: 'auto', block: 'start' });
    }
    $('#dprev').addEventListener('click', function () { go(i - 1); });
    $('#dnext').addEventListener('click', function () { go(i + 1); });
    $$('.dot', dots).forEach(function (d, n) { d.addEventListener('click', function () { go(n); }); });
    shell.addEventListener('keydown', function (e) { if (e.key === 'ArrowRight' || e.key === 'PageDown') { go(i + 1); e.preventDefault(); } if (e.key === 'ArrowLeft' || e.key === 'PageUp') { go(i - 1); e.preventDefault(); } });
    window.addEventListener('resize', fit); fit(); go(i, true);
  }

  /* ---------- whitepaper ---------- */
  function wpPage() {
    $$('.toc a').forEach(function (a) { a.addEventListener('click', function () { if (a.getAttribute('href') === '#limits') setTimeout(function () { done(6); }, 50); }); });
    if (location.hash === '#limits' && store.get('task') === 6) done(6);
  }

  /* ---------- test page ---------- */
  function testPage() {
    var res = store.get('results') || {}, n = 0;
    $$('[data-task]').forEach(function (row) { var k = row.dataset.task, s = $('.st', row); if (res[k] === 'pass') { n++; s.textContent = 'pass'; s.style.color = '#211a16'; s.style.fontWeight = '600'; } else { s.textContent = '—'; } });
    var need = Math.ceil(Object.keys(TASKS).length * 0.7);
    $('#tdial').innerHTML = Guide.svg('dial', { label: 'Tasks passed', value: n, flip: need, min: 0, max: 7, unit: 'of 7', decimals: 0, flipLabel: 'bar', holds: 'BELOW BAR', flips: 'CLEARS BAR', focus: true });
    $('#treset').addEventListener('click', function () { store.set('results', {}); store.set('task', null); location.reload(); });
  }

  document.addEventListener('DOMContentLoaded', function () {
    chrome();
    var pg = document.body.dataset.page;
    var fl = $('#floor'); if (fl) drawFloor(fl, { leaders: fl.dataset.leaders !== 'off', detail: fl.dataset.detail === 'on' });
    var fo = $('#floorOv'), fc = $('#floorCrop'); if (fo && fc) drawMobile(fo, fc);
    var lg = $('#legend'); if (lg) legend(lg);
    ({ ventures: venturesPage, venture: venturePage, evidence: evidencePage, pilot: pilotPage, deck: deckPage, whitepaper: wpPage, test: testPage }[pg] || function () {})();
    document.documentElement.setAttribute('data-ready', pg);
  });
})();
