r"""outlook.com 真实邮箱接入：IMAP 轮询 → Harness 信号。

个人 outlook.com 账号走微软 IMAP（imap-mail.outlook.com:993 SSL），
登录凭据必须是「应用密码」：先在微软账户开启两步验证，再到
https://account.live.com/proofs/manage/additional 生成应用密码，
填入 .env 的 OUTLOOK_IMAP_PASS（绝不进代码、绝不进日志）。

去重：邮件 Message-ID 作为信号 event_id，服务端指纹去重 + IMAP \Seen
双保险，崩溃重拉不会重复打扰。
"""

from __future__ import annotations

import email
import imaplib
import json
import re
from email.header import decode_header, make_header
from pathlib import Path
from email.utils import parseaddr
from typing import Any

DEFAULT_HOST = "imap-mail.outlook.com"
DEFAULT_PORT = 993
MAX_BODY_CHARS = 3000


def decode_mime(value: str | None) -> str:
    """解码 RFC2047 编码的邮件头（中文主题/发件人常见）。"""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _extract_body(msg: email.message.Message) -> str:
    """优先 text/plain，其次 text/html 去标签兜底。"""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return _part_text(part)
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return _strip_html(_part_text(part))
        return ""
    return _strip_html(_part_text(msg)) if msg.get_content_type() == "text/html" else _part_text(msg)


def _part_text(part: email.message.Message) -> str:
    try:
        payload = part.get_payload(decode=True)
        if payload is None:
            return str(part.get_payload() or "")
        charset = part.get_content_charset() or "utf-8"
        return payload.decode(charset, errors="replace")
    except Exception:
        return str(part.get_payload() or "")


_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(html: str) -> str:
    text = _TAG_RE.sub(" ", html)
    text = re.sub(r"&nbsp;", " ", text)
    text = re.sub(r"\s{2,}", " ", text)
    return text.strip()


def parse_message(raw: bytes) -> dict[str, Any]:
    """把一封原始邮件解析成可读字段。"""
    msg = email.message_from_bytes(raw)
    subject = decode_mime(msg.get("Subject"))
    from_raw = decode_mime(msg.get("From"))
    from_name, from_addr = parseaddr(from_raw)
    body = _extract_body(msg)
    return {
        "messageId": (msg.get("Message-ID") or "").strip() or "",
        "subject": subject,
        "fromName": from_name,
        "fromAddr": from_addr,
        "date": decode_mime(msg.get("Date")),
        "body": body[:MAX_BODY_CHARS],
    }


def build_signal(parsed: dict[str, Any], *, user: str, session_id: str = "outlook-inbox") -> dict[str, Any]:
    """一封邮件 → 一条 Harness 信号（event_id=Message-ID 供服务端去重）。"""
    who = parsed.get("fromAddr") or parsed.get("fromName") or "未知发件人"
    subject = parsed.get("subject") or "（无主题）"
    body = (parsed.get("body") or "").strip() or "（正文为空）"
    content = f"[收件箱 · {user}] 来自 {who} 主题：{subject}\n正文：{body}"
    return {
        "source": "mail",
        "session_id": session_id,
        "modality": "text",
        "event_type": "email",
        "content": content,
        "priority": 2,
        "payload": {
            "from": who,
            "subject": subject,
            "date": parsed.get("date", ""),
        },
        "event_id": parsed.get("messageId") or None,
    }


def default_host_for(user: str) -> str:
    """按邮箱域名推断 IMAP 服务器（outlook → 微软，qq/foxmail → 腾讯）。"""
    domain = (user.rsplit("@", 1)[-1] if "@" in user else "").lower()
    if domain in ("qq.com", "foxmail.com"):
        return "imap.qq.com"
    return DEFAULT_HOST


class OutlookImapPoller:
    """IMAP 连接 + UNSEEN 轮询；每条邮件产出一条信号。

    支持 outlook.com（应用密码）与 QQ 邮箱（imap.qq.com + 授权码）。
    """

    def __init__(self, user: str, password: str, *,
                 host: str | None = None, port: int = DEFAULT_PORT,
                 folder: str = "INBOX", poll_seconds: float = 30.0) -> None:
        self.user = user
        self.password = password
        self.host = host or default_host_for(user)
        self.port = port
        self.folder = folder
        self.poll_seconds = poll_seconds

    def _connect(self) -> imaplib.IMAP4_SSL:
        conn = imaplib.IMAP4_SSL(self.host, self.port)
        conn.login(self.user, self.password)
        # QQ 邮箱要求登录后先发 IMAP ID（RFC 297），否则 SELECT 报
        # "Unsafe Login"；其他服务器不支持时静默忽略。
        try:
            conn.xatom("ID", '("name" "personal-agent" "version" "1.0.0")')
        except Exception:
            pass
        conn.select(self.folder, readonly=False)
        return conn

    def fetch_new(self, limit: int = 20) -> list[dict[str, Any]]:
        """拉取未读邮件并逐条标记已读；返回信号列表（不含凭据）。"""
        conn = self._connect()
        signals: list[dict[str, Any]] = []
        try:
            status, data = conn.uid("search", None, "UNSEEN")
            if status != "OK":
                return signals
            uids = (data[0].split() if data and data[0] else [])[:limit]
            for uid in uids:
                status, fetched = conn.uid("fetch", uid, "(RFC822)")
                if status != "OK" or not fetched or not isinstance(fetched[0], tuple):
                    continue
                parsed = parse_message(bytes(fetched[0][1]))
                parsed["_uid"] = uid.decode()
                signals.append(parsed)
            # 拉取即标记已读：服务端 event_id 去重兜底，重连不重复打扰
            if uids:
                for uid in uids:
                    conn.uid("store", uid, "+FLAGS", "\\Seen")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        return signals


# ─── OAuth2 设备码流程（微软已禁用个人账号 IMAP 基础认证） ───────

DEVICE_CODE_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
IMAP_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All"
_TOKEN_PATH = Path(__file__).resolve().parents[1] / "data" / "outlook_token.json"


class TokenFlowRequired(Exception):
    """需要用户完成设备码授权（打印代码、等待浏览器确认）。"""


def _post_form(url: str, form: dict[str, str]) -> dict[str, Any]:
    import urllib.error
    import urllib.parse
    import urllib.request

    body = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"微软接口 {url.rsplit('/', 1)[-1]} 返回 HTTP {exc.code}：{detail[:400]}") from exc


def request_device_code(client_id: str) -> dict[str, Any]:
    """向微软申请设备码；返回 user_code / verification_uri / interval。"""
    return _post_form(DEVICE_CODE_URL, {
        "client_id": client_id,
        "scope": IMAP_SCOPE,
    })


def poll_device_token(client_id: str, device_code: str, interval: float = 1.0,
                      timeout: float = 900.0) -> dict[str, Any]:
    """轮询授权结果；用户完成浏览器确认后返回 token dict。"""
    import time as _time

    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        try:
            data = _post_form(TOKEN_URL, {
                "client_id": client_id,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": device_code,
            })
            if "access_token" in data:
                return data
            error = data.get("error", "")
            if error == "authorization_pending":
                _time.sleep(interval)
                continue
            raise TokenFlowRequired(f"设备码授权失败：{error or data.get('error_description', '未知')}")
        except TokenFlowRequired:
            raise
        except Exception:
            _time.sleep(interval)
    raise TokenFlowRequired("设备码授权超时（15 分钟）")


def refresh_access_token(client_id: str, refresh_token: str) -> dict[str, Any]:
    """用 refresh_token 静默换新 access_token（无需用户再次确认）。"""
    return _post_form(TOKEN_URL, {
        "client_id": client_id,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "scope": IMAP_SCOPE,
    })


class OutlookOAuthPoller(OutlookImapPoller):
    """XOAUTH2 版 IMAP 轮询：设备码授权一次，之后静默刷新令牌。"""

    def __init__(self, user: str, client_id: str, *, host: str | None = None,
                 port: int = DEFAULT_PORT, folder: str = "INBOX",
                 token_path: Path | None = None) -> None:
        super().__init__(user=user, password="", host=host or default_host_for(user),
                         port=port, folder=folder)
        self.client_id = client_id
        self.token_path = token_path or _TOKEN_PATH

    def _device_flow(self) -> dict[str, Any]:
        """交互式设备码授权：打印一次性代码，用户浏览器确认后换 token。"""
        code = request_device_code(self.client_id)
        print("请在浏览器打开 https://microsoft.com/link 并输入以下代码完成授权：")
        print(f"    {code.get('user_code', '')}")
        print(f"（{code.get('verification_uri', 'https://microsoft.com/link')}，"
              f"有效期 {int(code.get('expires_in', 900))} 秒）")
        token = poll_device_token(self.client_id, code["device_code"],
                                  interval=float(code.get("interval", 5)))
        self._save_token(token)
        return token

    def _save_token(self, token: dict[str, Any]) -> None:
        import time as _time

        payload = {
            "access_token": token.get("access_token", ""),
            "refresh_token": token.get("refresh_token", ""),
            "expires_at": _time.time() + int(token.get("expires_in", 3600)) - 60,
        }
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def _load_token(self) -> dict[str, Any] | None:
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _access_token(self, interactive: bool = True) -> str:
        token = self._load_token()
        if not token or not token.get("access_token"):
            if not interactive:
                raise TokenFlowRequired("缺少 access_token，请先完成设备码授权")
            self._device_flow()
            token = self._load_token() or {}
        import time as _time

        if _time.time() >= float(token.get("expires_at", 0)):
            fresh = refresh_access_token(self.client_id, token.get("refresh_token", ""))
            self._save_token(fresh)
            token = fresh
        return str(token.get("access_token", ""))

    def _connect(self) -> imaplib.IMAP4_SSL:
        import base64

        access = self._access_token()
        conn = imaplib.IMAP4_SSL(self.host, self.port)
        auth = f"user={self.user}\x01auth=Bearer {access}\x01\x01"
        conn.authenticate("XOAUTH2", lambda _: base64.b64encode(auth.encode("utf-8")))
        conn.select(self.folder, readonly=False)
        return conn
