# WeSeek 系统架构设计

WeSeek 是一套面向 2C2G 轻量云主机设计的微信多群 / 私聊 AI 助手架构，核心目标是在极低资源占用与严格风控前提下，同时实现「物理级跨会话隔离」「低延迟口语闲聊 + 高深度联网 Pro 答疑」「受控学术与文档工具」和「热插拔私有 Prompt 覆盖层」。

## 1. 整体架构图

```mermaid
flowchart TB
    subgraph Transport["通信适配层（app/adapters/）"]
        AW["AgentWeChatAdapter\nSSE 游标续传 / 按 msg_id 去重 / 仅 read+send+media"]
        MW["MockWebAdapter\n本地零风险网页模拟群聊沙盒"]
    end

    subgraph Orchestrator["核心大脑调度（app/core/session_worker.py）"]
        W1["SessionWorker · couple\n独立队列 / 防抖 / 版本检查 / 60s出站防重"]
        W2["SessionWorker · family\n独立队列 / 低频克制护栏 / 长辈分段排版"]
        W3["SessionWorker · private\n独立队列 / 必回模式 / 情绪与参谋切换"]
        W4["SessionWorker · test\n独立队列 / friends 预设 / 隔离验证"]
    end

    subgraph Brain["路由、生成与受控工具（app/core/ & app/llm/）"]
        RT["MessageRouter\n两阶段判定 + 热对话窗口 + 自动 Pro/Search 护栏"]
        RP["ReplyResponder\nPrompt 覆盖层加载 + 联网预处理 + 清洗排版"]
        FT["ControlledFileTools\nOpenAlex/arXiv/PMC PDF + python-docx + 只读 library"]
        RM["ReminderController\n自然语言建/查/删 + 30s 周期调度 + 原生 @人"]
        BG["BudgetGuard + RateLimiter\n日软/硬限熔断 + 频控 + 两级 OUTBOUND_MODE 闸门"]
    end

    subgraph Storage["物理分库存储（data/，绝不跨库访问）"]
        GM[("global_meta.db\n费用账本 / 告警事件 / SSE 游标 / 紧急停嘴")]
        DB1[("sessions/couple/memory.db\nL1 / L2 / L3(FTS5) / stickers / reminders")]
        DB2[("sessions/family/memory.db\nL1 / L2 / L3(FTS5) / stickers / reminders")]
        DB3[("sessions/private/memory.db\nL1 / L2 / L3(FTS5) / stickers / reminders")]
        DB4[("sessions/test/memory.db\nL1 / L2 / L3(FTS5) / stickers / reminders")]
    end

    subgraph WebUI["本地控制台（app/web/ · 仅监听 127.0.0.1:8080）"]
        UI["总览与费用 / 记忆与提醒管理 / 人设热重载 / 表情包库 / 模拟沙盒"]
    end

    AW --> Orchestrator
    MW --> Orchestrator
    Orchestrator --> RT --> RP
    RP --> FT
    Orchestrator --> RM
    Orchestrator --> BG --> Transport
    W1 <--> DB1
    W2 <--> DB2
    W3 <--> DB3
    W4 <--> DB4
    BG <--> GM
    WebUI <--> Orchestrator
    WebUI <--> GM
```

## 2. 核心设计要点

### 2.1 跨会话物理隔离
- 每个白名单会话拥有独立的 `SessionWorker`、独立 `data/sessions/{session_id}/memory.db`（WAL 模式）、独立 `stickers/`、`media/`、`library/` 与 `reminders` 表。
- `global_meta.db` 仅存放跨会话系统元数据（费用台账、系统告警事件、SSE 消费游标与紧急停嘴标志），严禁存放聊天原文、记忆事实或提醒内容。

### 2.2 三层记忆与六大隐私拦截
- **L1 短期上下文**：保留最近 35–50 条非撤回消息，入库前自动执行六类敏感隐私脱敏（手机号、身份证号、银行卡号、密码/验证码、精确门牌住址、具体薪资存款），已提炼记录默认保留 90 天后自动清理。
- **L2 会话与成员档案**：`group_profile`（群风格与梗，压缩注入上限 500 字）+ `member_cards`（称呼辈分与简短画像）。
- **L3 长期事件记忆**：支持 SQLite FTS5 + 短词 LIKE + 可选百炼向量混合检索，删除时同步清除 FTS5 索引；支持群内自然语言查询、补充与本人记忆删除（严禁跨人越权）。

### 2.3 单开源主干 + 私有 Prompt 覆盖层
- `app/config.py` 读取环境变量 `PROMPTS_OVERRIDE_DIR`（默认为空）。
- 加载任意 Prompt 时按以下优先级解析（全部经 `resolve()` 越界校验，严防路径穿越）：
  1. `${PROMPTS_OVERRIDE_DIR}/<subpath>` 或 `${PROMPTS_OVERRIDE_DIR}/<filename>`
  2. 仓库内置 `prompts/core/`（核心行为准则、路由裁判、高质量检索规范、记忆提炼与每周复盘）
  3. 仓库内置 `prompts/presets/`（`couple` / `family` / `friends` / `private` 通用开箱即用人设模板）
- 会话行为通过 `config/sessions.yaml` 中的 `profile_type`（`couple` / `family` / `friends` / `private`）解耦，不再硬编码绑定具体群名。

### 2.4 三层防重发与统一外发闸门
1. **入站 SSE 去重**：`AgentWeChatAdapter` 按 `messageId` 维护有界去重表，过滤重连/游标重放事件；
2. **入库状态去重**：`SessionStore.append_message_checked()` 识别已存在的 `msg_id`，重复事件直接跳过不入回复批次；
3. **出站 60s 正文防重**：`SessionWorker._deliver_outbound_inner()` 对同一目标 60 秒内完全相同的长正文自动去重拦停；
4. **统一外发闸门**：全部文本、图片、文件与定时提醒统一经过两级 `OUTBOUND_MODE`（`off` / `shadow` / `on`）→ 紧急停嘴 → 预算硬限 → 安静时段（显式 `@`/私聊/定时提醒除外）→ 频率限速 → 拟人打字延迟。
