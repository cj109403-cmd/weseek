# WeSeek 部署与私有配置覆盖层指南

本文档覆盖两种运行方式：
1. **本地零风险沙盒试玩（`MockWebAdapter`）**：无需微信账号，2 分钟即可在浏览器模拟多群对话、记忆检索、Word 生成与定时提醒；
2. **2C2G Linux 服务器生产部署（Docker Compose + 私有覆盖层）**：保持开源主干干净可升级，同时通过私有目录安全挂载定制人设与密钥。

---

## 一、快速本地试玩（零微信风险）

```bash
git clone <your-weseek-repo-url>
cd weseek
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# 在 .env 中填入你的 DEEPSEEK_API_KEY（其他选项保持默认 mock_web + off/on 即可）
# 如需在网页沙盒测试回复，将 OUTBOUND_MODE 改为 on，并将 ADMIN_TOKEN 留空或设为本地口令

python -m app.main
```

浏览器打开 `http://127.0.0.1:8080`，切到「模拟群聊沙盒」页签即可直接体验。

---

## 二、生产部署（2C2G 服务器 + Docker Compose）

### 1. 准备密钥与目录权限
```bash
mkdir -p secrets data backups prompts_custom
# 写入 agent-wechat 最小权限 Token（仅授予 read + send + media，绝不授予 admin/login）
printf '%s' 'your_agent_wechat_token_here' > secrets/api-token
chmod 600 secrets/api-token

cp .env.example .env
chmod 600 .env
# 编辑 .env：填写 DEEPSEEK_API_KEY、ADMIN_TOKEN（必填强口令）、ADAPTER_MODE=agent_wechat
# 建议首次上线保持 OUTBOUND_MODE=off 或 shadow，确认收消息正常后再逐群开启 on

# 容器内 bot-brain 使用固定 UID 1000（非 root）
chown -R 1000:1000 data backups config prompts prompts_custom
```

### 2. 私有配置覆盖层（推荐：`docker-compose.override.yml`）
为了让你在跟随 WeSeek 开源主干 `git pull` 更新时**不产生任何冲突、也不把私人称呼/城市/群梗写进公开仓库**，推荐使用已被 `.gitignore` 忽略的 `prompts_custom/` + `docker-compose.override.yml`：

1. 将需要定制的人设模板拷贝到 `prompts_custom/`（文件名与内置文件同名即可自动覆盖）：
   ```bash
   cp prompts/presets/couple.example.md prompts_custom/couple.example.md
   cp prompts/presets/family.example.md prompts_custom/family.example.md
   # 按个人习惯修改 prompts_custom/*.md，例如写明自己的常用称呼、城市偏好、家庭称谓等
   ```
2. 在项目根目录新建 `docker-compose.override.yml`（已被 `.gitignore` 忽略，不会被提交）：
   ```yaml
   services:
     bot-brain:
       environment:
         PROMPTS_OVERRIDE_DIR: "/app/prompts_custom"
         DEFAULT_CITY: "你的常驻城市"
         HOME_REGION: "你的家庭所在省份"
       volumes:
         - ./prompts_custom:/app/prompts_custom:ro
   ```
3. 启动服务：
   ```bash
   docker compose up -d
   ```

> 加载优先级：`PROMPTS_OVERRIDE_DIR` 同名文件 → 仓库内置 `prompts/core/` 与 `prompts/presets/`。修改覆盖层 Markdown 后**即时热生效**，无需重建镜像。

### 3. 安全访问 Web 管理后台（严禁公网暴露端口）
WeSeek 后端硬编码强制绑定 `127.0.0.1:8080` 并启用 `TrustedHostMiddleware`，请仅通过 SSH 本地端口转发访问：

```bash
ssh -N -L 8080:127.0.0.1:8080 your_user@your_server_host
# 随后在本地浏览器访问 http://127.0.0.1:8080 并输入 ADMIN_TOKEN
```

### 4. 每日加密热备（可选）
```bash
# 将强口令单独存放在仅属主可读的文件中（如 ~/.weseek_backup_pass，chmod 600）
# 配合 crontab 每天凌晨执行：
10 4 * * * BACKUP_PASSPHRASE="$(cat ~/.weseek_backup_pass)" /path/to/weseek/scripts/backup_encrypted.sh >> /var/log/weseek_backup.log 2>&1
```

---

## 三、日常运维要点

- **单独更新大脑容器（不断开微信连接）**：
  ```bash
  docker compose build bot-brain && docker compose up -d --no-deps bot-brain
  ```
- **一键紧急停嘴**：Web 后台总览页点击「紧急停嘴」，持久化写入 `global_meta.db`，重启容器后依然保持所有会话只收不发，直至手动解除。
- **预算熔断**：`.env` 默认配置 `DAILY_BUDGET_SOFT_CNY=6.0`（触发后停主动插话、禁升 Pro）、`DAILY_BUDGET_HARD_CNY=15.0`（触发后当日全面停发，北京时间 00:00 自动重置）。
