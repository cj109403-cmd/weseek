# WeSeek Windows Server + 官方 PC 微信 (wxauto4) 一键环境初始化脚本
# 用法（在项目根目录以管理员 PowerShell 运行）：
#   powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_wxauto.ps1

$ErrorActionPreference = "Stop"

Write-Host "=== 1. 检查 Python 3.12 ===" -ForegroundColor Cyan
python --version

if (-not (Test-Path ".venv")) {
    Write-Host "=== 2. 创建虚拟环境 .venv ===" -ForegroundColor Cyan
    python -m venv .venv
}

Write-Host "=== 3. 安装依赖 (requirements-windows.txt) ===" -ForegroundColor Cyan
.\.venv\Scripts\python.exe -m pip install --upgrade pip -i https://pypi.tuna.tsinghua.edu.cn/simple
.\.venv\Scripts\pip.exe install -r requirements-windows.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

Write-Host "=== 4. 开启微信 4.x UIAutomation 控件树注册表标记 (RunningState=1) ===" -ForegroundColor Cyan
reg add "HKCU\Software\Microsoft\Narrator\NoRoam" /v RunningState /t REG_DWORD /d 1 /f | Out-Null

Write-Host "=== 5. 检查配置与目录 ===" -ForegroundColor Cyan
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "[提示] 已生成 .env，请填入 DEEPSEEK_API_KEY / ADMIN_TOKEN，并将 ADAPTER_MODE 设为 wxauto" -ForegroundColor Yellow
}

Write-Host "=== 6. 运行本地配置自检 ===" -ForegroundColor Cyan
.\.venv\Scripts\python.exe -c "from app.config import load_config; c = load_config(); print('Prompts OK:', len(c.validate_all_prompts()), 'ADAPTER_MODE:', c.env.adapter_mode)"

Write-Host ""
Write-Host "安装完成！启动前请确保：" -ForegroundColor Green
Write-Host "  1) 已安装 Microsoft VC++ x64 Redistributable，并登录腾讯官方签名 PC 微信 4.1.8.x（建议关闭自动更新）；"
Write-Host "  2) config\sessions.yaml 中各会话的 wechat_thread_id 填的是微信侧栏中的【精确群名/好友备注名】；"
Write-Host "  3) 启动命令：.\.venv\Scripts\python.exe -m app.main"
Write-Host "  4) 若通过 RDP 远程桌面连接，断开前务必右键以管理员运行 .\scripts\disconnect_rdp_keep_gui.bat，避免锁屏导致 UIAutomation 冻结。"
