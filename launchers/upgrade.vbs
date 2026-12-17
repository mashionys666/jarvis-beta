Option Explicit
Dim fso, shell, launcher, host, q
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
launcher = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "launch.vbs")
host = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")
q = Chr(34)
shell.Run q & host & q & " //B " & q & launcher & q & " upgrade", 1, False
