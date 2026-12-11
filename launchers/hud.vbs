Option Explicit
Dim fso, shell, folder, launcher, host, q, args
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
' Also works at an old shortcut target after upgrading.
If fso.FileExists(fso.BuildPath(folder, "jarvis_ctl.py")) Then
    launcher = fso.BuildPath(folder, "launchers\launch.vbs")
Else
    launcher = fso.BuildPath(folder, "launch.vbs")
End If
host = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")
q = Chr(34)
args = " hud"
If WScript.Arguments.Count > 0 Then
    If LCase(WScript.Arguments(0)) = "--hidden" Then args = " hidden"
End If
shell.Run q & host & q & " //B " & q & launcher & q & args, 1, False
