(function () {
  // VPN section (decision 244): every account gets the Happ subscription and the steps; the owner also gets the WARP switch.
  var P = window.Portal;
  var el = P.el;
  var box = null;
  var timer = null;
  var busy = false;

  function note(text) {
    box.textContent = "";
    box.appendChild(el("h2", { text: "VPN" }));
    box.appendChild(el("div", { class: "stub", text: text }));
  }

  function step(n, title, kids) {
    return el("div", { class: "vpn-step" }, [el("h3", { text: n + ". " + title })].concat(kids));
  }

  function toggle(sw) {
    if (busy) return;
    var action = sw.saved === "on" ? "off" : "on";
    var text = action === "on"
      ? "Пустить трафик клиентов VPN через Cloudflare WARP? Сайты увидят адрес WARP, а не сервера. UDP (звонки, игры) по-прежнему идёт напрямую."
      : "Вернуть клиентам VPN прямой выход с адреса сервера?";
    P.ask(text, { ok: action === "on" ? "Включить" : "Выключить" }).then(function (yes) {
      if (!yes) return;
      busy = true;
      note(action === "on" ? "Включаю WARP…" : "Выключаю WARP…");
      P.api("POST", "/api/vpn/warp", { action: action, confirm: "route-vpn" }).then(function (r) {
        busy = false;
        render(r);
      }).catch(function (e) {
        busy = false;
        note("Не получилось: " + e.message);
        setTimeout(load, 3000);
      });
    });
  }

  function owner(r) {
    var wrap = el("div", { class: "vpn-owner" }, [el("h3", { text: "Выход через WARP (только владелец)" })]);
    if (r.result) wrap.appendChild(el("div", { class: "sess-meta", text: "Последнее действие: " + r.result }));
    var sw = r.switch;
    if (sw) {
      var on = sw.saved === "on";
      var btn = el("button", { type: "button", class: "btn" + (on ? "" : " primary"), text: on ? "Выключить" : "Включить" });
      btn.addEventListener("click", function () { toggle(sw); });
      wrap.appendChild(el("div", { class: "row" }, [
        el("span", { class: "pcdot " + (on ? (sw.warp_ok ? "ok" : "bad") : "wait") }),
        el("span", { class: "pcname", text: on ? "Клиенты выходят через WARP" : "Клиенты выходят с адреса сервера" }),
        btn
      ]));
      wrap.appendChild(el("div", { class: "sess-meta", text: sw.warp_ok ? "WARP отвечает" + (sw.warp_ip ? ", адрес " + sw.warp_ip : "") : "WARP сейчас не отвечает" }));
    }
    wrap.appendChild(el("div", { class: "sess-meta", text: "Claude Code ходит через WARP всегда; переключатель меняет выход только для клиентов VPN." }));
    (r.errors || []).forEach(function (e) { wrap.appendChild(el("div", { class: "warn", text: e })); });
    var j = r.journal || [];
    if (j.length) {
      wrap.appendChild(el("h3", { text: "Журнал переключений" }));
      j.forEach(function (i) {
        wrap.appendChild(el("div", { class: "sess-meta", text: P.fmtTime(i.ts) + "  " + i.email + "  " + i.action + "  " + i.result }));
      });
    }
    return wrap;
  }

  function render(r) {
    box.textContent = "";
    box.appendChild(el("h2", { text: "VPN" }));
    box.appendChild(el("p", { class: "muted", text: "Личный VPN на сервере портала. Работает в приложении Happ на телефоне и компьютере." }));
    if (!r.ready) {
      box.appendChild(el("div", { class: "stub", text: "На этом сервере VPN не настроен." }));
      if (r.owner) box.appendChild(owner(r));
      return;
    }

    var link = el("a", { href: r.happ, target: "_blank", rel: "noopener noreferrer", text: "happ.su" });
    var where = el("p", { text: "Приложение есть для iPhone, Android, macOS и Windows. Ссылки на магазины — на сайте " });
    where.appendChild(link);
    where.appendChild(document.createTextNode("."));
    box.appendChild(step(1, "Поставь Happ", [where]));

    var url = el("code", { class: "vpn-url", text: r.subscription });
    var copy = el("button", { type: "button", class: "btn primary", text: "Скопировать подписку" });
    copy.addEventListener("click", function () {
      Promise.resolve(P.copyText(r.subscription)).then(function () { copy.textContent = "Скопировано"; }, function () { copy.textContent = "Скопируй вручную"; });
      setTimeout(function () { copy.textContent = "Скопировать подписку"; }, 2500);
    });
    box.appendChild(step(2, "Добавь подписку", [
      el("p", { text: "Скопируй ссылку, открой Happ, нажми «+» и выбери вставку из буфера. Маршрутизация добавится сама: российские сайты пойдут напрямую, остальное через VPN." }),
      el("div", { class: "row" }, [copy]),
      url,
      el("p", { class: "sess-meta", text: "Ссылка личная для этого сервера: не публикуй её." })
    ]));

    box.appendChild(step(3, "Подключись", [el("ul", {}, (r.servers || []).map(function (s) {
      var li = el("li", {}, [el("strong", { text: s.name })]);
      li.appendChild(document.createTextNode(" — " + s.about));
      return li;
    }))]));

    box.appendChild(step(4, "Если не работает", [el("ul", {}, [
      el("li", { text: "Обнови подписку в Happ (кнопка обновления у подписки). Если обновление не проходит, временно отключи VPN и обнови ещё раз." }),
      el("li", { text: "Если правила маршрутизации поменялись, удали подписку и добавь её заново: Happ применяет их при добавлении." }),
      el("li", { text: "Если основной сервер не подключается, переключись на запасные из списка по очереди: они идут разными путями и блокировка одного обычно не трогает остальные." })
    ])]));

    if (r.owner) box.appendChild(owner(r));
  }

  function load(refresh) {
    if (busy) return Promise.resolve();
    return P.api("GET", "/api/vpn").then(function (r) {
      if (refresh && r.owner) {
        P.api("POST", "/api/vpn/refresh", {}).then(function () { setTimeout(function () { load(); }, 4000); }, function () {});
      }
      if (!busy) render(r);
    }).catch(function (e) {
      note("Не удалось загрузить раздел: " + e.message);
    });
  }

  P.tabs.vpn = {
    init: function (section) {
      box = el("div", { class: "pcbox vpn-box" });
      section.appendChild(box);
      note("Загружаю…");
    },
    onShow: function () {
      load(true);
      if (timer) clearInterval(timer);
      timer = setInterval(function () {
        var s = document.querySelector('[data-tab="vpn"]');
        if (s && !s.hidden) load();
      }, 30000);
    }
  };
})();
