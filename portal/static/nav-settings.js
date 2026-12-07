(function () {
  // Settings > Sidebar: which sections show in the sidebar and where (main list or under Other). Kept per browser (decision 250).
  var P = window.Portal, el = P.el;
  var pane, list, icons;

  function svg(d) {
    var s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('aria-hidden', 'true');
    var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', d); s.appendChild(path);
    return s;
  }

  function row(section) {
    var where = P.navPrefs.layout(section.id);
    var shown = where !== 'hidden';
    var toggle = el('button', { type: 'button', class: 'ns-switch', role: 'switch', 'aria-checked': shown ? 'true' : 'false', 'aria-label': 'Show ' + section.title }, [el('span', { class: 'ns-knob' })]);
    toggle.addEventListener('click', function () {
      // Showing a section again puts it back where the default has it.
      P.navPrefs.set(section.id, shown ? 'hidden' : null);
    });
    var seg = el('div', { class: 'ns-seg', role: 'radiogroup', 'aria-label': 'Place of ' + section.title });
    [['main', 'Main'], ['other', 'Other']].forEach(function (o) {
      var b = el('button', { type: 'button', role: 'radio', text: o[1], 'aria-checked': shown && where === o[0] ? 'true' : 'false' });
      if (!shown) b.disabled = true;
      b.addEventListener('click', function () { P.navPrefs.set(section.id, o[0]); });
      seg.appendChild(b);
    });
    var entry = (P.navIcons || {})[section.id];
    return el('div', { class: 'ns-row' + (shown ? '' : ' off'), 'data-id': section.id }, [
      svg(entry ? entry[1] : 'M4 12h16'), el('span', { class: 'ns-name', text: section.title }), seg, toggle
    ]);
  }

  function paint() {
    var sections = P.navPrefs.sections();
    list.textContent = '';
    if (!sections.length) { list.appendChild(el('p', { class: 'ns-empty', text: 'The sidebar is still loading.' })); return; }
    sections.forEach(function (s, i) {
      var r = row(s);
      r.style.setProperty('--i', String(i));
      list.appendChild(r);
    });
  }

  function init(node) {
    pane = node;
    pane.classList.add('appearance', 'nav-settings');
    list = el('div', { class: 'ns-list' });
    var reset = el('button', { type: 'button', class: 'btn ns-reset', text: 'Restore defaults' });
    reset.addEventListener('click', function () { P.navPrefs.reset(); });
    pane.append(
      el('header', { class: 'ap-head' }, [el('h2', { text: 'Sidebar' }), el('p', { text: 'Choose which sections appear in the sidebar and whether they sit in the main list or under Other. Saved in this browser. Code and Settings always stay.' })]),
      el('section', { class: 'ap-block' }, [list, reset])
    );
    window.addEventListener('portal-nav-change', function () { if (pane && !pane.hidden) paint(); });
  }

  P.navSettings = { init: init, onShow: paint, onHide: function () {} };
})();
