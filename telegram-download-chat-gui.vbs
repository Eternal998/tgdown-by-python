Set sh = CreateObject("WScript.Shell")
base = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
sh.Run """" & base & "runtime\python\pythonw.exe"" -m telegram_download_chat gui", 0, False
