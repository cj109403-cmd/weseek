# WeSeek

<p align="center">
  <strong>轻量、安全、物理隔离的多群与私聊微信 AI 助手（基于 DeepSeek Flash + V4 Pro）</strong>
</p>

WeSeek 是一个面向 **2 核 2GB 轻量服务器** 设计的自托管微信 AI 群友与私人参谋系统。它在保留真人松弛聊天感的同时，结合 DeepSeek Flash 极速路由/多模态预处理与 DeepSeek Pro 深度联网推理，提供**跨会话物理隔离记忆、双态纯文本微信排版、学术论文 PDF 直下、自动 Word 资料整理、热对话免 `@` 续接、群内原生引用回复、物理隔离定时提醒（含 `@人`）**以及自带的 **本地零风险网页模拟群聊沙盒**。

---

## 核心特性

- **严格物理隔离（零串群）**：每个会话拥有独立异步 `SessionWorker`、独立 `data/sessions/{session_id}/memory.db`（SQLite WAL + FTS5）、独立 `stickers/`、`media/`、`library/` 与 `reminders` 表，绝不跨库读取。
- **双模型协同 + 自动高配联网**：
  - 日常闲聊由 `deepseek-flash` 低成本快速响应（5–25 字口语短句、表情包斗图）；
  - 涉及吃喝探店、测评、升学政策、考试复习、医疗社保、家电对比、学术文献或转发链接核实时，自动开启 `mode="task" + need_pro + need_search`（Flash 联网/读链接整理事实摘要 → Pro 深度推理），并在耗时任务前秒发随机自然缓冲短句。
- **微信纯文本双态排版**：彻底区分闲聊（短句空格断句、去句末句号）与办事答疑（正常逗号句号、空行分段、`【小标题】`、`· ` 分点，剥离 `**`/`###`/`[1][2]` 角标），绝不把长文压成无换行一坨字。
- **受控文件与学术工具（无 Shell / 无任意路径访问）**：
  - 对接 OpenAlex / arXiv / Europe PMC 免费公开 API，有 Open Access 直链时自动下载 PDF（≤15MB、20s 超时、发完即删）发群；
  - 内置 `python-docx`，按需或当 `mode="task"` 结构化干货超过 500 字时自动排版生成 `.docx` 发群；
  - 每会话独立只读 `library/` 资料库，防路径穿越。
- **高眼力见交互与定时提醒**：
  - 热对话窗口（普通群 120s / 家庭群 90s）支持免 `@` 顺嘴追问（群友互聊保持安静）；
  - 群聊回复期间有新消息插队时自动携带原生 `quote` 引用回复；
  - 支持微信视频号卡片标题/博主轻量提取（不下载视频流，绝不装看懂瞎编）；
  - 物理隔离定时提醒（支持一次性 / 每日 / 每周循环，自然语言建/查/删，到点支持原生 `@人` 弹窗且穿透深夜安静时段）。
- **单开源主干 + 私有 Prompt 覆盖层**：通过 `PROMPTS_OVERRIDE_DIR` 与 `profile_type`（`couple` / `family` / `friends` / `private`）解耦，开源代码随时升级，私人称呼与定制人设保留在本地 `prompts_custom/` 中永不提交。
- **生产级风控与安全护栏**：仅使用 `agent-wechat` 的 `read + send + media` 最小权限；两级 `OUTBOUND_MODE` 总开关（默认 `off`）+ 一键「紧急停嘴」+ 三层防重发 + 每日费用软/硬限熔断 + 六大隐私正则硬拦截 + 后台强制仅监听 `127.0.0.1`。

---

## 系统架构

```mermaid
flowchart LR
    WX["微信 / 本地沙盒\nagent-wechat-native (read+send+media)\n或 MockWebAdapter"] -->|"SSE / 事件流"| OR["BrainOrchestrator\n按 session_id 物理隔离"]
    OR --> W["SessionWorker\n防抖 / msg_id去重 / 版本检查"]
    W --> RT["MessageRouter\nFlash 轻量路由 + 热对话窗口"]
    RT --> RP["ReplyResponder\nFlash 联网预处理 + Pro 深度回答\n+ 微信双态纯文本清洗"]
    RP --> FT["ControlledFileTools\nOA 论文 PDF / Word(.docx) / 只读 library"]
    W --> RM["ReminderController & 30s Scheduler\n物理分库定时提醒 + 原生 @人"]
    W --> GATE["统一外发闸门\nOUTBOUND_MODE / 紧急停嘴 / 预算熔断 / 限速 / 60s防重"]
    GATE --> WX
    W <--> DB[("独立 memory.db\nL1/L2/L3 + FTS5 + reminders")]
    GATE <--> GM[("global_meta.db\n费用账本 / 告警 / 游标")]
    WEB["Web 本地控制台\n127.0.0.1:8080"] <--> OR
```

更详细的数据流与模块职责见 [docs/architecture.md](docs/architecture.md)。

---

## 2C2G 实测资源占用

在 2 核 2GB 轻量云主机（Docker Compose 运行 `agent-wechat-native` + `bot-brain`）实测：

| 组件 | 内存限制 (`mem_limit`) | 日常稳态占用 | 说明 |
| :--- | :--- | :--- | :--- |
| `bot-brain`（Python 3.12 + FastAPI + SQLite） | `512m` | ~85–140 MiB | 零本地 ML 重依赖，内置 `ffmpeg` 仅单并发按需转码 |
| `agent-wechat-native`（Rust 守护进程） | `256m` | ~65–80 MiB | 仅监听 `127.0.0.1:6174`，无公网端口 |
| **整机合计** | **768m 上限** | **~160–220 MiB** | 2GB 内存余量充足，日常 CPU 占用 < 5% |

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

打开浏览器访问 `http://127.0.0.1:8080`：
- 切换到 **「模拟群聊沙盒」**，即可选择 `couple` / `family` / `private` / `test` 会话，自由切换虚拟发言人、测试 `@AI`、追问、撤回、查/删记忆、定时提醒、Word 生成与实时路由 JSON 调试面板；
- 切换到 **「人设与参数」** 可在线热编辑 Prompt 模板与防抖/冷却参数，立即生效。

---

## 私有配置覆盖层部署

若需在服务器上长期运行并保留个人定制人设（而不修改开源仓库内置文件），只需：
1. 将要定制的模板复制到本地 `prompts_custom/` 目录（已被 `.gitignore` 忽略）；
2. 新建 `docker-compose.override.yml`（同样被 `.gitignore` 忽略），设置 `PROMPTS_OVERRIDE_DIR=/app/prompts_custom` 并只读挂载 `./prompts_custom:/app/prompts_custom:ro`；
3. 按需在 `.env` 中配置 `DEFAULT_CITY` / `HOME_REGION` 与各会话绑定。

完整生产部署、SSH 隧道访问后台与每日 AES-256 加密热备步骤请见 [docs/deployment.md](docs/deployment.md)。

---

## 目录结构

```text
weseek/
├── app/
│   ├── adapters/        # 通信适配层：agent_wechat（官方 /v1 契约）与 mock_web 沙盒
│   ├── core/            # 路由、回复生成、双态排版清洗、受控文件工具、定时提醒、熔断与状态机
│   ├── llm/             # DeepSeek（Flash/Pro/联网/ASR）与可选 Embedding 客户端
│   ├── memory/          # 物理分库 SQLite WAL、FTS5 混合检索、隐私过滤与异步提炼
│   ├── ops/             # Watchdog 掉线保护、UTC+8 调度器与多渠道告警
│   └── web/             # 本地 Web 控制台 API 与单页前端（强制 127.0.0.1）
├── config/              # sessions.yaml（profile_type / 参数配置，无真实群号）
├── prompts/
│   ├── core/            # global_rules / router_judge / search_guidelines / memory_extract / weekly_review
│   └── presets/         # couple / family / friends / private 通用开箱即用人设模板
├── docs/                # architecture.md / deployment.md / agent_wechat_contract.md
├── scripts/             # check_sanitized.py（防泄密门禁）与 backup_encrypted.sh（加密热备）
└── tests/               # 纯 Mock 单元测试与回归测试
```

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

- **上游致谢**：真实微信协议适配层基于开源项目 [thisnick/agent-wechat](https://github.com/thisnick/agent-wechat) 的官方 HTTP / SSE 契约构建，在此向原作者及社区致谢。
- **免责声明**：本项目仅供个人学习、研究与自托管实验使用，遵循 MIT 协议开源。请严格遵守微信平台服务条款及相关法律法规，切勿用于群发营销、爬虫滥用或任何侵犯他人隐私的用途；因使用本项目产生的账号风险或数据责任由使用者自行承担。
