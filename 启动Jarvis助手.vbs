Option Explicit
Dim sh, fso, processEnv, rootDir, envPyw, venvPyw, pyw, rc, q, cmd
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
q = Chr(34)
Set processEnv = sh.Environment("PROCESS")
envPyw = processEnv("JARVIS_PYTHONW_EXE")
venvPyw = fso.BuildPath(rootDir, ".venv\Scripts\pythonw.exe")
If fso.FileExists(venvPyw) Then
    pyw = q & venvPyw & q
    processEnv("JARVIS_PYTHONW_EXE") = venvPyw
ElseIf envPyw <> "" And fso.FileExists(envPyw) Then
    pyw = q & envPyw & q
Else
    rc = sh.Run("where.exe pyw.exe", 0, True)
    If rc = 0 Then
        pyw = "pyw.exe -3"
    Else
        pyw = "pythonw.exe"
    End If
End If
sh.CurrentDirectory = rootDir
cmd = pyw & " " & q & fso.BuildPath(rootDir, "jarvis_ctl.py") & q & " hud"
sh.Run cmd, 0, False