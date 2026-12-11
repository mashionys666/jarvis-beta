Option Explicit
Dim fso, shell, root, host, script, mode, q
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
host = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")
script = fso.BuildPath(root, "launchers\launch.vbs")
mode = "sentinel"
q = Chr(34)
shell.Run q & host & q & " //B " & q & script & q & " " & mode, 1, False
