import{mt as e}from"./index-DRdpLKJF.js";var t=`// Functions that chrome.scripting.executeScript runs inside the page. Each one must be self-contained: only its own source is sent.

export function snapshotPage(maxChars, maxRefs) {
  const S = (window.__claudeBridge = window.__claudeBridge || { refs: new Map(), n: 0 });
  S.refs = new Map();
  S.n = 0;
  const SKIP = new Set(["script", "style", "noscript", "template", "head", "meta", "link", "svg", "defs", "title"]);
  const INLINE = new Set(["a", "span", "b", "i", "em", "strong", "small", "code", "u", "s", "mark", "sub", "sup", "abbr", "label", "font", "cite", "time", "kbd", "q"]);
  const BLOCK_BREAK = new Set(["p", "div", "section", "article", "li", "ul", "ol", "tr", "table", "header", "footer", "nav", "main", "aside", "form", "br", "hr", "dd", "dt", "dl", "blockquote", "pre", "figure", "figcaption", "fieldset", "details", "summary", "h1", "h2", "h3", "h4", "h5", "h6"]);
  const lines = [];
  let size = 0;
  let stopped = false;
  let skippedInteractive = 0;

  const clean = (t) => (t || "").replace(/\\s+/g, " ").trim();
  const cut = (t, n) => (t.length > n ? t.slice(0, n - 1) + "…" : t);
  const visible = (el) => {
    if (el.hidden) return false;
    if (typeof el.checkVisibility === "function") return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
    const cs = getComputedStyle(el);
    return cs.display !== "none" && cs.visibility !== "hidden";
  };
  const frameOffset = (el) => {
    let x = 0, y = 0;
    let w = el.ownerDocument.defaultView;
    while (w && w.frameElement) {
      const f = w.frameElement.getBoundingClientRect();
      x += f.left;
      y += f.top;
      w = w.parent;
    }
    return { x, y };
  };
  const where = (el) => {
    const r = el.getBoundingClientRect();
    const o = frameOffset(el);
    const top = r.top + o.y, bottom = r.bottom + o.y;
    if (bottom < 0) return " (above)";
    if (top > window.innerHeight) return " (below)";
    return "";
  };
  const labelText = (el) => {
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = by.split(/\\s+/).map((id) => { const n = el.ownerDocument.getElementById(id); return n ? clean(n.textContent) : ""; }).join(" ").trim();
      if (t) return t;
    }
    if (el.getAttribute("aria-label")) return clean(el.getAttribute("aria-label"));
    if (el.labels && el.labels.length) return clean(el.labels[0].textContent);
    return "";
  };
  const roleOf = (el) => {
    const explicit = (el.getAttribute("role") || "").split(" ")[0];
    const tag = el.localName;
    if (explicit && explicit !== "presentation" && explicit !== "none" && explicit !== "generic") {
      if (["button", "link", "checkbox", "radio", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option", "switch", "textbox", "searchbox", "combobox", "slider", "spinbutton", "treeitem", "listbox"].includes(explicit)) return explicit;
    }
    if (tag === "a") return el.hasAttribute("href") ? "link" : null;
    if (tag === "button" || tag === "summary") return "button";
    if (tag === "select") return el.multiple || el.size > 1 ? "listbox" : "combobox";
    if (tag === "textarea") return "textbox";
    if (tag === "input") {
      const t = (el.type || "text").toLowerCase();
      if (t === "hidden") return null;
      if (["button", "submit", "reset", "image"].includes(t)) return "button";
      if (t === "checkbox" || t === "radio") return t;
      if (t === "range") return "slider";
      if (t === "file") return "file";
      if (t === "search") return "searchbox";
      return "textbox";
    }
    if (el.isContentEditable && el.getAttribute("contenteditable") !== "inherit" && el.parentElement && !el.parentElement.isContentEditable) return "textbox";
    return null;
  };
  const nameOf = (el, role) => {
    let t = labelText(el) || clean(el.getAttribute("alt")) || clean(el.getAttribute("title"));
    if (!t && (role === "button" || role === "link" || role === "tab" || role.startsWith("menuitem") || role === "option")) {
      t = clean(el.value && el.localName === "input" ? el.value : el.innerText || el.textContent);
      if (!t) { const img = el.querySelector("img[alt],svg title"); if (img) t = clean(img.getAttribute ? img.getAttribute("alt") : img.textContent); }
    }
    if (!t) t = clean(el.getAttribute("placeholder")) || clean(el.getAttribute("name"));
    return cut(t, 90);
  };
  const emit = (text) => {
    if (stopped) return;
    if (size + text.length > maxChars) { stopped = true; lines.push("… (page text truncated; scroll and take a new snapshot, or raise max_chars)"); return; }
    lines.push(text);
    size += text.length + 1;
  };
  const addRef = (el, role, depth) => {
    if (S.n >= maxRefs) { skippedInteractive++; return; }
    S.n++;
    const ref = "e" + S.n;
    S.refs.set(ref, el);
    const extras = [];
    const tag = el.localName;
    if (role === "link" && el.href) {
      let shown = el.href;
      try { const u = new URL(el.href); if (u.origin === location.origin) shown = u.pathname + u.search + u.hash; } catch (e) { /* keep as is */ }
      extras.push("href=" + cut(shown, 90));
    }
    if (tag === "input" || tag === "textarea") {
      const t = (el.type || "text").toLowerCase();
      if (t === "checkbox" || t === "radio") { if (el.checked) extras.push("checked"); }
      else if (t === "password") extras.push(el.value ? "value=•••" : "empty");
      else if (t !== "file" && t !== "button" && t !== "submit") extras.push(el.value ? "value=" + JSON.stringify(cut(el.value, 80)) : "empty");
      if (el.placeholder && !el.value) extras.push("placeholder=" + JSON.stringify(cut(el.placeholder, 50)));
    }
    if (tag === "select") {
      const opts = Array.from(el.options).slice(0, 25).map((o) => (o.selected ? "*" : "") + cut(clean(o.textContent), 40));
      extras.push("options=[" + opts.join(" | ") + (el.options.length > 25 ? " | …" : "") + "]");
    }
    if (el.disabled || el.getAttribute("aria-disabled") === "true") extras.push("disabled");
    if (el.required) extras.push("required");
    const ex = el.getAttribute("aria-expanded");
    if (ex) extras.push(ex === "true" ? "expanded" : "collapsed");
    const sel = el.getAttribute("aria-selected") || el.getAttribute("aria-checked") || el.getAttribute("aria-pressed");
    if (sel === "true") extras.push("on");
    emit("  ".repeat(Math.min(depth, 6)) + "- [" + ref + "] " + role + (nameOf(el, role) ? ' "' + nameOf(el, role) + '"' : "") + (extras.length ? " " + extras.join(" ") : "") + where(el));
  };

  const walk = (root, depth, buf) => {
    for (const node of root.childNodes) {
      if (stopped) return;
      if (node.nodeType === 3) { buf.push(node.nodeValue); continue; }
      if (node.nodeType !== 1) continue;
      const el = node;
      const tag = el.localName;
      if (SKIP.has(tag) || el.hasAttribute("data-claude-overlay")) continue;
      if (el.getAttribute("aria-hidden") === "true" && !el.matches("input,button,a,select,textarea")) continue;
      if (!visible(el)) continue;
      if (tag === "iframe" || tag === "frame") {
        flush(buf, depth);
        let doc = null;
        try { doc = el.contentDocument; } catch (e) { doc = null; }
        if (doc && doc.body) { emit("  ".repeat(Math.min(depth, 6)) + "[frame " + cut(el.src || el.name || "", 80) + "]"); walk(doc.body, depth + 1, []); }
        else emit("  ".repeat(Math.min(depth, 6)) + "[frame from another site, not readable: " + cut(el.src || "", 80) + "]");
        continue;
      }
      const role = roleOf(el);
      if (role) {
        flush(buf, depth);
        addRef(el, role, depth);
        continue;
      }
      if (/^h[1-6]$/.test(tag)) {
        flush(buf, depth);
        const text = clean(el.innerText || el.textContent);
        if (text) emit("#".repeat(Number(tag[1])) + " " + cut(text, 160));
        continue;
      }
      if (tag === "img") { const alt = clean(el.getAttribute("alt")); if (alt) buf.push("[image: " + cut(alt, 80) + "]"); continue; }
      const block = BLOCK_BREAK.has(tag) || !INLINE.has(tag);
      if (block) flush(buf, depth);
      let clickable = false;
      if (!INLINE.has(tag) || tag === "span") {
        const cs = getComputedStyle(el);
        const pcs = el.parentElement ? getComputedStyle(el.parentElement) : null;
        clickable = cs.cursor === "pointer" && (!pcs || pcs.cursor !== "pointer") && (el.hasAttribute("onclick") || el.tabIndex >= 0 || (el.children.length <= 3 && clean(el.innerText).length < 80));
      }
      if (clickable) {
        flush(buf, depth);
        S.n < maxRefs ? addClickable(el, depth) : skippedInteractive++;
        continue;
      }
      if (el.shadowRoot) walk(el.shadowRoot, depth, buf);
      else walk(el, block && tag !== "div" && tag !== "section" && tag !== "p" ? depth + (tag === "ul" || tag === "ol" ? 1 : 0) : depth, buf);
      if (block) flush(buf, depth);
    }
  };
  const addClickable = (el, depth) => {
    S.n++;
    const ref = "e" + S.n;
    S.refs.set(ref, el);
    emit("  ".repeat(Math.min(depth, 6)) + "- [" + ref + "] clickable " + JSON.stringify(cut(clean(el.innerText || el.getAttribute("aria-label") || ""), 80)) + where(el));
  };
  function flush(buf, depth) {
    if (!buf.length) return;
    const text = clean(buf.join(" "));
    buf.length = 0;
    if (text) emit("  ".repeat(Math.min(depth, 6)) + cut(text, 300));
  }

  const body = document.body || document.documentElement;
  const top = [];
  walk(body, 0, top);
  flush(top, 0);
  if (skippedInteractive) lines.push("… " + skippedInteractive + " more interactive elements not listed (limit " + maxRefs + ")");
  const de = document.scrollingElement || document.documentElement;
  return {
    title: document.title,
    url: location.href,
    viewport: { width: window.innerWidth, height: window.innerHeight, scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY), scrollHeight: de.scrollHeight },
    refs: S.n,
    text: lines.join("\\n") || "(the page has no readable text yet)",
  };
}

export function resolveRef(ref) {
  const S = window.__claudeBridge;
  const el = S && S.refs.get(ref);
  if (!el || !el.isConnected) return { error: "Unknown or stale ref " + ref + ". Take a new browser_snapshot and use the refs from it." };
  const frameOffset = () => {
    let x = 0, y = 0;
    let w = el.ownerDocument.defaultView;
    while (w && w.frameElement) {
      const f = w.frameElement.getBoundingClientRect();
      x += f.left;
      y += f.top;
      w = w.parent;
    }
    return { x, y };
  };
  try { el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" }); } catch (e) { el.scrollIntoView(); }
  const r = el.getBoundingClientRect();
  const o = frameOffset();
  const rect = { x: r.left + o.x, y: r.top + o.y, w: r.width, h: r.height };
  if (rect.w <= 0 || rect.h <= 0) return { error: "The element " + ref + " has no visible size (hidden or collapsed)." };
  const doc = el.ownerDocument;
  const top = window.top === window ? document : window.top.document;
  const points = [[0.5, 0.5], [0.25, 0.5], [0.75, 0.5], [0.5, 0.25], [0.5, 0.75], [0.15, 0.15], [0.85, 0.85]];
  let best = null, coveredBy = "";
  for (const [fx, fy] of points) {
    const x = rect.x + rect.w * fx, y = rect.y + rect.h * fy;
    if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) continue;
    let hit = top.elementFromPoint(x, y);
    while (hit && hit.contentDocument && hit.contentDocument !== doc) {
      try {
        const f = hit.getBoundingClientRect();
        const inner = hit.contentDocument.elementFromPoint(x - f.left, y - f.top);
        if (!inner) break;
        hit = inner;
      } catch (e) { break; }
    }
    if (hit && (hit === el || el.contains(hit) || hit.contains(el))) { best = { x, y }; break; }
    if (!coveredBy && hit) coveredBy = hit.localName + (hit.id ? "#" + hit.id : "") + (hit.className && typeof hit.className === "string" ? "." + hit.className.trim().split(/\\s+/)[0] : "");
  }
  const point = best || { x: Math.min(Math.max(rect.x + rect.w / 2, 1), window.innerWidth - 1), y: Math.min(Math.max(rect.y + rect.h / 2, 1), window.innerHeight - 1) };
  return { x: point.x, y: point.y, w: rect.w, h: rect.h, tag: el.localName, covered: !best, coveredBy };
}

// Finds the <input type=file> behind a ref (the input itself, a label for it, or an element that contains it), or the only one on the page,
// and marks it so the extension can hand it files through DevTools. Hidden inputs count: sites hide them behind an "Attach" button.
export function markFileInput(ref, token) {
  const S = window.__claudeBridge;
  const isFile = (n) => n && n.localName === "input" && (n.type || "").toLowerCase() === "file";
  let input = null, el = null;
  if (ref) {
    el = S && S.refs.get(ref);
    if (!el || !el.isConnected) return { error: "Unknown or stale ref " + ref + ". Take a new browser_snapshot and use the refs from it." };
    if (isFile(el)) input = el;
    else if (el.localName === "label" && isFile(el.control)) input = el.control;
    else if (el.querySelector) input = Array.from(el.querySelectorAll("input")).find(isFile) || null;
  } else {
    const all = Array.from(document.querySelectorAll("input")).filter(isFile);
    if (all.length === 1) input = all[0];
    else if (all.length > 1) return { error: "The page has " + all.length + " file fields. Give the ref of the one to use (or of its Attach button)." };
    else return { error: "The page has no file field. Give the ref of the button that opens the file picker." };
  }
  if (!input) return { input: false };
  input.setAttribute("data-claude-upload", token);
  return { input: true, multiple: !!input.multiple, accept: input.accept || "", disabled: !!input.disabled };
}

export function fileInputState(token) {
  const input = document.querySelector('[data-claude-upload="' + token + '"]');
  if (!input) return { names: [] };
  input.removeAttribute("data-claude-upload");
  const files = Array.from(input.files || []).map((f) => [f.name, f.size]);
  // Chrome turns a path that does not exist into an empty file: take it back out instead of letting the page upload nothing.
  if (files.some((f) => f[1] === 0)) {
    input.value = "";
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }
  return { files };
}

export function prepareTyping(ref, clear) {
  const S = window.__claudeBridge;
  let el = ref ? S && S.refs.get(ref) : document.activeElement;
  if (!el || !el.isConnected) return { error: ref ? "Unknown or stale ref " + ref + ". Take a new browser_snapshot." : "Nothing has focus." };
  if (ref) el.focus();
  const doc = el.ownerDocument;
  const tag = el.localName;
  if (clear) {
    if (tag === "input" || tag === "textarea") { try { el.select(); } catch (e) { el.value = ""; } }
    else if (el.isContentEditable) {
      const range = doc.createRange();
      range.selectNodeContents(el);
      const sel = doc.defaultView.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
    }
  }
  return { tag, editable: tag === "input" || tag === "textarea" || el.isContentEditable };
}

export function selectOption(ref, value, label) {
  const S = window.__claudeBridge;
  const el = S && S.refs.get(ref);
  if (!el || !el.isConnected) return { error: "Unknown or stale ref " + ref + ". Take a new browser_snapshot." };
  if (el.localName !== "select") return { error: ref + " is not a <select> element." };
  const options = Array.from(el.options);
  const match = options.find((o) => (value != null && o.value === value) || (label != null && o.textContent.trim() === label.trim())) ||
    options.find((o) => label != null && o.textContent.toLowerCase().includes(label.toLowerCase()));
  if (!match) return { error: "No option matches. Available: " + options.slice(0, 30).map((o) => JSON.stringify(o.textContent.trim())).join(", ") };
  el.value = match.value;
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
  return { selected: match.textContent.trim(), value: match.value };
}

export function pageMetrics() {
  const de = document.scrollingElement || document.documentElement;
  return { scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY), scrollHeight: de.scrollHeight, innerHeight: window.innerHeight, innerWidth: window.innerWidth };
}

export function scrollPage(to) {
  const de = document.scrollingElement || document.documentElement;
  window.scrollTo({ top: to === "top" ? 0 : de.scrollHeight, behavior: "instant" });
  return { scrollY: Math.round(window.scrollY), scrollHeight: de.scrollHeight, innerHeight: window.innerHeight };
}

export function pageHasText(text) {
  return (document.body ? document.body.innerText : "").toLowerCase().includes(String(text).toLowerCase());
}

export function cursorOverlay(x, y, action, instant) {
  const S = (window.__claudeBridge = window.__claudeBridge || { refs: new Map(), n: 0 });
  let host = document.querySelector("[data-claude-overlay]");
  if (!host) {
    host = document.createElement("div");
    host.setAttribute("data-claude-overlay", "1");
    host.style.cssText = "all:initial;position:fixed;inset:0;z-index:2147483647;pointer-events:none;display:block;";
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML =
      "<style>" +
      ".edge{position:absolute;inset:0;box-shadow:inset 0 0 0 2px rgba(217,119,87,.8);animation:fade .35s ease-out}" +
      "@keyframes fade{from{opacity:0}to{opacity:1}}" +
      ".tag{position:absolute;right:12px;bottom:12px;font:600 12px/1 system-ui,sans-serif;background:#d97757;color:#fff;padding:6px 10px;border-radius:999px;box-shadow:0 2px 8px rgba(0,0,0,.25)}" +
      ".cur{position:absolute;left:0;top:0;width:24px;height:24px;transition:transform .28s cubic-bezier(.2,.8,.2,1);filter:drop-shadow(0 1px 2px rgba(0,0,0,.5));will-change:transform}" +
      ".ring{position:absolute;left:0;top:0;width:36px;height:36px;margin:-18px 0 0 -18px;border-radius:50%;border:3px solid #d97757;opacity:0}" +
      ".ring.go{animation:pulse .55s ease-out}" +
      "@keyframes pulse{0%{opacity:.95;transform:scale(.35)}100%{opacity:0;transform:scale(1.4)}}" +
      "</style><div class='edge'></div><div class='tag'>Claude is working in this tab</div>" +
      "<svg class='cur' viewBox='0 0 24 24'><path d='M3 2l7.5 19 2.6-7.6L21 10.8z' fill='#d97757' stroke='#fff' stroke-width='1.6' stroke-linejoin='round'/></svg><div class='ring'></div>";
    document.documentElement.appendChild(host);
    S.root = root;
    const cur = root.querySelector(".cur");
    cur.style.transition = "none";
    cur.style.transform = "translate(" + x + "px," + y + "px)";
    cur.getBoundingClientRect();
  }
  const root = S.root;
  if (root) {
    const cur = root.querySelector(".cur");
    const ring = root.querySelector(".ring");
    cur.style.transition = instant ? "none" : "";
    cur.style.transform = "translate(" + x + "px," + y + "px)";
    if (action === "click") {
      ring.style.left = x + "px";
      ring.style.top = y + "px";
      ring.classList.remove("go");
      void ring.getBoundingClientRect();
      ring.classList.add("go");
    }
  }
  clearTimeout(S.hide);
  S.hide = setTimeout(() => { const h = document.querySelector("[data-claude-overlay]"); if (h) h.remove(); S.root = null; }, 7000);
  return true;
}

export function clearOverlay() {
  const h = document.querySelector("[data-claude-overlay]");
  if (h) h.remove();
  if (window.__claudeBridge) window.__claudeBridge.root = null;
  return true;
}
`,n={Enter:[`Enter`,13],Tab:[`Tab`,9],Escape:[`Escape`,27],Backspace:[`Backspace`,8],Delete:[`Delete`,46],ArrowLeft:[`ArrowLeft`,37],ArrowUp:[`ArrowUp`,38],ArrowRight:[`ArrowRight`,39],ArrowDown:[`ArrowDown`,40],Home:[`Home`,36],End:[`End`,35],PageUp:[`PageUp`,33],PageDown:[`PageDown`,34],Space:[`Space`,32],Insert:[`Insert`,45]},r={esc:`Escape`,return:`Enter`,del:`Delete`,up:`ArrowUp`,down:`ArrowDown`,left:`ArrowLeft`,right:`ArrowRight`," ":`Space`,space:`Space`,pgup:`PageUp`,pgdn:`PageDown`,enter:`Enter`,tab:`Tab`,escape:`Escape`};function i(e){let t=e===` `?[` `]:e.split(`+`).map(e=>e.trim()).filter(Boolean);(e.endsWith(`++`)||e===`+`)&&t.push(`+`);let i=t.pop();if(!i)throw Error(`Empty key.`);let a=r[i.toLowerCase()]??i,o=n[a];if(o)return{mods:t,key:a,code:o[0],vk:o[1]};let s=/^F([1-9]|1[0-2])$/.exec(a);if(s)return{mods:t,key:a,code:a,vk:111+Number(s[1])};if(i.length!==1)throw Error(`Unknown key ${JSON.stringify(i)}. Use names like Enter, Tab, Escape, ArrowDown, PageDown, F5 or a single character.`);let c=/[a-z]/i.test(i),l=/[0-9]/.test(i);return{mods:t,key:i,code:c?`Key${i.toUpperCase()}`:l?`Digit${i}`:``,vk:c||l?i.toUpperCase().charCodeAt(0):i.charCodeAt(0)}}var a=Array.from(t.matchAll(/^export function (\w+)/gm),e=>e[1]),o=`(globalThis.__claudePage ??= (() => {${t.replace(/^export /gm,``)}\nreturn {${a.join(`,`)}}})())`,s=new Map,c=null,l=e=>{throw Error(e)},u=t=>e(`sleep`,{ms:t},t+3e4);async function d(t,n,r=[]){let i=await e(`run`,{tab:t,code:`${o}.${n}(...${JSON.stringify(r)})`});return i?JSON.parse(i):null}var f=t=>e(`info`,{tab:t}),p=async t=>{try{let n=await e(`info`,{tab:t,heard:!0});return{url:n.url,title:n.title,...n.dialog?{dialog:`The page showed: ${n.dialog}`}:{}}}catch{return{}}};async function m(t){let n=typeof t.tabId==`number`?t.tabId:null,r=await e(`tabs`),i=e=>e!==null&&r.some(t=>t.id===e);n!==null&&!i(n)&&l(`Tab ${n} does not exist.`);let a=n??(i(c)?c:null)??r.find(e=>e.active&&e.url)?.id??null;return a===null?l(`There is no tab to work in. Use browser_open first.`):(c=a,a)}async function h(e,t){let n=0;for(let r=0;r<t;r+=120)if(await u(120),n=(await f(e)).loading?0:n+1,n>=3)return!0;return!1}var g=e=>{let t=String(e??``);return/^https?:\/\//i.test(t)?t:l(`Give a full address starting with http:// or https://.`)};async function _(e,t,n,r,i){try{await d(e,`cursorOverlay`,[t,n,r,i])}catch{return}}async function v(e,t){if(t.ref){let n=await d(e,`resolveRef`,[t.ref]);return!n||n.error?l(n?.error??`Could not find the element.`):{x:n.x,y:n.y,ref:String(t.ref),covered:n.covered?n.coveredBy||`another element`:``}}return typeof t.x==`number`&&typeof t.y==`number`?{x:t.x,y:t.y}:null}var y=(t,n,r,i,a={})=>e(`mouse`,{tab:t,type:n,x:r,y:i,...a});async function b(e,t,n){let r=s.get(e),i=r??{x:t,y:n};await _(e,t,n,`move`,!r);for(let r=1;r<=8;r++){let a=1-(1-r/8)**3;await y(e,`move`,i.x+(t-i.x)*a,i.y+(n-i.y)*a)}s.set(e,{x:t,y:n}),await u(r?200:80)}async function x(e,t,n=`left`,r=1,i=[]){await _(e,t.x,t.y,`click`,!0);for(let a=1;a<=r;a++)await y(e,`down`,t.x,t.y,{button:n,clicks:a,modifiers:i}),await y(e,`up`,t.x,t.y,{button:n,clicks:a,modifiers:i})}async function S(t,n,r=[]){let a=i(String(n));await e(`key`,{tab:t,key:a.key,code:a.code,vk:a.vk,modifiers:[...a.mods,...Array.isArray(r)?r.map(String):[]]})}var C=(e,t,n,r)=>Math.min(Math.max(Number(e)||t,n),r),w=async(e,t)=>{let n=await h(e,t),r=await f(e);return{tabId:e,title:r.title,url:r.url,loaded:n&&!r.failed,...r.failed?{problem:`The page did not open: the browser shows an error page.`}:{}}},T={async tabs_list(){return{tabs:(await e(`tabs`)).map(e=>({id:e.id,active:e.active,title:e.title,url:e.url,controlled:!0}))}},async tab_open(t){let n=await e(`open`,{url:g(t.url),...typeof t.active==`boolean`?{show:t.active}:{}});return c=n,w(n,2e4)},async tab_navigate(t){let n=await m(t);return t.action===`back`||t.action===`forward`||t.action===`reload`?await e(t.action,{tab:n}):t.url?await e(`go`,{tab:n,url:g(t.url)}):l(`Give a url or an action (back, forward, reload).`),s.delete(n),w(n,25e3)},async tab_focus(t){let n=await m(t);return await e(`show`,{tab:n}),{tabId:n,focused:!0}},async tab_close(t){let n=await m(t);return await e(`close`,{tab:n}),s.delete(n),c=null,{closed:n}},async tab_allow(e){return{tabId:await m(e),controlled:!0}},async page_snapshot(e){let t=await d(await m(e),`snapshotPage`,[C(e.max_chars,14e3,1e3,6e4),400]);if(!t)return l(`The page did not answer. It may still be loading.`);let n=t.viewport;return{title:t.title,url:t.url,text:`[viewport ${n.width}x${n.height}, scrolled ${n.scrollY} of ${n.scrollHeight}, ${t.refs} interactive elements]\n${t.text}`}},async page_screenshot(t){let n=await m(t),r=await e(`shot`,{tab:n,quality:C(t.quality,60,20,90)});return{tabId:n,width:r.width,height:r.height,image:{data:r.data,mimeType:`image/jpeg`}}},async mouse_move(e){let t=await m(e),n=await v(t,e)??l(`Give a ref or x and y.`);return await b(t,n.x,n.y),{moved:{x:Math.round(n.x),y:Math.round(n.y)},...n.covered?{warning:`Covered by ${n.covered}`}:{}}},async click(e){let t=await m(e),n=await v(t,e)??l(`Give a ref or x and y.`);return await b(t,n.x,n.y),await x(t,n,typeof e.button==`string`?e.button:`left`,e.double?2:1,e.modifiers),await u(200),{clicked:{x:Math.round(n.x),y:Math.round(n.y),...n.ref?{ref:n.ref}:{}},...await p(t),...n.covered?{warning:`Another element (${n.covered}) covers the target; the click may have hit it instead. Take a new snapshot or screenshot.`}:{}}},async type(t){let n=await m(t),r=String(t.text??``);if(t.ref){let e=await v(n,t)??l(`Could not find the element.`);await b(n,e.x,e.y),await x(n,e)}let i=await d(n,`prepareTyping`,[t.ref||null,!!t.clear]);return!i||i.error?l(i?.error??`Could not focus the element.`):(i.editable||l(`The focused element (${i.tag}) is not a text field. Click the field first.`),r?await e(`run`,{tab:n,code:`document.execCommand('insertText', false, ${JSON.stringify(r)})`})!==`true`&&l(`The field did not take the text. Click it first, or type it with browser_key.`):t.clear&&await e(`run`,{tab:n,code:`document.execCommand('delete')`}),t.submit&&(await u(60),await S(n,`Enter`),await u(250)),{typed:r.length,...t.submit?{submitted:!0}:{},...await p(n)})},async key(e){let t=await m(e);return e.key||l(`Give a key.`),await S(t,e.key,e.modifiers),await u(120),{pressed:e.key,...await p(t)}},async scroll(t){let n=await m(t),r;if(t.ref)await v(n,{ref:t.ref}),r=await d(n,`pageMetrics`);else if(t.to===`top`||t.to===`bottom`)r=await d(n,`scrollPage`,[t.to]);else{let i=s.get(n);await e(`run`,{tab:n,code:`(${E.toString()})(${JSON.stringify(i??null)}, ${Number(t.dx)||0}, ${Number(t.dy)||0})`}),await u(250),r=await d(n,`pageMetrics`)}return{scrollY:r?.scrollY,scrollHeight:r?.scrollHeight,viewportHeight:r?.innerHeight}},async select_option(e){let t=await d(await m(e),`selectOption`,[e.ref,e.value==null?null:String(e.value),e.label==null?null:String(e.label)]);return!t||t.error?l(t?.error??`Could not select.`):t},async drag(e){let t=await m(e),n=await v(t,{ref:e.from_ref,x:e.from_x,y:e.from_y}),r=await v(t,{ref:e.to_ref,x:e.to_x,y:e.to_y});if(!n||!r)return l(`Give from_ref or from_x/from_y, and to_ref or to_x/to_y.`);await b(t,n.x,n.y),await y(t,`down`,n.x,n.y);try{for(let e=1;e<=12;e++){let i=n.x+(r.x-n.x)*e/12,a=n.y+(r.y-n.y)*e/12;await y(t,`drag`,i,a),await _(t,i,a,`move`,!0)}}finally{await y(t,`up`,r.x,r.y)}return s.set(t,{x:r.x,y:r.y}),await u(150),{dragged:!0}},async file_upload(t){let n=await m(t),r=Array.isArray(t.paths)?t.paths.map(String).filter(Boolean):[];r.length||l(`Give paths: full paths of the files on this computer.`),r.length>20&&l(`At most 20 files at a time.`);let i=Math.random().toString(36).slice(2),a=await d(n,`markFileInput`,[t.ref||null,i]);if(!a||a.error)return l(a?.error??`Could not look at the page.`);a.disabled&&l(`The file field is disabled on the page.`),a.input&&r.length>1&&!a.multiple&&l(`This field takes one file only.`),await e(`files`,{tab:n,paths:r});let o=!1;try{if(a.input)await e(`run`,{tab:n,code:`document.querySelector('[data-claude-upload="${i}"]').click()`});else{let e=await v(n,t)??l(`Give the ref of the Attach/Upload button or of the file field.`);await b(n,e.x,e.y),await x(n,e)}await u(1200)}finally{o=!await e(`files-left`,{tab:n})}return o||l(`Clicking it did not open a file picker. Give the ref of the Attach/Upload button or of the file field.`),{attached:(a.input?await d(n,`fileInputState`,[i]):null)?.files?.map(([e,t])=>`${e} (${t} bytes)`)??r.map(e=>e.split(/[\\/]/).pop()??e),note:`The page now has the files, as if chosen in the file picker. Some sites upload them only after a Send or Save click.`}},async eval(t){let n=await m(t),r=await e(`eval`,{tab:n,code:String(t.expression??``)})??`null`;return{result:r.length>12e3?`${r.slice(0,12e3)}… (truncated)`:r}},async wait(e){let t=await m(e),n=Date.now();if(e.text){let r=C(e.timeout_ms,1e4,0,6e4);for(;Date.now()-n<r;){if(await d(t,`pageHasText`,[e.text]))return{found:!0,waited_ms:Date.now()-n};await u(300)}return{found:!1,waited_ms:Date.now()-n}}let r=C(e.ms,1e3,0,3e4);return await u(r),{waited_ms:r}}};function E(e,t,n){let r=document.elementFromPoint(e?e.x:innerWidth/2,e?e.y:innerHeight/2);for(;r&&r!==document.scrollingElement&&r!==document.body;){let e=getComputedStyle(r),i=/auto|scroll/.test(e.overflowY)&&(n>0?r.scrollTop+r.clientHeight<r.scrollHeight-1:n<0&&r.scrollTop>0),a=/auto|scroll/.test(e.overflowX)&&(t>0?r.scrollLeft+r.clientWidth<r.scrollWidth-1:t<0&&r.scrollLeft>0);if(i||a){r.scrollBy({left:t,top:n,behavior:`instant`});return}r=r.parentElement}window.scrollBy({left:t,top:n,behavior:`instant`})}Object.keys(T);async function D(e,t){let n=Object.prototype.hasOwnProperty.call(T,e)?T[e]:void 0;return n?n(t&&typeof t==`object`?t:{}):l(`Unknown tool ${e}`)}export{D as runTool};