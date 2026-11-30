' Запуск бота без окна консоли (для автозапуска при входе в Windows)
Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "C:\Users\Asus\Documents\Проект по умолчанию\mogilev-events-bot"
WshShell.Run """C:\Users\Asus\AppData\Local\Programs\Python\Python312\python.exe"" main.py", 0, False
