# email-mcp

多账号邮箱 MCP Server（stdio，纯 Python 标准库，JSON-RPC 2.0 / MCP 工具协议）。
账号与密码只从 `C:/my/key/vault.json` 读取，不写进配置文件、不打印到日志或错误信息。

## 账号配置（vault.json）

账号与密码放在 `C:/my/key/vault.json`（可用 `EMAIL_VAULT_PATH` 覆盖）的 `email.accounts` 下，
每个账号一个 id，结构示例：

```json
{
  "email": {
    "accounts": {
      "qq": {
        "label": "QQ邮箱",
        "address": "you@qq.com",
        "username": "you@qq.com",
        "password": "<QQ 16 位授权码>",
        "imap": { "host": "imap.qq.com", "port": 993, "tls": true, "starttls": false },
        "smtp": { "host": "smtp.qq.com", "port": 465, "tls": true, "starttls": false },
        "readonly": false,
        "note": "QQ 邮箱需在网页设置里开启 IMAP/SMTP 后用授权码"
      },
      "school": {
        "label": "学校邮箱",
        "address": "you@school.example.edu",
        "username": "you@school.example.edu",
        "password": "<邮箱登录密码>",
        "imap": { "host": "imap.qiye.163.com", "port": 993, "tls": true, "starttls": false },
        "smtp": { "host": "smtp.qiye.163.com", "port": 465, "tls": true, "starttls": false },
        "readonly": false,
        "note": "网易企业邮宿主按学校实际配置填 host/port"
      },
      "gmail": {
        "address": "you@gmail.com",
        "username": "you@gmail.com",
        "password": "<Google 应用专用密码>",
        "imap": { "host": "imap.gmail.com", "port": 993, "tls": true },
        "smtp": { "host": "smtp.gmail.com", "port": 465, "tls": true },
        "proxy": "http://127.0.0.1:17890",
        "note": "需开启两步验证生成应用专用密码；IMAP 993 需网络放行或改用 Gmail API OAuth"
      },
      "outlook": {
        "address": "you@outlook.com",
        "username": "you@outlook.com",
        "password": "<应用密码或留待 OAuth2>",
        "imap": { "host": "outlook.office365.com", "port": 993, "tls": true },
        "smtp": { "host": "smtp-mail.outlook.com", "port": 587, "tls": false, "starttls": true },
        "note": "微软个人账号已禁用 Basic 认证，通常需要 Microsoft Graph OAuth2"
      }
    }
  }
}
```

- 每次调用现读 vault，改密码/授权码后无需重启 MCP 进程。
- 账号密码不会出现在日志、错误或 `email_list_accounts` 返回里（只返回 `has_password` / `credential_missing`）。
- `readonly: true` 的账号拒绝 `email_send` / `email_mark_read`；全局 `EMAIL_MCP_READONLY=1` 时写工具不注册。
- QQ/学校邮箱走通用 IMAP/SMTP 已验证；Gmail/Outlook 受网络与 Basic 认证限制，需 OAuth/API 路线。

## 启动

```bash
python C:/tools/email-mcp/server.py
```

stdin/stdout 为 MCP 协议（JSON 行），日志只走 stderr。接入 agent 时（以后）：把 `command` 设为
`python`（或本机 python.exe 绝对路径），`args` 设为
`["<本目录>/server.py"]`；需要只读就在该 agent 的 env 里设 `EMAIL_MCP_READONLY=1`。

## 工具

读（始终注册）：

| 工具 | 说明 |
|---|---|
| `email_list_accounts` | 列出账号、服务器、是否有密码、是否只读（不回显密码） |
| `email_list_mailboxes` | IMAP 列文件夹 |
| `email_list_messages` | 最新邮件头（UID/发件人/主题/日期/大小/已读），不改已读状态 |
| `email_search_messages` | IMAP SEARCH TEXT 搜索（UTF-8） |
| `email_read_message` | 按 UID 读正文（HTML 转文本；不标记已读）+ 附件清单 |
| `email_get_attachment` | 按 UID + 附件 index 取附件（base64，默认上限 5MB） |

写（`EMAIL_MCP_READONLY=1` 时不注册，且调用会被拒绝）：

| 工具 | 说明 |
|---|---|
| `email_send` | 以账号发信（SMTP，支持 to/cc/bcc、text/html、In-Reply-To/References） |
| `email_mark_read` | 标记已读/未读（IMAP STORE `\Seen`） |

账号级 `readonly: true` 也会拒绝写操作。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `EMAIL_VAULT_PATH` | `C:/my/key/vault.json` | vault 路径 |
| `EMAIL_MCP_READONLY` | 关 | `1`/`true`：只注册读工具并拒绝写调用 |
| `EMAIL_TIMEOUT` | `20` | IMAP/SMTP 连接超时（秒） |

## 错误码

`EMAIL_VAULT_UNAVAILABLE`、`EMAIL_CONFIG_INVALID`、`EMAIL_ACCOUNT_UNKNOWN`、`EMAIL_CREDENTIAL_MISSING`、
`EMAIL_LOGIN_FAILED`、`EMAIL_IMAP_CONNECT_FAILED`、`EMAIL_SMTP_CONNECT_FAILED`、`EMAIL_PROXY_ERROR`、
`EMAIL_MAILBOX_FAILED`、`EMAIL_MESSAGE_NOT_FOUND`、`EMAIL_ATTACHMENT_NOT_FOUND`、`EMAIL_ATTACHMENT_TOO_LARGE`、
`EMAIL_READONLY`、`EMAIL_SEND_FAILED`、`EMAIL_MARK_FAILED`、`INVALID_ARGUMENT`、`UNKNOWN_TOOL`。

## 测试

```bash
cd C:/tools/email-mcp && python test/test_email_mcp.py
```

11 项测试全部离线（假 IMAP/SMTP + 临时 vault + 真实 stdio JSON-RPC 子进程），不访问真实邮箱。
