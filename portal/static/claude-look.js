(function () {
  // Light or dark mode and the colour palette, chosen per browser in Settings → Appearance. Runs in <head> so the page never flashes.
  var root = document.documentElement;
  var media = window.matchMedia('(prefers-color-scheme: dark)');
  var PALETTES = ['clay', 'graphite', 'ocean', 'forest', 'plum', 'rose', 'mono'];
  function read(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function write(key, value) { try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch (e) {} }
  function loadMode() { var m = read('portal-theme'); return m === 'light' || m === 'dark' ? m : 'system'; }
  function loadPalette() { var p = read('portal-palette'); return PALETTES.indexOf(p) >= 0 ? p : 'clay'; }
  var mode = loadMode(), palette = loadPalette(), button, listeners = [], fadeTimer;

  function resolved() { return mode === 'system' ? (media.matches ? 'dark' : 'light') : mode; }
  function paint() {
    root.dataset.theme = resolved();
    root.dataset.palette = palette;
    if (button) {
      button.textContent = resolved() === 'dark' ? 'Light theme' : 'Dark theme';
      button.setAttribute('aria-label', button.textContent);
    }
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta && document.body) {
      var bg = getComputedStyle(root).getPropertyValue('--bg').trim();
      if (bg) meta.setAttribute('content', bg);
    }
    listeners.forEach(function (fn) { fn(); });
  }
  function fade() {
    root.classList.add('theme-fade');
    clearTimeout(fadeTimer);
    fadeTimer = setTimeout(function () { root.classList.remove('theme-fade'); }, 260);
  }

  window.PortalTheme = {
    palettes: PALETTES,
    mode: function () { return mode; },
    resolved: resolved,
    palette: function () { return palette; },
    setMode: function (value) {
      if (['system', 'light', 'dark'].indexOf(value) < 0 || value === mode) return;
      fade(); mode = value; write('portal-theme', value === 'system' ? null : value); paint();
    },
    setPalette: function (value) {
      if (PALETTES.indexOf(value) < 0 || value === palette) return;
      fade(); palette = value; write('portal-palette', value); paint();
    },
    onChange: function (fn) { listeners.push(fn); }
  };

  paint();
  document.addEventListener('DOMContentLoaded', function () {
    button = document.createElement('button');
    button.type = 'button';
    button.className = 'theme-toggle';
    button.addEventListener('click', function () { window.PortalTheme.setMode(resolved() === 'dark' ? 'light' : 'dark'); });
    document.querySelector('.account').appendChild(button);
    paint();
  });
  media.addEventListener('change', function () { if (mode === 'system') paint(); });
  window.addEventListener('storage', function (event) {
    if (event.key !== 'portal-theme' && event.key !== 'portal-palette') return;
    mode = loadMode(); palette = loadPalette(); paint();
  });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Tab') root.classList.add('kbd-nav');
  }, true);
  ['pointerdown', 'touchstart', 'mousedown'].forEach(function (type) {
    document.addEventListener(type, function () { root.classList.remove('kbd-nav'); }, { capture: true, passive: true });
  });
})();
