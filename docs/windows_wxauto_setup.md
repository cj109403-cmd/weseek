# Windows + Official PC WeChat (`wxauto4` UIAutomation) Deployment Guide

> **Recommended Low-Risk Mode**: Runs the **official Tencent-signed Windows PC WeChat client** driven strictly via Windows UIAutomation (`wxauto4`, zero protocol reverse engineering, zero DLL hooks), while reusing 100% of WeSeek's isolated SQLite memory, DeepSeek Flash/Pro routing, web grounding, academic PDFs, `.docx` generation, scheduled reminders, and autonomous sticker hunter.

---

## Why `wxauto4` Multi-Session Polling (`v4_session_poll`)?

1. **Zero Reverse-Engineered Protocol**: All encryption, heartbeat, and anti-abuse checks are handled natively by Tencent's official Windows WeChat client.
2. **Works on WeChat 4.1.x Without the Free-Edition 1-Chat Cap**: `wxauto4` free edition caps `AddListenChat()` subwindows to 1 chat. WeSeek's `WxAutoAdapter` automatically detects `wxauto4` and uses **main-window multi-session sidebar polling (`v4_session_poll`)**, monitoring all 4 bound chats simultaneously with zero extra Qt subwindows and lower RAM usage.
3. **Fits on 2 vCPU / 2 GB RAM Windows Server**: With a 4096 MB fixed Windows PageFile and non-essential services disabled, Windows Server 2019 + WeChat 4.1.8 + WeSeek runs comfortably (~1.4 GB RAM used / 4 GB PageFile headroom).

---

## 1. Prerequisites on Windows (PC or Windows Server 2019/2022)

1. **Python 3.12 (64-bit)** (check `Add python.exe to PATH`) and **Microsoft Visual C++ x64 Redistributable** (required by `pywin32` / `wxauto4`).
2. **Official Signed Windows PC WeChat `4.1.8.x`** (e.g., `v4.1.8` build `107` — verify Tencent Authenticode signature!).
   - *Important*: Newer `4.2.x` builds currently hide the logged-in main window's UIAutomation child tree (`Qt51514QWindowIcon` with 0 children), while older `3.9.x` builds may trigger Tencent's "version too low" login prompt. `4.1.8.x` passes login checks and exposes the native `mmui::MainWindow` UIA tree cleanly.
   - **Disable Auto-Update**: After installing `4.1.8.x`, rename `WeixinUpdate.exe` (inside `C:\Program Files\Tencent\Weixin\4.1.8.*\`) to `WeixinUpdate.exe.disabled` so WeChat doesn't silently upgrade into `4.2.x`.
3. **Enable WeChat 4.x UIAutomation Tree**:
   WeChat 4.x checks `HKCU\Software\Microsoft\Narrator\NoRoam\RunningState == 1` at process startup before exposing `mmui::` controls:
   ```cmd
   reg add "HKCU\Software\Microsoft\Narrator\NoRoam" /v RunningState /t REG_DWORD /d 1 /f
   ```
   *(WeSeek's `setup_windows_wxauto.ps1` and `WxAutoAdapter` set this automatically; restart WeChat once after setting it.)*
4. **2C2G Server Tuning (if running on 2 GB RAM)**:
   - Set a fixed `4096 MB` PageFile (`C:\pagefile.sys`) and reboot once.
   - Disable screen timeout, sleep, screensaver, and lock screen (`powercfg /change monitor-timeout-ac 0`, `ScreenSaveActive=0`, `NoLockScreen=1`).
   - Keep port `8080` strictly closed to the public internet (WeSeek binds `127.0.0.1:8080` only).

---

## 2. Install Dependencies & Configure WeSeek

Open an Administrator PowerShell in your WeSeek folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows_wxauto.ps1
```

Edit `.env`:

```ini
ADAPTER_MODE=wxauto
OUTBOUND_MODE=on
ADMIN_TOKEN=your_strong_random_token_here
WXAUTO_POLL_INTERVAL_SEC=1.5
# Optional: leave empty to auto-detect logged-in WeChat nickname
WXAUTO_BOT_NAME=
```

Edit `config/sessions.yaml` and set each session's `wechat_thread_id` to the **exact group name or contact remark shown in WeChat's left sidebar** (for example: `DemoCoupleGroup`, `FamilyGroup`, `Alice`, `TestGroup`), and ensure `bot_aliases` includes your bot's WeChat nickname.

---

## 3. Run in the Interactive Desktop Session

Start WeSeek inside the logged-in Windows desktop session (not a headless SSH session 0):

```powershell
.\.venv\Scripts\python.exe -m app.main
```

Verify locally:
- `http://127.0.0.1:8080/healthz` returns `{"ok":true}`.
- Startup logs show `WxAutoAdapter 启动成功（官方 PC 微信 v4_session_poll UIAutomation）... 已监听 N 个会话`.

---

## 4. Crucial Tip: Disconnecting RDP Without Locking the Screen

> **Closing Microsoft Remote Desktop (RDP) with the `×` button locks the Windows session, which freezes UIAutomation!**

- Before disconnecting an RDP session, **right-click → Run as administrator** on `scripts\disconnect_rdp_keep_gui.bat` (runs `tscon` to hand the session back to the unlocked local console).
- Closing a cloud provider's browser VNC console does **not** lock the screen.
