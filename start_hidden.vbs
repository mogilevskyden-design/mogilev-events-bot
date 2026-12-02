' Launch the bot with no console window (Windows startup)
Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
WshShell.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = "C:\Users\Asus\AppData\Local\Programs\Python\Python312\pythonw.exe"
If Not fso.FileExists(pythonw) Then pythonw = "pyw.exe"
WshShell.Run """" & pythonw & """ main.py", 0, False
