Option Explicit
Dim hiddenFlag, sh, fso, rootDir, envPyw, venvPyw, pyw, rc, q, cmd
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
hiddenFlag = False
If WScript.Arguments.Count > 0 Then
    If LCase(WScript.Arguments(0)) = "--hidden" Then hiddenFlag = True
End If
If hiddenFlag Then
cmd = pyw & " " & q & fso.BuildPath(rootDir, "app\jarvis_hud.py") & q & " --hidden"
sh.Run cmd, 0, False
Else
cmd = pyw & " " & q & fso.BuildPath(rootDir, "app\wake_jarvis.py") & q
sh.Run cmd, 0, False
End If