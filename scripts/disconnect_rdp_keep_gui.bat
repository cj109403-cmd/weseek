@echo off
REM 安全断开远程桌面（RDP）同时保持 Windows 图形桌面激活不锁屏
REM 必须右键「以管理员身份运行」，否则断开 RDP 后锁屏会导致 wxauto UIAutomation 无法操作微信窗口！

for /f "skip=1 tokens=3" %%s in ('query user %USERNAME%') do (
  %windir%\System32\tscon.exe %%s /dest:console
)
