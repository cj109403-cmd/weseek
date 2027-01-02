# WeSeek

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

<p align="center">
  <strong>轻量、安全、物理隔离的多群与私聊微信 AI 助手（基于 DeepSeek Flash + V4 Pro）</strong>
</p>

WeSeek 是一个面向 **2 核 2GB 轻量服务器**（或本地常开主机）设计的自托管微信 AI 群友与私人参谋系统。它采用精简去扮演化提示词释放 DeepSeek 原生清醒、直爽带点冷幽默的表达风格，结合 DeepSeek Flash 极速路由/多模态预处理与 DeepSeek Pro 深度联网推理，提供**跨会话物理隔离记忆、双态纯文本微信排版、学术论文 PDF 直下、自动 Word 资料整理、热对话免 `@` 续接、群内原生引用回复、物理隔离定时提醒（含 `@人`）、拟人化发消息节奏、官方安全提醒自动熔断**以及自带的 **本地零风险网页模拟群聊沙盒**。

---

## 核心特性

- **严格物理隔离（零串群）**：每个会话拥有独立异步 `SessionWorker`、独立 `data/sessions/{session_id}/memory.db`（SQLite WAL + FTS5）、独立 `stickers/`、`media/`、`library/` 与 `reminders` 表，绝不跨库读取。
- **双模型协同 + 自动高配联网**：
  - 日常闲聊由 `deepseek-flash` 低成本快速响应（轻松短句、表情包斗图）；
  - 涉及吃喝探店、测评、升学政策、考试复习、医疗社保、家电对比、学术文献或转发链接核实时，自动开启 `mode="task" + need_pro + need_search`（Flash 联网/读链接整理事实摘要 → Pro 深度推理），并在耗时任务前自然发送轻量缓冲短句。
- **去扮演化原生风格 + 微信双态纯文本排版**：
  - 精简提示词不捆绑死板剧本与客服尾缀，释放模型原生分寸感与幽默感；
  - 彻底区分闲聊（自然短句）与办事答疑（正常标点、空行分段、`【小标题】`、`· ` 分点，剥离 `**`/`###`/`[1][2]` 角标）。
- **受控文件与学术工具（无 Shell / 无任意路径访问）**：
  - 对接 OpenAlex / arXiv / Europe PMC 免费公开 API，有 Open Access 直链时自动下载 PDF（≤15MB、20s 超时、发完即删）发群；
  - 内置 `python-docx`，按需或当 `mode="task"` 结构化干货超过 500 字时自动排版生成 `.docx` 发群；
  - 每会话独立只读 `library/` 资料库，防路径穿越。
- **高眼力见交互与定时提醒**：
  - 热对话窗口（普通群 120s / 家庭群 90s）支持免 `@` 顺嘴追问（群友互聊保持安静）；
  - 群聊回复期间有新消息插队时自动携带原生 `quote` 引用回复；
  - 支持微信视频号卡片标题/博主轻量提取（不下载视频流，绝不装看懂瞎编）；
  - 物理隔离定时提醒（支持一次性 / 每日 / 每周循环，自然语言建/查/删，到点支持原生 `@人` 弹窗且穿透深夜安静时段）。
- **三套可插拔通信适配器（推荐官方 PC 微信 UIAutomation 路线）**：
  - **`wxauto`（低风险推荐方案）**：直接驱动**腾讯官方正版签名 Windows PC 微信 `4.1.8.x`**（基于微软 UIAutomation / `wxauto4`，零逆向协议、零 DLL Hook）。内置 **`v4_session_poll` 主窗口多群侧栏扫描模式**（无需开独立子窗、无免费版单群监听限制且更省内存），自动写入 `Narrator\NoRoam\RunningState=1` 解锁微信 4.x 控件树，实测在 **2 核 2GB Windows Server**（配合 4GB 固定虚拟内存）亦可稳定运行。详见 [docs/windows_wxauto_setup.md](docs/windows_wxauto_setup.md)。
  - **`mock_web`**：内置本地零风险仿微信网页沙盒，无需微信账号 2 分钟开箱试玩。
  - **`agent_wechat`（可选 Linux 守护进程模式）**：兼容 `thisnick/agent-wechat` 官方 HTTP / SSE 契约（最小权限 `read + send + media`）。
- **自主表情包收藏与联网淘图（`StickerHunter`）**：
  - 群友发送有趣表情包时自动按 SHA-256 去重收录至对应会话独立 `stickers/` 目录（物理隔离、零额外模型成本，家庭群默认关闭）；
  - 支持对话点名搜图（如“帮我搜几个可爱猫咪表情包”）与每日 15:20 定时自主淘图，经 SSRF/DNS 校验、纵横比/尺寸过滤及 DeepSeek Flash 视觉把关打标后入库。
- **拟人化发包节奏与生产级风控护栏**：
  - **拟人节奏**：首句打字延迟叠加随机抖动，长文多段回复 2.0–6.5s 自然停顿，表情包/文件随机停顿，跨消息强制保持 1.2–2.2s 防连击最小间隔；
  - **官方安全提醒硬熔断**：监听微信团队（`weixin`）安全通知，命中限制/风控提醒 1 秒内硬锁外发并推告警；
  - **长稳保活与最小权限**：默认锁定 `agent-wechat-native v4.13.0`（含每 24 小时定时静默续期与 `-13` 续期保护），仅使用 `read + send + media` 权限；两级 `OUTBOUND_MODE` 总开关（默认 `off`）+ 一键紧急停嘴 + 每日费用熔断 + 六大隐私正则硬拦截 + 后台仅监听 `127.0.0.1`。
- **单开源主干 + 私有 Prompt 覆盖层**：通过 `PROMPTS_OVERRIDE_DIR` 与 `profile_type`（`couple` / `family` / `friends` / `private`）解耦，开源代码随时升级，私人称呼与定制人设保留在本地 `prompts_custom/` 中永不提交。

---

## 系统架构

```mermaid
flowchart LR
    WX["微信 / 本地沙盒\n官方 PC 微信 (wxauto4 UIA)\n或 agent-wechat / MockWebAdapter"] -->|"事件流 / 轮询"| OR["BrainOrchestrator\n按 session_id 物理隔离"]
    OR --> W["SessionWorker\n防抖 / msg_id去重 / 版本检查"]
    W --> RT["MessageRouter\nFlash 轻量路由 + 热对话窗口"]
    RT --> RP["ReplyResponder\nFlash 联网预处理 + Pro 深度回答\n+ 微信双态纯文本清洗"]
    RP --> FT["ControlledFileTools & StickerHunter\nOA 论文 PDF / Word(.docx) / 只读 library / 表情包"]
    W --> RM["ReminderController & 30s Scheduler\n物理分库定时提醒 + 原生 @人"]
    W --> GATE["统一外发闸门\nOUTBOUND_MODE / 紧急停嘴 / 预算熔断 / 限速 / 拟人节奏"]
    GATE --> WX
    W <--> DB[("独立 memory.db\nL1/L2/L3 + FTS5 + reminders")]
    GATE <--> GM[("global_meta.db\n费用账本 / 告警 / 游标")]
    WEB["Web 本地控制台\n127.0.0.1:8080"] <--> OR
```

更详细的数据流与模块职责见 [docs/architecture.md](docs/architecture.md)。

---

## 2C2G 实测资源占用

在 2 核 2GB 轻量云主机（Docker Compose 运行 `agent-wechat-native v4.13.0` + `bot-brain`）实测：

| 组件 | 内存限制 (`mem_limit`) | 日常稳态占用 | 说明 |
| :--- | :--- | :--- | :--- |
| `bot-brain`（Python 3.12 + FastAPI + SQLite） | `512m` | ~80–130 MiB | 零本地 ML 重依赖，内置 `ffmpeg` 仅单并发按需转码 |
| `agent-wechat-native`（Rust 守护进程） | `256m` | ~25–75 MiB | 仅监听 `127.0.0.1:6174`，无公网端口 |
| **整机合计** | **768m 上限** | **~110–200 MiB** | 2GB 内存余量充足，日常 CPU 占用 < 5% |

---

## 2 分钟零风险试玩（`MockWebAdapter` 网页沙盒）

无需微信账号、无需服务器，本地 3 条命令即可在浏览器打开仿微信模拟群聊沙盒：

```bash
# 1. 创建虚拟环境并安装轻量依赖
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. 复制示例配置（仅需填入 DEEPSEEK_API_KEY；试玩可将 OUTBOUND_MODE 改为 on、ADMIN_TOKEN 留空）
cp .env.example .env

# 3. 启动本地控制台与模拟群聊沙盒（默认仅监听 127.0.0.1:8080）
python -m app.main
```

打开浏览器访问 `http://127.0.0.1:8080` 即可在「模拟群聊沙盒」体验全功能，并在「人设与参数」热编辑提示词与节奏参数。

---

## 私有配置覆盖层部署

1. 将要定制的模板复制到本地 `prompts_custom/` 目录（已被 `.gitignore` 忽略）；
2. 新建 `docker-compose.override.yml`（同样被 `.gitignore` 忽略），设置 `PROMPTS_OVERRIDE_DIR=/app/prompts_custom` 并只读挂载 `./prompts_custom:/app/prompts_custom:ro`；
3. 按需在 `.env` 中配置 `DEFAULT_CITY` / `HOME_REGION` 与各会话绑定。

> **稳定性提示**：上游 `agent-wechat` 建议有条件时尽量将协议端部署在与主力移动设备同城的本地/家庭宽带环境，而非云机房公网 IP。

官方 Windows PC 微信（`wxauto4` UIAutomation）完整部署指南见 [docs/windows_wxauto_setup.md](docs/windows_wxauto_setup.md)；Linux Docker 部署、SSH 隧道与每日 AES-256 加密热备请见 [docs/deployment.md](docs/deployment.md)。

---

## 开发与自检

```bash
# 运行防泄密安全门禁（支持读取本地 .sanitize_keywords.local 个人词黑名单）
python scripts/check_sanitized.py

# 运行全量单元测试与回归测试
pytest -q

# 校验 Docker Compose 配置渲染
docker compose --env-file .env.example config > /dev/null
```

---

## 致谢与免责声明

- **上游致谢**：感谢开源项目 [cluic/wxauto4](https://github.com/cluic/wxauto4)（官方 PC 微信 4.x UIAutomation 封装）与 [thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)（官方 HTTP / SSE 契约）。
- **免责声明**：本项目仅供个人学习、研究与自托管实验使用，遵循 MIT 协议开源。请严格遵守微信平台服务条款及相关法律法规，切勿用于群发营销、爬虫滥用或任何侵犯他人隐私的用途；因使用本项目产生的账号风险或数据责任由使用者自行承担。
