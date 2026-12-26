// The cockpit lives in its own UI process. No access to Python objects or ambient browser state.
using System;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.Net;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

[assembly: System.Reflection.AssemblyTitle("Jarvis Console")]
[assembly: System.Reflection.AssemblyProduct("Jarvis OS")]

internal sealed class Cockpit : Form
{
    private const int Reused = 10, Dismissed = 11, NoRuntime = 20, InitFailed = 21, Unavailable = 22;
    private readonly Uri origin;
    private readonly string profile;
    private readonly bool connect;
    private readonly WebView2 view;
    private readonly EventWaitHandle loaded, receipt;
    private readonly System.Windows.Forms.Timer deadline = new System.Windows.Forms.Timer { Interval = 18000 };
    private bool navigated;
    // Closing the loading screen is a user decision. Do not offer browser repair.
    private int result = Dismissed;

    [DllImport("user32.dll")]
    private static extern bool SetProcessDpiAwarenessContext(IntPtr context);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            if (args.Length != 9) return InitFailed;
            var port = UInt16.Parse(args[0], CultureInfo.InvariantCulture);
            if (port == 0) return InitFailed;
            string id = @"Local\Jarvis.Console." + Guid.ParseExact(args[1], "N").ToString("N");
            bool connect = args[2] == "connect";
            string signal = @"Local\Jarvis.Start." + Guid.ParseExact(args[3], "N").ToString("N");
            bool first;
            using (var receipt = EventWaitHandle.OpenExisting(signal))
            using (var singleton = new Mutex(true, id, out first))
            using (var loaded = new EventWaitHandle(false, EventResetMode.ManualReset, id + ".loaded"))
            using (var show = new EventWaitHandle(false, EventResetMode.AutoReset, id + ".show"))
            using (var setup = new EventWaitHandle(false, EventResetMode.AutoReset, id + ".setup"))
            {
                if (!first)
                {
                    if (!loaded.WaitOne(18000)) return Unavailable;
                    (connect ? setup : show).Set();
                    return Reused;
                }
                loaded.Reset();
                try
                {
                    if (String.IsNullOrEmpty(CoreWebView2Environment.GetAvailableBrowserVersionString()))
                        return NoRuntime;
                }
                catch (WebView2RuntimeNotFoundException) { return NoRuntime; }
                // Preflight uses the same SDK and loader as the window.
                if (args[2] == "check") return 0;
                try { SetProcessDpiAwarenessContext(new IntPtr(-4)); }
                catch (EntryPointNotFoundException) { SetProcessDPIAware(); }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                var home = new Uri("http://127.0.0.1:" + port + "/");
                using (var form = new Cockpit(home, args, loaded, receipt))
                {
                    var raise = form.Watch(show, false);
                    var configure = form.Watch(setup, true);
                    try { Application.Run(form); }
                    finally
                    {
                        loaded.Reset();
                        raise.Unregister(null);
                        configure.Unregister(null);
                    }
                    if (form.navigated) NotifyClosed(home);
                    return form.result;
                }
            }
        }
        catch (Exception) { return InitFailed; }
    }

    private Cockpit(Uri home, string[] args, EventWaitHandle loaded, EventWaitHandle receipt)
    {
        this.origin = home;
        this.profile = args[4];
        this.connect = args[2] == "connect";
        this.loaded = loaded;
        this.receipt = receipt;
        Text = args[5];
        Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
        BackColor = Color.FromArgb(10, 12, 20);
        StartPosition = FormStartPosition.Manual;
        var area = Screen.FromPoint(Cursor.Position).WorkingArea;
        int width = Math.Min(area.Width, Math.Max(640, Int32.Parse(args[6])));
        int height = Math.Min(area.Height, Math.Max(480, Int32.Parse(args[7])));
        Bounds = new Rectangle(area.Left + (area.Width - width) / 2, area.Top + (area.Height - height) / 2, width, height);
        MinimumSize = new Size(Math.Min(840, area.Width), Math.Min(560, area.Height));
        var loading = new Label { Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter,
            Text = args[8], ForeColor = Color.Gainsboro, Font = new Font("Segoe UI", 12) };
        view = new WebView2 { Dock = DockStyle.Fill, DefaultBackgroundColor = BackColor };
        Controls.Add(view);
        Controls.Add(loading);
        loading.BringToFront();
        deadline.Tick += delegate { Finish(Unavailable); };
        FormClosed += delegate { deadline.Dispose(); };
        Shown += async delegate
        {
            deadline.Start();
            try
            {
                var env = await CoreWebView2Environment.CreateAsync(null, profile);
                if (IsDisposed) return;
                var options = env.CreateCoreWebView2ControllerOptions();
                options.IsInPrivateModeEnabled = true;
                await view.EnsureCoreWebView2Async(env, options);
                if (IsDisposed) return;
                var core = view.CoreWebView2;
                core.Settings.AreDevToolsEnabled = false;
                core.Settings.AreHostObjectsAllowed = false;
                core.Settings.IsWebMessageEnabled = false;
                core.Settings.IsStatusBarEnabled = false;
                core.Settings.IsPasswordAutosaveEnabled = false;
                core.Settings.IsGeneralAutofillEnabled = false;
                core.PermissionRequested += (sender, e) => e.State = CoreWebView2PermissionState.Deny;
                core.DownloadStarting += (sender, e) => e.Cancel = true;
                core.NewWindowRequested += (sender, e) => {
                    e.Handled = true;
                    if (e.IsUserInitiated) External(e.Uri);
                };
                core.NavigationStarting += (sender, e) => {
                    if (SameOrigin(e.Uri)) return;
                    e.Cancel = true;
                    if (e.IsUserInitiated && !e.IsRedirected) External(e.Uri);
                };
                core.FrameNavigationStarting += (sender, e) => e.Cancel = !SameOrigin(e.Uri);
                core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All);
                core.WebResourceRequested += (sender, e) => {
                    string target = e.Request.Uri;
                    if (!SameOrigin(target) && !target.StartsWith("data:", StringComparison.OrdinalIgnoreCase)
                                            && !target.StartsWith("blob:" + home.AbsoluteUri, StringComparison.OrdinalIgnoreCase))
                        e.Response = env.CreateWebResourceResponse(null, 403, "Forbidden", "");
                };
                core.NavigationCompleted += (sender, e) => {
                    if (IsDisposed || navigated) return;
                    if (!e.IsSuccess || e.HttpStatusCode != 200 || !SameOrigin(core.Source))
                    {
                        Finish(Unavailable);
                        return;
                    }
                    deadline.Stop();
                    navigated = true;
                    result = 0;
                    loading.Dispose();
                    view.Focus();
                    loaded.Set();
                    receipt.Set();
                };
                core.ProcessFailed += (sender, e) => {
                    if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited ||
                        e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited)
                        Finish(InitFailed);
                };
                core.Navigate(home.AbsoluteUri + (this.connect ? "#connect" : ""));
            }
            catch (WebView2RuntimeNotFoundException) { Finish(NoRuntime); }
            catch (Exception) { Finish(InitFailed); }
        };
    }

    private bool SameOrigin(string address)
    {
        Uri uri;
        return Uri.TryCreate(address, UriKind.Absolute, out uri) && uri.Scheme == origin.Scheme &&
            uri.Host == origin.Host && uri.Port == origin.Port && uri.UserInfo.Length == 0;
    }

    private static void External(string address)
    {
        Uri uri;
        if (Uri.TryCreate(address, UriKind.Absolute, out uri) && uri.Scheme == "https" &&
            uri.UserInfo.Length == 0 && !uri.IsLoopback)
        {
            try { Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true }); }
            catch (System.ComponentModel.Win32Exception) { }
        }
    }

    private RegisteredWaitHandle Watch(EventWaitHandle request, bool configure)
    {
        return ThreadPool.RegisterWaitForSingleObject(request, delegate {
            try
            {
                BeginInvoke((Action)delegate {
                    if (!navigated || IsDisposed) return;
                    if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
                    Show();
                    Activate();
                    view.Focus();
                    if (configure && SameOrigin(view.Source.AbsoluteUri))
                        view.CoreWebView2.ExecuteScriptAsync(
                            "if(typeof tourBrain==='function'){history.replaceState(null,'','#connect');tourBrain();}");
                });
            }
            catch (InvalidOperationException) { }
        }, null, Timeout.Infinite, false);
    }

    private void Finish(int code)
    {
        if (IsDisposed || Disposing) return;
        result = code;
        Close();
    }

    private static void NotifyClosed(Uri home)
    {
        try
        {
            var req = (HttpWebRequest)WebRequest.Create(new Uri(home, "api/window-closed"));
            req.Method = "POST";
            req.Proxy = null;
            req.Timeout = 650;
            req.AllowAutoRedirect = false;
            req.ContentLength = 0;
            using (req.GetResponse()) { }
        }
        catch (WebException) { }
    }
}
