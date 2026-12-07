(function () {
  var P = window.Portal, el = P.el;
  var pane, limitCard, limitName, limitPct, limitTrack, limitFill, limitMeta, sectionTitle, sinceText, bar, legend, detail, note, tabs, head, seq = 0, timer = null, data = null, windowKey = '5h', picked = null, drawn = '';

  function pct(x) { return x == null ? 'N/A' : x < 0.01 && x > 0 ? '<1%' : Math.round(x * 100) + '%'; }
  function kilo(n) { return n >= 1e6 ? (n / 1e6).toFixed(1) + 'M' : n >= 1e3 ? Math.round(n / 1e3) + 'k' : String(n); }
  function count(n) { return n.toLocaleString(); }
  function cost(value) { return value == null ? 'Rate unavailable' : value > 0 && value < .01 ? '<$0.01' : '$' + value.toFixed(2); }
  function stamp(sec) {
    var d = new Date(sec * 1000);
    return d.toDateString() === new Date().toDateString()
      ? d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
      : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  }
  function current() { return data && data.windows.filter(function (w) { return w.label === windowKey; })[0]; }

  function paintBar(w, animate) {
    var priced = w.people.filter(function (p) { return p.share > 0; });
    bar.hidden = !priced.length;
    var key = windowKey + '|' + priced.map(function (p) { return p.id + ':' + p.share + ':' + p.colour; }).join(',');
    if (key === drawn) return;
    drawn = key;
    bar.textContent = '';
    var inner = el('div', { class: 'us-fill' });
    priced.forEach(function (p, i) {
      var seg = el('button', { type: 'button', class: 'us-seg', 'data-id': p.id, 'data-c': String(p.colour % 8),
        'aria-label': p.name + ': ' + pct(p.share), 'aria-pressed': p.id === picked ? 'true' : 'false' },
        [el('span', { class: 'us-seg-text', text: p.share >= 0.12 ? pct(p.share) : '' })]);
      seg.style.setProperty('--w', p.share * 100 + '%');
      seg.style.setProperty('--i', String(i));
      if (!animate) seg.style.transition = 'none';
      seg.addEventListener('click', function () { choose(p.id === picked ? null : p.id); });
      inner.appendChild(seg);
    });
    bar.appendChild(inner);
    requestAnimationFrame(function () { requestAnimationFrame(function () { bar.classList.add('on'); }); });
  }

  function paintLegend(w) {
    legend.textContent = '';
    if (!w.people.length) {
      legend.appendChild(el('p', { class: 'us-empty', text: w.from == null ? 'Waiting for reset time' : 'No activity in this window' }));
      return;
    }
    w.people.forEach(function (p, i) {
      var row = el('button', { type: 'button', class: 'us-row', 'data-id': p.id, 'data-c': String(p.colour % 8), 'aria-pressed': p.id === picked ? 'true' : 'false' }, [
        el('span', { class: 'us-dot' }),
        el('span', { class: 'us-name', text: p.name + (p.me ? ' (you)' : '') }),
        el('span', { class: 'us-tokens', title: count(p.tokens) + ' tokens', text: kilo(p.tokens) }),
        el('b', { class: 'us-pct', text: pct(p.share) })
      ]);
      row.style.setProperty('--i', String(i));
      row.addEventListener('click', function () { choose(p.id === picked ? null : p.id); });
      legend.appendChild(row);
    });
  }

  function paintDetail(w) {
    var p = w.people.filter(function (x) { return x.id === picked; })[0];
    detail.classList.toggle('open', !!p);
    if (!p) { detail.textContent = ''; return; }
    detail.setAttribute('data-c', String(p.colour % 8));
    var list = el('div', { class: 'us-models' });
    p.models.forEach(function (m, i) {
      var fill = el('span', { class: 'us-mfill' });
      fill.style.setProperty('--w', ((m.share || 0) * 100) + '%');
      fill.style.setProperty('--i', String(i));
      var t = m.breakdown;
      list.appendChild(el('div', { class: 'us-model' }, [
        el('div', { class: 'us-mhead' }, [
          el('b', { text: m.label }),
          el('span', { title: count(m.tokens) + ' tokens', text: kilo(m.tokens) + ' · ' + cost(m.estimated_usd) + (m.share != null ? ' · ' + pct(m.share) : '') })
        ]),
        m.share != null && el('div', { class: 'us-mtrack' }, [fill]),
        t && el('p', { class: 'us-counts', text: 'In ' + count(t.input) + ' · Cache ' + count(t.cache_read) + ' · W ' + count(t.cache_write_5m) + '/' + count(t.cache_write_1h) + ' · Out ' + count(t.output) })
      ]));
    });
    detail.textContent = '';
    detail.appendChild(el('div', { class: 'us-detail-in' }, [
      el('h3', { text: p.name + (p.me ? ' (you)' : '') + ' · ' + (p.share == null ? 'Rate unavailable' : pct(p.share)) }), list
    ]));
    requestAnimationFrame(function () { requestAnimationFrame(function () { detail.classList.add('go'); }); });
    detail.classList.remove('go');
  }

  function paintNote(w, animate) {
    var title = w.label === 'Monthly' ? 'Monthly limit' : w.label === 'Weekly' ? 'Weekly limit' : '5-hour limit';
    limitName.textContent = title;
    var hasUsed = w.used != null;
    limitPct.textContent = hasUsed ? w.used + '%' : 'Unavailable';
    limitPct.classList.toggle('empty', !hasUsed);
    limitTrack.hidden = !hasUsed;
    if (hasUsed) {
      limitFill.setAttribute('aria-valuenow', String(w.used));
      limitFill.classList.toggle('hot', w.used >= 80);
      limitFill.style.setProperty('--w', Math.max(0, Math.min(100, w.used)) + '%');
      if (!animate) limitFill.style.transition = 'none';
      else limitFill.style.removeProperty('transition');
      limitCard.classList.remove('on');
      requestAnimationFrame(function () { requestAnimationFrame(function () { limitCard.classList.add('on'); }); });
    }
    var meta = [];
    if (w.resets_at) meta.push('Resets ' + stamp(w.resets_at));
    if (w.limit_checked_at && hasUsed) meta.push('Checked ' + stamp(w.limit_checked_at));
    limitMeta.textContent = meta.join(' · ');
    limitMeta.hidden = !meta.length;
    sinceText.textContent = w.from != null ? 'since ' + stamp(w.from) : '';
    sinceText.hidden = w.from == null;
    var foot = [];
    if (data.updated) foot.push('Updated ' + stamp(data.updated));
    if (w.unpriced_tokens) foot.push(kilo(w.unpriced_tokens) + ' unpriced');
    note.textContent = foot.join(' · ');
    note.hidden = !foot.length;
  }

  function choose(id) {
    picked = id;
    var w = current();
    if (!w) return;
    [bar, legend].forEach(function (box) {
      box.querySelectorAll('[data-id]').forEach(function (b) { b.setAttribute('aria-pressed', b.dataset.id === id ? 'true' : 'false'); });
    });
    bar.classList.toggle('picking', !!id);
    paintDetail(w);
  }

  function paint(animate) {
    var w = current();
    if (!w) return;
    tabs.querySelectorAll('button').forEach(function (b) { b.setAttribute('aria-selected', b.dataset.key === windowKey ? 'true' : 'false'); });
    if (picked && !w.people.some(function (p) { return p.id === picked; })) picked = null;
    paintBar(w, animate);
    paintLegend(w);
    paintNote(w, animate);
    bar.classList.toggle('picking', !!picked);
    paintDetail(w);
  }

  function load(first) {
    var request = ++seq;
    return P.api('GET', '/api/usage/stats').then(function (d) {
      if (request !== seq) return;
      data = d;
      head.classList.remove('failed');
      paint(first);
    }, function () {
      if (request !== seq) return;
      head.classList.add('failed');
      note.hidden = false;
      note.textContent = data ? 'Refresh failed' : 'Statistics unavailable';
    });
  }

  function init(node) {
    pane = node;
    pane.classList.add('appearance', 'usage-stats');
    head = el('header', { class: 'ap-head' }, [el('h2', { text: 'Usage analytics' })]);
    tabs = el('div', { class: 'us-tabs', role: 'tablist', 'aria-label': 'Window' });
    [['5h', '5 hours'], ['Weekly', 'Week'], ['Monthly', 'Month']].forEach(function (t) {
      var b = el('button', { type: 'button', role: 'tab', 'data-key': t[0], text: t[1], 'aria-selected': t[0] === windowKey ? 'true' : 'false' });
      b.addEventListener('click', function () {
        if (windowKey === t[0]) return;
        windowKey = t[0]; drawn = ''; bar.classList.remove('on'); paint(true);
      });
      tabs.appendChild(b);
    });
    limitName = el('span', { id: 'us-limit-name', class: 'us-limit-name' });
    limitPct = el('strong', { class: 'us-limit-pct' });
    limitFill = el('span', { class: 'us-limit-fill', role: 'progressbar', 'aria-valuemin': '0', 'aria-valuemax': '100', 'aria-labelledby': 'us-limit-name' });
    limitTrack = el('div', { class: 'us-limit-track', hidden: '' }, [limitFill]);
    limitMeta = el('p', { class: 'us-limit-meta', hidden: '' });
    limitCard = el('div', { class: 'us-limit-card' }, [
      el('div', { class: 'us-limit-head' }, [limitName, limitPct]),
      limitTrack,
      limitMeta
    ]);
    sectionTitle = el('h3', { class: 'us-title', text: 'Accounts' });
    sinceText = el('span', { class: 'us-since', hidden: '' });
    bar = el('div', { class: 'us-bar', hidden: '' });
    legend = el('div', { class: 'us-legend' });
    detail = el('div', { class: 'us-detail', 'aria-live': 'polite' });
    note = el('p', { class: 'us-note', text: 'Loading…' });
    pane.append(head, el('section', { class: 'ap-block' }, [
      tabs,
      limitCard,
      el('div', { class: 'us-section-head' }, [sectionTitle, sinceText]),
      bar,
      detail,
      legend,
      note
    ]));
    window.addEventListener('portal-identity-reset', function () { hide(); data = null; picked = null; drawn = ''; });
  }

  function show() {
    drawn = ''; bar.classList.remove('on');
    load(true);
    clearInterval(timer);
    timer = setInterval(function () { if (!document.hidden) load(false); }, 30000);
  }
  function hide() { seq++; clearInterval(timer); timer = null; }

  P.usageStats = { init: init, onShow: show, onHide: hide };
})();
