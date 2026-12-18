// Separate portable recovery entry point. Never call Setup.Apply or register shortcuts.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Windows.Forms;

internal partial class Setup
{
    internal static void OpenRecovery(string folder)
    {
        Extract(folder);
        using (var source = Assembly.GetExecutingAssembly().GetManifestResourceStream("recovery.py"))
        using (var dest = new FileStream(Path.Combine(folder, "recovery.py"), FileMode.CreateNew))
            source.CopyTo(dest);
    }

    internal static void CleanRecovery(string folder)
    {
        CheckTree(folder);
        Directory.Delete(folder, true);
    }
}

internal static class QuickUpgrade
{
    [STAThread]
    static int Main(string[] args)
    {
        bool probe = args.Length == 1 && args[0] == "--self-test";
        if (!probe && args.Length != 0) return 2;
        string folder = Path.Combine(Path.GetTempPath(), "JarvisUpgrade-" + Guid.NewGuid().ToString("N"));
        bool created = false;
        try
        {
            if (Directory.Exists(folder)) return 3;
            Directory.CreateDirectory(folder);
            created = true;
            Setup.OpenRecovery(folder);
            string runner = Path.Combine(folder, "runtime", "pythonw.exe");
            var info = new ProcessStartInfo(runner, "-I -B -X utf8 recovery.py" + (probe ? " --self-test" : ""));
            info.UseShellExecute = false;
            info.CreateNoWindow = true;
            info.WorkingDirectory = folder;
            var env = info.EnvironmentVariables;
            foreach (string key in new System.Collections.ArrayList(env.Keys))
                if (key.StartsWith("JARVIS_", StringComparison.OrdinalIgnoreCase)) env.Remove(key);
            foreach (string key in new[] { "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "TCL_LIBRARY", "TK_LIBRARY" })
                env.Remove(key);
            env["JARVIS_AUTO_BOOTSTRAP"] = "0";
            env["JARVIS_UPGRADE_LOCATION"] = Path.GetDirectoryName(Application.ExecutablePath);
            using (var child = Process.Start(info))
            {
                child.WaitForExit();
                if (child.ExitCode != 0) throw new InvalidOperationException("升级助手启动或校验失败，请重新获取完整版。");
            }
            return 0;
        }
        catch (Exception e)
        {
            if (!probe) MessageBox.Show(e.Message, "Jarvis · 升级与恢复", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
        finally
        {
            if (created) try { Setup.CleanRecovery(folder); } catch (IOException) { } catch (UnauthorizedAccessException) { }
        }
    }
}
