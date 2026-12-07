(function () {
  var P = window.Portal;
  var el = P.el;
  var G = P.gestures = {};

  // One step of a <select>: the next enabled option, wrapping around. Options inside optgroups are included, because
  // select.options is the flat document-order list — that is what makes the grouped model menu steppable as one ring.
  function stepSelect(select, dir, quiet) {
    if (!select || select.disabled || select.hidden) return false;
    var options = Array.prototype.filter.call(select.options, function (o) { return !o.disabled; });
    if (options.length < 2) return false;
    var at = options.indexOf(select.selectedOptions[0]);
    if (at < 0) at = 0;
    var next = options[(at + dir + options.length) % options.length];
    if (next === select.selectedOptions[0]) return false;
    select.value = next.value;
    if (!quiet) select.dispatchEvent(new Event("change", { bubbles: true }));
    return true;
  }
  G.stepSelect = stepSelect;

  // The chip reads "Name · Level": one separator, so the split is unambiguous.
  function splitLabel(text) {
    var s = String(text == null ? "" : text), i = s.indexOf(" · ");
    return i < 0 ? { model: s, effort: "" } : { model: s.slice(0, i), effort: s.slice(i + 3) };
  }
  G.splitLabel = splitLabel;

  // A drag walks one entry per 34px. The wheel counts pixels, not events: one notch of a mouse is about 100px, and a
  // trackpad flick sends many small events that must add up to the same single step.
  var DRAG_STEP = 34, WHEEL_STEP = 100, WHEEL_RESET = 250;

  // The model chip in two halves: the model on the left, the reasoning level on the right. Each half answers to a
  // vertical drag (phone) and to the wheel (laptop) by walking its own menu, so neither needs the panel to be open.
  // A tap still opens the panel; a drag suppresses the click that would follow it.
  G.splitChip = function (toggle, opts) {
    var modelSpan = el("span", { class: "model-label model-chip-model" });
    var sep = el("span", { class: "model-chip-sep", "aria-hidden": "true", text: " · " });
    var effortSpan = el("span", { class: "model-chip-effort" });
    toggle.replaceChildren(modelSpan, sep, effortSpan);
    var enabled = {
      model: opts.modelEnabled || function () { return true; },
      effort: opts.effortEnabled || function () { return true; }
    };

    // The level is shown at once, under the finger, and only sent to the server when the gesture is over: a drag walks
    // through several levels, and each one used to start its own switch in the CLI menu. A wheel has no "release", so it
    // commits after a short pause instead.
    var pending = null, commitTimer = 0, WHEEL_COMMIT = 450;
    function commit() {
      clearTimeout(commitTimer);
      commitTimer = 0;
      if (!pending) return;
      var from = pending.from, select = opts.effort;
      pending = null;
      toggle.classList.remove("model-chip-pending");
      if (select && select.value !== from) select.dispatchEvent(new Event("change", { bubbles: true }));
    }
    function step(which, dir) {
      var select = which === "model" ? opts.model : opts.effort;
      if (!enabled[which]() || !select) return false;
      var before = select.value;
      var moved = stepSelect(select, dir, which === "effort");
      if (moved && which === "effort") {
        if (!pending) pending = { from: before };
        effortSpan.textContent = select.selectedOptions[0] ? select.selectedOptions[0].text : "";
        effortSpan.classList.remove("model-chip-empty");
        sep.textContent = " · ";
        toggle.classList.add("model-chip-pending");
      }
      if (moved && opts.onStep) opts.onStep(which, select);
      return moved;
    }

    // One flag for the whole chip, not one per half: both halves sit inside the same button, so a drag that ended on one of
    // them used to leave its own flag behind and eat the next tap on the other half.
    var suppress = false;
    // A finished drag must not also open the panel. The flag is cleared on the next press as well as by the click it eats:
    // preventing the default of pointermove can stop the click from firing at all, and a flag nobody consumed would
    // swallow the next genuine tap instead.
    toggle.addEventListener("click", function (ev) {
      if (!suppress) return;
      suppress = false;
      ev.preventDefault();
      ev.stopImmediatePropagation();
    }, true);

    // A press on either half starts afresh, also on the model half that is no longer a grip (it never cleared the flag itself).
    toggle.addEventListener("pointerdown", function () { suppress = false; }, true);

    function bind(span, which) {
      var drag = null, wheelAcc = 0, wheelAt = 0;
      // Suppressing the click is owed only by a drag that moved the selection: a short drag on a half whose list is
      // locked changes nothing, and swallowing the click too would leave the panel impossible to open from that half.
      span.addEventListener("pointerdown", function (ev) {
        if (toggle.disabled) return;
        if (ev.pointerType === "mouse" && ev.button !== 0) return;
        suppress = false;
        drag = { id: ev.pointerId, y: ev.clientY, acc: 0, moved: false, changed: false };
      });
      window.addEventListener("pointermove", function (ev) {
        if (!drag || ev.pointerId !== drag.id) return;
        var dy = drag.y - ev.clientY;
        if (!drag.moved && Math.abs(dy) < 9) return;
        if (!drag.moved) {
          drag.moved = true;
          toggle.classList.add("model-chip-dragging");
          span.classList.add("model-chip-active");
        }
        ev.preventDefault();
        // One step per DRAG_STEP pixels, the remainder kept: a slow drag walks the list one level at a time.
        drag.acc += dy;
        drag.y = ev.clientY;
        var steps = Math.trunc(drag.acc / DRAG_STEP);
        if (!steps) return;
        drag.acc -= steps * DRAG_STEP;
        // Up means later: dragging the list up brings the next entry, matching the wheel and natural scrolling.
        if (step(which, steps > 0 ? 1 : -1)) drag.changed = true;
      }, { passive: false });
      function release() {
        if (!drag) return;
        var changed = drag.changed;
        drag = null;
        toggle.classList.remove("model-chip-dragging");
        span.classList.remove("model-chip-active");
        if (changed) suppress = true;
        if (which === "effort") commit();
      }
      window.addEventListener("pointerup", release);
      window.addEventListener("pointercancel", release);
      span.addEventListener("wheel", function (ev) {
        if (toggle.disabled || !enabled[which]()) return;
        if (!ev.deltaY) return;
        ev.preventDefault();
        // Delta is accumulated, not counted per event: one mouse notch and one trackpad flick are very different numbers
        // of events, and counting events would let a trackpad's inertia walk the whole model list in one go.
        var now = Date.now();
        if (now - wheelAt > WHEEL_RESET || (wheelAcc > 0) !== (ev.deltaY > 0)) wheelAcc = 0;
        wheelAt = now;
        var unit = ev.deltaMode === 1 ? 16 : ev.deltaMode === 2 ? 100 : 1;
        wheelAcc += ev.deltaY * unit;
        var steps = Math.trunc(wheelAcc / WHEEL_STEP);
        if (!steps) return;
        wheelAcc -= steps * WHEEL_STEP;
        step(which, steps > 0 ? 1 : -1);
        if (which === "effort") { clearTimeout(commitTimer); commitTimer = setTimeout(commit, WHEEL_COMMIT); }
      }, { passive: false });
    }
    // The model is not walked by gesture any more (a mid-drag switch kept landing on the CLI's model menu in a bad state): only the level is, and it cycles. A tap on either half still opens the panel.
    bind(effortSpan, "effort");

    return {
      model: modelSpan, effort: effortSpan, sep: sep,
      set: function (modelText, effortText, title) {
        modelSpan.textContent = modelText == null ? "" : String(modelText);
        effortSpan.textContent = effortText == null ? "" : String(effortText);
        // An empty level keeps its half of the chip: the grip stays, so it can still be dragged to a level. The divider
        // is emptied rather than hidden, because a hidden node still contributes to textContent.
        effortSpan.classList.toggle("model-chip-empty", !effortText);
        sep.textContent = effortText ? " · " : "";
        if (title != null) toggle.title = title;
      },
      setLabel: function (text, title) {
        var parts = splitLabel(text);
        this.set(parts.model, parts.effort, title);
      },
      dispose: function () { toggle.replaceChildren(); }
    };
  };

  // Holding a button: fires once after a pause, without the pointer wandering off it. Used by Send on the phone, where
  // there is no Ctrl+Enter.
  G.longPress = function (node, opts) {
    var wait = opts.ms || 450, slop = opts.slop || 12;
    var hold = null;
    node.addEventListener("pointerdown", function (ev) {
      if (node.disabled) return;
      if (ev.pointerType === "mouse" && ev.button !== 0) return;
      clearTimeout(hold);
      hold = setTimeout(function () {
        hold = null;
        if (navigator.vibrate) navigator.vibrate(12);
        if (opts.armed) opts.armed();
      }, wait);
      var x = ev.clientX, y = ev.clientY, id = ev.pointerId;
      function off(ev2) {
        if (ev2.pointerId !== id) return;
        clearTimeout(hold);
        hold = null;
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", off);
        window.removeEventListener("pointercancel", off);
      }
      function move(ev2) {
        if (ev2.pointerId !== id) return;
        if (Math.abs(ev2.clientX - x) > slop || Math.abs(ev2.clientY - y) > slop) { clearTimeout(hold); hold = null; }
      }
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", off);
      window.addEventListener("pointercancel", off);
    });
  };

  // The drawer follows the finger from anywhere on the page and settles on release. Two guards keep it out of the way:
  // the drag has to be clearly horizontal, and it is not claimed at all inside something that scrolls sideways itself.
  G.navSwipe = function (cfg) {
    var root = document.documentElement;
    var CLAIM = 12, FLING = 0.35, samples = [];
    var down = null, drag = null, frame = 0;
    // The two custom properties live on the drawer itself: writing them on <html> made the browser recalculate styles for
    // the whole page on every move, which is what made the drag stutter. One write per frame is enough.
    function paint() {
      frame = 0;
      if (!drag) return;
      cfg.nav.style.setProperty("--nav-shift", drag.shift.toFixed(1) + "px");
      if (cfg.backdrop) cfg.backdrop.style.opacity = String(Math.max(0, Math.min(1, drag.ratio)));
    }

    function scrollsSideways(node) {
      while (node && node !== document.body && node !== document.documentElement) {
        if (node.scrollWidth - node.clientWidth > 4) {
          var style = getComputedStyle(node);
          if (/auto|scroll/.test(style.overflowX)) return true;
        }
        node = node.parentElement;
      }
      return false;
    }
    function skip(target) {
      if (!target || !target.closest) return true;
      // A field selects text sideways, the terminal and the remote desktop have their own gestures, a popup owns its clicks.
      // The model chip and Send own a vertical gesture of their own (walk a list, queue a message), so a finger that starts
      // on them and wanders sideways must not also drag the drawer out from under it.
      if (target.closest("input,textarea,select,[contenteditable],.term-box,#noVNC_container,canvas,iframe," +
        ".modal,.model-panel,.tip-pop,.dialogue-menu,.fv-body,.dialogue-usage,.model-toggle,.dialogue-send,.dialogue-deferred")) return true;
      return scrollsSideways(target);
    }
    function ratio() { return drag ? drag.ratio : 0; }
    function velocity() {
      if (samples.length < 2) return 0;
      var a = samples[0], b = samples[samples.length - 1], dt = b.t - a.t;
      return dt > 0 ? (b.x - a.x) / dt : 0;
    }
    function finish(target, claimed) {
      root.classList.remove("nav-dragging");
      if (frame) { cancelAnimationFrame(frame); frame = 0; }
      cfg.nav.style.removeProperty("--nav-base");
      cfg.nav.style.removeProperty("--nav-shift");
      if (cfg.backdrop) cfg.backdrop.style.opacity = "";
      down = null; drag = null; samples = [];
      if (claimed) suppressClick();
      cfg.settle(target);
    }
    function suppressClick() {
      var once = function (ev) {
        ev.preventDefault();
        ev.stopImmediatePropagation();
        document.removeEventListener("click", once, true);
      };
      document.addEventListener("click", once, true);
      setTimeout(function () { document.removeEventListener("click", once, true); }, 400);
    }

    document.addEventListener("pointerdown", function (ev) {
      if (!cfg.active() || down || drag) return;
      if (ev.pointerType === "mouse" && ev.button !== 0) return;
      if (skip(ev.target)) return;
      down = { id: ev.pointerId, x: ev.clientX, y: ev.clientY };
    }, { capture: true, passive: true });

    // A real finger is taken by the browser for panning as soon as a touchmove is left alone, and the pointer then ends in
    // pointercancel. A sideways move is kept from the browser here; a vertical one still scrolls the page.
    document.addEventListener("touchmove", function (ev) {
      if (!down || !ev.touches.length) return;
      var t = ev.touches[0], dx = t.clientX - down.x, dy = t.clientY - down.y;
      if (drag || Math.abs(dx) > Math.abs(dy)) ev.preventDefault();
    }, { passive: false });

    window.addEventListener("pointermove", function (ev) {
      if (!down || ev.pointerId !== down.id) return;
      var dx = ev.clientX - down.x, dy = ev.clientY - down.y;
      if (!drag) {
        // A clearly vertical drag belongs to the page: let go and do not come back for this pointer.
        if (Math.abs(dy) > CLAIM && Math.abs(dx) < Math.abs(dy)) { down = null; return; }
        if (Math.abs(dx) < CLAIM || Math.abs(dx) < Math.abs(dy) * 1.6) return;
        var width = cfg.nav.offsetWidth || 1, open = cfg.isOpen();
        drag = { id: down.id, width: width, open: open, ratio: open ? 1 : 0 };
        samples = [{ x: ev.clientX, t: Date.now() }];
        drag.shift = 0;
        cfg.nav.style.setProperty("--nav-base", open ? "0%" : "-100%");
        root.classList.add("nav-dragging");
        if (cfg.backdrop) { cfg.backdrop.hidden = false; cfg.backdrop.style.opacity = open ? "1" : "0"; }
      }
      ev.preventDefault();
      var shift = drag.open ? Math.min(0, Math.max(-drag.width, dx)) : Math.max(0, Math.min(drag.width, dx));
      drag.ratio = drag.open ? 1 + shift / drag.width : shift / drag.width;
      drag.shift = shift;
      if (!frame) frame = requestAnimationFrame(paint);
      samples.push({ x: ev.clientX, t: Date.now() });
      if (samples.length > 5) samples.shift();
    }, { passive: false });

    function end(ev) {
      if (!down || ev.pointerId !== down.id) return;
      if (!drag) { down = null; return; }
      var v = velocity(), r = ratio();
      var target = drag.open
        ? (v < -FLING ? false : v > FLING ? true : r > 0.5)
        : (v > FLING ? true : v < -FLING ? false : r > 0.4);
      finish(target, true);
    }
    window.addEventListener("pointerup", end);
    function abandon(ev) {
      if (ev && (!down || ev.pointerId !== down.id)) return;
      if (!drag) { down = null; return; }
      // Released outside the window, or the tab lost focus mid-drag: settle where the drawer is instead of leaving the
      // page stuck in drag mode, which would take the transition away from the drawer for good.
      finish(drag.open, true);
    }
    window.addEventListener("pointercancel", abandon);
    window.addEventListener("blur", function () { abandon(null); });
  };
})();
