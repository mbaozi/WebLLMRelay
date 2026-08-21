' WebLLMRelay 启动器(静默方式):复用 start_webllmrelay.bat 的检测/启动/打开页面逻辑。
' 已在运行 → 打开页面退出;未运行 → 后台启动服务并打开页面。
' 用法: wscript start_webllmrelay.vbs
Set ws = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
ws.Run """" & scriptDir & "\start_webllmrelay.bat""", 0, False
