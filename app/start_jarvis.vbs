Option Explicit
Dim fso, shell, root, host, script, mode, q
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
host = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\wscript.exe")
script = fso.BuildPath(root, "launchers\launch.vbs")
mode = "wake"
If WScript.Arguments.Count > 0 Then
    If LCase(WScript.Arguments(0)) = "--hidden" Then mode = "hidden"
End If
q = Chr(34)
shell.Run q & host & q & " //B " & q & script & q & " " & mode, 1, False
