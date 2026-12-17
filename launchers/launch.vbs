Option Explicit
Const CREATE_NO_WINDOW = &H08000000
Const CREATE_UNICODE_ENVIRONMENT = &H400
Dim fso, shell, root, mode, runner, args, system, command
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
shell.CurrentDirectory = root
mode = "all"
If WScript.Arguments.Count > 0 Then mode = LCase(WScript.Arguments(0))
Select Case mode
    Case "all", "hud", "wake", "cockpit", "hidden", "sentinel", "worker", "upgrade"
    Case Else
        WScript.Quit 2
End Select
args = " " & Quote(fso.BuildPath(root, "launchers\bootstrap.py")) & " " & mode
runner = FindPython()
If runner <> "" Then
    If LCase(fso.GetFileName(runner)) = "pythonw.exe" Then
        shell.Run Quote(runner) & args, 1, False
    Else
        StartNoConsole Quote(runner) & args, 1
    End If
Else
    ' Windows has no Python yet. Provision it using a console-free process.
    system = shell.ExpandEnvironmentStrings("%SystemRoot%")
    command = Quote(fso.BuildPath(system, "System32\WindowsPowerShell\v1.0\powershell.exe"))
    command = command & " -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "
    command = command & Quote(fso.BuildPath(root, "launchers\provision_python.ps1")) & " " & mode
    StartNoConsole command, 0
End If

Function Quote(value)
    Quote = Chr(34) & value & Chr(34)
End Function

Function Usable(file)
    Usable = False
    If InStr(1, file, "\WindowsApps\", vbTextCompare) > 0 Then Exit Function
    If fso.FileExists(file) Then Usable = fso.GetFile(file).Size > 0
End Function

Function Interpreter(folder, windowed)
    Dim file
    Interpreter = ""
    If folder = "" Then Exit Function
    If windowed Then
        file = fso.BuildPath(folder, "pythonw.exe")
    Else
        file = fso.BuildPath(folder, "python.exe")
    End If
    If Usable(file) Then Interpreter = file
End Function

Function FindPython()
    Dim env, prefix, folder, file, version, key, hive, dirs, raw, windows
    Set env = shell.Environment("PROCESS")
    If ValidVenv() Then
        folder = fso.BuildPath(root, ".venv\Scripts")
        FindPython = Interpreter(folder, True)
        If FindPython <> "" Then Exit Function
        FindPython = Interpreter(folder, False)
        If FindPython <> "" Then Exit Function
    End If
    prefix = env("LOCALAPPDATA")
    dirs = Array(fso.BuildPath(prefix, "Programs\Python\Python313"))
    For Each hive In Array("HKCU\Software\", "HKLM\Software\", "HKLM\Software\WOW6432Node\")
        For version = 20 To 10 Step -1
            key = hive & "Python\PythonCore\3." & version & "\InstallPath\"
            folder = RegistryValue(key)
            If folder <> "" Then
                ReDim Preserve dirs(UBound(dirs) + 1)
                dirs(UBound(dirs)) = folder
            End If
        Next
    Next
    For Each raw In Split(env("PATH"), ";")
        folder = Trim(Replace(raw, Chr(34), ""))
        If folder <> "" And fso.GetDriveName(folder) <> "" Then
            ReDim Preserve dirs(UBound(dirs) + 1)
            dirs(UBound(dirs)) = folder
        End If
    Next
    file = env("JARVIS_PYTHONW_EXE")
    If Usable(file) Then
        FindPython = file
        Exit Function
    End If
    file = env("JARVIS_PYTHON_EXE")
    If Usable(file) Then
        FindPython = Interpreter(fso.GetParentFolderName(file), True)
        If FindPython = "" Then FindPython = file
        Exit Function
    End If
    For Each windows In Array(True, False)
        For Each folder In dirs
            FindPython = Interpreter(folder, windows)
            If FindPython <> "" Then Exit Function
        Next
    Next
End Function

Function ValidVenv()
    Dim config, stream, line, setting, home
    ValidVenv = False
    config = fso.BuildPath(root, ".venv\pyvenv.cfg")
    If Not fso.FileExists(config) Then Exit Function
    On Error Resume Next
    Set stream = CreateObject("ADODB.Stream")
    stream.Charset = "UTF-8"
    stream.Open
    stream.LoadFromFile config
    If Err.Number = 0 Then
        For Each line In Split(stream.ReadText, vbLf)
            setting = Split(Replace(line, vbCr, ""), "=", 2)
            If UBound(setting) = 1 Then
                If LCase(Trim(setting(0))) = "home" Then
                    home = Trim(setting(1))
                    ValidVenv = Interpreter(home, False) <> ""
                    Exit For
                End If
            End If
        Next
    End If
    stream.Close
    On Error GoTo 0
End Function

Function RegistryValue(key)
    On Error Resume Next
    RegistryValue = shell.RegRead(key)
    If Err.Number <> 0 Then RegistryValue = ""
    On Error GoTo 0
End Function

Sub StartNoConsole(line, show)
    Dim wmi, startup, status, pid, detail, env, variable, variables(), i
    On Error Resume Next
    Set wmi = GetObject("winmgmts:\\.\root\cimv2")
    Set startup = wmi.Get("Win32_ProcessStartup").SpawnInstance_
    startup.CreateFlags = CREATE_NO_WINDOW Or CREATE_UNICODE_ENVIRONMENT
    startup.ShowWindow = show
    Set env = shell.Environment("PROCESS")
    ReDim variables(env.Count - 1)
    i = 0
    For Each variable In env
        variables(i) = variable
        i = i + 1
    Next
    startup.EnvironmentVariables = variables
    status = wmi.Get("Win32_Process").Create(line, root, startup, pid)
    detail = Err.Description
    If Err.Number <> 0 Or status <> 0 Then
        shell.Popup "Jarvis could not start a console-free process. " & detail & " (" & status & ")", 0, "Jarvis OS", 16
        WScript.Quit 1
    End If
End Sub
