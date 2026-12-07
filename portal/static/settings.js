(function () {
  // Settings (19 Nov 2026): appearance for everyone, then the account's own pages (instructions, memory, computers) and,
  // for the owner, the server's pages (access, file sync, VPN). Those pages keep their own modules; Settings hosts them.
  var P = window.Portal, el = P.el;
  var PAGES = [
    { id: 'appearance', title: 'Appearance', group: 'Personal', icon: 'M12 3a9 9 0 1 0 0 18c1.1 0 2-.9 2-2 0-.5-.2-1-.5-1.3-.3-.4-.5-.8-.5-1.3 0-1.1.9-2 2-2h2.4A4.6 4.6 0 0 0 21 9.8C21 6 17 3 12 3m-5.5 9a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3m3-4a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3m5 0a1.5 1.5 0 1 1 0-3 1.5 1.5 0 0 1 0 3' },
    { id: 'usage', title: 'Usage analytics', group: 'Personal', builtin: true, icon: 'M5 20V10h3v10H5m5.5 0V4h3v16h-3m5.5 0v-7h3v7h-3' },
    { id: 'navigation', title: 'Sidebar', group: 'Personal', builtin: true, icon: 'M4 6h16M4 12h10M4 18h16' },
    { id: 'instructions', title: 'System instructions', group: 'Personal' },
    { id: 'memory', title: 'Memory', group: 'Personal' },
    { id: 'devices', title: 'Computers', group: 'Personal' },
    { id: 'access', title: 'Access', group: 'Server' },
    { id: 'sync', title: 'File sync', group: 'Server' },
    { id: 'vpn', title: 'VPN', group: 'Server' }
  ];
  var THEMES = [
    ['clay', 'Clay', 'Warm terracotta, the default'], ['graphite', 'Graphite', 'Cool grey with a steel-blue accent'],
    ['ocean', 'Ocean', 'Calm blue'], ['forest', 'Forest', 'Soft green'], ['plum', 'Plum', 'Muted violet'],
    ['rose', 'Rose', 'Dusty pink'], ['mono', 'Mono', 'Black and white, highest contrast']
  ];
  var MODES = [['system', 'System'], ['light', 'Light'], ['dark', 'Dark']];
  var section, nav, body, panes = {}, current = null, shown = false;

  // Pages the Settings module owns itself, besides Appearance: they are not sections of the sidebar.
  function builtin(id) { return id === 'usage' ? P.usageStats : id === 'navigation' ? P.navSettings : null; }

  function svg(d) {
    var s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('aria-hidden', 'true');
    var path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    path.setAttribute('d', d); s.appendChild(path);
    return s;
  }
  function available() {
    var allowed = P.allowedTabs || [];
    return PAGES.filter(function (p) { return p.id === 'appearance' || p.builtin || (allowed.indexOf(p.id) >= 0 && P.tabs[p.id]); });
  }

  function paintNav() {
    nav.textContent = '';
    nav.appendChild(el('h2', { class: 'settings-title', text: 'Settings' }));
    var group = null;
    available().forEach(function (p) {
      if (p.group !== group) { group = p.group; nav.appendChild(el('p', { class: 'settings-group', text: group })); }
      var icon = p.icon || ((P.navIcons || {})[p.id] || [])[1] || 'M4 12h16';
      var b = el('button', { type: 'button', class: 'settings-link', 'data-page': p.id, 'aria-current': p.id === current ? 'page' : 'false' }, [svg(icon), el('span', { text: p.title })]);
      b.addEventListener('click', function () { open(p.id); });
      nav.appendChild(b);
    });
  }

  function appearance(node) {
    node.classList.add('appearance');
    var modes = el('div', { class: 'ap-modes', role: 'radiogroup', 'aria-label': 'Mode' });
    MODES.forEach(function (m) {
      var b = el('button', { type: 'button', role: 'radio', class: 'ap-mode', 'data-mode': m[0], text: m[1] });
      b.addEventListener('click', function () { window.PortalTheme.setMode(m[0]); });
      modes.appendChild(b);
    });
    var grid = el('div', { class: 'ap-grid', role: 'radiogroup', 'aria-label': 'Colour theme' });
    THEMES.forEach(function (t) {
      var preview = el('span', { class: 'ap-preview pv-' + t[0], 'aria-hidden': 'true' }, [
        el('span', { class: 'ap-side' }, [el('span', { class: 'ap-bar on' }), el('span', { class: 'ap-bar' }), el('span', { class: 'ap-bar' })]),
        el('span', { class: 'ap-main' }, [el('span', { class: 'ap-text' }), el('span', { class: 'ap-bubble' }), el('span', { class: 'ap-text short' }), el('span', { class: 'ap-send' })])
      ]);
      var card = el('button', { type: 'button', role: 'radio', class: 'ap-theme', 'data-palette': t[0], 'aria-label': t[1] + ': ' + t[2] }, [
        preview, el('span', { class: 'ap-name' }, [el('b', { text: t[1] }), el('small', { text: t[2] })])
      ]);
      card.addEventListener('click', function () { window.PortalTheme.setPalette(t[0]); });
      grid.appendChild(card);
    });
    node.append(
      el('header', { class: 'ap-head' }, [el('h2', { text: 'Appearance' }), el('p', { text: 'Saved in this browser. Other devices keep their own choice.' })]),
      el('section', { class: 'ap-block' }, [el('h3', { text: 'Mode' }), el('p', { text: 'System follows the light or dark setting of this device.' }), modes]),
      el('section', { class: 'ap-block' }, [el('h3', { text: 'Colour theme' }), grid])
    );
    function sync() {
      var T = window.PortalTheme;
      modes.querySelectorAll('.ap-mode').forEach(function (b) { b.setAttribute('aria-checked', b.dataset.mode === T.mode() ? 'true' : 'false'); });
      grid.querySelectorAll('.ap-theme').forEach(function (b) {
        b.setAttribute('aria-checked', b.dataset.palette === T.palette() ? 'true' : 'false');
        var p = b.querySelector('.ap-preview');
        p.classList.toggle('pv-dark', T.resolved() === 'dark'); p.classList.toggle('pv-light', T.resolved() !== 'dark');
      });
    }
    window.PortalTheme.onChange(sync);
    sync();
  }

  function open(id) {
    var list = available();
    if (!list.some(function (p) { return p.id === id; })) id = 'appearance';
    if (current && current !== id && panes[current]) {
      var old = builtin(current) || P.tabs[current];
      if (old && old.onHide) old.onHide();
      panes[current].hidden = true;
    }
    if (!panes[id]) {
      var pane = el('div', { class: 'settings-pane', 'data-tab': id });
      body.appendChild(pane);
      panes[id] = pane;
      if (id === 'appearance') appearance(pane); else (builtin(id) || P.tabs[id]).init(pane);
    }
    panes[id].hidden = false;
    current = id;
    try { sessionStorage.setItem('portal-settings-page', id); } catch (e) {}
    nav.querySelectorAll('.settings-link').forEach(function (b) { b.setAttribute('aria-current', b.dataset.page === id ? 'page' : 'false'); });
    var host = builtin(id) || P.tabs[id];
    if (id !== 'appearance' && host.onShow) host.onShow();
    // app.js and the menu write #settings and the page title after onShow; this page's own address and title go in once they are done.
    var page = list.filter(function (p) { return p.id === id; })[0];
    setTimeout(function () {
      if (!shown || current !== id) return;
      try { history.replaceState(null, '', '#' + (id === 'appearance' || builtin(id) ? 'settings' : id)); } catch (e) {}
      var title = document.getElementById('page-title');
      if (title && page) title.textContent = 'Settings · ' + page.title;
    }, 0);
  }

  P.tabs.settings = {
    init: function (node) {
      section = node;
      section.classList.add('settings');
      nav = el('nav', { class: 'settings-nav', 'aria-label': 'Settings' });
      body = el('div', { class: 'settings-body' });
      section.append(nav, body);
      // Each hosted page clears its own data on this event, so the panes stay; the list is redrawn for the new account on show.
      window.addEventListener('portal-identity-reset', function () {
        Object.keys(panes).forEach(function (id) { panes[id].hidden = true; });
        current = null;
        try { sessionStorage.removeItem('portal-settings-page'); } catch (e) {}
      });
    },
    onShow: function () {
      shown = true;
      var saved = null;
      try { saved = sessionStorage.getItem('portal-settings-page'); } catch (e) {}
      var target = P.settingsPage || (current ? current : saved) || 'appearance';
      P.settingsPage = null;
      paintNav();
      open(target);
    },
    onHide: function () {
      shown = false;
      var cur = current && (builtin(current) || P.tabs[current]);
      if (current && current !== 'appearance' && cur && cur.onHide) cur.onHide();
    }
  };
})();
