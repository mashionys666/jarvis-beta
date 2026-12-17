// Console-free entry point for the installed x64 application.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;

[assembly: AssemblyTitle("Jarvis")]
[assembly: AssemblyProduct("Jarvis OS")]

internal static class Launcher
{
    [STAThread]
    private static int Main(string[] args)
    {
        string mode = args.Length == 0 ? "" : args[0];
        bool quiet = mode == "--self-test" || mode == "--hidden" ||
            Environment.GetEnvironmentVariable("JARVIS_BOOTSTRAP_HEADLESS") == "1";
        try
        {
            if (args.Length > (mode == "--migrate-from" ? 2 : 1) ||
                (args.Length != 0 && mode != "--hud" && mode != "--hidden" &&
                 mode != "--overview" && mode != "--self-test" && mode != "--migrate-from"))
                return Error(quiet, "无法识别启动参数。请使用开始菜单里的快捷方式启动。", 2);

            string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
                return Error(quiet, "找不到当前用户的本地应用数据目录。请重新登录 Windows 后重试。", 3);
            string data = Path.GetFullPath(Path.Combine(local, "JarvisOS"));
            string root = AppDomain.CurrentDomain.BaseDirectory;
            string engine = Path.Combine(root, "engine");
            string entry = Path.Combine(engine, "launchers", "windows_entry.py");
            string python = Path.Combine(root, "runtime", "python.exe");
            string pythonw = Path.Combine(root, "runtime", "pythonw.exe");
            if (!File.Exists(python) || !File.Exists(pythonw))
                return Error(quiet, "缺少内置运行环境。请重新运行安装程序修复，无需另装 Python。", 4);
            if (!File.Exists(entry) || !File.Exists(Path.Combine(engine, "jarvis_ctl.py")))
                return Error(quiet, "应用文件不完整。请重新运行安装程序修复。", 5);

            var start = new ProcessStartInfo(pythonw, "-I -B -X utf8 \"" + entry + "\" " + mode);
            start.WorkingDirectory = engine;
            start.UseShellExecute = false;
            start.CreateNoWindow = true;
            var env = start.EnvironmentVariables;
            foreach (string key in new[] { "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV",
                                           "TCL_LIBRARY", "TK_LIBRARY", "JARVIS_MIGRATION_SOURCE" })
                env.Remove(key);
            env["JARVIS_INSTALLED"] = "1";
            env["JARVIS_AUTO_BOOTSTRAP"] = "1";
            env["JARVIS_DATA_DIR"] = data;
            env["JARVIS_CONFIG_TOML"] = Path.Combine(data, "config.toml");
            env["JARVIS_ENV_FILE"] = Path.Combine(data, ".env");
            env["JARVIS_PYTHON_EXE"] = python;
            env["JARVIS_PYTHONW_EXE"] = pythonw;
            // Keep the user-supplied path out of the Python command line.
            if (mode == "--migrate-from" && args.Length == 2)
                env["JARVIS_MIGRATION_SOURCE"] = Path.GetFullPath(args[1]);

            int status = mode == "--self-test" ? Run(start) : LaunchOnce(start, data, mode);
            if (status == 0)
                return 0;
            if (status == 10)
                return Error(quiet, "未能导入便携版。请检查旧目录、访问权限及新数据目录是否已有配置。", status);
            if (status == 11)
                return Error(quiet, "初次配置窗口未能打开。请先关闭旧版 Jarvis，再从开始菜单打开「Jarvis 总览」。个人资料已保留。", status);
            return Error(quiet, "应用启动失败。请重试，若仍无法启动请运行安装程序修复。错误码 " + status, status);
        }
        catch (Exception)
        {
            return Error(quiet, "无法启动应用。请检查安装目录和访问权限，或重新运行安装程序修复。", 6);
        }
    }

    private static int LaunchOnce(ProcessStartInfo start, string data, string mode)
    {
        // Coalesce double clicks, but serialize distinct requests through first-run
        // migration. The HUD's own mutex and wake channel take over after startup.
        string name;
        using (var hash = SHA256.Create())
            name = @"Local\JarvisOS-Start-" + BitConverter.ToString(
                hash.ComputeHash(Encoding.UTF8.GetBytes(data.ToUpperInvariant())));
        bool first;
        using (var request = new Mutex(false, name + "-request" + mode, out first))
        {
            if (!first)
                return 0;
            using (var gate = new Mutex(false, name))
            {
                try { gate.WaitOne(); }
                catch (AbandonedMutexException) { /* We own the recovered lock. */ }
                try { return Run(start); }
                finally { gate.ReleaseMutex(); }
            }
        }
    }

    private static int Run(ProcessStartInfo start)
    {
        using (Process child = Process.Start(start))
        {
            child.WaitForExit();
            return child.ExitCode;
        }
    }

    private static int Error(bool quiet, string message, int code)
    {
        if (!quiet)
            MessageBox.Show(message, "Jarvis OS", MessageBoxButtons.OK, MessageBoxIcon.Error);
        return code;
    }
}
