# `agent-wechat-native`（v4.13.0）HTTP / SSE 接口契约说明

> 参考基线：`ghcr.io/thisnick/agent-wechat-native@sha256:9562586a046eefdd72c5b17266f4acb066853fe5d0c5d90140297a320ff284ef`（`v4.13.0`，向后兼容 `v4.0.0` 契约，并内置每 24 小时定时静默续期与 `-13` 续期保护），对应上游 `thisnick/agent-wechat` `interfaces/http/openapi.json`。  
> 最小权限红线：WeSeek 仅使用 `read + send + media` 作用域，不调用任何 `login` / `admin` / 加好友 / 拉人踢人 / 改群名 / 朋友圈接口。

---

## 1. 账号在线状态（`GET /v1/accounts/{a}`）

关键字段：
- `id`：守护进程账号 ID（如 `account-demo-0001`）
- `authenticated`：`true` / `false`
- `connection`：常见值 `"online"`（在线）/ `"disconnected"`（未登录或离线）
- `ownUsername`：当前已登录账号自身用户名（用于排除自回环和自身 `@`）
- `incomingTransport`：如 `"native_push"` / `"disconnected"`

判定规范：
- `authenticated is False` 或 `connection` 处于明确离线枚举（`disconnected` / `offline` / `logged_out` / `error` / `unauthenticated`）→ 判离线（Watchdog 连续 3 次失败暂停外发并告警）；
- `authenticated is True` 且 `connection in {"online", "connected", "ready"}` → 判在线；
- 其他未见过的值按在线处理并仅告警 1 次，避免误暂停。

---

## 2. 群信息与群成员（`GET /groups/{room}` & `GET /groups/{room}/members`）

- 群成员分页返回 `items[]`（`id`、`username`、`roomDisplayName`、`displayName`、`nickname`、`mentionName`、`alias`）。
- **展示名优先级**：`roomDisplayName` → `displayName` → `nickname` → 兜底 `群友#<固定4位短号>`，防止原始内部 ID 进入模型上下文、记忆库或回复文本。
- 同时识别机器人自身群昵称并加入当前会话运行时别名列表。

---

## 3. SSE 事件与 `NativeMessage` → `UnifiedMessage` 映射

| 场景 | SSE `kind` | `type` | `appMessageType` | 上游关键字段 | `UnifiedMessage` 映射 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 纯文本 | `message.committed` | `1` | `null` | `body`、`mentions` | `msg_type="text"`, `text=body` |
| `@机器人` | `message.committed` | `1` | `null` | `mentions.self=true` / `mentions.userIds` | `is_mentioned=True`, `mention_all=False` |
| `@所有人` | `message.committed` | `1` | `null` | `mentions.all=true` | `is_mentioned=False`, `mention_all=True` |
| 引用消息 | `message.committed` | `49` | `57` | `quote.embeddedText`、`quote.embeddedLink`、`quote.direction` | `msg_type="quote"`, `is_reply_to_bot=(direction=="outgoing")` |
| 图片 | `message.committed` | `3` | `null` | 附件 `original` / `standard` / `thumbnail` | `msg_type="image"`, 选 `variant="standard"` |
| 表情包 | `message.committed` | `47` 或 `49` | `null` 或 `8` | 附件 `kind="sticker"`, `variant="original"` | `msg_type="sticker"`, 选 `variant="original"` |
| 语音 | `message.committed` | `34` | `null` | 附件 `kind="voice"`, `variant="normal"` | `msg_type="voice"`, 选 `variant="normal"`（必要时经 `ffmpeg` 转码） |
| 撤回 | `message.recalled` | `10000` | `null` | `data.messageId`, `recall` | `msg_type="revoke"`, `target_msg_id=data.messageId` |
| 分享链接 | `message.committed` | `49` | `5` | `link.sourceName`、`link.title`、`link.description`、`link.url` | `msg_type="link"`, 不下载附件 |
| 视频号卡片 | `message.committed` | `49` | `51` | `link.sourceName`、`link.title`、`link.durationSeconds` | `msg_type="other"`, `[视频号分享: 博主 - 标题]`，不下载视频流 |
| 原生小视频 | `message.committed` | `43` | `null` | — | `msg_type="other"`, `[视频/小视频，无法查看画面]`，不下载视频流 |
| 合并转发 | `message.committed` | `49` | `19` | `chatHistory` | `msg_type="forward"` |

---

## 4. 媒体下载四步流程

1. `GET /v1/accounts/{a}/messages/{id}/media` 获取附件清单；
2. 若 `state != "available"`，调用 `POST /v1/accounts/{a}/messages/{id}/media-transfers`，请求体严格为 `{"messageId", "assetId", "quality"}`（图片 `standard`、表情 `best`、语音 `normal`）；
3. 轮询 `GET /v1/accounts/{a}/media-jobs/{jobId}` 至终态（`available` / `failed` / `cancelled` / `expired` / `unsupported`）；
4. 调用 `GET /v1/accounts/{a}/media/{assetId}/content` 拉取字节流并写入本会话独立 `media/`。

---

## 5. 文本、引用、`@` 与文件发送契约

### 5.1 文本发送（`POST /v1/accounts/{a}/sends`，必带 `Idempotency-Key`）
```json
{
  "threadId": "demo_group_001",
  "text": "到点啦，记得喝水",
  "quote": {
    "messageId": "msg_demo_001",
    "serverId": "1000000000001"
  },
  "mentions": {
    "userIds": ["user_alice", "user_bob"]
  }
}
```
- `quote`（可选）：群聊有新消息插队时自动携带，需原始 `messageId` 与字符串 `serverId`；
- `mentions`（可选，仅群聊允许）：传入非重复 `userIds`（不含机器人自身），省略 `positions` 时守护进程自动将 `@昵称` 置于正文前；
- 终态枚举：`accepted`（成功）、`failed`（失败）、`needs_review`（状态未知，严禁更换 `Idempotency-Key` 重发）、`cancelled`（已取消）。

### 5.2 两步发图片 / 发文件（仅需 `send` 作用域）
1. **上传暂存字节**：`POST /v1/accounts/{a}/uploads`（`multipart/form-data`，仅包含唯一 part `file`，携带文件名与 MIME 类型），返回 `201 Created` 及 `id`（`sourceId`）；
2. **发起发送**：`POST /v1/accounts/{a}/sends`（带 `Idempotency-Key`，`additionalProperties: false`）：
   - 发文件（`kind: "file"`，不得附带 `imageQuality`/`videoQuality`）：
     ```json
     {
       "threadId": "demo_group_001",
       "kind": "file",
       "sourceId": "src_demo_001"
     }
     ```
   - 随后轮询 `GET /v1/accounts/{a}/media-jobs/{id}` 至终态。
