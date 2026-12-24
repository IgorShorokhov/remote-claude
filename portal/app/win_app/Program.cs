using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Net.NetworkInformation;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.7.2")]

namespace RemoteClaudeWin
{
    internal static class JsonUtil
    {
        public static Dictionary<string, object> ReadFile(string path)
        {
            try
            {
                if (!File.Exists(path)) return new Dictionary<string, object>();
                string raw = File.ReadAllText(path, Encoding.UTF8);
                JavaScriptSerializer js = new JavaScriptSerializer();
                Dictionary<string, object> parsed = js.DeserializeObject(raw) as Dictionary<string, object>;
                return parsed ?? new Dictionary<string, object>();
            }
            catch
            {
                return new Dictionary<string, object>();
            }
        }

        public static void WriteFile(string path, object data)
        {
            string dir = Path.GetDirectoryName(path);
            if (!string.IsNullOrEmpty(dir) && !Directory.Exists(dir))
            {
                Directory.CreateDirectory(dir);
            }
            JavaScriptSerializer js = new JavaScriptSerializer();
            string json = js.Serialize(data);
            string tmp = path + ".tmp";
            File.WriteAllText(tmp, json, new UTF8Encoding(false));
            if (File.Exists(path))
            {
                try { File.Replace(tmp, path, null); return; } catch { }
                try { File.Delete(path); } catch { }
            }
            File.Move(tmp, path);
        }

        public static Dictionary<string, object> Parse(string raw)
        {
            try
            {
                JavaScriptSerializer js = new JavaScriptSerializer();
                return js.DeserializeObject(raw) as Dictionary<string, object> ?? new Dictionary<string, object>();
            }
            catch
            {
                return new Dictionary<string, object>();
            }
        }

        public static string GetString(Dictionary<string, object> dict, string key, string fallback)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val is string)
            {
                return (string)val;
            }
            return fallback;
        }

        public static bool GetBool(Dictionary<string, object> dict, string key, bool fallback)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val) && val is bool)
            {
                return (bool)val;
            }
            return fallback;
        }

        public static double GetDouble(Dictionary<string, object> dict, string key, double fallback)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val))
            {
                try { return Convert.ToDouble(val); } catch { }
            }
            return fallback;
        }

        public static int GetInt(Dictionary<string, object> dict, string key, int fallback)
        {
            object val;
            if (dict != null && dict.TryGetValue(key, out val))
            {
                try { return Convert.ToInt32(val); } catch { }
            }
            return fallback;
        }
    }

    internal sealed class SessionStore
    {
        private readonly string _file;

        public SessionStore(string rootDir)
        {
            _file = Path.Combine(rootDir, "session.json");
        }

        public string Token
        {
            get
            {
                string t = JsonUtil.GetString(JsonUtil.ReadFile(_file), "token", "");
                return string.IsNullOrEmpty(t) ? null : t;
            }
        }

        public void Save(string token)
        {
            Dictionary<string, object> data = new Dictionary<string, object>();
            data["token"] = token;
            JsonUtil.WriteFile(_file, data);
        }

        public void Clear()
        {
            try { if (File.Exists(_file)) File.Delete(_file); } catch { }
        }
    }

    internal sealed class PrefsStore
    {
        private readonly string _file;
        private readonly Dictionary<string, object> _data;

        public PrefsStore(string rootDir)
        {
            _file = Path.Combine(rootDir, "prefs.json");
            _data = JsonUtil.ReadFile(_file);
        }

        public string Portal { get { return JsonUtil.GetString(_data, "portal", ""); } set { _data["portal"] = value ?? ""; Save(); } }
        public bool ComputerControl { get { return JsonUtil.GetBool(_data, "computerControl", false); } set { _data["computerControl"] = value; Save(); } }
        public bool PromptedControl { get { return JsonUtil.GetBool(_data, "promptedControl", false); } set { _data["promptedControl"] = value; Save(); } }
        public int WinX { get { return JsonUtil.GetInt(_data, "winX", -1); } set { _data["winX"] = value; } }
        public int WinY { get { return JsonUtil.GetInt(_data, "winY", -1); } set { _data["winY"] = value; } }
        public int WinW { get { return JsonUtil.GetInt(_data, "winW", 1220); } set { _data["winW"] = value; } }
        public int WinH { get { return JsonUtil.GetInt(_data, "winH", 820); } set { _data["winH"] = value; } }
        public bool Maximized { get { return JsonUtil.GetBool(_data, "maximized", false); } set { _data["maximized"] = value; } }

        public void Save()
        {
            JsonUtil.WriteFile(_file, _data);
        }
    }

    internal sealed class AgentManager
    {
        private readonly string _appDir;
        private readonly string _dataDir;
        private readonly PrefsStore _prefs;
        private Process _process;
        private Process _pairing;
        private readonly SynchronizationContext _ui;
        private bool _stopping;

        public AgentManager(string appDir, string localAppData, PrefsStore prefs)
        {
            _appDir = appDir;
            _dataDir = Path.Combine(localAppData, "ClaudePortal");
            _prefs = prefs;
            _ui = SynchronizationContext.Current;
            MigrateLegacyPairing();
        }

        public string ScriptPath { get { return Path.Combine(_dataDir, "portal_agent.py"); } }
        public string ElementsPath { get { return Path.Combine(_appDir, "rc-elements.exe"); } }

        public bool Enabled
        {
            get { return _prefs.ComputerControl; }
            set { _prefs.ComputerControl = value; }
        }

        public bool Paused
        {
            get { return File.Exists(Path.Combine(_dataDir, "paused")); }
        }

        public bool Paired
        {
            get
            {
                string token = JsonUtil.GetString(JsonUtil.ReadFile(Path.Combine(_dataDir, "config.json")), "token", "");
                return !string.IsNullOrEmpty(token);
            }
        }

        public string State
        {
            get
            {
                if (!Enabled) return "off";
                if (Paused) return "paused";
                return JsonUtil.GetString(JsonUtil.ReadFile(Path.Combine(_dataDir, "status.json")), "state", "starting");
            }
        }

        private void MigrateLegacyPairing()
        {
            if (!_prefs.PromptedControl && Paired)
            {
                _prefs.ComputerControl = true;
                _prefs.PromptedControl = true;
                _prefs.Save();
            }
        }

        private string FindPython(bool console)
        {
            string exeName = console ? "python.exe" : "pythonw.exe";
            string appPy = Path.Combine(_appDir, "python", exeName);
            if (File.Exists(appPy)) return appPy;
            string legacyPy = Path.Combine(_dataDir, "python", exeName);
            if (File.Exists(legacyPy)) return legacyPy;
            string fallback = Path.Combine(_appDir, "python", "python.exe");
            if (File.Exists(fallback)) return fallback;
            return null;
        }

        private static List<int> ParseVersion(string path)
        {
            List<int> parts = new List<int>();
            try
            {
                if (!File.Exists(path)) return parts;
                foreach (string line in File.ReadAllLines(path))
                {
                    if (line.StartsWith("VERSION = "))
                    {
                        string raw = line.Substring(10).Trim().Trim('"', '\'');
                        foreach (string seg in raw.Split('.'))
                        {
                            int num;
                            if (int.TryParse(seg, out num)) parts.Add(num);
                        }
                        break;
                    }
                }
            }
            catch { }
            return parts;
        }

        private static bool IsNewer(List<int> candidate, List<int> current)
        {
            int max = Math.Max(candidate.Count, current.Count);
            for (int i = 0; i < max; i++)
            {
                int a = i < candidate.Count ? candidate[i] : 0;
                int b = i < current.Count ? current[i] : 0;
                if (a != b) return a > b;
            }
            return false;
        }

        public void InstallScript()
        {
            string bundled = Path.Combine(_appDir, "portal_agent.py");
            if (!File.Exists(bundled)) return;
            List<int> bundledVer = ParseVersion(bundled);
            List<int> currentVer = ParseVersion(ScriptPath);
            if (!File.Exists(ScriptPath) || IsNewer(bundledVer, currentVer))
            {
                Directory.CreateDirectory(_dataDir);
                File.Copy(bundled, ScriptPath, true);
            }
        }

        public void RetireLegacy()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run", true))
                {
                    if (key != null) key.DeleteValue("ClaudePortalAgent", false);
                }
            }
            catch { }

            try
            {
                string legacyMenu = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.Programs),
                    "Claude Portal");
                if (Directory.Exists(legacyMenu)) Directory.Delete(legacyMenu, true);
            }
            catch { }

            try
            {
                string legacyPyDir = Path.Combine(_dataDir, "python") + Path.DirectorySeparatorChar;
                foreach (string name in new[] { "python", "pythonw" })
                {
                    foreach (Process p in Process.GetProcessesByName(name))
                    {
                        try
                        {
                            string path = p.MainModule != null ? p.MainModule.FileName : "";
                            if (!string.IsNullOrEmpty(path) && path.StartsWith(legacyPyDir, StringComparison.OrdinalIgnoreCase))
                            {
                                p.Kill();
                            }
                        }
                        catch { }
                    }
                }
            }
            catch { }
        }

        private ProcessStartInfo BuildStartInfo(string python, string[] args, bool captureOutput)
        {
            List<string> quoted = new List<string>();
            quoted.Add("\"" + ScriptPath + "\"");
            foreach (string arg in args)
            {
                quoted.Add("\"" + arg.Replace("\"", "\\\"") + "\"");
            }
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = python;
            psi.Arguments = string.Join(" ", quoted.ToArray());
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = captureOutput;
            psi.RedirectStandardError = captureOutput;
            psi.EnvironmentVariables["PYTHONUNBUFFERED"] = "1";
            psi.EnvironmentVariables["REMOTE_CLAUDE_HOSTED"] = "1";
            psi.EnvironmentVariables["REMOTE_CLAUDE_ELEMENTS"] = ElementsPath;
            return psi;
        }

        public void Command(params string[] args)
        {
            InstallScript();
            string py = FindPython(false);
            if (string.IsNullOrEmpty(py)) return;
            try { Process.Start(BuildStartInfo(py, args, false)); } catch { }
        }

        public void Enable(string portalUrl, Action<string> onApproveUrl, Action onReady, Action<string> onError)
        {
            Enabled = true;
            RetireLegacy();
            InstallScript();
            if (Paired)
            {
                Start();
                if (onReady != null) onReady();
                return;
            }
            string py = FindPython(true);
            if (string.IsNullOrEmpty(py))
            {
                Enabled = false;
                if (onError != null) onError("Embedded Python was not found in " + _appDir);
                return;
            }
            if (_pairing != null)
            {
                try { _pairing.Kill(); } catch { }
                _pairing = null;
            }

            ProcessStartInfo psi = BuildStartInfo(py, new[]
            {
                "pair", "--portal", portalUrl, "--no-browser", "--label", "Windows " + Environment.MachineName
            }, true);

            Process proc = new Process();
            proc.StartInfo = psi;
            proc.EnableRaisingEvents = true;
            proc.OutputDataReceived += delegate(object sender, DataReceivedEventArgs ev)
            {
                if (string.IsNullOrEmpty(ev.Data)) return;
                int idx = ev.Data.IndexOf("Page: ", StringComparison.Ordinal);
                if (idx >= 0)
                {
                    string url = ev.Data.Substring(idx + 6).Trim();
                    if (!string.IsNullOrEmpty(url) && onApproveUrl != null)
                    {
                        PostUi(delegate { onApproveUrl(url); });
                    }
                }
            };
            proc.Exited += delegate
            {
                int code = -1;
                try { code = proc.ExitCode; } catch { }
                PostUi(delegate
                {
                    if (_pairing == proc) _pairing = null;
                    if (code == 0)
                    {
                        Start();
                        if (onReady != null) onReady();
                    }
                    else
                    {
                        Enabled = false;
                        if (onError != null) onError("Pairing did not complete.");
                    }
                });
            };
            _pairing = proc;
            try
            {
                proc.Start();
                proc.BeginOutputReadLine();
            }
            catch (Exception ex)
            {
                _pairing = null;
                Enabled = false;
                if (onError != null) onError(ex.Message);
            }
        }

        public void Start()
        {
            if (_stopping || !Enabled || _process != null || !Paired) return;
            RetireLegacy();
            InstallScript();
            string py = FindPython(false);
            if (string.IsNullOrEmpty(py)) return;
            Process proc = new Process();
            proc.StartInfo = BuildStartInfo(py, new[] { "run" }, false);
            proc.EnableRaisingEvents = true;
            proc.Exited += delegate
            {
                PostUi(delegate
                {
                    if (_process != proc) return;
                    _process = null;
                    if (_stopping || !Enabled) return;
                    System.Windows.Forms.Timer retry = new System.Windows.Forms.Timer();
                    retry.Interval = 10000;
                    retry.Tick += delegate
                    {
                        retry.Stop();
                        retry.Dispose();
                        Start();
                    };
                    retry.Start();
                });
            };
            _process = proc;
            try { proc.Start(); } catch { _process = null; }
        }

        public void Stop(bool exiting)
        {
            if (exiting) _stopping = true;
            Process pairing = _pairing;
            _pairing = null;
            if (pairing != null)
            {
                try { if (!pairing.HasExited) pairing.Kill(); } catch { }
            }
            Process proc = _process;
            _process = null;
            if (proc != null)
            {
                try { if (!proc.HasExited) proc.Kill(); } catch { }
            }
        }

        public void Disable()
        {
            Enabled = false;
            Stop(false);
        }

        private void PostUi(Action action)
        {
            if (_ui != null) _ui.Post(delegate { action(); }, null);
            else action();
        }
    }

    internal sealed class Updater
    {
        private readonly HttpClient _http;
        private readonly Action<string, string> _tell;
        private bool _busy;

        public Updater(HttpClient http, Action<string, string> tell)
        {
            _http = http;
            _tell = tell;
        }

        public async void Start(Uri portal, string ticket)
        {
            if (_busy) return;
            _busy = true;
            _tell("working", "");
            string folder = Path.Combine(Path.GetTempPath(), "RemoteClaudeUpdate-" + Guid.NewGuid().ToString("N"));
            string reason = "";
            try
            {
                byte[] body = null;
                using (HttpResponseMessage resp = await _http.GetAsync(new Uri(portal, "/ext/enter?ticket=" + Uri.EscapeDataString(ticket))))
                {
                    if ((int)resp.StatusCode == 200) body = await resp.Content.ReadAsByteArrayAsync();
                }
                if (body == null || !Encoding.ASCII.GetString(body, 0, Math.Min(body.Length, 200)).StartsWith("@echo off\r\nrem Remote Claude installer"))
                {
                    reason = "The new version did not download. Check the network and try again.";
                }
                else
                {
                    Directory.CreateDirectory(folder);
                    string setup = Path.Combine(folder, "RemoteClaude-Setup.cmd");
                    string log = Path.Combine(folder, "log.txt");
                    File.WriteAllBytes(setup, body);
                    reason = await Task.Run(delegate { return Install(setup, log); });
                }
            }
            catch (Exception ex)
            {
                reason = ex.Message;
            }
            try { if (Directory.Exists(folder)) Directory.Delete(folder, true); } catch { }
            _busy = false;
            _tell("failed", reason);
        }

        // A successful setup closes this program before it ends, so coming back from here means that it did not work.
        private static string Install(string setup, string log)
        {
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = Environment.GetEnvironmentVariable("ComSpec") ?? "cmd.exe";
            psi.Arguments = "/d /c \"\"" + setup + "\" > \"" + log + "\" 2>&1\"";
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.EnvironmentVariables["RC_QUIET"] = "1";
            using (Process proc = Process.Start(psi))
            {
                proc.WaitForExit();
            }
            string last = "The setup stopped.";
            foreach (string line in File.ReadAllLines(log))
            {
                string text = line.Trim();
                if (text.Length > 0) last = text;
            }
            return last.Length > 300 ? last.Substring(0, 300) : last;
        }
    }

    internal static class Place
    {
        [StructLayout(LayoutKind.Sequential)]
        private struct Box { public int Left, Top, Right, Bottom; }

        [DllImport("user32.dll")]
        private static extern bool GetWindowRect(IntPtr hWnd, out Box box);

        [DllImport("user32.dll")]
        private static extern int MapWindowPoints(IntPtr from, IntPtr to, ref Box points, int count);

        [DllImport("user32.dll")]
        private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

        // Control.Bounds is what WinForms remembers, which may differ from where Windows really shows the control.
        public static void Fix(Control control, Rectangle want)
        {
            Box box;
            if (control == null || !control.IsHandleCreated || control.Parent == null || !GetWindowRect(control.Handle, out box)) return;
            MapWindowPoints(IntPtr.Zero, control.Parent.Handle, ref box, 2);
            if (Rectangle.FromLTRB(box.Left, box.Top, box.Right, box.Bottom) == want && control.Bounds == want) return;
            SetWindowPos(control.Handle, IntPtr.Zero, want.X, want.Y, want.Width, want.Height, 0x0014);
        }
    }

    internal sealed class MainForm : Form
    {
        private const int WM_HOTKEY = 0x0312;
        private const int WM_WINDOWPOSCHANGED = 0x0047;
        private const int WM_ACTIVATE = 0x0006;
        private const int HOTKEY_ID = 1;
        private const uint MOD_ALT = 0x0001;
        private const uint MOD_CONTROL = 0x0002;
        private const uint MOD_NOREPEAT = 0x4000;
        private const uint VK_SPACE = 0x20;

        [DllImport("user32.dll")]
        private static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);

        [DllImport("user32.dll")]
        private static extern bool UnregisterHotKey(IntPtr hWnd, int id);

        [DllImport("dwmapi.dll")]
        private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

        [DllImport("user32.dll")]
        private static extern bool IsIconic(IntPtr hWnd);

        [DllImport("user32.dll")]
        private static extern bool SetWindowPos(IntPtr hWnd, IntPtr after, int x, int y, int cx, int cy, uint flags);

        private const uint SWP_NOSIZE = 0x0001;
        private const uint SWP_NOMOVE = 0x0002;
        private const uint SWP_NOZORDER = 0x0004;
        private const uint SWP_NOACTIVATE = 0x0010;
        private const uint SWP_FRAMECHANGED = 0x0020;

        private static readonly HttpClient Http = CreateHttpClient();

        private readonly string _appDir;
        private readonly string _localDataDir;
        private readonly SessionStore _session;
        private readonly PrefsStore _prefs;
        private readonly AgentManager _agent;
        private readonly Updater _updater;
        private readonly string _build;
        private readonly List<Uri> _portals;
        private Uri _portal;
        private WebView2 _web;
        private Browser _browser;
        private NotifyIcon _tray;
        private ContextMenuStrip _trayMenu;
        private System.Windows.Forms.Timer _notifyTimer;
        private System.Windows.Forms.Timer _watchTimer;
        private System.Windows.Forms.Timer _signPollTimer;
        private DateTime _renewedAt = DateTime.MinValue;
        private double _noticedAt;
        private string _pendingNotificationHash = "/";
        private bool _broken;
        private bool _quitting;
        private bool _webReady;
        private FormBorderStyle _savedBorder = FormBorderStyle.Sizable;
        private FormWindowState _savedState = FormWindowState.Normal;
        private Icon _appIcon;

        private static HttpClient CreateHttpClient()
        {
            HttpClientHandler handler = new HttpClientHandler();
            handler.AllowAutoRedirect = false;
            HttpClient client = new HttpClient(handler);
            client.Timeout = TimeSpan.FromSeconds(15);
            return client;
        }

        public MainForm(EventWaitHandle showSignal)
        {
            _appDir = AppDomain.CurrentDomain.BaseDirectory;
            _localDataDir = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string rcDir = Path.Combine(_localDataDir, "RemoteClaude");
            Directory.CreateDirectory(rcDir);

            _session = new SessionStore(rcDir);
            _prefs = new PrefsStore(rcDir);
            _agent = new AgentManager(_appDir, _localDataDir, _prefs);
            _build = JsonUtil.GetString(JsonUtil.ReadFile(Path.Combine(_appDir, "app.json")), "build", "");
            _updater = new Updater(Http, delegate(string state, string text) { SafeInvoke(delegate { TellUpdate(state, text); }); });
            _portals = LoadPortals(Path.Combine(_appDir, "app.json"));
            _portal = PickSavedPortal();
            _noticedAt = DateTimeOffset.UtcNow.ToUnixTimeSeconds();

            Text = "Remote Claude";
            BackColor = Color.FromArgb(18, 18, 22);
            Width = Math.Max(640, _prefs.WinW);
            Height = Math.Max(480, _prefs.WinH);
            if (_prefs.WinX >= 0 && _prefs.WinY >= 0)
            {
                StartPosition = FormStartPosition.Manual;
                Location = new Point(_prefs.WinX, _prefs.WinY);
            }
            else
            {
                StartPosition = FormStartPosition.CenterScreen;
            }
            if (_prefs.Maximized) WindowState = FormWindowState.Maximized;

            string icoPath = Path.Combine(_appDir, "icon.ico");
            if (File.Exists(icoPath))
            {
                try { _appIcon = new Icon(icoPath); } catch { _appIcon = SystemIcons.Application; }
            }
            else
            {
                _appIcon = SystemIcons.Application;
            }
            Icon = _appIcon;

            _web = new WebView2();
            _web.Dock = DockStyle.Fill;
            _web.DefaultBackgroundColor = Color.FromArgb(18, 18, 22);
            Controls.Add(_web);

            SetupTray();

            Load += delegate { OnLoaded(); };
            FormClosing += OnFormClosing;
            ResizeEnd += delegate { SaveBounds(); };
            Move += delegate { if (WindowState == FormWindowState.Normal) SaveBounds(); };

            NetworkChange.NetworkAvailabilityChanged += delegate
            {
                SafeInvoke(delegate { VerifyAsync(); });
            };
            SystemEvents.PowerModeChanged += delegate(object s, PowerModeChangedEventArgs e)
            {
                if (e.Mode == PowerModes.Resume)
                {
                    SafeInvoke(delegate { VerifyAsync(); });
                }
            };

            Thread waitThread = new Thread(delegate()
            {
                while (!_quitting)
                {
                    if (showSignal.WaitOne(500) && !_quitting)
                    {
                        SafeInvoke(delegate { ShowWindow(); });
                    }
                }
            });
            waitThread.IsBackground = true;
            waitThread.Start();
        }

        private static void Forget(Task task) { }

        private void SafeInvoke(Action action)
        {
            if (!_quitting && IsHandleCreated && !IsDisposed)
            {
                try { BeginInvoke(action); } catch { }
            }
        }

        private void ApplyDarkTitleBar()
        {
            try
            {
                int one = 1;
                if (DwmSetWindowAttribute(Handle, 20, ref one, sizeof(int)) != 0)
                {
                    DwmSetWindowAttribute(Handle, 19, ref one, sizeof(int));
                }
                SetWindowPos(Handle, IntPtr.Zero, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED);
            }
            catch { }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            ApplyDarkTitleBar();
            try { RegisterHotKey(Handle, HOTKEY_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_SPACE); } catch { }
        }

        protected override void WndProc(ref Message m)
        {
            if (m.Msg == WM_HOTKEY && m.WParam.ToInt32() == HOTKEY_ID)
            {
                if (Visible && WindowState != FormWindowState.Minimized && Form.ActiveForm == this)
                {
                    Hide();
                }
                else
                {
                    ShowWindow();
                }
                return;
            }
            base.WndProc(ref m);
            if (m.Msg == WM_ACTIVATE && _browser != null)
            {
                int how = (int)(m.WParam.ToInt64() & 0xFFFF);
                _browser.Activate(how != 0, how == 2);
            }
            if (m.Msg != WM_WINDOWPOSCHANGED) return;
            if (IsIconic(Handle) || Marshal.ReadInt32(m.LParam, IntPtr.Size * 2) <= -30000) { _parked = true; return; }
            if (!_parked) return;
            _parked = false;
            SafeInvoke(Straighten);
            Forget(StraightenLater());
        }

        private bool _parked;

        private async Task StraightenLater()
        {
            await Task.Delay(250);
            SafeInvoke(Straighten);
        }

        // Windows keeps a minimized window at -32000. When another program restores it, WinForms can read that place halfway and leave the page 32000 pixels away, so the window looks empty.
        private void Straighten()
        {
            if (IsIconic(Handle)) return;
            Place.Fix(_web, ClientRectangle);
            if (_browser != null) _browser.Straighten();
        }

        private List<Uri> LoadPortals(string appJsonPath)
        {
            List<Uri> found = new List<Uri>();
            Dictionary<string, object> cfg = JsonUtil.ReadFile(appJsonPath);
            string main = JsonUtil.GetString(cfg, "portal", "");
            TryAddUri(found, main);
            object altsObj;
            if (cfg.TryGetValue("alternates", out altsObj) && altsObj is object[])
            {
                foreach (object item in (object[])altsObj)
                {
                    if (item is string) TryAddUri(found, (string)item);
                }
            }
            else if (cfg.TryGetValue("alternates", out altsObj) && altsObj is System.Collections.ArrayList)
            {
                foreach (object item in (System.Collections.ArrayList)altsObj)
                {
                    if (item is string) TryAddUri(found, (string)item);
                }
            }
            if (found.Count == 0) found.Add(new Uri("https://localhost"));
            return found;
        }

        private static void TryAddUri(List<Uri> list, string raw)
        {
            if (string.IsNullOrEmpty(raw)) return;
            Uri u;
            if (Uri.TryCreate(raw.Trim(), UriKind.Absolute, out u) && !string.IsNullOrEmpty(u.Host))
            {
                foreach (Uri existing in list)
                {
                    if (string.Equals(existing.Host, u.Host, StringComparison.OrdinalIgnoreCase)) return;
                }
                list.Add(u);
            }
        }

        private Uri PickSavedPortal()
        {
            string saved = _prefs.Portal;
            if (!string.IsNullOrEmpty(saved))
            {
                foreach (Uri u in _portals)
                {
                    if (string.Equals(u.Host, saved, StringComparison.OrdinalIgnoreCase) ||
                        string.Equals(u.AbsoluteUri.TrimEnd('/'), saved.TrimEnd('/'), StringComparison.OrdinalIgnoreCase))
                    {
                        return u;
                    }
                }
            }
            return _portals[0];
        }

        private async void OnLoaded()
        {
            try
            {
                string emulated = Path.Combine(_appDir, "win-x64");
                if (Environment.GetEnvironmentVariable("PROCESSOR_ARCHITECTURE") == "AMD64" && File.Exists(Path.Combine(emulated, "WebView2Loader.dll")))
                {
                    CoreWebView2Environment.SetLoaderDllFolderPath(emulated);
                }
                string wvData = Path.Combine(_localDataDir, "RemoteClaude", "WebView2");
                CoreWebView2Environment env = await CoreWebView2Environment.CreateAsync(null, wvData, null);
                await _web.EnsureCoreWebView2Async(env);
                _webReady = true;

                CoreWebView2Settings settings = _web.CoreWebView2.Settings;
                settings.UserAgent = settings.UserAgent + " RemoteClaudeWin/" + (_build.Length > 0 ? _build : "local");
                settings.IsSwipeNavigationEnabled = false;
                settings.IsPinchZoomEnabled = true;
                settings.AreDefaultContextMenusEnabled = true;

                _web.CoreWebView2.NavigationStarting += OnNavigationStarting;
                _web.CoreWebView2.WebMessageReceived += OnWebMessage;
                _web.CoreWebView2.NavigationCompleted += OnNavigationCompleted;
                _web.CoreWebView2.NewWindowRequested += OnNewWindowRequested;
                _web.CoreWebView2.PermissionRequested += OnPermissionRequested;
                _web.CoreWebView2.DownloadStarting += OnDownloadStarting;
                _web.CoreWebView2.ContainsFullScreenElementChanged += OnFullScreenChanged;
                await _web.CoreWebView2.AddScriptToExecuteOnDocumentCreatedAsync("if (window === top) window.portalBrowser = 1");
                _browser = new Browser(this, _web, env, delegate { return _portal; }, settings.UserAgent, Path.Combine(_localDataDir, "RemoteClaude"), OnDownloadStarting);
                ShowStatusPage("Remote Claude", "Connecting to the portal...", "");
            }
            catch (Exception ex)
            {
                MessageBox.Show(
                    this,
                    "WebView2 failed to initialize: " + ex.Message + "\nInstall Microsoft Edge WebView2 Runtime and restart Remote Claude.",
                    "Remote Claude",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
                return;
            }

            _notifyTimer = new System.Windows.Forms.Timer();
            _notifyTimer.Interval = 10000;
            _notifyTimer.Tick += delegate { CheckNotificationsAsync(); };
            _notifyTimer.Start();

            _watchTimer = new System.Windows.Forms.Timer();
            _watchTimer.Interval = 20000;
            _watchTimer.Tick += delegate { VerifyAsync(); };
            _watchTimer.Start();

            _agent.Start();
            await ChoosePortalAsync();
            await EnterAsync();
        }

        private void OnWebMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
        {
            Uri source;
            if (!Uri.TryCreate(e.Source, UriKind.Absolute, out source)) return;
            if (source.Scheme != _portal.Scheme || !string.Equals(source.Host, _portal.Host, StringComparison.OrdinalIgnoreCase)) return;
            Dictionary<string, object> body = JsonUtil.Parse(e.WebMessageAsJson);
            if (JsonUtil.GetString(body, "do", "") == "browser" && _browser != null) { _browser.Take(body); return; }
            if (JsonUtil.GetString(body, "do", "") != "update") return;
            string ticket = JsonUtil.GetString(body, "ticket", "");
            if (ticket.Length > 0) _updater.Start(_portal, ticket);
        }

        private void TellUpdate(string state, string text)
        {
            if (!_webReady || !OnPortal) return;
            Dictionary<string, object> detail = new Dictionary<string, object>();
            detail["state"] = state;
            detail["text"] = text;
            string json = new JavaScriptSerializer().Serialize(detail);
            Forget(_web.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new CustomEvent('portal-app-update', {detail: " + json + "}))"));
        }

        private void SetupTray()
        {
            _trayMenu = new ContextMenuStrip();
            _trayMenu.Opening += delegate { RebuildTrayMenu(); };
            _tray = new NotifyIcon();
            _tray.Icon = _appIcon;
            _tray.Text = "Remote Claude";
            _tray.ContextMenuStrip = _trayMenu;
            _tray.Visible = true;
            _tray.MouseClick += delegate(object s, MouseEventArgs e)
            {
                if (e.Button == MouseButtons.Left) ShowWindow();
            };
            _tray.BalloonTipClicked += delegate
            {
                ShowWindow();
                if (_webReady && OnPortal && !string.IsNullOrEmpty(_pendingNotificationHash) && _pendingNotificationHash.StartsWith("/#"))
                {
                    string h = _pendingNotificationHash.Substring(1);
                    JavaScriptSerializer js = new JavaScriptSerializer();
                    Forget(_web.CoreWebView2.ExecuteScriptAsync("location.hash = " + js.Serialize(h)));
                }
            };
        }

        private void RebuildTrayMenu()
        {
            _trayMenu.Items.Clear();

            ToolStripMenuItem openItem = new ToolStripMenuItem("Open Remote Claude (Ctrl+Alt+Space)");
            openItem.Click += delegate { ShowWindow(); };
            _trayMenu.Items.Add(openItem);
            _trayMenu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem stateItem = new ToolStripMenuItem("Computer control: " + _agent.State);
            stateItem.Enabled = false;
            _trayMenu.Items.Add(stateItem);

            ToolStripMenuItem controlItem = new ToolStripMenuItem("Let Claude use this PC");
            controlItem.Checked = _agent.Enabled;
            controlItem.Click += delegate { ToggleAgent(); };
            _trayMenu.Items.Add(controlItem);

            if (_agent.Enabled)
            {
                ToolStripMenuItem pauseItem = new ToolStripMenuItem(_agent.Paused ? "Resume Claude on this PC" : "Pause Claude on this PC");
                pauseItem.Click += delegate { _agent.Command(_agent.Paused ? "resume" : "pause"); };
                _trayMenu.Items.Add(pauseItem);

                ToolStripMenuItem settingsItem = new ToolStripMenuItem("Computer settings...");
                settingsItem.Click += delegate { _agent.Command("settings"); };
                _trayMenu.Items.Add(settingsItem);
            }

            _trayMenu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem loginItem = new ToolStripMenuItem("Open at login");
            loginItem.Checked = IsLoginAutostartOn();
            loginItem.Click += delegate { ToggleLoginAutostart(); };
            _trayMenu.Items.Add(loginItem);

            ToolStripMenuItem updateItem = new ToolStripMenuItem("Check for updates...");
            updateItem.Click += delegate
            {
                ShowWindow();
                if (_webReady && OnPortal) Forget(_web.CoreWebView2.ExecuteScriptAsync("window.dispatchEvent(new Event('portal-app-check'))"));
            };
            _trayMenu.Items.Add(updateItem);

            ToolStripMenuItem reloadItem = new ToolStripMenuItem("Reload");
            reloadItem.Click += delegate { ReloadPortal(); };
            _trayMenu.Items.Add(reloadItem);

            ToolStripMenuItem zoomInItem = new ToolStripMenuItem("Zoom In");
            zoomInItem.Click += delegate { if (_webReady) _web.ZoomFactor = Math.Min(2.0, _web.ZoomFactor + 0.1); };
            _trayMenu.Items.Add(zoomInItem);

            ToolStripMenuItem zoomOutItem = new ToolStripMenuItem("Zoom Out");
            zoomOutItem.Click += delegate { if (_webReady) _web.ZoomFactor = Math.Max(0.6, _web.ZoomFactor - 0.1); };
            _trayMenu.Items.Add(zoomOutItem);

            ToolStripMenuItem zoomResetItem = new ToolStripMenuItem("Actual Size");
            zoomResetItem.Click += delegate { if (_webReady) _web.ZoomFactor = 1.0; };
            _trayMenu.Items.Add(zoomResetItem);

            _trayMenu.Items.Add(new ToolStripSeparator());

            ToolStripMenuItem signOutItem = new ToolStripMenuItem("Sign out");
            signOutItem.Click += delegate { SignOutAsync(); };
            _trayMenu.Items.Add(signOutItem);

            ToolStripMenuItem quitItem = new ToolStripMenuItem("Quit");
            quitItem.Click += delegate { QuitApp(); };
            _trayMenu.Items.Add(quitItem);
        }

        private bool IsLoginAutostartOn()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.OpenSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run", false))
                {
                    return key != null && key.GetValue("RemoteClaude") != null;
                }
            }
            catch { return false; }
        }

        private void ToggleLoginAutostart()
        {
            try
            {
                using (RegistryKey key = Registry.CurrentUser.CreateSubKey(@"Software\Microsoft\Windows\CurrentVersion\Run"))
                {
                    if (key == null) return;
                    if (IsLoginAutostartOn())
                    {
                        key.DeleteValue("RemoteClaude", false);
                    }
                    else
                    {
                        string exe = Path.Combine(_appDir, "RemoteClaude.exe");
                        key.SetValue("RemoteClaude", "\"" + exe + "\"", RegistryValueKind.String);
                    }
                }
            }
            catch { }
        }

        private void ShowWindow()
        {
            if (!Visible) Show();
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            BringToFront();
            Activate();
        }

        private void SaveBounds()
        {
            _prefs.Maximized = WindowState == FormWindowState.Maximized;
            if (WindowState == FormWindowState.Normal)
            {
                _prefs.WinX = Location.X;
                _prefs.WinY = Location.Y;
                _prefs.WinW = Width;
                _prefs.WinH = Height;
            }
            _prefs.Save();
        }

        private void OnFormClosing(object sender, FormClosingEventArgs e)
        {
            SaveBounds();
            if (e.CloseReason == CloseReason.UserClosing && !_quitting)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            QuitAppCleanup();
        }

        private void QuitAppCleanup()
        {
            _quitting = true;
            try { UnregisterHotKey(Handle, HOTKEY_ID); } catch { }
            if (_notifyTimer != null) _notifyTimer.Stop();
            if (_watchTimer != null) _watchTimer.Stop();
            if (_signPollTimer != null) _signPollTimer.Stop();
            _agent.Stop(true);
            if (_tray != null)
            {
                _tray.Visible = false;
                _tray.Dispose();
                _tray = null;
            }
        }

        private void QuitApp()
        {
            QuitAppCleanup();
            Application.Exit();
        }

        private bool OnPortal
        {
            get
            {
                if (!_webReady || _web.Source == null) return false;
                return string.Equals(_web.Source.Host, _portal.Host, StringComparison.OrdinalIgnoreCase);
            }
        }

        private static async Task<bool> ProbeAsync(Uri address)
        {
            try
            {
                using (CancellationTokenSource cts = new CancellationTokenSource(4000))
                {
                    HttpRequestMessage req = new HttpRequestMessage(HttpMethod.Get, new Uri(address, "/api/health"));
                    req.Headers.TryAddWithoutValidation("Sec-Fetch-Dest", "empty");
                    using (HttpResponseMessage resp = await Http.SendAsync(req, cts.Token))
                    {
                        int code = (int)resp.StatusCode;
                        return code > 0 && code < 500;
                    }
                }
            }
            catch { return false; }
        }

        private async Task<bool> ChoosePortalAsync()
        {
            if (await ProbeAsync(_portal)) return false;
            foreach (Uri alt in _portals)
            {
                if (string.Equals(alt.Host, _portal.Host, StringComparison.OrdinalIgnoreCase)) continue;
                if (await ProbeAsync(alt))
                {
                    _portal = alt;
                    _prefs.Portal = alt.Host;
                    return true;
                }
            }
            return false;
        }

        private async void VerifyAsync()
        {
            if (_quitting || _session.Token == null || !_webReady) return;
            bool switched = await ChoosePortalAsync();
            if (switched || (_broken && !OnPortal && await ProbeAsync(_portal)))
            {
                _broken = false;
                await EnterAsync();
            }
        }

        private async Task<KeyValuePair<int, Dictionary<string, object>>> PostJsonAsync(string path, Dictionary<string, object> body)
        {
            try
            {
                JavaScriptSerializer js = new JavaScriptSerializer();
                string payload = js.Serialize(body);
                HttpRequestMessage req = new HttpRequestMessage(HttpMethod.Post, new Uri(_portal, path));
                req.Content = new StringContent(payload, Encoding.UTF8, "application/json");
                using (HttpResponseMessage resp = await Http.SendAsync(req))
                {
                    string text = await resp.Content.ReadAsStringAsync();
                    return new KeyValuePair<int, Dictionary<string, object>>((int)resp.StatusCode, JsonUtil.Parse(text));
                }
            }
            catch
            {
                return new KeyValuePair<int, Dictionary<string, object>>(0, new Dictionary<string, object>());
            }
        }

        private void ShowStatusPage(string title, string text, string buttonLabel)
        {
            if (!_webReady) return;
            string btn = string.IsNullOrEmpty(buttonLabel)
                ? ""
                : "<a href=\"remoteclaude://signin\">" + WebUtility.HtmlEncode(buttonLabel) + "</a>";
            string html =
                "<!doctype html><html><head><meta charset='utf-8'><style>" +
                "body{font:15px/1.55 'Segoe UI',system-ui,sans-serif;background:#121216;color:#ececf1;display:flex;flex-direction:column;align-items:center;justify-content:center;height:90vh;margin:0;text-align:center;padding:0 24px}" +
                "h1{font-size:22px;font-weight:600;margin:0 0 8px}p{max-width:440px;color:#a0a4b0;margin:0 0 18px}" +
                "a{padding:10px 22px;border:1px solid #3f424e;border-radius:10px;color:#fff;background:#23252d;text-decoration:none;font-weight:500}" +
                "a:hover{background:#2e313c}" +
                "</style></head><body><h1>" + WebUtility.HtmlEncode(title) + "</h1><p>" + WebUtility.HtmlEncode(text) + "</p>" + btn + "</body></html>";
            _web.CoreWebView2.NavigateToString(html);
        }

        private async Task EnterAsync()
        {
            if (!_webReady) return;
            string token = _session.Token;
            if (string.IsNullOrEmpty(token))
            {
                ShowStatusPage("Remote Claude", "Sign in once in your browser. This app then stays signed in.", "Sign in");
                return;
            }
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["token"] = token;
            KeyValuePair<int, Dictionary<string, object>> res = await PostJsonAsync("/ext/ticket", body);
            string ticket = JsonUtil.GetString(res.Value, "ticket", "");
            if (!string.IsNullOrEmpty(ticket))
            {
                _broken = false;
                Uri target = new Uri(_portal, "/ext/enter?ticket=" + Uri.EscapeDataString(ticket));
                _web.CoreWebView2.Navigate(target.AbsoluteUri);
            }
            else if (res.Key == 401)
            {
                _session.Clear();
                await EnterAsync();
            }
            else
            {
                _broken = true;
                ShowStatusPage("No connection", "Could not reach the portal. The app will keep trying.", "Try again");
            }
        }

        private async void SignInAsync()
        {
            if (_session.Token != null)
            {
                await EnterAsync();
                return;
            }
            if (_signPollTimer != null)
            {
                _signPollTimer.Stop();
                _signPollTimer.Dispose();
                _signPollTimer = null;
            }
            await ChoosePortalAsync();

            Dictionary<string, object> body = new Dictionary<string, object>();
            body["label"] = "Windows app " + Environment.MachineName;
            body["kind"] = "app";
            KeyValuePair<int, Dictionary<string, object>> res = await PostJsonAsync("/ext/device", body);
            string device = JsonUtil.GetString(res.Value, "device_code", "");
            string code = JsonUtil.GetString(res.Value, "user_code", "");
            string uri = JsonUtil.GetString(res.Value, "verification_uri", "");
            if (string.IsNullOrEmpty(device) || string.IsNullOrEmpty(code) || string.IsNullOrEmpty(uri))
            {
                string reason = res.Key == 0 ? "The portal did not answer. Check the network." : "The portal refused with code " + res.Key + ".";
                ShowStatusPage("Sign in did not start", reason, "Try again");
                return;
            }

            string sep = uri.Contains("?") ? "&" : "?";
            string link = uri + sep + "code=" + Uri.EscapeDataString(code);
            try { Process.Start(new ProcessStartInfo(link) { UseShellExecute = true }); } catch { }
            ShowStatusPage("Approve in your browser", "Check that the page shows the code " + code + ", then press Approve.", "Start again");

            _signPollTimer = new System.Windows.Forms.Timer();
            _signPollTimer.Interval = 3000;
            _signPollTimer.Tick += async delegate
            {
                Dictionary<string, object> pollBody = new Dictionary<string, object>();
                pollBody["device_code"] = device;
                KeyValuePair<int, Dictionary<string, object>> poll = await PostJsonAsync("/ext/poll", pollBody);
                if (_signPollTimer == null) return;
                string tok = JsonUtil.GetString(poll.Value, "token", "");
                if (!string.IsNullOrEmpty(tok))
                {
                    _signPollTimer.Stop();
                    _signPollTimer.Dispose();
                    _signPollTimer = null;
                    _session.Save(tok);
                    ShowWindow();
                    await EnterAsync();
                }
                else if (JsonUtil.GetString(poll.Value, "status", "") == "expired")
                {
                    _signPollTimer.Stop();
                    _signPollTimer.Dispose();
                    _signPollTimer = null;
                    ShowStatusPage("The code expired", "Start again to get a new one.", "Sign in");
                }
            };
            _signPollTimer.Start();
        }

        private async void SignOutAsync()
        {
            if (_signPollTimer != null)
            {
                _signPollTimer.Stop();
                _signPollTimer.Dispose();
                _signPollTimer = null;
            }
            string token = _session.Token;
            if (!string.IsNullOrEmpty(token))
            {
                Dictionary<string, object> body = new Dictionary<string, object>();
                body["token"] = token;
                await PostJsonAsync("/ext/revoke", body);
            }
            _session.Clear();
            if (_webReady)
            {
                try { _web.CoreWebView2.CookieManager.DeleteAllCookies(); } catch { }
                if (_browser != null) _browser.Clear();
                await EnterAsync();
            }
        }

        private void ReloadPortal()
        {
            if (!_webReady) return;
            if (OnPortal) _web.CoreWebView2.Reload();
            else { Forget(EnterAsync()); }
        }

        private void ToggleAgent()
        {
            if (_agent.Enabled)
            {
                _agent.Disable();
                return;
            }
            ShowWindow();
            DialogResult ans = MessageBox.Show(
                this,
                "Let Claude see the screen, find UI elements by name, use the mouse and keyboard, run commands and edit files on this PC?\n\nOnly your own chats can use it. You can pause or switch it off here at any time.",
                "Remote Claude",
                MessageBoxButtons.OKCancel,
                MessageBoxIcon.Question);
            if (ans != DialogResult.OK) return;
            _agent.Enable(
                _portal.AbsoluteUri.TrimEnd('/'),
                delegate(string approveUrl) { if (_webReady) _web.CoreWebView2.Navigate(approveUrl); },
                delegate { Forget(EnterAsync()); },
                delegate(string err) { MessageBox.Show(this, err, "Remote Claude", MessageBoxButtons.OK, MessageBoxIcon.Warning); });
        }

        private async void CheckNotificationsAsync()
        {
            if (_quitting || !_webReady || !OnPortal) return;
            try
            {
                string raw = await _web.CoreWebView2.ExecuteScriptAsync(
                    "(async function(){ try { var r = await fetch('/api/prefs/notifications/latest'); return r.ok ? JSON.stringify((await r.json()).message) : 'null'; } catch(e){ return 'null'; } })()");
                if (string.IsNullOrEmpty(raw) || raw == "null") return;
                JavaScriptSerializer js = new JavaScriptSerializer();
                string innerJson = js.DeserializeObject(raw) as string;
                if (string.IsNullOrEmpty(innerJson) || innerJson == "null") return;
                Dictionary<string, object> msg = JsonUtil.Parse(innerJson);
                double at = JsonUtil.GetDouble(msg, "at", 0);
                if (at <= _noticedAt) return;
                _noticedAt = at;
                string title = JsonUtil.GetString(msg, "title", "Claude");
                string body = JsonUtil.GetString(msg, "body", "");
                _pendingNotificationHash = JsonUtil.GetString(msg, "url", "/");
                if (_tray != null) _tray.ShowBalloonTip(5000, title, string.IsNullOrEmpty(body) ? title : body, ToolTipIcon.Info);
            }
            catch { }
        }

        private void OnNavigationStarting(object sender, CoreWebView2NavigationStartingEventArgs e)
        {
            Uri url;
            if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out url)) return;
            if (url.Scheme == "remoteclaude")
            {
                e.Cancel = true;
                SignInAsync();
                return;
            }
            if (url.Scheme == "about" || url.Scheme == "blob" || url.Scheme == "data") return;

            if (string.Equals(url.Host, _portal.Host, StringComparison.OrdinalIgnoreCase) && url.Port == _portal.Port)
            {
                if (url.AbsolutePath == "/oauth2/sign_out")
                {
                    e.Cancel = true;
                    SignOutAsync();
                    return;
                }
                if (url.AbsolutePath.StartsWith("/oauth2/", StringComparison.Ordinal))
                {
                    e.Cancel = true;
                    if ((DateTime.UtcNow - _renewedAt).TotalSeconds < 20)
                    {
                        ShowStatusPage("Sign in again", "The session could not be renewed.", "Try again");
                        return;
                    }
                    _renewedAt = DateTime.UtcNow;
                    Forget(EnterAsync());
                    return;
                }
                return;
            }

            foreach (Uri alt in _portals)
            {
                if (string.Equals(alt.Host, url.Host, StringComparison.OrdinalIgnoreCase) &&
                    string.Equals(alt.Scheme, url.Scheme, StringComparison.OrdinalIgnoreCase))
                {
                    e.Cancel = true;
                    _portal = alt;
                    _prefs.Portal = alt.Host;
                    Forget(EnterAsync());
                    return;
                }
            }

            if (url.Scheme == "http" || url.Scheme == "https" || url.Scheme == "mailto")
            {
                e.Cancel = true;
                try { Process.Start(new ProcessStartInfo(url.AbsoluteUri) { UseShellExecute = true }); } catch { }
            }
        }

        private void OnNavigationCompleted(object sender, CoreWebView2NavigationCompletedEventArgs e)
        {
            if (!e.IsSuccess)
            {
                if (OnPortal)
                {
                    _broken = true;
                    VerifyAsync();
                }
                return;
            }
            if (OnPortal && _browser != null) WarmBrowserAsync();
            if (OnPortal && _web.Source != null &&
                !_web.Source.AbsolutePath.StartsWith("/oauth2/", StringComparison.Ordinal) &&
                !_web.Source.AbsolutePath.StartsWith("/ext/", StringComparison.Ordinal) &&
                _session.Token != null &&
                !_prefs.PromptedControl &&
                !_agent.Enabled)
            {
                _prefs.PromptedControl = true;
                _prefs.Save();
                BeginInvoke((Action)delegate { ToggleAgent(); });
            }
        }

        private async void WarmBrowserAsync()
        {
            await Task.Delay(3000);
            if (!_quitting && OnPortal) _browser.Warm();
        }

        private void OnNewWindowRequested(object sender, CoreWebView2NewWindowRequestedEventArgs e)
        {
            Uri url;
            if (!Uri.TryCreate(e.Uri, UriKind.Absolute, out url)) return;
            e.Handled = true;
            if (string.Equals(url.Host, _portal.Host, StringComparison.OrdinalIgnoreCase))
            {
                _web.CoreWebView2.Navigate(url.AbsoluteUri);
                return;
            }
            if (url.Scheme == "http" || url.Scheme == "https" || url.Scheme == "mailto")
            {
                try { Process.Start(new ProcessStartInfo(url.AbsoluteUri) { UseShellExecute = true }); } catch { }
            }
        }

        private void OnPermissionRequested(object sender, CoreWebView2PermissionRequestedEventArgs e)
        {
            Uri origin;
            bool trusted = Uri.TryCreate(e.Uri, UriKind.Absolute, out origin) &&
                _portals.Exists(delegate(Uri p) { return string.Equals(p.Host, origin.Host, StringComparison.OrdinalIgnoreCase); });
            if (trusted && (e.PermissionKind == CoreWebView2PermissionKind.Microphone ||
                            e.PermissionKind == CoreWebView2PermissionKind.Camera ||
                            e.PermissionKind == CoreWebView2PermissionKind.ClipboardRead ||
                            e.PermissionKind == CoreWebView2PermissionKind.Notifications))
            {
                e.State = CoreWebView2PermissionState.Allow;
            }
            else
            {
                e.State = CoreWebView2PermissionState.Deny;
            }
        }

        private void OnDownloadStarting(object sender, CoreWebView2DownloadStartingEventArgs e)
        {
            string downloads = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), "Downloads");
            Directory.CreateDirectory(downloads);
            string rawName = Path.GetFileName(e.ResultFilePath ?? "download");
            if (string.IsNullOrEmpty(rawName)) rawName = "download";
            string stem = Path.GetFileNameWithoutExtension(rawName);
            string ext = Path.GetExtension(rawName);
            string target = Path.Combine(downloads, rawName);
            int n = 2;
            while (File.Exists(target))
            {
                target = Path.Combine(downloads, stem + " (" + n + ")" + ext);
                n++;
            }
            e.ResultFilePath = target;
            e.Handled = true;
            e.DownloadOperation.StateChanged += delegate
            {
                if (e.DownloadOperation.State == CoreWebView2DownloadState.Completed && _tray != null)
                {
                    _tray.ShowBalloonTip(3000, "Remote Claude", "Saved: " + Path.GetFileName(target), ToolTipIcon.Info);
                }
            };
        }

        private void OnFullScreenChanged(object sender, object e)
        {
            if (!_webReady) return;
            if (_web.CoreWebView2.ContainsFullScreenElement)
            {
                _savedBorder = FormBorderStyle;
                _savedState = WindowState;
                FormBorderStyle = FormBorderStyle.None;
                WindowState = FormWindowState.Maximized;
            }
            else
            {
                FormBorderStyle = _savedBorder;
                WindowState = _savedState;
            }
        }
    }

    internal static class Program
    {
        [STAThread]
        private static void Main()
        {
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;

            bool created;
            using (Mutex mutex = new Mutex(true, @"Local\RemoteClaudeWinApp", out created))
            {
                EventWaitHandle showSignal = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\RemoteClaudeWinAppShow");
                if (!created)
                {
                    showSignal.Set();
                    return;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                Application.Run(new MainForm(showSignal));
            }
        }
    }
}
