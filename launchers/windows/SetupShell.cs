// Native shell integration for the installer. No script host or command interpreter.
using System;
using System.Collections.Generic;
using System.IO;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.ComTypes;
using System.Text;
using Microsoft.Win32;

internal partial class Setup
{
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    private class ShellLink { }

    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    [Guid("000214F9-0000-0000-C000-000000000046")]
    private interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int n, IntPtr data, uint flags);
        void GetIDList(out IntPtr list);
        void SetIDList(IntPtr list);
        void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int n);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int n);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder text, int n);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetHotkey(out short hotkey);
        void SetHotkey(short hotkey);
        void GetShowCmd(out int command);
        void SetShowCmd(int command);
        void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int n, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        void Resolve(IntPtr window, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }

    private static bool Same(string a, string b)
    {
        return String.Equals(a, b, StringComparison.OrdinalIgnoreCase);
    }

    private string Folder(Environment.SpecialFolder folder)
    {
        string path = test ? Path.Combine(local, folder.ToString()) :
            Environment.GetFolderPath(folder, Environment.SpecialFolderOption.DoNotVerify);
        if (String.IsNullOrEmpty(path)) throw new IOException("无法找到 Windows 文件夹 " + folder);
        if (test) CheckEntry(path);
        return path;
    }

    private bool OwnLink(string path, string args, bool allowPortable)
    {
        CheckEntry(path);
        if (!File.Exists(path)) return false;
        var link = (IShellLinkW)new ShellLink();
        try
        {
            ((IPersistFile)link).Load(path, 0);
            var executable = new StringBuilder(1024);
            var command = new StringBuilder(4096);
            link.GetPath(executable, executable.Capacity, IntPtr.Zero, 4); // raw path, no Resolve
            link.GetArguments(command, command.Capacity);
            if (Same(executable.ToString(), launcher)) return command.ToString() == args;
            if (!allowPortable || (args != "" && args != "--overview")) return false;
            // v1.0 links have an exact target, argument and working-directory convention.
            string host = Path.Combine(Environment.SystemDirectory, "wscript.exe");
            if (!Same(host, executable.ToString())) return false;
            var cwd = new StringBuilder(1024);
            link.GetWorkingDirectory(cwd, cwd.Capacity);
            string script = args == "" ? "hud.vbs" : "overview.vbs";
            return cwd.Length > 0 && Same(command.ToString(), "//B \"" +
                Path.Combine(cwd.ToString(), "launchers", script) + "\"");
        }
        catch (COMException) { return false; }
        finally { Marshal.FinalReleaseComObject(link); }
    }

    // A failed install must leave existing portable shortcuts and startup choices intact.
    private void ChangeFile(string path, Action<string> create)
    {
        CheckEntry(path);
        string temp = Path.Combine(Path.GetDirectoryName(path), Guid.NewGuid().ToString("N") + Path.GetExtension(path));
        string backup = temp + ".bak";
        if (File.Exists(path))
        {
            File.Move(path, backup);
            undo.Push(delegate { File.Move(backup, path); });
            cleanup.Add(delegate { File.Delete(backup); });
        }
        if (create == null) return;
        try
        {
            create(temp);
            File.Move(temp, path);
            undo.Push(delegate { File.Delete(path); });
        }
        finally { File.Delete(temp); }
    }

    private void Shortcut(string folder, string name, string args, bool add)
    {
        string path = Path.Combine(folder, name + ".lnk");
        string alternate = Path.Combine(folder, name + " (Windows).lnk");
        if (!add)
        {
            if (OwnLink(path, args, false)) ChangeFile(path, null);
            if (OwnLink(alternate, args, false)) ChangeFile(alternate, null);
            return;
        }
        if (File.Exists(path) && !OwnLink(path, args, true))
        {
            path = alternate;
            if (File.Exists(path) && !OwnLink(path, args, false))
            {
                conflicts.Add(path);
                return;
            }
        }
        else if (!File.Exists(path) && OwnLink(alternate, args, false)) path = alternate;
        Directory.CreateDirectory(folder);
        ChangeFile(path, delegate(string temp)
        {
            var link = (IShellLinkW)new ShellLink();
            try
            {
                link.SetPath(launcher);
                link.SetWorkingDirectory(install);
                link.SetArguments(args);
                link.SetIconLocation(launcher, 0);
                ((IPersistFile)link).Save(temp, true);
            }
            finally { Marshal.FinalReleaseComObject(link); }
        });
    }

    private bool AutostartEnabled()
    {
        string folder = Folder(Environment.SpecialFolder.Startup);
        return OwnLink(Path.Combine(folder, "Jarvis OS.lnk"), "--hidden", false)
            || OwnLink(Path.Combine(folder, "Jarvis OS (Windows).lnk"), "--hidden", false);
    }

    private void Shortcuts()
    {
        string menu = Folder(Environment.SpecialFolder.Programs);
        foreach (string folder in new[] { Folder(Environment.SpecialFolder.DesktopDirectory), menu })
        {
            Shortcut(folder, "Jarvis 助手", "", !remove);
            bool legacy = OwnLink(Path.Combine(folder, "Jarvis 总览舱.lnk"), "--overview", true);
            if (legacy || remove) Shortcut(folder, "Jarvis 总览舱", "--overview", !remove);
            if (!legacy || remove) Shortcut(folder, "Jarvis 总览", "--overview", !remove);
        }
        Shortcut(menu, "Jarvis 导入便携包", "--migrate-from", !remove);
        Shortcut(Folder(Environment.SpecialFolder.Startup), "Jarvis OS", "--hidden", !remove && autoStart.Value);
    }

    private const string Key = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\JarvisOS";

    private void Register()
    {
        string command = "\"" + Path.Combine(install, "Uninstall.exe") + "\"";
        var values = new Dictionary<string, object> {
            { "DisplayName", "Jarvis" }, { "DisplayVersion", BuildInfo.Version },
            { "DisplayIcon", launcher }, { "InstallLocation", install }, { "NoModify", 1 }, { "NoRepair", 1 },
            { "UninstallString", command }, { "QuietUninstallString", command + " /S" }
        };
        if (test)
        {
            // Only this adapter is substituted. Write real Shell Links into the test profile.
            string path = Path.Combine(local, "Uninstall.txt");
            if (remove) ChangeFile(path, null);
            else ChangeFile(path, delegate(string temp) {
                var lines = new List<string>();
                foreach (var pair in values) lines.Add(pair.Key + "=" + pair.Value);
                File.WriteAllLines(temp, lines);
            });
            return;
        }
        // Last fallible part of the transaction. Never delete an unrelated key or subtree.
        using (var existing = Registry.CurrentUser.OpenSubKey(Key))
        {
            if (existing != null && !Same(existing.GetValue("InstallLocation") as string, install))
                throw new IOException("已存在指向其他目录的卸载项，未覆盖。");
        }
        if (remove)
        {
            Registry.CurrentUser.DeleteSubKey(Key, false);
            return;
        }
        using (var registry = Registry.CurrentUser.CreateSubKey(Key))
        {
            try
            {
                foreach (var pair in values)
                {
                    string name = pair.Key;
                    object old = registry.GetValue(name);
                    undo.Push(delegate {
                        using (var key = Registry.CurrentUser.OpenSubKey(Key, true))
                        {
                            if (old == null) key.DeleteValue(name, false);
                            else key.SetValue(name, old);
                        }
                    });
                    registry.SetValue(name, pair.Value);
                }
            }
            catch
            {
                Rollback();
                if (registry.ValueCount == 0) Registry.CurrentUser.DeleteSubKey(Key, false);
                throw;
            }
        }
    }
}
