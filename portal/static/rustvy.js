(function () {
  var P = window.Portal, el = P.el;
  var ui = {}, current = null, epoch = 0, dialogue, pending = Object.create(null);
  var chats = [], statusText = '', ready = false, shown = true;
  var search = { q: '', inside: false, seq: 0, timer: null, found: null };
  var EFFORT_LABELS = { default: 'Effort: auto', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'X-high', max: 'Max' };
  // Every model the provider lists, and the levels each one accepts (its own reasoning_levels field).
  var catalogModels = [];

  var engine = 'rustvy-opencode';
  function api(method, path, body) { return P.api(method, '/api/' + engine + path, body); }
  function isOpencode() { return engine === 'rustvy-opencode'; }
  function status(text) { statusText = text || ''; if (ui.status) ui.status.textContent = statusText; }

  function markActive() {
    if (!ui.list) return;
    Array.prototype.forEach.call(ui.list.children, function (li) {
      var on = current && li.dataset && li.dataset.id === current.id;
      li.classList.toggle('active', !!on);
      var opener = li.querySelector && li.querySelector('.sess-open');
      if (opener) {
        if (on) opener.setAttribute('aria-current', 'true');
        else if (opener.removeAttribute) opener.removeAttribute('aria-current');
      }
    });
  }

  // A chat with Auto: the first message is where the model is chosen once, so the button says Auto until then.
  function currentModel() {
    if (!current) return { model: 'auto', effort: isOpencode() ? 'max' : 'medium', chosen: 0 };
    return { model: current.chosen ? current.model : 'auto', effort: current.effort || 'medium', chosen: current.chosen ? 1 : 0 };
  }

  function open(chat) {
    current = chat;
    epoch++;
    ui.title.textContent = chat.title;
    if (ui.path) { ui.path.textContent = chat.path || ''; ui.path.title = chat.path || ''; }
    // Opening another chat must also move the menus, not just the button: the previous chat's model may not exist here.
    if (ui.model) {
      ui.model.value = chat.chosen ? chat.model : 'auto';
      renderEfforts();
      ui.effort.value = chat.effort && ui.effort.querySelector('option[value="' + chat.effort + '"]') ? chat.effort : 'default';
    }
    showModel();
    dialogue.select(chat.id, true, chat.id);
    dialogue.connection(ready);
    ui.section.classList.remove('side-open');
    if (ui.compactBtn) ui.compactBtn.disabled = !ready || !!chat.running;
    if (ui.controlResult) ui.controlResult.textContent = '';
    markActive();
    watch(chat.id);
  }

  function effortsFor(id) {
    if (!id || id === 'auto') {
      // Auto: every level any listed model accepts, because the model is not chosen yet.
      var all = [];
      catalogModels.forEach(function (m) {
        (m.efforts || []).forEach(function (level) { if (all.indexOf(level) < 0) all.push(level); });
      });
      return all;
    }
    var row = catalogModels.filter(function (m) { return m.id === id; })[0];
    return row && row.efforts ? row.efforts : [];
  }

  // The effort menu follows the chosen model: a model without "medium" never offers it, and a model with no levels at all gets a
  // single disabled line instead of a menu full of levels that would be dropped before the request leaves.
  var ALL_EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max'];
  function renderEfforts() {
    if (!ui.effort) return;
    var picked = ui.model.value || 'auto';
    var levels = picked === 'auto' ? (isOpencode() ? ALL_EFFORTS.slice() : []) : effortsFor(picked);
    ui.effort.textContent = '';
    if (picked !== 'auto' && !levels.length) {
      ui.effort.appendChild(el('option', { value: 'default', text: 'No effort levels' }));
      ui.effort.disabled = true;
      ui.effort.value = 'default';
      return;
    }
    ui.effort.disabled = false;
    var ordered = ALL_EFFORTS.filter(function (v) { return !levels.length || levels.indexOf(v) >= 0; });
    ui.effort.appendChild(el('option', { value: 'default', text: 'Effort: auto' }));
    ordered.forEach(function (v) {
      ui.effort.appendChild(el('option', { value: v, text: EFFORT_LABELS[v] || v }));
    });
    var keep = current ? (current.effort || (isOpencode() ? 'max' : 'default')) : (isOpencode() ? 'max' : 'default');
    ui.effort.value = ui.effort.querySelector('option[value="' + keep + '"]') ? keep : 'default';
  }

  function modelLabelOf(id) {
    var row = catalogModels.filter(function (m) { return m.id === id; })[0];
    return row ? row.label : id;
  }

  // The button reads from the chat itself, never from the select: the select is rebuilt when the catalog arrives, and reading it
  // mid-rebuild is what made a chat with a fixed model still say "Auto". The label is two halves — model and reasoning level —
  // and each half is dragged or scrolled on its own, so the text is set through the chip, never as one string.
  function showModel() {
    if (!ui.modelToggle) return;
    var picked = currentModel();
    var name = picked.chosen && picked.model ? modelLabelOf(picked.model) : 'Auto';
    var level = picked.chosen ? picked.effort : (isOpencode() ? 'max' : 'default');
    var text = name + (level && level !== 'default' ? ' · ' + (EFFORT_LABELS[level] || level) : '');
    if (ui.modelChip) ui.modelChip.setLabel(text);
    else ui.modelToggle.replaceChildren(el('span', { class: 'model-label', text: text }));
    ui.modelToggle.title = picked.chosen
      ? text + ' (fixed for this chat)'
      : 'Auto: the first message picks the model and effort for this chat';
    ui.modelToggle.classList.toggle('model-missing', false);
  }

  var watching = null;
  function unwatch() { if (watching) { clearTimeout(watching.timer); watching = null; } }
  function watch(sid) {
    if (!shown) return;  // a hidden tab does not poll the server; onShow starts again
    if (watching && watching.sid === sid) return;
    if (watching) clearTimeout(watching.timer);
    var me = watching = { sid: sid, timer: null, events: -1, quiet: 0 };
    function tick() {
      if (watching !== me) return;
      api('GET', '/chats/' + sid + '/live').then(function (live) {
        if (watching !== me) return;
        if (live.events !== me.events) {
          me.events = live.events;
          dialogue.reloadHistory();
          if (isOpencode()) dialogue.refreshOutbox();
        }
        // source 'agent': the model writes Markdown, not a terminal screen. Without the mark the reply is painted as
        // terminal text and only turns into Markdown, tables and visual blocks once it is saved — the whole answer long.
        if (live.running && live.text) dialogue.event({ type: 'terminal_preview', source: 'agent', sid: sid, turn_id: live.turn_id, stream_id: 's' + live.step, part_id: 0, text: live.text });
        ui.section.classList.toggle('agent-running', !!live.running);
        if (ui.compactBtn) ui.compactBtn.disabled = !current || !ready || !!live.running;
        var row = chats.find(function (c) { return c.id === sid; });
        if (row && !!row.running !== !!live.running) { refresh(); }
        // Auto is chosen at the first message, on the server: when the chat's model changes under us, the button and the effort
        // menu must follow it, or the chat keeps saying "Auto" although the model is already fixed.
        if (row && current && current.id === sid && (row.chosen !== current.chosen || row.model !== current.model
            || row.effort !== current.effort)) {
          current.chosen = row.chosen;
          current.model = row.model;
          current.effort = row.effort;
          ui.model.value = row.chosen ? row.model : 'auto';
          renderEfforts();
          ui.effort.value = row.effort && ui.effort.querySelector('option[value="' + row.effort + '"]') ? row.effort : 'default';
          showModel();
        }
        ui.modelStatus.textContent = live.running && live.usage && live.usage.context
          ? 'Context ' + kilo(live.usage.context) + ' tokens · this chat: ' + kilo(live.usage.input) + ' in, ' + kilo(live.usage.output) + ' out'
          : isOpencode() && live.usage && live.usage.tokens && live.usage.tokens.input
            ? 'Context ' + kilo(live.usage.tokens.input) + ' tokens · output ' + kilo(live.usage.tokens.output || 0)
            : ui.providerText || '';
        me.quiet = live.running ? 0 : me.quiet + 1;
        me.timer = setTimeout(tick, live.running ? 350 : document.hidden ? 15000 : me.quiet > 3 ? 4000 : 1000);
      }).catch(function () { if (watching === me) me.timer = setTimeout(tick, 3000); });
    }
    tick();
  }
  function kilo(n) { return n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n); }
  function wakeWatch() { if (watching) { clearTimeout(watching.timer); watching.quiet = 0; var sid = watching.sid; watching = null; watch(sid); } }

  function snippet(text, q) {
    var span = el('span', { class: 'chat-snippet' });
    var lower = text.toLowerCase(), pos = lower.indexOf(q.toLowerCase());
    if (pos < 0) { span.textContent = text; return span; }
    function txt(s) { return (typeof document !== 'undefined' && document.createTextNode) ? document.createTextNode(s) : el('span', { text: s }); }
    span.appendChild(txt(text.slice(0, pos)));
    span.appendChild(el('mark', { text: text.slice(pos, q.length + pos) }));
    span.appendChild(txt(text.slice(pos + q.length)));
    return span;
  }

  function editChat(c, li, label) {
    if (ui.editing) return;
    var input = el('input', { class: 'chat-edit', type: 'text', 'aria-label': 'Chat name' });
    input.value = c.title;
    ui.editing = input;
    li.classList.add('editing');
    li.insertBefore(input, label);
    label.hidden = true;
    var done = false;
    function finish(save) {
      if (done) return;
      done = true;
      ui.editing = null;
      var title = input.value.trim();
      input.remove();
      label.hidden = false;
      li.classList.remove('editing');
      if (!save || !title || title === c.title) return;
      label.querySelector('.sess-name').textContent = title;
      api('PATCH', '/chats/' + c.id, { title: title }).then(function (res) {
        c.title = res.title;
        if (current && current.id === c.id) ui.title.textContent = res.title;
        return refresh();
      }).catch(function (e) { status(e.message); renderList(); });
    }
    input.addEventListener('click', function (ev) { ev.stopPropagation(); });
    input.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter') { ev.preventDefault(); finish(true); }
      else if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); finish(false); }
    });
    input.addEventListener('blur', function () { finish(true); });
    input.focus();
    input.select();
  }

  // The bin deletes at once, as in Code Web: no question box. The row leaves immediately and comes back only if the server
  // refuses, so a mis-click is visible straight away instead of behind a modal.
  function deleteChat(c) {
    var li = ui.list.querySelector('.chat-item[data-id="' + c.id + '"]');
    var still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (li && li.animate && !still && li.getClientRects().length) {
      var height = li.getBoundingClientRect().height;
      li.style.overflow = "hidden";
      li.animate([{ opacity: 1, transform: "none", height: height + "px" }, { opacity: 0, transform: "translateX(-12px)", height: height + "px", offset: .55 }, { opacity: 0, transform: "translateX(-12px)", height: "0px" }],
        { duration: 260, easing: "cubic-bezier(.23,1,.32,1)", fill: "forwards" });
    }
    if (current && current.id === c.id) {
      current = null;
      ui.title.textContent = isOpencode() ? 'Rustvy · OpenCode' : 'Rustvy · Classic';
      if (ui.path) ui.path.textContent = '';
      dialogue.select(null, false, null);
    }
    api('DELETE', '/chats/' + c.id, {}).then(function () { return refresh(); })
      .catch(function (e) { status(e.message); renderList(); });
  }

  var ICON_PEN = ['M4 20h4L18.5 9.5a2.1 2.1 0 0 0-3-3L5 17v3z', 'M13.5 8.5l3 3'];
  var ICON_BIN = ['M4 7h16', 'M9 7V4.5h6V7', 'M6.5 7l1 12.5h9l1-12.5', 'M10 11v5M14 11v5'];
  function svgIcon(paths) {
    var NS = 'http://www.w3.org/2000/svg', svg = document.createElementNS(NS, 'svg');
    var attrs = { viewBox: '0 0 24 24', width: '15', height: '15', fill: 'none', stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' };
    Object.keys(attrs).forEach(function (k) { svg.setAttribute(k, attrs[k]); });
    paths.forEach(function (d) { var p = document.createElementNS(NS, 'path'); p.setAttribute('d', d); svg.appendChild(p); });
    return svg;
  }

  function chatRow(c) {
    var label = el('button', { class: 'sess-open chat-open', type: 'button', title: c.title }, [
      el('span', { class: 'sess-name', text: c.title })
    ]);
    label.addEventListener('click', function () { open(c); });
    var pen = el('button', { class: 'chat-act chat-rename', type: 'button', title: 'Rename', 'aria-label': 'Rename ' + c.title });
    pen.appendChild(svgIcon(ICON_PEN));
    var bin = el('button', { class: 'chat-act chat-delete', type: 'button', title: 'Delete', 'aria-label': 'Delete ' + c.title });
    bin.appendChild(svgIcon(ICON_BIN));
    var li = el('li', { class: 'chat-item' + (c.running ? ' live starting' : ' sleeping'), 'data-id': c.id, title: c.running ? 'Working' : '' }, [
      el('span', { class: 'chat-dot', 'aria-hidden': 'true' }),
      label,
      el('span', { class: 'chat-acts' }, [pen, bin])
    ]);
    pen.addEventListener('click', function (ev) { ev.stopPropagation(); editChat(c, li, label); });
    bin.addEventListener('click', function (ev) { ev.stopPropagation(); deleteChat(c); });
    return li;
  }

  function renderList() {
    ui.list.textContent = '';
    var q = search.q.trim().toLowerCase();
    var shown = !q ? chats : chats.filter(function (c) { return c.title.toLowerCase().indexOf(q) >= 0; });
    shown.forEach(function (c) { ui.list.appendChild(chatRow(c)); });
    if (!chats.length) {
      ui.list.appendChild(el('li', { class: 'muted small chat-none', text: isOpencode() ? 'No OpenCode chats' : 'No Rustvy chats' }));
    } else if (!shown.length) {
      ui.list.appendChild(el('li', { class: 'muted small chat-none', text: 'Nothing found' }));
    }
    markActive();
  }

  function searchBox() {
    var input = el('input', { class: 'chat-search-input', type: 'search', placeholder: 'Search chats', 'aria-label': 'Search chats', maxlength: '120' });
    var clear = el('button', { class: 'chat-search-clear', type: 'button', title: 'Clear', 'aria-label': 'Clear search', text: '×', hidden: 'hidden' });
    function set(v) { input.value = v; search.q = v; clear.hidden = !v; renderList(); }
    input.addEventListener('input', function () { set(input.value); });
    input.addEventListener('keydown', function (ev) { if (ev.key === 'Escape' && input.value) { ev.preventDefault(); ev.stopPropagation(); set(''); } });
    clear.addEventListener('click', function () { set(''); input.focus(); });
    return el('div', { class: 'chat-search' }, [
      el('div', { class: 'chat-search-field' }, [input, clear])
    ]);
  }

  function refresh() {
    return api('GET', '/chats').then(function (r) {
      chats = r.chats || [];
      renderList();
      if (!current && chats.length) {
        open(chats[0]);
      } else if (current) {
        var found = chats.find(function (c) { return c.id === current.id; });
        if (found) {
          var modelChanged = found.chosen !== current.chosen || found.model !== current.model || found.effort !== current.effort;
          current = found;
          ui.title.textContent = found.title;
          if (modelChanged) {
            ui.model.value = found.chosen ? found.model : 'auto';
            renderEfforts();
            ui.effort.value = found.effort && ui.effort.querySelector('option[value="' + found.effort + '"]') ? found.effort : 'default';
            showModel();
          }
        } else {
          current = null;
          dialogue.select(null, false, null);
        }
        markActive();
      }
    });
  }

  function create() {
    if (isOpencode() && createDialog) { createDialog(); return Promise.resolve(); }
    return api('POST', '/chats', { title: 'New chat' }).then(function (chat) {
      chats.unshift(chat);
      open(chat);
      return refresh();
    }).catch(function (e) { status(e.message); });
  }

  var createDialog;
  function createOpencodeDialog() {
    var title = el('input', { type: 'text', maxlength: '120', placeholder: 'Optional chat name', 'aria-label': 'Chat name' });
    var path = el('input', { type: 'text', maxlength: '4096', value: '', placeholder: 'Empty = new private chat folder; or work/project', 'aria-label': 'Path', spellcheck: 'false' });
    var err = el('p', { class: 'err', role: 'alert' });
    var ok = el('button', { type: 'button', class: 'btn primary', text: 'Create' });
    var cancel = el('button', { type: 'button', class: 'btn', text: 'Cancel' });
    var overlay = el('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'New OpenCode chat' }, [
      el('div', { class: 'modal-box' }, [el('h2', { text: 'New OpenCode chat' }), el('label', { text: 'Chat name' }), title,
        el('label', { text: 'Working folder' }), path,
        el('p', { class: 'muted small', text: 'Leave empty for a private folder. Existing folders under ~ are allowed; new folders can be created only inside ~/work.' }),
        err, el('div', { class: 'row end' }, [cancel, ok])])
    ]);
    function close() { overlay.remove(); }
    cancel.addEventListener('click', close);
    overlay.addEventListener('keydown', function (ev) { if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); close(); } });
    function submit(body) {
      ok.disabled = true;
      api('POST', '/chats', body).then(function (chat) {
        close(); chats.unshift(chat); open(chat); return refresh();
      }).catch(function (e) {
        ok.disabled = false;
        var data = e.data || {};
        if (e.status === 409 && data.error === 'missing_path' && data.can_create) {
          P.ask('Folder “' + data.path + '” not found. Create it?', { ok: 'Create folder' }).then(function (yes) {
            if (!yes) return;
            P.api('POST', '/api/dirs', { path: body.path }).then(function () { submit(body); }).catch(function (error) { err.textContent = error.message; });
          });
          return;
        }
        err.textContent = (data && data.message) || e.message;
      });
    }
    ok.addEventListener('click', function () {
      var value = path.value.trim();
      if (value && !/^~$|^~?\/?[^/]/.test(value)) { err.textContent = 'Use a relative path such as work/project'; return; }
      submit({ title: title.value.trim() || 'New chat', path: value });
    });
    ui.section.appendChild(overlay);
    title.focus();
  }

  P.rustvyEngine = function () { return engine; };
  P.tabs.rustvy = {
    onShow: function () {
      shown = true;
      if (dialogue && current) watch(current.id);
      if (dialogue && ready) refresh().catch(function (e) { status(e.message); });
      var label = document.querySelector('#navigation-sessions .navigation-label');
      if (label) label.textContent = isOpencode() ? 'OpenCode chats' : 'Rustvy chats';
    },
    onHide: function () { shown = false; unwatch(); },
    init: function (section) {
      ui.section = section;
      section.classList.add('code', 'backup-agent', 'rustvy');
      P.loadCss('/static/code-management.css');
      P.loadCss('/static/code-dialogue.css');
      ui.list = el('ul', { class: 'sess-list chat-list', 'aria-label': 'Rustvy chats' });
      var add = el('button', { type: 'button', class: 'btn primary chat-new', text: 'New chat', disabled: 'disabled' });
      add.addEventListener('click', create);
      createDialog = createOpencodeDialog;
      ui.title = el('strong', { class: 'term-title', text: 'Rustvy · OpenCode' });
      ui.path = el('span', { class: 'dialogue-path muted small', title: 'Working folder' });
      ui.status = el('span', { class: 'muted small backup-status', role: 'status' });
      ui.model = el('select', { class: 'active-model', 'aria-label': 'Model' });
      ui.effort = el('select', { class: 'active-effort', 'aria-label': 'Effort' });
      ui.modelStatus = el('span', { class: 'model-status muted small' });
      ui.effortNote = el('span', { class: 'effort-note muted small', text: 'New chats: Kimi K3.1 Pro at Max effort. Auto and the other provider models remain available.' });

      var configKey = el('input', {
        type: 'password',
        class: 'backup-config-key',
        placeholder: 'Rustvy API key',
        autocomplete: 'off',
        spellcheck: 'false',
        'aria-label': 'Rustvy API key'
      });
      var configBase = el('input', {
        type: 'url',
        class: 'backup-config-base',
        placeholder: 'Provider base URL, https://… (empty = keep current)',
        autocomplete: 'off',
        spellcheck: 'false',
        'aria-label': 'Rustvy provider base URL'
      });
      var providerConfigured = false, canConfigure = false;
      var keyLine = el('span', { class: 'muted small backup-config-keyline', text: 'Key: no key set' });
      var configSave = el('button', { type: 'button', class: 'btn backup-config-save', text: 'Save key' });
      var configBox = el('div', { class: 'backup-config-bar', role: 'region', 'aria-label': 'Rustvy provider settings', hidden: 'hidden' }, [
        el('div', { class: 'backup-config-section' }, [
          el('strong', { class: 'small', text: 'Rustvy provider' }),
          keyLine,
          configKey,
          configBase,
          configSave
        ])
      ]);
      var settingsBtn = el('button', { type: 'button', class: 'btn backup-settings-btn', text: 'Provider settings', title: 'API key and provider settings', hidden: 'hidden' });
      settingsBtn.addEventListener('click', function () {
        if (!canConfigure) return;
        configBox.hidden = !configBox.hidden;
        if (!configBox.hidden) configKey.focus();
      });
      function saveConfig() {
        var key = configKey.value ? configKey.value.trim() : '';
        if (!key) { status('Enter the Rustvy API key before saving'); return; }
        configSave.disabled = true;
        status('Saving the key…');
        var base = configBase.value ? configBase.value.trim() : '';
        var body = { api_key: key, replace: providerConfigured };
        if (base) body.base_url = base;
        P.api('POST', '/api/rustvy/config', body).then(function () {
          configKey.value = '';
          configBase.value = '';
          configSave.disabled = false;
          configBox.hidden = true;
          status('Key saved');
          return loadStatusAndModels();
        }).catch(function (e) {
          configKey.value = '';
          configSave.disabled = false;
          var msg = (e && e.message) ? String(e.message) : 'Could not save the configuration';
          if (msg.indexOf(key) >= 0) msg = 'Could not save the configuration';
          status(msg);
        });
      }
      configSave.addEventListener('click', saveConfig);
      configKey.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter') { ev.preventDefault(); saveConfig(); }
      });

      function saveModel() {
        if (!current) return;
        var model = ui.model.value || 'auto';
        // "Effort: auto" is a menu state, not a level: the server only accepts real levels, so auto means the middle one and the
        // server fits it to what the chosen model actually offers.
        var effort = ui.effort.value && ui.effort.value !== 'default' ? ui.effort.value : (isOpencode() ? 'max' : 'medium');
        var sid = current.id;
        var my = epoch;
        return api('PUT', '/chats/' + sid + '/settings', { model: model, effort: effort }).then(function (res) {
          if (my === epoch && current && current.id === sid) {
            current.model = res.model;
            current.effort = res.effort;
            current.chosen = res.chosen;
            ui.model.value = res.chosen ? res.model : 'auto';
            renderEfforts();
            ui.effort.value = res.effort && ui.effort.querySelector('option[value="' + res.effort + '"]') ? res.effort : 'default';
            showModel();
            status(res.chosen ? '' : 'Auto: the first message of the chat chooses');
          }
          return res;
        }).catch(function (e) {
          status((e && e.message) ? e.message : 'Could not save the model');
          showModel();
        });
      }
      ui.model.addEventListener('change', function () { renderEfforts(); saveModel(); });
      ui.effort.addEventListener('change', saveModel);

      var menu = el('button', { class: 'btn', type: 'button', text: 'Chat history' });
      menu.addEventListener('click', function () {
        var navigation = document.getElementById('navigation-open');
        if (navigation && navigation.getAttribute('aria-expanded') === 'false') navigation.click();
        else section.classList.toggle('side-open');
      });
      var host = el('div', { class: 'code-dialogue' });
      section.appendChild(el('aside', { class: 'code-side' }, [
        el('div', { class: 'row' }, [add]),
        searchBox(),
        ui.list
      ]));
      ui.modelToggle = el('button', { type: 'button', class: 'model-toggle', 'aria-haspopup': 'true', 'aria-expanded': 'false' });
      // Two halves of one chip: dragging or scrolling the left one walks the model list, the right one the reasoning levels.
      // Both reuse the selects' own change handlers, so the save path is the same as picking from the panel.
      if (P.gestures) ui.modelChip = P.gestures.splitChip(ui.modelToggle, {
        model: ui.model, effort: ui.effort,
        modelEnabled: function () { return !ui.model.disabled && !!catalogModels.length; },
        effortEnabled: function () { return !ui.effort.disabled && ui.effort.options.length > 1; }
      });
      ui.modelPanel = el('div', { class: 'model-panel viewport-menu', role: 'group', 'aria-label': 'Engine, model and effort', hidden: 'hidden' });
      function placeMenu() {
        if (ui.modelPanel.hidden) return;
        var view = window.visualViewport, width = view ? view.width : innerWidth, height = view ? view.height : innerHeight;
        var left = (view ? view.offsetLeft : 0) + 12, top = (view ? view.offsetTop : 0) + 12, room = Math.max(1, width - 24);
        ui.modelPanel.style.width = Math.min(300, room) + 'px';
        ui.modelPanel.style.maxHeight = Math.max(1, height - 24) + 'px';
        var anchor = ui.modelToggle.getBoundingClientRect(), h = ui.modelPanel.offsetHeight, w = ui.modelPanel.offsetWidth;
        var x = Math.max(left, Math.min(anchor.right - w, left + room - w)), y = anchor.top - h - 8;
        if (y < top && anchor.bottom + 8 + h <= top + height - 24) y = anchor.bottom + 8;
        ui.modelPanel.style.left = x + 'px';
        ui.modelPanel.style.top = Math.max(top, Math.min(y, top + Math.max(0, height - 24 - h))) + 'px';
      }
      function modelMenu(open) {
        ui.modelPanel.hidden = !open;
        ui.modelToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (open) placeMenu();
      }
      ui.modelToggle.addEventListener('click', function () { modelMenu(ui.modelPanel.hidden); });
      document.addEventListener('click', function (ev) { if (!ui.modelPanel.hidden && !bar.contains(ev.target) && !ev.target.closest('.modal.ask')) modelMenu(false); });
      document.addEventListener('keydown', function (ev) { if (ev.key === 'Escape' && !ui.modelPanel.hidden) { modelMenu(false); ui.modelToggle.focus(); } });
      window.addEventListener('resize', placeMenu);
      if (window.visualViewport) window.visualViewport.addEventListener('resize', placeMenu);
      var bar = el('div', { class: 'model-bar' }, [ui.modelToggle, ui.modelPanel]);
      showModel();
      ui.engine = el('select', { class: 'chat-engine', 'aria-label': 'Engine' }, [
        el('option', { value: 'rustvy-opencode', text: 'Rustvy · OpenCode' }),
        el('option', { value: 'rustvy', text: 'Rustvy · Classic' })
      ]);
      ui.engine.value = engine;
      ui.engine.addEventListener('change', function () {
        if (ui.engine.value === engine) return;
        switchEngine(ui.engine.value);
      });
      ui.engineNote = el('span', { class: 'engine-note muted small', text: 'OpenCode: OpenCode V2, compaction and resumable runs. Classic: the portal agent loop. Histories stay separate.' });
      ui.controlResult = el('span', { class: 'model-status muted small', role: 'status' });
      ui.compactBtn = el('button', { type: 'button', class: 'btn', text: 'Compact chat', title: 'Summarise the conversation so Rustvy pays more attention to new instructions', disabled: 'disabled' });
      ui.compactBtn.addEventListener('click', function () {
        if (!current || !ready || ui.compactBtn.disabled) return;
        var sid = current.id;
        P.ask('Compact this chat? Rustvy summarises the conversation and the old messages are hidden, so new instructions get more attention. Rustvy must be idle. Optionally say what the summary should keep:', { ok: 'Compact', value: '', max: 200 }).then(function (answer) {
          if (answer === false || answer === null || answer === undefined) return;
          var instructions = typeof answer === 'string' ? answer : '';
          ui.controlResult.textContent = 'Compacting…';
          api('POST', '/chats/' + sid + '/compact', { confirm: sid, confirm_idle: true, instructions: instructions }).then(function () {
            ui.controlResult.textContent = 'Compaction started. The chat will show a note when it is done.';
            wakeWatch();
          }).catch(function (e) { ui.controlResult.textContent = 'Not compacted: ' + (e && e.message ? e.message : 'failed'); });
        });
      });
      ui.modelPanel.replaceChildren(ui.engine, ui.engineNote, ui.compactBtn, ui.model, ui.effort, ui.effortNote, ui.modelStatus, ui.controlResult, settingsBtn);
      section.appendChild(el('div', { class: 'code-main' }, [
        el('p', { class: 'code-primary-note muted small', text: 'Two engines through the API · open to every account · separate history per engine and account' }),
        el('div', { class: 'term-head' }, [menu, ui.title, ui.path, ui.status]),
        configBox,
        host
      ]));

      function loadStatusAndModels() {
        return api('GET', '/status').then(function (r) {
          add.disabled = !r.ready;
          ready = !!r.ready;
          canConfigure = !!(r && r.can_configure);
          providerConfigured = !!(r && r.key_status && r.key_status.indexOf('key set') === 0);
          settingsBtn.hidden = !canConfigure;
          keyLine.textContent = 'Key: ' + ((r && r.key_status) || 'no key set');
          if (!r.ready) {
            if (ui.compactBtn) ui.compactBtn.disabled = true;
            ui.model.textContent = '';
            ui.model.disabled = true;
            dialogue.connection(false);
            if (!providerConfigured) {
              configBox.hidden = !canConfigure;
              status(canConfigure
                ? (r.opencode === false ? 'Connect Rustvy: enter the API key below (OpenCode V2 is not ready yet)' : 'Connect Rustvy: enter the API key below')
                : 'Rustvy is not connected: ask the owner to set the key');
            } else if (r.opencode === false) {
              configBox.hidden = true;
              status('OpenCode V2 is not running or is not ready');
            } else {
              configBox.hidden = !canConfigure;
              status(canConfigure ? 'Connect Rustvy: check the API key or provider URL below' : 'Rustvy is not connected: ask the owner to check the key');
            }
            return refresh();
          }
          configBox.hidden = true;
          return api('GET', '/models').then(function (catalog) {
            catalogModels = catalog.models || [];
            ui.model.textContent = '';
            ui.model.appendChild(el('option', { value: 'auto', text: 'Auto · chosen once per chat' }));
            // Every model the provider lists, grouped by maker so 22 names stay readable.
            var groups = [];
            catalogModels.forEach(function (m) {
              var name = m.group || 'Other';
              if (groups.indexOf(name) < 0) groups.push(name);
            });
            groups.forEach(function (name) {
              var group = el('optgroup', { label: name });
              catalogModels.filter(function (m) { return (m.group || 'Other') === name; }).forEach(function (m) {
                var option = el('option', { value: m.id, text: m.label || m.id });
                option.title = [m.note, m.context_k ? m.context_k + 'k context' : '', m.free ? 'free' : '',
                                m.efforts && m.efforts.length ? 'effort: ' + m.efforts.join(', ') : 'no effort levels'].filter(Boolean).join(' · ');
                group.appendChild(option);
              });
              ui.model.appendChild(group);
            });
            ui.providerText = (isOpencode() ? 'OpenCode ' + (r.version || 'V2') + ' · ' : 'Provider: ') + (r.provider || 'rustvy') + ' · ' + catalogModels.length + ' models';
            ui.modelStatus.textContent = ui.providerText;
            ui.model.disabled = false;
            if (ui.compactBtn) ui.compactBtn.disabled = !current;
            renderEfforts();
            dialogue.connection(true);
            showModel();
            status('');
            return refresh();
          });
        }).catch(function (e) {
          add.disabled = true;
          ready = false;
          dialogue.connection(false);
          status((e && e.message) ? e.message : 'Connection error');
        });
      }

      function switchEngine(next) {
        unwatch();
        epoch++;
        current = null;
        chats = [];
        ready = false;
        engine = next;
        add.disabled = true;
        ui.title.textContent = isOpencode() ? 'Rustvy · OpenCode' : 'Rustvy · Classic';
        ui.path.textContent = '';
        ui.effortNote.textContent = isOpencode()
          ? 'New chats: Kimi K3.1 Pro at Max effort. Auto and the other provider models remain available.'
          : 'Auto picks the model once, from the first message. Every model the provider lists is here, with the effort levels it accepts.';
        ui.model.textContent = '';
        ui.model.disabled = true;
        ui.effort.textContent = '';
        ui.modelStatus.textContent = '';
        if (ui.controlResult) ui.controlResult.textContent = '';
        if (ui.compactBtn) ui.compactBtn.disabled = true;
        var oldDialogue = dialogue;
        oldDialogue.dispose();
        dialogue = makeDialogue();
        var clip = host.querySelector('.dialogue-attach');
        if (clip) clip.after(bar); else host.querySelector('.dialogue-composer').prepend(bar);
        dialogue.connection(false);
        renderList();
        status('');
        showModel();
        loadStatusAndModels();
      }

      function makeDialogue() {
        return P.CodeDialogue(host, {
          api: function () { return '/api/' + engine + '/chats/'; },
          brand: 'Rustvy',
          attachments: true,
          markdownOnly: true,
          initialCursorZero: false,
          maxUpload: 250 * 1024 * 1024,
          usage: false,
          send: function (text) {
            if (!ready || !current || pending[current.id]) return false;
            var id = current.id, my = epoch, model = current.chosen ? current.model : 'auto';
            if (isOpencode() && !current.chosen) model = 'kimi-k3.1-pro';
            var effort = ui.effort && ui.effort.value && ui.effort.value !== 'default' ? ui.effort.value : (current.effort || (isOpencode() ? 'max' : 'medium'));
            pending[id] = true;
            api('POST', '/chats/' + id + '/messages', { text: text, model: model, effort: effort }).then(function () {
              if (my === epoch) status('');
              wakeWatch();
              if (isOpencode()) setTimeout(function () { if (my === epoch) dialogue.reloadHistory(); }, 150);
            }).catch(function (e) { if (my === epoch) status(e.message); }).then(function () { delete pending[id]; });
            return true;
          },
          enter: function () { return false; },
          liveLabel: 'live',
          waiting: function () {
            if (!current) return 'Create a chat to start';
            if (!ready) return isOpencode() ? 'OpenCode is not connected' : 'Rustvy is not connected';
            if (!ui.model || !ui.model.value) return 'Choose a model to send a message';
            return null;
          },
          stop: function () {
            if (!current) return false;
            api('POST', '/chats/' + current.id + '/stop', {}).then(wakeWatch).catch(function (e) { status(e.message); });
            return true;
          },
          forceClose: function () {
            if (!current) return Promise.resolve(false);
            return api('POST', '/chats/' + current.id + '/stop', {}).then(function (r) { wakeWatch(); return true; }).catch(function () { return false; });
          },
          cwd: function () { return current ? current.id : ''; },
          uploadUrl: function (f) { return '/api/' + engine + '/chats/' + encodeURIComponent(f.dir) + '/uploads/raw?name=' + encodeURIComponent(f.file); },
          resume: function () { return Promise.resolve(false); }
        });
      }

      (P.touchOnly && P.touchOnly() ? Promise.resolve() : P.loadPromptEditor()).then(function () {
        return P.loadScript('/static/code-voice.js').catch(function () { return null; });
      }).then(function () {
        return P.loadScript('/static/code-dialogue.js');
      }).then(function () {
        return P.loadMarkdown ? P.loadMarkdown() : null;
      }).then(function () {
        dialogue = makeDialogue();
        if (P.loadMarkdown) P.loadMarkdown().then(function () { if (dialogue.renderMarkdown) dialogue.renderMarkdown(); }, function () {});
        window.addEventListener('portal-identity-reset', function () {
          unwatch(); epoch++; current = null; chats = []; pending = Object.create(null);
          ui.title.textContent = isOpencode() ? 'Rustvy · OpenCode' : 'Rustvy · Classic';
          if (ui.path) ui.path.textContent = '';
          renderList();
          dialogue.select(null, false, null);
        });
        var clip = host.querySelector('.dialogue-attach');
        if (clip) clip.after(bar); else host.querySelector('.dialogue-composer').prepend(bar);
        return loadStatusAndModels();
      }).catch(function (e) { status(e.message); });
    }
  };
})();