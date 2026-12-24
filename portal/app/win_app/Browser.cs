using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace RemoteClaudeWin
{
    // The browser at the right side of the window. The portal page says where it stands and how it moves (web/src/platform/appBrowser.ts),
    // the bar above the pages is a portal page too (browser-bar.html). The same protocol lives in mac_app/Browser.swift.
    internal sealed class Tab
    {
        public int Id;
        public WebView2 Web;
        public string Waiting;
        public string Url = "";
        public string Title = "";
        public string Icon = "";
        public string Dialog = "";
        public double Progress;
        public bool Loading;
        public bool Failed;
        public bool Ready;
        public List<string> Files;
        public Task Made;

        public string Address { get { return Waiting ?? Url; } }
        public bool Blank { get { string a = Address; return string.IsNullOrEmpty(a) || a == "about:blank"; } }
    }

    internal sealed class Browser
    {
        private const int BarHeight = 84;
        private const int MaxTabs = 20;
        private const uint SWP_NOSIZE = 0x0001;
        private const uint SWP_NOZORDER = 0x0004;
        private const uint SWP_NOACTIVATE = 0x0010;

        // Tells the app about the keys of the browser.
        private const string PageScript = @"(() => {
  if (window !== top || !window.chrome || !chrome.webview) return
  const post = (body) => chrome.webview.postMessage(body)
  const keys = { 'Ctrl+Shift+KeyB': 'toggle', 'Ctrl+KeyT': 'new', 'Ctrl+KeyW': 'close', 'Ctrl+KeyL': 'address', 'Ctrl+Tab': 'next', 'Ctrl+Shift+Tab': 'previous' }
  addEventListener('keydown', (event) => {
    if (!event.isTrusted || !event.ctrlKey || event.altKey || event.metaKey) return
    const name = keys['Ctrl+' + (event.shiftKey ? 'Shift+' : '') + event.code]
    if (!name) return
    event.preventDefault()
    event.stopImmediatePropagation()
    post({ key: name })
  }, true)
})()";

        [DllImport("user32.dll")]
        private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

        [DllImport("user32.dll")]
        private static extern IntPtr GetFocus();

        [DllImport("user32.dll")]
        private static extern bool IsChild(IntPtr parent, IntPtr child);

        [DllImport("dwmapi.dll")]
        private static extern int DwmFlush();

        private sealed class Workshop : Form
        {
            protected override bool ShowWithoutActivation { get { return true; } }
            protected override CreateParams CreateParams
            {
                get
                {
                    CreateParams made = base.CreateParams;
                    made.ExStyle |= 0x08000000 | 0x00000080; // WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
                    return made;
                }
            }
        }

        private readonly Form _form;
        private readonly WebView2 _main;
        private readonly CoreWebView2Environment _env;
        private readonly Func<Uri> _portal;
        private readonly string _userAgent;
        private readonly string _store;
        private readonly EventHandler<CoreWebView2DownloadStartingEventArgs> _downloads;
        private readonly Panel _panel = new Panel();
        private readonly List<Tab> _tabs = new List<Tab>();
        private WebView2 _bar;
        private bool _barReady;
        private Tab _active;
        private int _next;
        private double _width = 560;
        private double _top = 44;
        private double _share;
        private int _turn;
        private bool _pushing;
        private bool _clearing;
        private Dictionary<string, object> _theme = new Dictionary<string, object>();
        private DateTime _agentUntil = DateTime.MinValue;
        private System.Windows.Forms.Timer _agentTimer;
        private Workshop _workshop;

        public Browser(Form form, WebView2 main, CoreWebView2Environment env, Func<Uri> portal, string userAgent, string folder, EventHandler<CoreWebView2DownloadStartingEventArgs> downloads)
        {
            _form = form;
            _main = main;
            _env = env;
            _portal = portal;
            _userAgent = userAgent;
            _store = Path.Combine(folder, "browser.json");
            _downloads = downloads;
            _panel.Visible = false;
            _panel.TabStop = false;
            _form.Controls.Add(_panel);
            _panel.BringToFront();
            _form.ClientSizeChanged += delegate { if (_panel.Visible) Put(_share); };
        }

        private WebView2 _left;

        // Called with every WM_ACTIVATE of the window. A click on a page chooses that page itself, so nothing is returned then.
        public void Activate(bool active, bool clicked)
        {
            if (!active) { _left = Focused() ?? _left; return; }
            if (clicked && _form.ClientRectangle.Contains(_form.PointToClient(Cursor.Position))) return;
            _form.BeginInvoke((Action)Return);
        }

        // A click inside a page does not tell the form about the new focus, so the form would give the keyboard to a wrong page when its window is used again.
        private WebView2 Focused()
        {
            IntPtr focus = GetFocus();
            if (focus == IntPtr.Zero) return null;
            List<WebView2> views = new List<WebView2>();
            views.Add(_main);
            if (_bar != null) views.Add(_bar);
            foreach (Tab tab in _tabs) views.Add(tab.Web);
            return views.Find(delegate(WebView2 v) { return v.IsHandleCreated && (v.Handle == focus || IsChild(v.Handle, focus)); });
        }

        private void Return()
        {
            if (Form.ActiveForm != _form) return;
            WebView2 view = _left != null && !_left.IsDisposed && _left.Visible && _left.FindForm() == _form ? _left : _main;
            if (Focused() != view) view.Focus();
        }

        private static void Forget(Task task) { }
        private static JavaScriptSerializer Json() { JavaScriptSerializer js = new JavaScriptSerializer(); js.MaxJsonLength = int.MaxValue; return js; }

        private static Dictionary<string, object> Map(params object[] pairs)
        {
            Dictionary<string, object> made = new Dictionary<string, object>();
            for (int i = 0; i + 1 < pairs.Length; i += 2) made[(string)pairs[i]] = pairs[i + 1];
            return made;
        }

        private static double Number(Dictionary<string, object> body, string key, double usual)
        {
            object value;
            if (body == null || !body.TryGetValue(key, out value) || value == null || value is string || value is bool) return usual;
            try { return Convert.ToDouble(value, CultureInfo.InvariantCulture); } catch { return usual; }
        }

        private static List<object> Items(Dictionary<string, object> body, string key)
        {
            object value;
            List<object> found = new List<object>();
            if (body != null && body.TryGetValue(key, out value) && value is System.Collections.IEnumerable && !(value is string))
            {
                foreach (object one in (System.Collections.IEnumerable)value) found.Add(one);
            }
            return found;
        }

        private static bool IsWeb(string text)
        {
            Uri url;
            return Uri.TryCreate(text, UriKind.Absolute, out url) && (url.Scheme == "http" || url.Scheme == "https");
        }

        private double Scale { get { return _main.DeviceDpi / 96.0 * _main.ZoomFactor; } }
        private bool Working { get { return DateTime.UtcNow < _agentUntil; } }
        public bool IsOpen { get { return _share > 0; } }

        // ---- place and movement

        public void Warm()
        {
            if (_bar != null) return;
            _bar = new WebView2();
            _bar.DefaultBackgroundColor = Color.FromArgb(18, 18, 22);
            _panel.Controls.Add(_bar);
            Forget(StartBar());
            Restore();
        }

        private async Task StartBar()
        {
            await _bar.EnsureCoreWebView2Async(_env);
            CoreWebView2Settings settings = _bar.CoreWebView2.Settings;
            settings.UserAgent = _userAgent;
            settings.IsSwipeNavigationEnabled = false;
            settings.IsZoomControlEnabled = false;
            settings.AreBrowserAcceleratorKeysEnabled = false;
            settings.IsStatusBarEnabled = false;
            _bar.CoreWebView2.WebMessageReceived += OnBarMessage;
            LoadBar();
        }

        public void LoadBar()
        {
            if (_bar != null && _bar.CoreWebView2 != null) _bar.CoreWebView2.Navigate(new Uri(_portal(), "/app/browser-bar.html").AbsoluteUri);
        }

        private void Put(double share)
        {
            Size area = _form.ClientSize;
            int width = (int)Math.Round(_width);
            int top = (int)Math.Round(_top);
            Rectangle place = new Rectangle(area.Width - (int)Math.Round(width * share), top, width, Math.Max(0, area.Height - top));
            if (_panel.Size == place.Size && _panel.IsHandleCreated)
            {
                SetWindowPos(_panel.Handle, IntPtr.Zero, place.X, place.Y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
            }
            else
            {
                _panel.Bounds = place;
            }
            Arrange();
        }

        private void Arrange()
        {
            Rectangle rest = PageArea();
            if (_bar != null)
            {
                Rectangle all = new Rectangle(0, 0, _panel.Width, _panel.Height);
                if (_bar.Bounds != all) _bar.Bounds = all;
            }
            foreach (Tab tab in _tabs)
            {
                if (tab.Web.Parent != _panel) continue;
                if (tab.Web.Bounds != rest) tab.Web.Bounds = rest;
                bool seen = tab == _active && !tab.Blank;
                if (tab.Web.Visible != seen) tab.Web.Visible = seen;
                if (seen && _panel.Controls.GetChildIndex(tab.Web) != 0) tab.Web.BringToFront();
            }
        }

        public void Straighten()
        {
            if (!_panel.Visible || _moving != null) return;
            Put(_share);
            if (_bar != null) Place.Fix(_bar, new Rectangle(0, 0, _panel.Width, _panel.Height));
            foreach (Tab tab in _tabs) if (tab.Web.Parent == _panel) Place.Fix(tab.Web, PageArea());
        }

        private Rectangle PageArea()
        {
            int bar = (int)Math.Round(BarHeight * _main.DeviceDpi / 96.0);
            return new Rectangle(0, bar, _panel.Width, Math.Max(0, _panel.Height - bar));
        }

        public void Take(Dictionary<string, object> body)
        {
            string op = JsonUtil.GetString(body, "op", "");
            if (op == "place")
            {
                _width = Math.Max(200, Number(body, "width", 560) * Scale);
                _top = Number(body, "top", 44) * Scale;
                if (_moving == null) Put(_share);
            }
            else if (op == "move")
            {
                List<object> ease = Items(body, "ease");
                Move(Number(body, "from", _share), Number(body, "at", 0), Number(body, "ms", 0), ease);
            }
            else if (op == "theme")
            {
                _theme = body;
                try { _panel.BackColor = ColorTranslator.FromHtml(JsonUtil.GetString(body, "bg", "#121216")); } catch { }
                Say(_bar, "bar-theme", body);
            }
            else if (op == "focus") Focus();
            else if (op == "call") Forget(Answer((int)Number(body, "id", 0), JsonUtil.GetString(body, "what", ""), Inner(body, "args")));
        }

        private static Dictionary<string, object> Inner(Dictionary<string, object> body, string key)
        {
            object value;
            return body.TryGetValue(key, out value) && value is Dictionary<string, object> ? (Dictionary<string, object>)value : new Dictionary<string, object>();
        }

        private Stopwatch _moving;

        // Another window cannot be moved by the page's own animation, so the panel is shifted once per frame of the screen, by the same curve.
        private void Move(double from, double to, double ms, List<object> ease)
        {
            Warm();
            _share = Math.Min(1, Math.Max(0, to));
            int mine = ++_turn;
            double start = Math.Min(1, Math.Max(0, from));
            double end = _share;
            if (_share > 0 || ms > 0) Settle(_active);
            _moving = null;
            Put(ms > 0 ? start : end);
            if (!_panel.Visible) { _panel.Visible = true; _panel.BringToFront(); }
            if (_share <= 0) _focusLater = false;
            else if (_focusLater) Focus();
            if (ms <= 0) { Rest(); return; }
            double[] c = { 0.32, 0.72, 0, 1 };
            for (int i = 0; i < 4 && ease.Count == 4; i++) c[i] = Convert.ToDouble(ease[i], CultureInfo.InvariantCulture);
            Stopwatch clock = Stopwatch.StartNew();
            _moving = clock;
            Thread frames = new Thread(delegate()
            {
                while (_turn == mine && !_form.IsDisposed)
                {
                    if (DwmFlush() != 0) Thread.Sleep(8);
                    double part = Math.Min(1, clock.Elapsed.TotalMilliseconds / ms);
                    double at = start + (end - start) * Bezier(part, c);
                    try
                    {
                        _form.Invoke((Action)delegate
                        {
                            if (_turn != mine) return;
                            Put(part >= 1 ? end : at);
                            if (part >= 1) { _moving = null; Rest(); }
                        });
                    }
                    catch { return; }
                    if (part >= 1) return;
                }
            });
            frames.IsBackground = true;
            frames.Priority = ThreadPriority.AboveNormal;
            frames.Start();
        }

        internal static double Bezier(double x, double[] c)
        {
            if (x <= 0) return 0;
            if (x >= 1) return 1;
            double low = 0, high = 1, t = x;
            for (int i = 0; i < 24; i++)
            {
                double got = 3 * (1 - t) * (1 - t) * t * c[0] + 3 * (1 - t) * t * t * c[2] + t * t * t;
                if (got < x) low = t; else high = t;
                t = (low + high) / 2;
            }
            return 3 * (1 - t) * (1 - t) * t * c[1] + 3 * (1 - t) * t * t * c[3] + t * t * t;
        }

        private void Rest()
        {
            if (_share > 0) return;
            bool inside = _panel.ContainsFocus;
            _panel.Visible = false;
            if (inside) _main.Focus();
        }

        private bool _focusLater;

        // Windows gives no focus to a hidden panel, and the page asks for it a moment before the panel starts to move.
        private void Focus()
        {
            _focusLater = !_panel.Visible;
            if (_focusLater) return;
            if (_tabs.Count == 0) Add(null, true);
            if (_active != null && _active.Waiting != null) Load(_active, _active.Waiting);
            if (_active != null && !_active.Blank) _active.Web.Focus(); else TypeAddress();
        }

        private void TypeAddress()
        {
            if (_bar == null) return;
            _bar.Focus();
            Say(_bar, "bar-focus", new Dictionary<string, object>());
        }

        // ---- talking to the two portal pages

        private void Say(WebView2 view, string name, Dictionary<string, object> detail)
        {
            if (view == null || view.CoreWebView2 == null || view.Source == null) return;
            if (!string.Equals(view.Source.Host, _portal().Host, StringComparison.OrdinalIgnoreCase)) return;
            Forget(view.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new CustomEvent('" + name + "', {detail: " + Json().Serialize(detail) + "}))"));
        }

        private void TellPage(params object[] pairs) { Say(_main, "portal-browser", Map(pairs)); }

        private Dictionary<string, object> Describe(Tab tab)
        {
            return Map("id", tab.Id, "title", tab.Title, "url", tab.Address, "loading", tab.Loading, "active", tab == _active, "progress", tab.Progress, "dialog", tab.Dialog, "failed", tab.Failed);
        }

        private async void Changed()
        {
            if (_pushing) return;
            _pushing = true;
            await Task.Delay(30);
            _pushing = false;
            if (_form.IsDisposed) return;
            Arrange();
            List<object> list = new List<object>();
            List<string> kept = new List<string>();
            foreach (Tab tab in _tabs)
            {
                Dictionary<string, object> one = Describe(tab);
                one["icon"] = tab.Icon;
                list.Add(one);
                if (!tab.Blank && IsWeb(tab.Address)) kept.Add(tab.Address);
            }
            bool back = _active != null && _active.Ready && _active.Web.CanGoBack;
            bool forward = _active != null && _active.Ready && _active.Web.CanGoForward;
            if (_barReady) Say(_bar, "bar-state", Map("tabs", list, "back", back, "forward", forward, "claude", Working));
            TellPage("what", "tabs", "count", kept.Count, "claude", Working);
            string text = string.Join("\n", kept.ToArray());
            if (text == _saved) return;
            _saved = text;
            try { JsonUtil.WriteFile(_store, Map("tabs", kept)); } catch { }
        }

        private string _saved = "";

        private void OnBarMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            Uri source;
            if (!Uri.TryCreate(e.Source, UriKind.Absolute, out source) || !string.Equals(source.Host, _portal().Host, StringComparison.OrdinalIgnoreCase) || source.Scheme != _portal().Scheme) return;
            Dictionary<string, object> body = JsonUtil.Parse(e.WebMessageAsJson);
            if (JsonUtil.GetString(body, "do", "") != "bar") return;
            string op = JsonUtil.GetString(body, "op", "");
            int id = (int)Number(body, "id", 0);
            Tab tab = _tabs.Find(delegate(Tab t) { return t.Id == id; }) ?? _active;
            if (op == "ready") { _barReady = true; Say(_bar, "bar-theme", _theme); Changed(); }
            else if (op == "go")
            {
                string url = JsonUtil.GetString(body, "url", "");
                if (!IsWeb(url)) return;
                Tab target = _active ?? Add(null, true);
                Load(target, url);
                target.Web.Visible = true;
                target.Web.Focus();
            }
            else if (op == "close") { if (tab != null) Close(tab); }
            else if (op == "select") { if (tab != null) { Select(tab); if (!tab.Blank) tab.Web.Focus(); } }
            else if (op == "outside") { if (_active != null && IsWeb(_active.Address)) { try { Process.Start(new ProcessStartInfo(_active.Address) { UseShellExecute = true }); } catch { } } }
            else if (op == "clear") Clear();
            else Press(op);
        }

        private void Press(string op)
        {
            bool ready = _active != null && _active.Ready;
            if (op == "toggle" || op == "hide") TellPage("what", op);
            else if (op == "new") { Add(null, true); TypeAddress(); }
            else if (op == "close") { if (_active != null) Close(_active); }
            else if (op == "address") TypeAddress();
            else if (op == "back") { if (ready) _active.Web.GoBack(); }
            else if (op == "forward") { if (ready) _active.Web.GoForward(); }
            else if (op == "reload") { if (_active != null && _active.Waiting != null) Load(_active, _active.Waiting); else if (ready) _active.Web.Reload(); }
            else if (op == "stop") { if (ready) _active.Web.Stop(); }
            else if ((op == "next" || op == "previous") && _tabs.Count > 1)
            {
                int at = _tabs.IndexOf(_active);
                Select(_tabs[(at + (op == "next" ? 1 : _tabs.Count - 1)) % _tabs.Count]);
                if (!_active.Blank) _active.Web.Focus();
            }
        }

        // ---- tabs

        private Tab Make()
        {
            Tab tab = new Tab();
            tab.Id = --_next;
            tab.Web = new WebView2();
            tab.Web.Visible = false;
            _panel.Controls.Add(tab.Web);
            _tabs.Add(tab);
            tab.Made = Start(tab);
            return tab;
        }

        private async Task Start(Tab tab)
        {
            CoreWebView2ControllerOptions options = _env.CreateCoreWebView2ControllerOptions();
            options.ProfileName = "browser";
            await tab.Web.EnsureCoreWebView2Async(_env, options);
            CoreWebView2 core = tab.Web.CoreWebView2;
            core.Settings.IsSwipeNavigationEnabled = false;
            core.Settings.AreDefaultScriptDialogsEnabled = false;
            core.WebMessageReceived += delegate(object s, CoreWebView2WebMessageReceivedEventArgs e) { OnPageMessage(tab, e); };
            core.DocumentTitleChanged += delegate { tab.Title = core.DocumentTitle; Changed(); };
            core.SourceChanged += delegate { if (tab.Waiting == null) tab.Url = core.Source; Changed(); };
            core.HistoryChanged += delegate { Changed(); };
            core.NavigationStarting += delegate(object s, CoreWebView2NavigationStartingEventArgs e)
            {
                tab.Loading = true;
                tab.Progress = 0.15;
                if (IsWeb(e.Uri)) { tab.Url = e.Uri; tab.Failed = false; }
                Changed();
            };
            core.ContentLoading += delegate { tab.Progress = 0.6; Changed(); };
            core.NavigationCompleted += delegate(object s, CoreWebView2NavigationCompletedEventArgs e)
            {
                tab.Loading = false;
                tab.Progress = 1;
                tab.Failed = !e.IsSuccess && e.WebErrorStatus != CoreWebView2WebErrorStatus.OperationCanceled && e.HttpStatusCode == 0;
                Changed();
            };
            core.FaviconChanged += delegate { Forget(FindIcon(tab)); };
            core.NewWindowRequested += delegate(object s, CoreWebView2NewWindowRequestedEventArgs e) { Forget(OpenFor(e)); };
            core.WindowCloseRequested += delegate { Close(tab); };
            core.ScriptDialogOpening += delegate(object s, CoreWebView2ScriptDialogOpeningEventArgs e) { Ask(tab, e); };
            core.PermissionRequested += delegate(object s, CoreWebView2PermissionRequestedEventArgs e) { if (Working) e.State = CoreWebView2PermissionState.Deny; };
            core.DownloadStarting += _downloads;
            core.ProcessFailed += delegate(object s, CoreWebView2ProcessFailedEventArgs e) { if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited) core.Reload(); };
            core.LaunchingExternalUriScheme += delegate(object s, CoreWebView2LaunchingExternalUriSchemeEventArgs e) { if (Working) e.Cancel = true; };
            core.GetDevToolsProtocolEventReceiver("Page.fileChooserOpened").DevToolsProtocolEventReceived += delegate(object s, CoreWebView2DevToolsProtocolEventReceivedEventArgs e) { Forget(GiveFiles(tab, e.ParameterObjectAsJson)); };
            await core.AddScriptToExecuteOnDocumentCreatedAsync(PageScript);
            tab.Ready = true;
        }

        private async Task FindIcon(Tab tab)
        {
            try
            {
                using (Stream picture = await tab.Web.CoreWebView2.GetFaviconAsync(CoreWebView2FaviconImageFormat.Png))
                using (MemoryStream copy = new MemoryStream())
                {
                    if (picture == null) return;
                    await picture.CopyToAsync(copy);
                    tab.Icon = copy.Length > 0 && copy.Length < 400000 ? "data:image/png;base64," + Convert.ToBase64String(copy.ToArray()) : "";
                }
                Changed();
            }
            catch { }
        }

        private void OnPageMessage(Tab tab, CoreWebView2WebMessageReceivedEventArgs e)
        {
            if (tab != _active || !_panel.Visible) return;
            Dictionary<string, object> body = JsonUtil.Parse(e.WebMessageAsJson);
            string key = JsonUtil.GetString(body, "key", "");
            if (key.Length > 0) Press(key);
        }

        private Tab Add(string url, bool show)
        {
            Warm();
            Tab tab = Make();
            if (url != null) Load(tab, url);
            if (show || _active == null) Select(tab);
            Changed();
            return tab;
        }

        private async void Load(Tab tab, string url)
        {
            tab.Waiting = null;
            tab.Url = url;
            tab.Failed = false;
            tab.Loading = true;
            tab.Progress = 0.1;
            Changed();
            try
            {
                await tab.Made;
                if (_tabs.Contains(tab)) tab.Web.CoreWebView2.Navigate(url);
            }
            catch { tab.Loading = false; tab.Failed = true; Changed(); }
        }

        private void Select(Tab tab)
        {
            _active = tab;
            if (tab.Waiting != null) Load(tab, tab.Waiting);
            Settle(tab);
            Changed();
        }

        private void Close(Tab tab)
        {
            int at = _tabs.IndexOf(tab);
            if (at < 0) return;
            bool inside = _panel.ContainsFocus;
            _tabs.RemoveAt(at);
            if (tab.Web.Parent != null) tab.Web.Parent.Controls.Remove(tab.Web);
            tab.Web.Dispose();
            if (_active == tab)
            {
                _active = null;
                if (_tabs.Count > 0 && !_clearing) Select(_tabs[Math.Min(at, _tabs.Count - 1)]);
            }
            Changed();
            if (_tabs.Count == 0) TellPage("what", "hide");
            else if (inside && _active != null) { if (_active.Blank) _bar.Focus(); else _active.Web.Focus(); }
        }

        // Tabs of the last run come back, and each one loads only when it is looked at.
        private void Restore()
        {
            List<object> kept = Items(JsonUtil.ReadFile(_store), "tabs");
            for (int i = Math.Max(0, kept.Count - 12); i < kept.Count; i++)
            {
                string url = kept[i] as string;
                if (url == null || !IsWeb(url)) continue;
                Tab tab = Make();
                tab.Waiting = url;
            }
            if (_tabs.Count > 0 && _active == null) _active = _tabs[_tabs.Count - 1];
            Changed();
        }

        public async void Clear()
        {
            try
            {
                Tab any = _tabs.Find(delegate(Tab t) { return t.Ready; }) ?? Make();
                await any.Made;
                await any.Web.CoreWebView2.Profile.ClearBrowsingDataAsync();
            }
            catch { }
            _clearing = true;
            foreach (Tab tab in _tabs.ToArray()) Close(tab);
            _clearing = false;
        }

        private async Task OpenFor(CoreWebView2NewWindowRequestedEventArgs e)
        {
            CoreWebView2Deferral wait = e.GetDeferral();
            e.Handled = true;
            try
            {
                if (_tabs.Count >= MaxTabs) return;
                Tab tab = Make();
                tab.Url = e.Uri;
                await tab.Made;
                e.NewWindow = tab.Web.CoreWebView2;
                Select(tab);
            }
            catch { }
            finally { wait.Complete(); }
        }

        // A dialog of a page Claude works in is answered at once, with a no: nobody may be at the computer to press a button.
        private void Ask(Tab tab, CoreWebView2ScriptDialogOpeningEventArgs e)
        {
            string text = e.Message ?? "";
            if (e.Kind == CoreWebView2ScriptDialogKind.Beforeunload) { e.Accept(); return; }
            tab.Dialog = text.Length > 300 ? text.Substring(0, 300) : text;
            if (Working || !IsOpen || tab != _active) return;
            CoreWebView2Deferral wait = e.GetDeferral();
            _form.BeginInvoke((Action)delegate
            {
                try
                {
                    string host = new Uri(e.Uri).Host;
                    if (e.Kind == CoreWebView2ScriptDialogKind.Prompt)
                    {
                        string answer = Prompt(host, text, e.DefaultText);
                        if (answer != null) { e.ResultText = answer; e.Accept(); }
                    }
                    else if (MessageBox.Show(_form, text, host, e.Kind == CoreWebView2ScriptDialogKind.Alert ? MessageBoxButtons.OK : MessageBoxButtons.OKCancel) == DialogResult.OK) e.Accept();
                }
                catch { }
                finally { wait.Complete(); }
            });
        }

        private string Prompt(string title, string text, string value)
        {
            using (Form ask = new Form())
            {
                ask.Text = title;
                ask.FormBorderStyle = FormBorderStyle.FixedDialog;
                ask.MinimizeBox = ask.MaximizeBox = false;
                ask.StartPosition = FormStartPosition.CenterParent;
                ask.ClientSize = new Size(380, 130);
                Label words = new Label();
                words.Text = text;
                words.SetBounds(14, 12, 352, 44);
                TextBox field = new TextBox();
                field.Text = value ?? "";
                field.SetBounds(14, 60, 352, 24);
                Button ok = new Button();
                ok.Text = "OK";
                ok.DialogResult = DialogResult.OK;
                ok.SetBounds(206, 94, 76, 26);
                Button no = new Button();
                no.Text = "Cancel";
                no.DialogResult = DialogResult.Cancel;
                no.SetBounds(290, 94, 76, 26);
                ask.Controls.AddRange(new Control[] { words, field, ok, no });
                ask.AcceptButton = ok;
                ask.CancelButton = no;
                return ask.ShowDialog(_form) == DialogResult.OK ? field.Text : null;
            }
        }

        // ---- Claude's hands

        // A page draws itself only in a visible window, so while the panel is closed Claude works in a window beside the screen.
        private void Settle(Tab tab)
        {
            if (tab == null) return;
            bool here = IsOpen && tab == _active && _form.Visible && _form.WindowState != FormWindowState.Minimized;
            if (here || !Working)
            {
                if (tab.Web.Parent != _panel) { tab.Web.Visible = false; _panel.Controls.Add(tab.Web); }
                Arrange();
                return;
            }
            if (_workshop == null)
            {
                _workshop = new Workshop();
                _workshop.FormBorderStyle = FormBorderStyle.None;
                _workshop.ShowInTaskbar = false;
                _workshop.StartPosition = FormStartPosition.Manual;
                double dpi = _main.DeviceDpi / 96.0;
                _workshop.Bounds = new Rectangle(-30000, -30000, (int)(1100 * dpi), (int)(800 * dpi));
            }
            if (!_workshop.Visible) _workshop.Show();
            if (tab.Web.Parent != _workshop)
            {
                _workshop.Controls.Add(tab.Web);
                tab.Web.Bounds = new Rectangle(0, 0, _workshop.ClientSize.Width, _workshop.ClientSize.Height);
                tab.Web.Visible = true;
            }
        }

        private void Work()
        {
            bool fresh = !Working;
            _agentUntil = DateTime.UtcNow.AddSeconds(25);
            if (_agentTimer == null)
            {
                _agentTimer = new System.Windows.Forms.Timer();
                _agentTimer.Interval = 25500;
                _agentTimer.Tick += delegate
                {
                    _agentTimer.Stop();
                    foreach (Tab tab in _tabs) Settle(tab);
                    if (_workshop != null) _workshop.Hide();
                    Changed();
                };
            }
            _agentTimer.Stop();
            _agentTimer.Start();
            if (fresh) Changed();
        }

        private async Task Answer(int id, string what, Dictionary<string, object> args)
        {
            object value = null;
            string problem = null;
            try { value = await Do(what, args); }
            catch (Exception e) { problem = e.Message; }
            Say(_main, "portal-browser-reply", problem == null ? Map("id", id, "ok", true, "value", value) : Map("id", id, "ok", false, "error", problem));
        }

        private static async Task<Dictionary<string, object>> Cdp(Tab tab, string method, params object[] pairs)
        {
            string raw = await tab.Web.CoreWebView2.CallDevToolsProtocolMethodAsync(method, Json().Serialize(Map(pairs)));
            return Json().DeserializeObject(raw) as Dictionary<string, object> ?? new Dictionary<string, object>();
        }

        private async Task<object> Do(string what, Dictionary<string, object> args)
        {
            if (what == "sleep") { await Task.Delay((int)Number(args, "ms", 0)); return null; }
            Work();
            if (what == "tabs")
            {
                List<object> list = new List<object>();
                foreach (Tab one in _tabs) list.Add(Describe(one));
                return list;
            }
            string url = JsonUtil.GetString(args, "url", "");
            if ((what == "open" || what == "go") && !IsWeb(url)) throw new Exception("Give a full address starting with http:// or https://.");
            if (what == "open")
            {
                if (_tabs.Count >= MaxTabs) throw new Exception("20 tabs are open already. Close some with browser_close.");
                Tab made = Add(url, JsonUtil.GetBool(args, "show", !IsOpen));
                Settle(made);
                await made.Made;
                return made.Id;
            }
            int id = (int)Number(args, "tab", 0);
            Tab tab = _tabs.Find(delegate(Tab t) { return t.Id == id; });
            if (tab == null) throw new Exception("This tab does not exist any more. Look at browser_tabs.");
            if (tab.Waiting != null) Load(tab, tab.Waiting);
            Settle(tab);
            await tab.Made;
            double x = Number(args, "x", 0), y = Number(args, "y", 0);
            switch (what)
            {
                case "info":
                    Dictionary<string, object> told = Describe(tab);
                    if (JsonUtil.GetBool(args, "heard", false)) tab.Dialog = "";
                    return told;
                case "go": Load(tab, url); return null;
                case "back": tab.Web.GoBack(); return null;
                case "forward": tab.Web.GoForward(); return null;
                case "reload": tab.Web.Reload(); return null;
                case "close": Close(tab); return null;
                case "show": Select(tab); return null;
                case "run": return await Evaluate(tab, JsonUtil.GetString(args, "code", ""), true);
                case "eval": return await Evaluate(tab, JsonUtil.GetString(args, "code", ""), false);
                case "shot": return await Shot(tab, Number(args, "quality", 60));
                case "mouse": await Mouse(tab, JsonUtil.GetString(args, "type", "move"), x, y, args); return null;
                case "key": await Key(tab, args); return null;
                case "files":
                    List<string> files = new List<string>();
                    foreach (object one in Items(args, "paths"))
                    {
                        string path = Environment.ExpandEnvironmentVariables(Convert.ToString(one));
                        if (!File.Exists(path)) throw new Exception("This file does not exist on this computer: " + path);
                        files.Add(path);
                    }
                    await Cdp(tab, "Page.enable");
                    await Cdp(tab, "Page.setInterceptFileChooserDialog", "enabled", true);
                    tab.Files = files;
                    return null;
                case "files-left":
                    bool left = tab.Files != null;
                    tab.Files = null;
                    await Cdp(tab, "Page.setInterceptFileChooserDialog", "enabled", false);
                    return left;
            }
            throw new Exception("The app on this computer does not know \"" + what + "\". Update it.");
        }

        private async Task GiveFiles(Tab tab, string raw)
        {
            List<string> files = tab.Files;
            if (files == null) return;
            tab.Files = null;
            Dictionary<string, object> opened = JsonUtil.Parse(raw);
            if (JsonUtil.GetString(opened, "mode", "") != "selectMultiple" && files.Count > 1) files = files.GetRange(0, 1);
            try { await Cdp(tab, "DOM.setFileInputFiles", "files", files, "backendNodeId", (int)Number(opened, "backendNodeId", 0)); } catch { }
        }

        private static string Reason(Dictionary<string, object> answer)
        {
            Dictionary<string, object> details = Inner(answer, "exceptionDetails");
            if (details.Count == 0) return null;
            string text = JsonUtil.GetString(Inner(details, "exception"), "description", JsonUtil.GetString(details, "text", "error"));
            return "The page script failed: " + text.Split('\n')[0];
        }

        // Claude's own functions run in a closed world of the page: they see its elements, and the page does not see them.
        private async Task<object> Evaluate(Tab tab, string code, bool apart)
        {
            string whole = "(async () => { const value = await (" + code + "\n); return JSON.stringify(value === undefined ? null : value) })()";
            List<object> ask = new List<object>(new object[] { "expression", whole, "awaitPromise", true, "returnByValue", true, "userGesture", true });
            if (apart)
            {
                Dictionary<string, object> tree = await Cdp(tab, "Page.getFrameTree");
                string frame = JsonUtil.GetString(Inner(Inner(tree, "frameTree"), "frame"), "id", "");
                Dictionary<string, object> world = await Cdp(tab, "Page.createIsolatedWorld", "frameId", frame, "worldName", "claude");
                ask.Add("contextId");
                ask.Add((int)Number(world, "executionContextId", 0));
            }
            Dictionary<string, object> answer = await Cdp(tab, "Runtime.evaluate", ask.ToArray());
            string problem = Reason(answer);
            if (problem != null && !apart && problem.Contains("SyntaxError"))
            {
                answer = await Cdp(tab, "Runtime.evaluate", "expression", code, "awaitPromise", true, "returnByValue", true, "userGesture", true);
                problem = Reason(answer);
                object plain;
                if (problem == null) return Inner(answer, "result").TryGetValue("value", out plain) ? Json().Serialize(plain) : "null";
            }
            if (problem != null) throw new Exception(problem);
            return JsonUtil.GetString(Inner(answer, "result"), "value", null);
        }

        private async Task<object> Shot(Tab tab, double quality)
        {
            Dictionary<string, object> metrics = await Cdp(tab, "Page.getLayoutMetrics");
            Dictionary<string, object> view = Inner(metrics, "cssVisualViewport");
            double width = Number(view, "clientWidth", 0), height = Number(view, "clientHeight", 0);
            Dictionary<string, object> clip = Map("x", Number(view, "pageX", 0), "y", Number(view, "pageY", 0), "width", width, "height", height, "scale", 1);
            Dictionary<string, object> shot = await Cdp(tab, "Page.captureScreenshot", "format", "jpeg", "quality", (int)quality, "clip", clip, "captureBeyondViewport", false);
            return Map("data", JsonUtil.GetString(shot, "data", ""), "width", (int)Math.Round(width), "height", (int)Math.Round(height));
        }

        private static int Held(Dictionary<string, object> args)
        {
            int mask = 0;
            foreach (object one in Items(args, "modifiers"))
            {
                string name = Convert.ToString(one).ToLowerInvariant();
                if (name == "alt") mask |= 1;
                else if (name == "ctrl" || name == "control") mask |= 2;
                else if (name == "meta" || name == "cmd" || name == "command") mask |= 4;
                else if (name == "shift") mask |= 8;
            }
            return mask;
        }

        // A click that starts a navigation can leave the answer waiting until the new page comes: it is not waited for past a moment.
        private async Task Mouse(Tab tab, string type, double x, double y, Dictionary<string, object> args)
        {
            string button = JsonUtil.GetString(args, "button", "left");
            int mask = button == "right" ? 2 : button == "middle" ? 4 : 1;
            string name = type == "down" ? "mousePressed" : type == "up" ? "mouseReleased" : "mouseMoved";
            bool holds = type == "down" || type == "drag";
            Task sent = Cdp(tab, "Input.dispatchMouseEvent", "type", name, "x", x, "y", y, "modifiers", Held(args), "button", type == "move" ? "none" : button,
                "buttons", holds ? mask : 0, "clickCount", type == "move" || type == "drag" ? 0 : (int)Number(args, "clicks", 1));
            await Task.WhenAny(sent, Task.Delay(type == "up" ? 2500 : 8000));
        }

        private async Task Key(Tab tab, Dictionary<string, object> args)
        {
            string key = JsonUtil.GetString(args, "key", "");
            string code = JsonUtil.GetString(args, "code", "");
            int vk = (int)Number(args, "vk", 0), held = Held(args);
            string text = key == "Enter" ? "\r" : key == "Space" ? " " : key.Length == 1 ? key : null;
            if (key == "Space") key = " ";
            if ((held & 7) != 0) text = null;
            else if ((held & 8) != 0 && text != null) text = text.ToUpperInvariant();
            string edit = null;
            if ((held & 6) != 0)
            {
                string low = key.ToLowerInvariant();
                edit = low == "a" ? "selectAll" : low == "c" ? "copy" : low == "x" ? "cut" : low == "v" ? "paste" : low == "z" ? "undo" : low == "y" ? "redo" : null;
            }
            List<object> down = new List<object>(new object[] { "type", text != null ? "keyDown" : "rawKeyDown", "modifiers", held, "key", key, "code", code, "windowsVirtualKeyCode", vk, "nativeVirtualKeyCode", vk });
            if (text != null) down.AddRange(new object[] { "text", text, "unmodifiedText", text });
            if (edit != null) down.AddRange(new object[] { "commands", new string[] { edit } });
            await Cdp(tab, "Input.dispatchKeyEvent", down.ToArray());
            await Cdp(tab, "Input.dispatchKeyEvent", "type", "keyUp", "modifiers", held, "key", key, "code", code, "windowsVirtualKeyCode", vk, "nativeVirtualKeyCode", vk);
        }
    }
}
