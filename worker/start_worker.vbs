Option Explicit
Dim sh, fso, rootDir, envPyw, venvPyw, pyw, rc, q, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
q = Chr(34)
envPyw = sh.Environment("PROCESS")("JARVIS_PYTHONW_EXE")
venvPyw = fso.BuildPath(rootDir, ".venv\Scripts\pythonw.exe")
If envPyw <> "" And fso.FileExists(envPyw) Then
    pyw = q & envPyw & q
ElseIf fso.FileExists(venvPyw) Then
    pyw = q & venvPyw & q
Else
    rc = sh.Run("where.exe pyw.exe", 0, True)
    If rc = 0 Then
        pyw = "pyw.exe -3"
    Else
        pyw = "pythonw.exe"
    End If
End If
sh.CurrentDirectory = rootDir
cmd = pyw & " " & q & fso.BuildPath(rootDir, "jarvis_ctl.py") & q & " worker daemon"
sh.Run cmd, 0, False