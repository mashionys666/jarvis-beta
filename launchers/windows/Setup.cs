// .NET Framework per-user installer. Compiled again without a payload for Uninstall.exe.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Threading;
using System.Windows.Forms;

internal partial class Setup
{
    private const string ProgramMarker = ".jarvis-windows-install";
    private const string ProgramId = "Jarvis Windows v1";
    private const string DataMarker = ".jarvis-data-root";
    private const string DataId = "JarvisOS v1";
    private readonly Stack<Action> undo = new Stack<Action>();
    private readonly List<Action> cleanup = new List<Action>();
    private readonly List<string> conflicts = new List<string>();
    private string local, programs, install, launcher, data;
    private bool test, silent, remove, purge;
    private bool? autoStart;

    [STAThread]
    private static int Main(string[] args)
    {
        var app = new Setup();
        try
        {
            if (!app.Parse(args)) return 2;
            string id = Hash(new MemoryStream(System.Text.Encoding.UTF8.GetBytes(app.install.ToUpperInvariant())));
            bool created;
            using (var mutex = new Mutex(true, @"Local\JarvisSetup-" + id, out created))
            {
                if (!created) return 1618;
                if (!app.remove && !app.autoStart.HasValue) app.autoStart = app.AutostartEnabled();
                if (app.silent) app.Apply();
                else
                {
                    Application.EnableVisualStyles();
                    if (!app.Dialog()) return 1602;
                }
            }
            return 0;
        }
        catch (Exception e)
        {
            if (!app.silent && !app.test)
                MessageBox.Show(e.Message, "Jarvis", MessageBoxButtons.OK, MessageBoxIcon.Error);
            else if (app.test && app.install != null)
            {
                try { File.WriteAllText(Path.Combine(app.local, "error-" + Guid.NewGuid().ToString("N") + ".txt"), e.ToString()); }
                catch (Exception) { /* Diagnostic failure must not open an error dialog in silent mode. */ }
            }
            return 1;
        }
    }

    private bool Parse(string[] args)
    {
#if UNINSTALLER
        remove = true;
#endif
        foreach (string arg in args)
        {
            if (Same(arg, "/S")) silent = true;
            else if (Same(arg, "/UNINSTALL")) remove = true;
            else if (Same(arg, "/AUTOSTART") || Same(arg, "/NOAUTOSTART"))
            {
                if (autoStart.HasValue) return false;
                autoStart = Same(arg, "/AUTOSTART");
            }
            else if (arg.StartsWith("/TESTROOT=", StringComparison.OrdinalIgnoreCase) && !test)
            {
                test = true;
                local = arg.Substring("/TESTROOT=".Length);
            }
            else return false;
        }
        if (remove && autoStart.HasValue) return false;
        string profile = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        if (!test) local = profile;
        if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local)) return false;
        local = Path.GetFullPath(local).TrimEnd(Path.DirectorySeparatorChar);
        if (local.Length < 4 || local[1] != ':' || local[2] != '\\') return false;
        if (test)
        {
            if (!silent || Same(local, profile)) return false;
            for (var dir = new DirectoryInfo(local); dir != null; dir = dir.Parent) CheckEntry(dir.FullName);
            string flag = Path.Combine(local, ".jarvis-setup-test");
            CheckEntry(flag);
            if (!File.Exists(flag)) return false;
        }
        programs = Path.Combine(local, "Programs");
        install = Path.Combine(programs, "Jarvis");
        data = Path.Combine(local, "JarvisOS");
        launcher = Path.Combine(install, "Jarvis.exe");
#if UNINSTALLER
        if (!Same(Application.ExecutablePath, Path.Combine(install, "Uninstall.exe"))) return false;
#endif
        return true;
    }

    private static string Hash(Stream file)
    {
        using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
    }

    private static void CheckEntry(string path)
    {
        try
        {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("为保护数据，无法操作链接或联接目录 " + path);
        }
        catch (FileNotFoundException) { }
        catch (DirectoryNotFoundException) { }
    }

    private static void CheckTree(string directory)
    {
        CheckEntry(directory);
        foreach (string item in Directory.EnumerateFileSystemEntries(directory))
        {
            CheckEntry(item);
            if (Directory.Exists(item)) CheckTree(item);
        }
    }

    private static bool Marked(string path, string marker, string expected)
    {
        CheckEntry(path);
        string file = Path.Combine(path, marker);
        CheckEntry(file);
        return File.Exists(file) && new FileInfo(file).Length < 128 && File.ReadAllText(file).Trim() == expected;
    }

    private void ValidateInstall()
    {
        CheckEntry(local);
        CheckEntry(programs);
        CheckEntry(install);
        if (!Directory.Exists(install))
        {
            if (remove) throw new IOException("未找到已安装的程序。");
            return;
        }
        string[] contents = Directory.GetFileSystemEntries(install);
        if (!remove && contents.Length == 0) return;
        if (!Marked(install, ProgramMarker, ProgramId))
            throw new IOException("安装目录中有其他文件，未作改动。请先检查 " + install);
        foreach (string item in contents)
        {
            CheckEntry(item);
            string name = Path.GetFileName(item);
            bool allowed = Directory.Exists(item) ? Same(name, "engine") || Same(name, "runtime") :
                Same(name, "Jarvis.exe") || Same(name, "Uninstall.exe") || Same(name, ProgramMarker);
            if (!allowed)
                throw new IOException("为保护额外文件，请先将其移出安装目录 " + item);
        }
        CheckTree(install);
        foreach (string userPath in new[] { ".env", "instance", "memory", "dashboard" })
        {
            string path = Path.Combine(install, "engine", userPath);
            if (File.Exists(path) || Directory.Exists(path))
                throw new IOException("检测到旧版用户数据，请先迁移或移出安装目录 " + path);
        }
        foreach (string relative in new[] { "Jarvis.exe", @"runtime\pythonw.exe", @"runtime\python.exe" })
        {
            string path = Path.Combine(install, relative);
            if (!File.Exists(path)) continue;
            try { using (File.Open(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None)) { } }
            catch (IOException) { throw new IOException("请先退出 Jarvis 和总览，再重试。"); }
        }
    }

    private static void Extract(string stage)
    {
        using (Stream zip = Assembly.GetExecutingAssembly().GetManifestResourceStream("application.zip"))
        {
            if (zip == null || !Same(Hash(zip), BuildInfo.Sha256))
                throw new InvalidDataException("安装包校验失败，请重新下载安装包。");
            zip.Position = 0;
            using (var archive = new ZipArchive(zip, ZipArchiveMode.Read))
            {
                foreach (var entry in archive.Entries)
                {
                    string name = entry.FullName;
                    if (name.Contains("\\") || name.Contains(":") ||
                        !(name.StartsWith("runtime/", StringComparison.Ordinal) ||
                          name.StartsWith("engine/", StringComparison.Ordinal) ||
                          name == "Jarvis.exe" || name == "Uninstall.exe"))
                        throw new InvalidDataException(name);
                    foreach (string part in name.Split('/'))
                        if (part.Length == 0 || part.EndsWith(".") || part.EndsWith(" "))
                            throw new InvalidDataException(name);
                    string file = Path.GetFullPath(Path.Combine(stage, name));
                    if (!file.StartsWith(stage + "\\", StringComparison.OrdinalIgnoreCase))
                        throw new InvalidDataException(name);
                    Directory.CreateDirectory(Path.GetDirectoryName(file));
                    using (Stream src = entry.Open())
                    using (var dest = new FileStream(file, FileMode.CreateNew, FileAccess.Write))
                    {
                        src.CopyTo(dest);
                        if (dest.Length != entry.Length) throw new InvalidDataException(name);
                    }
                }
            }
        }
        File.WriteAllText(Path.Combine(stage, ProgramMarker), ProgramId);
    }

    private void PrepareData()
    {
        CheckEntry(data);
        if (!Directory.Exists(data))
        {
            Directory.CreateDirectory(data);
            undo.Push(delegate { Directory.Delete(data); });
        }
        if (Directory.GetFileSystemEntries(data).Length == 0)
        {
            string marker = Path.Combine(data, DataMarker);
            File.WriteAllText(marker, DataId);
            undo.Push(delegate { File.Delete(marker); });
        }
    }

    private void Rollback()
    {
        var failures = new List<Exception>();
        while (undo.Count > 0)
        {
            try { undo.Pop()(); }
            catch (Exception e) { failures.Add(e); }
        }
        if (failures.Count > 0) throw new AggregateException("未能完全回滚，请保留安装目录及其备份。", failures);
    }

    // Windows can briefly hold a freshly extracted folder open. Only retry
    // a single rename. Never replay extraction, registration or data changes.
    private void MoveProgramDirectory(string source, string target)
    {
        for (int delay = 20; ; delay *= 2)
        {
            try
            {
                Directory.Move(source, target);
                return;
            }
            catch (IOException e)
            {
                int error = e.HResult & 0xffff;
                if (delay > 640 || (error != 5 && error != 32 && error != 33)) throw;
                Thread.Sleep(delay);
                CheckEntry(local);
                CheckEntry(programs);
                CheckEntry(source);
                CheckEntry(target);
                if (!Directory.Exists(source) || Directory.Exists(target) || File.Exists(target)) throw;
            }
        }
    }

    private void Apply()
    {
        ValidateInstall();
        Directory.SetCurrentDirectory(local);
        Directory.CreateDirectory(programs);
        string stage = install + ".new-" + Guid.NewGuid().ToString("N");
        string old = install + ".old-" + Guid.NewGuid().ToString("N");
        try
        {
            if (purge)
            {
                if (!Marked(data, DataMarker, DataId)) throw new IOException("无法确认数据目录归属。");
                CheckTree(data);
            }
            if (!remove)
            {
                Directory.CreateDirectory(stage);
                undo.Push(delegate { Directory.Delete(stage, true); });
                Extract(stage);
                PrepareData();
            }
#if UNINSTALLER
            // A running Windows image cannot be deleted. Rename it into the user's
            // temporary directory on the same volume, without spawning any helper.
            string temp = Path.Combine(local, "Temp");
            CheckEntry(temp);
            Directory.CreateDirectory(temp);
            string self = Application.ExecutablePath;
            string retired = Path.Combine(temp, "Jarvis-Uninstall-" + Guid.NewGuid().ToString("N") + ".tmp");
            File.Move(self, retired);
            undo.Push(delegate { File.Move(retired, self); });
#endif
            if (Directory.Exists(install))
            {
                MoveProgramDirectory(install, old);
                undo.Push(delegate { MoveProgramDirectory(old, install); });
                cleanup.Add(delegate { Directory.Delete(old, true); });
            }
            if (!remove)
            {
                MoveProgramDirectory(stage, install);
                undo.Push(delegate { MoveProgramDirectory(install, stage); });
            }
            Shortcuts();
            Register();
        }
        catch
        {
            Rollback();
            throw;
        }
        foreach (Action done in cleanup) done();
        if (purge) Directory.Delete(data, true);
    }

    private bool Dialog()
    {
        string action = remove ? "卸载" : "安装";
        using (var form = new Form {
            Text = "Jarvis " + BuildInfo.Version, StartPosition = FormStartPosition.CenterScreen,
            FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false, MinimizeBox = false,
            Font = SystemFonts.MessageBoxFont, AutoScaleMode = AutoScaleMode.Dpi, ClientSize = new Size(470, 230),
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath)
        })
        {
            var location = new Label { Left = 20, Top = 20, Width = 430, Height = 92,
                Text = action + "目录\r\n" + install + "\r\n\r\n个人数据保存在\r\n" + data };
            var option = new CheckBox { Left = 20, Top = 116, Width = 430,
                Text = remove ? "同时删除个人数据（默认保留）" : "登录 Windows 后在后台启动",
                Enabled = !remove || Marked(data, DataMarker, DataId), Checked = !remove && autoStart.Value };
            var progress = new ProgressBar { Left = 20, Top = 150, Width = 430, Height = 8,
                Visible = false, Style = ProgressBarStyle.Marquee };
            var start = new Button { Text = action, Left = 265, Top = 178, Width = 88, Height = 32 };
            var cancel = new Button { Text = "取消", Left = 362, Top = 178, Width = 88, Height = 32,
                DialogResult = DialogResult.Cancel };
            form.Controls.AddRange(new Control[] { location, option, progress, start, cancel });
            form.CancelButton = cancel;
            Exception failure = null;
            bool busy = false;
            form.FormClosing += delegate(object sender, FormClosingEventArgs e) { e.Cancel = busy; };
            start.Click += delegate
            {
                purge = remove && option.Checked;
                if (purge && MessageBox.Show(form, "将永久删除该目录及全部内容，无法撤销。\r\n" + data,
                    "确认删除个人数据", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                    MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
                if (!remove) autoStart = option.Checked;
                start.Enabled = option.Enabled = cancel.Enabled = false;
                busy = progress.Visible = true;
                start.Text = "正在" + action;
                var worker = new Thread(new ThreadStart(delegate {
                    try { Apply(); }
                    catch (Exception e) { failure = e; }
                    form.BeginInvoke(new Action(delegate { busy = false; form.DialogResult = DialogResult.OK; }));
                }));
                worker.SetApartmentState(ApartmentState.STA);
                worker.Start();
            };
            if (form.ShowDialog() != DialogResult.OK) return false;
            if (failure != null) throw failure;
            string result = remove ? (purge ? "已卸载并删除个人数据。" : "已卸载，个人数据已保留。") :
                "Jarvis 已安装。以后可从开始菜单打开「Jarvis 助手」。";
            if (conflicts.Count > 0) result += "\r\n已保留同名快捷方式，未创建以下项目\r\n" +
                String.Join("\r\n", conflicts);
            if (remove)
                MessageBox.Show(result, "Jarvis");
            else
                FinishInstall(result);
            return true;
        }
    }

    private void FinishInstall(string result)
    {
        // Only interactive setup reaches this page. Never start the app on a silent update.
        // Only a hint. The importer independently checks ownership and reparse points.
        bool canImport = false;
        try {
            canImport = !Directory.Exists(data) || Array.TrueForAll(
                Directory.GetFileSystemEntries(data), p => {
                    string name = Path.GetFileName(p);
                    return Same(name, DataMarker) ||
                        (Directory.Exists(p) && (Same(name, "CockpitAppWindow") || Same(name, "butler_runtime"))) ||
                        (File.Exists(p) && Same(name, "identity_anchor.json"));
                });
        } catch (UnauthorizedAccessException) { } catch (IOException) { }
        using (var page = new Form {
            Text = "Jarvis · 安装完成", StartPosition = FormStartPosition.CenterScreen,
            FormBorderStyle = FormBorderStyle.FixedDialog, MaximizeBox = false, MinimizeBox = false,
            Font = SystemFonts.MessageBoxFont, AutoScaleMode = AutoScaleMode.Dpi, ClientSize = new Size(470, 222),
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath)
        })
        {
            var note = new Label { Left = 20, Top = 18, Width = 430, Height = 134,
                Text = result + (canImport ? "\r\n\r\n用过便携版？请先导入原来的资料，再开始使用。" : "") };
            var open = new Button { Left = 326, Top = 166, Width = 124, Height = 36,
                Text = "打开 Jarvis", DialogResult = DialogResult.OK };
            var import = new Button { Left = 20, Top = 166, Width = 140, Height = 36, Visible = canImport,
                Text = "导入便携版资料", DialogResult = DialogResult.Yes };
            var close = new Button { Left = 216, Top = 166, Width = 100, Height = 36,
                Text = "稍后打开", DialogResult = DialogResult.Cancel };
            page.Controls.AddRange(new Control[] { note, open, import, close });
            page.AcceptButton = open;
            page.CancelButton = close;
            DialogResult choice = page.ShowDialog();
            if (choice != DialogResult.OK && choice != DialogResult.Yes) return;
            try
            {
                CheckEntry(launcher);
                using (System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(
                    launcher, choice == DialogResult.Yes ? "--migrate-from" : "") {
                        WorkingDirectory = install, UseShellExecute = false })) { }
            }
            catch (Exception)
            {
                MessageBox.Show("安装已完成。启动未成功，请从开始菜单重新打开 Jarvis。", "Jarvis");
            }
        }
    }
}
