Option Explicit
Dim fso, shell, folder, launcher, host, q, args
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
launcher = fso.BuildPath(folder, "launchers\launch.vbs")
host = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")
q = Chr(34)
args = " all"
shell.Run q & host & q & " //B " & q & launcher & q & args, 1, False
