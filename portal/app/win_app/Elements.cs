using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;

namespace RemoteClaudeElements
{
    internal static class Program
    {
        [DllImport("user32.dll")]
        private static extern IntPtr GetForegroundWindow();

        [DllImport("user32.dll")]
        private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr value);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        private const int SM_XVIRTUALSCREEN = 76;
        private const int SM_YVIRTUALSCREEN = 77;
        private const int SM_CXVIRTUALSCREEN = 78;
        private const int SM_CYVIRTUALSCREEN = 79;

        [DllImport("user32.dll")]
        private static extern int GetSystemMetrics(int nIndex);

        private static void EnableDpiAwareness()
        {
            try
            {
                if (!SetProcessDpiAwarenessContext((IntPtr)(-4)))
                {
                    SetProcessDPIAware();
                }
            }
            catch
            {
                try { SetProcessDPIAware(); } catch { }
            }
        }

        private static readonly HashSet<string> InteractiveTypes = new HashSet<string>(StringComparer.Ordinal)
        {
            "Button", "Edit", "Document", "CheckBox", "RadioButton", "ComboBox",
            "MenuItem", "TabItem", "Hyperlink", "ListItem", "TreeItem", "Slider",
            "DataItem", "SplitButton"
        };

        private static string CleanLabel(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return "";
            string collapsed = string.Join(" ", raw.Split(new[] { '\r', '\n', '\t' }, StringSplitOptions.RemoveEmptyEntries)).Trim();
            return collapsed.Length > 80 ? collapsed.Substring(0, 80) : collapsed;
        }

        private static string TryReadValue(AutomationElement el)
        {
            try
            {
                object pat;
                if (el.TryGetCurrentPattern(ValuePattern.Pattern, out pat))
                {
                    ValuePattern vp = pat as ValuePattern;
                    if (vp != null) return vp.Current.Value ?? "";
                }
            }
            catch { }
            return "";
        }

        [STAThread]
        private static int Main()
        {
            EnableDpiAwareness();
            IntPtr hwnd = GetForegroundWindow();
            if (hwnd == IntPtr.Zero) return 1;

            string appName = "";
            uint pid;
            GetWindowThreadProcessId(hwnd, out pid);
            if (pid != 0)
            {
                try { appName = Process.GetProcessById((int)pid).ProcessName; } catch { }
            }

            AutomationElement root;
            try
            {
                root = AutomationElement.FromHandle(hwnd);
            }
            catch
            {
                return 1;
            }
            if (root == null) return 1;

            string title = "";
            try { title = root.Current.Name ?? ""; } catch { }

            int screenW = GetSystemMetrics(SM_CXVIRTUALSCREEN);
            int screenH = GetSystemMetrics(SM_CYVIRTUALSCREEN);
            Rect screen = new Rect(
                GetSystemMetrics(SM_XVIRTUALSCREEN),
                GetSystemMetrics(SM_YVIRTUALSCREEN),
                screenW > 0 ? screenW : 65536,
                screenH > 0 ? screenH : 65536);

            List<Dictionary<string, object>> found = new List<Dictionary<string, object>>();
            Queue<AutomationElement> queue = new Queue<AutomationElement>();
            queue.Enqueue(root);

            TreeWalker walker = TreeWalker.ControlViewWalker;
            Stopwatch sw = Stopwatch.StartNew();
            int seen = 0;

            while (queue.Count > 0 && seen < 4000 && found.Count < 250 && sw.ElapsedMilliseconds < 5000)
            {
                AutomationElement el = queue.Dequeue();
                seen++;

                try
                {
                    AutomationElement.AutomationElementInformation info = el.Current;
                    if (!info.IsOffscreen)
                    {
                        string role = info.ControlType != null ? (info.ControlType.ProgrammaticName ?? "").Replace("ControlType.", "") : "";
                        bool secure = info.IsPassword;
                        string label = CleanLabel(info.Name);
                        if (string.IsNullOrEmpty(label) && !secure)
                        {
                            label = CleanLabel(TryReadValue(el));
                        }
                        if (string.IsNullOrEmpty(label))
                        {
                            label = CleanLabel(info.HelpText);
                        }

                        if (InteractiveTypes.Contains(role) || (role == "Text" && !string.IsNullOrEmpty(label)))
                        {
                            Rect box = info.BoundingRectangle;
                            if (!box.IsEmpty &&
                                !double.IsNaN(box.X) && !double.IsNaN(box.Y) &&
                                !double.IsNaN(box.Width) && !double.IsNaN(box.Height) &&
                                !double.IsInfinity(box.X) && !double.IsInfinity(box.Y) &&
                                !double.IsInfinity(box.Width) && !double.IsInfinity(box.Height) &&
                                box.Width > 2 && box.Height > 2 &&
                                screen.IntersectsWith(box))
                            {
                                Dictionary<string, object> item = new Dictionary<string, object>();
                                item["role"] = role;
                                item["label"] = secure ? "password field" : label;
                                item["x"] = Math.Round(box.X + box.Width / 2.0, 1);
                                item["y"] = Math.Round(box.Y + box.Height / 2.0, 1);
                                item["w"] = Math.Round(box.Width, 1);
                                item["h"] = Math.Round(box.Height, 1);
                                found.Add(item);
                            }
                        }

                        AutomationElement child = walker.GetFirstChild(el);
                        while (child != null && queue.Count + seen < 4500)
                        {
                            queue.Enqueue(child);
                            child = walker.GetNextSibling(child);
                        }
                    }
                }
                catch { }
            }

            Dictionary<string, object> output = new Dictionary<string, object>();
            output["app"] = appName;
            output["window"] = title;
            output["elements"] = found;

            JavaScriptSerializer js = new JavaScriptSerializer();
            js.MaxJsonLength = int.MaxValue;
            byte[] bytes = Encoding.UTF8.GetBytes(js.Serialize(output));
            using (Stream stdout = Console.OpenStandardOutput())
            {
                stdout.Write(bytes, 0, bytes.Length);
            }
            return 0;
        }
    }
}
