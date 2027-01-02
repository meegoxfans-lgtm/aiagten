# 邮箱接入操作文档（一次性设置）

支持两类邮箱，按邮箱域名自动识别 IMAP 服务器（`tools.outlook_imap.default_host_for`）：

| 邮箱 | IMAP 服务器 | 认证方式 | 参考 |
|---|---|---|---|
| QQ 邮箱 / foxmail | `imap.qq.com` | **授权码**（基础认证） | 见下方「QQ 邮箱接入」 |
| outlook.com 个人 | `imap-mail.outlook.com` | OAuth2 设备码 | 见下方「outlook.com 接入」 |

---

## QQ 邮箱接入（推荐，最简单，约 3 分钟）

QQ 邮箱 IMAP 不需要 OAuth，只需在网页版生成一个**授权码**：

1. 浏览器打开 `https://mail.qq.com` 登录 → **设置** → **账户**。
2. 找到「POP3/IMAP/SMTP/Exchange/……服务」，**开启「IMAP/SMTP 服务」**
   （需要手机短信验证）。
3. 开启后会生成一个 **16 位授权码**（只显示一次，注意保存；忘了可以重新生成）。
4. 打开首页 `http://127.0.0.1:8000` → **设置** → **邮箱配置** 分区：
   - 邮箱账号填 `你的QQ号@qq.com`
   - 授权码 / 应用密码 填刚生成的 16 位授权码
   - IMAP 服务器留空（自动按域名选 `imap.qq.com`）
   - 点 **保存到 .env**
5. 启动监听：`D:/Program/Python/python scripts/outlook_imap_watch.py`
   （QQ 邮箱自动走授权码基础认证，忽略 OAuth 配置）。

注意：QQ 邮箱授权码登录后，轮询器会自动发送 IMAP ID 命令
（QQ 要求，否则 SELECT 报 `Unsafe Login`）；`Message-ID` 去重逻辑与 outlook 相同。

---

## outlook.com 接入（OAuth2 设备码）

个人 outlook.com 已被微软禁用 IMAP 基础认证（应用密码方式报
`Basic authentication is disabled`），必须走 **OAuth2 设备码流程**：
注册一个 Azure 应用 → 授权一次 → 之后令牌自动刷新，邮件每 30 秒自动进 Harness。

整个过程约 5 分钟，只需操作一次。

---

## 第 1 步：注册 Azure 应用（约 3 分钟）

1. 浏览器打开（用要收邮件的 outlook.com 账号登录）：

   ```
   https://portal.azure.com/#blade/Microsoft_AAD_IAM/ActiveDirectoryMenuBlade/RegisteredApps
   ```

2. 顶部搜索框输入 **App registrations**，回车进入「应用注册」列表页。
3. 页面顶部按钮点 **New registration（新注册）**。
4. 填写：
   - **Name（名称）**：随便填，如 `personal-mail-poller`
   - **Supported account types（支持的账户类型）**：
     选第二个「Accounts in any organizational directory or any Microsoft
     personal account（任何组织目录中的账户或个人 Microsoft 账户）」
   - **Redirect URI（重定向 URI）**：**留空**（设备码流程不需要）
5. 点 **Register（注册）**。

### 拿到 Application (client) ID

注册后会自动跳到应用的「概述」页：

- 页面顶部是应用名，**正下方第一行大 UUID（格式如
  `c44b4083-3bb0-49c1-b47d-974e53cbdf3c`）就是 Application (client) ID**
- 点 UUID 右侧的复制按钮保存

如果没自动跳到概述页：左上角搜索 `App registrations` → 点应用名进入。

### 开启「允许公共客户端流」（必需，否则设备码授权被拒）

1. 应用「概述」页左侧菜单找 **Authentication（身份验证）**，点进去。
2. 页面一直拉到最底部 **Advanced settings（高级设置）**。
3. 找到 **Allow public client flows（允许公共客户端流）**，下拉选 **Yes（是）**。
4. 页面底部 **Save（保存）**。

---

## 第 2 步：填写到首页设置页（1 分钟）

1. 打开首页 `http://127.0.0.1:8000`。
2. 顶部导航点 **设置** → **邮箱配置（outlook.com）** 分区。
3. 「OAuth 应用 ID」粘贴第 1 步复制的 Application (client) ID。
4. 点 **保存到 .env**。

（邮箱账号 aiff@outlook.com 已配置；应用密码一栏个人账号不需要填。）

---

## 第 3 步：启动监听 + 完成授权（1 分钟）

在项目目录运行：

```
cd D:/langai/new-agten
D:/Program/Python/python scripts/outlook_imap_watch.py
```

终端会打印类似内容：

```
outlook.com 监听已启动：aiff@outlook.com @ imap-mail.outlook.com（OAuth2 设备码）...
请在浏览器打开 https://microsoft.com/link 并输入以下代码完成授权：
    WDX-4QF7
（microsoft.com/link，有效期 900 秒）
```

此时：

1. 浏览器打开 https://microsoft.com/link
2. 输入终端打印的一次性代码（如 `WDX-4QF7`）
3. 用 outlook.com 账号登录并点确认授权

授权成功后终端继续轮询，日志不再打印授权提示。令牌保存在
`data/outlook_token.json`（含密钥，**不要分享这个文件**），过期自动刷新，
以后启动监听**无需再次授权**。

按 `Ctrl+C` 可随时停止监听，重新运行即恢复。

---

## 第 4 步：验证邮件真的进来了

1. 用别的邮箱（或手机）给 aiff@outlook.com 发一封测试邮件。
2. 等待约 30 秒，终端出现 `✓ 邮件主题`。
3. 刷新首页 **Harness** 页：
   - 「事件」标签 → 看到邮件原文（来源 mail、优先级、状态）
   - 「候选」标签 → 看到提炼出的待办/记忆条目（确认后入 Wiki）
   - 含截止时间/等待回复的邮件 → 「提醒」标签出现主动推送

---

## 故障排查

| 现象 | 原因与处理 |
|---|---|
| 终端报 `微软接口 devicecode 返回 HTTP 400 ... AADSTS9002332 ... configured for use by Azure Active Directory users only` | 应用注册时账户类型选成了"仅组织账户"：应用注册 → 点应用 → **Manifest editor（清单编辑器）** → 把 `signInAudience` 改为 `AzureADandPersonalMicrosoftAccount`（或 `availableToOtherTenants` 设为 `true`）→ 保存，30 秒内脚本自动重试成功 |
| 终端报 `设备码授权失败：...` | 授权码输错或过期；重新运行脚本拿新码 |
| `Basic authentication is disabled` | 走的还是基础认证：确认设置页已填 OAuth 应用 ID 且保存成功 |
| 终端报 `缺少邮箱账号/应用密码` | `.env` 的 OUTLOOK_IMAP_USER 为空；回设置页检查 |
| 邮件到了但 Harness 页没有 | 主服务 8000 没在跑；`python app.py` 启动后刷新页面 |
| 重复授权提示 | 令牌文件 `data/outlook_token.json` 已存在属正常（每次过期会静默刷新） |
| 想换邮箱/重新授权 | 删除 `data/outlook_token.json` 后重新运行脚本 |

## 安全说明

- 应用密码/client ID 只写本地 `.env` 与 Azure 门户，不进代码、不进日志。
- `data/outlook_token.json` 存有访问令牌，含密钥，勿提交到 Git（已在 .gitignore 范围外，建议手动加入忽略）。
- 监听脚本只读收件箱（UNSEEN → 标记已读），不会改动或删除任何邮件。
