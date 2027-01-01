"""Owner-only Feishu DM gateway for the local SQLite task queue."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import task_queue as tasks
from feishu_store import FeishuStore, FeishuTransaction

LOG = logging.getLogger(__name__)
WORKFLOWS = {"记忆总结": "memory_summary", "事件简报": "event_digest"}
STATUS = dict(PENDING="排队中", RUNNING="运行中", CANCELLING="正在取消", CANCELLED="已取消", COMPLETED="已完成", FAILED="失败")
HELP = "私聊指令：\n运行 记忆总结 <主题>\n运行 事件简报 <主题>\n查看待跟进事项\n进度 <任务ID>\n取消 <任务ID>\n帮助"
GROUP_HELP = "群聊中 @机器人 直接提问即可；任务控制指令仅限本人私聊使用。"
MAX_EVENT_AGE = 900
FOLLOWUP_COMMAND = "查看待跟进事项"
CONTROL_WORDS = {"运行", "进度", "取消", "帮助", FOLLOWUP_COMMAND}


def _id(prefix: str, value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(prefix + r"_[a-zA-Z0-9_-]{1,128}", value) is not None


@dataclass(frozen=True)
class GroupConfig:
    chat_ids: frozenset[str]
    sender_ids: frozenset[str]
    bot_open_id: str


@dataclass(frozen=True)
class DirectMessage:
    chat_id: str
    message_id: str
    text: str
    occurred_at: float
    chat_type: str = "p2p"
    sender_open_id: str = ""


def _mention_field(mention: Any, key: str, nested: str | None = None) -> Any:
    if isinstance(mention, dict):
        value = mention.get(key)
        return value.get(nested) if nested and isinstance(value, dict) else value
    value = getattr(mention, key, None)
    return getattr(value, nested, None) if nested else value


def _strip_mentions(text: str, mentions: Any) -> str:
    for mention in mentions or ():
        key = _mention_field(mention, "key")
        if isinstance(key, str) and key.startswith("@"):
            text = text.replace(key, "")
    return text.strip()


def parse_event(data: Any, app_id: str, owner_id: str, now: float,
                group_config: GroupConfig | None = None) -> DirectMessage | None:
    """Only called by the application-authenticated SDK event dispatcher."""
    try:
        header, sender, message = data.header, data.event.sender, data.event.message
        sender_open_id = sender.sender_id.open_id
        if (header.app_id != app_id or sender.sender_type != "user" or not isinstance(sender_open_id, str)
                or message.message_type != "text"
                or not _id("oc", message.chat_id) or not _id("om", message.message_id)):
            return None
        occurred_at = int(message.create_time) / 1000
        age = now - occurred_at
        if not -60 <= age <= MAX_EVENT_AGE:
            return None
        if not isinstance(message.content, str) or len(message.content) > 8192:
            return None
        payload = json.loads(message.content)
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str) or not text.strip():
            return None
        if message.chat_type == "p2p":
            if sender_open_id != owner_id:
                return None
            return DirectMessage(message.chat_id, message.message_id, text.strip(), occurred_at,
                                 "p2p", sender_open_id)
        if message.chat_type == "group" and group_config is not None:
            mentions = getattr(message, "mentions", None)
            if (message.chat_id not in group_config.chat_ids
                    or sender_open_id not in group_config.sender_ids
                    or not _id("ou", sender_open_id)
                    or not any(_mention_field(m, "id", "open_id") == group_config.bot_open_id
                               for m in mentions or ())):
                return None
            cleaned = _strip_mentions(text, mentions)
            if not cleaned:
                return None
            return DirectMessage(message.chat_id, message.message_id, cleaned, occurred_at,
                                 "group", sender_open_id)
        return None
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def log_group_event(data: Any) -> None:
    """Log only group event IDs so whitelist values can be discovered without extra scopes."""
    try:
        message = data.event.message
        if getattr(message, "chat_type", "") != "group":
            return
        mentions = getattr(message, "mentions", None) or ()
        LOG.info("群聊事件诊断：chat_id=%s sender_open_id=%s mention_open_ids=%s",
                 message.chat_id, data.event.sender.sender_id.open_id,
                 [_mention_field(m, "id", "open_id") for m in mentions])
    except (AttributeError, TypeError):
        pass


def _parse_ids(raw: str, prefix: str) -> frozenset[str]:
    values = [part.strip() for part in raw.split(",") if part.strip()]
    for value in values:
        if not _id(prefix, value):
            raise SystemExit(f"飞书配置包含无效的 {prefix}_ 标识：{value!r}")
    return frozenset(values)


def _parse_group_config(bot_open_id: str, chat_ids: str, sender_ids: str) -> GroupConfig:
    bot = bot_open_id.strip()
    if not _id("ou", bot):
        raise SystemExit("启用飞书群聊需配置有效的 FEISHU_BOT_OPEN_ID（机器人自身 open_id）。")
    chats = _parse_ids(chat_ids, "oc")
    senders = _parse_ids(sender_ids, "ou")
    if not chats or not senders:
        raise SystemExit("启用飞书群聊需配置 FEISHU_GROUP_CHAT_IDS 与 FEISHU_GROUP_ALLOWED_SENDERS 白名单。")
    return GroupConfig(chats, senders, bot)


@dataclass(frozen=True)
class Action:
    operation: str
    kind: str = ""
    label: str = ""
    argument: str = ""


def parse_action(text: str) -> Action | None:
    """None is ordinary text; invalid control syntax is never imported."""
    head = re.match(r"^([^\s：:]+)", text)
    if not text.startswith("/") and (head is None or head[1] not in CONTROL_WORDS):
        return None
    parts = text.split(maxsplit=2)
    if len(parts) == 3 and parts[0] == "运行" and parts[1] in WORKFLOWS and len(parts[2]) <= 1000:
        return Action("run", WORKFLOWS[parts[1]], parts[1], parts[2])
    if text == FOLLOWUP_COMMAND:
        return Action("run", "followup_list", FOLLOWUP_COMMAND)
    if len(parts) == 2 and parts[0] in {"进度", "取消"}:
        return Action(parts[0], argument=parts[1])
    return Action("help")


def _task_text(row: Any, *, include_result: bool = False) -> str:
    status = row["status"]
    text = f"任务 {row['id']} · {STATUS[status]} · {row['progress']}%"
    if include_result and status == tasks.STATUS_COMPLETED:
        result = tasks.decode_task_result(row["result_json"])
        body = result.get("text", "") if isinstance(result, dict) else result
        if isinstance(body, str) and body:
            text += "\n\n" + body[:4000]
            if len(body) > 4000:
                text += "\n（结果已截断；全文请在 Harness 工作台查看。）"
    elif status == tasks.STATUS_FAILED:
        text += "\n请在 Harness 工作台查看错误详情。"
    return text


async def request_chat(text: str, session_id: str, *, port: int = 8000, timeout: float = 90) -> str:
    """Forward text only to our loopback Chat API; never relay tool or reasoning events."""
    import httpx

    body = {"skill": "feishu-chat", "sessionId": session_id,
            "messages": [{"role": "user", "content": text}]}
    parts: list[str] = []
    remaining = 4001
    done = False
    async with asyncio.timeout(timeout), httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(None, connect=5)) as client:
        async with client.stream("POST", f"http://127.0.0.1:{port}/api/chat", json=body) as response:
            response.raise_for_status()
            if response.headers.get("content-type", "").split(";", 1)[0] != "application/x-ndjson":
                raise ValueError("unexpected Chat response type")
            async for line in response.aiter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                kind = event.get("type")
                if kind == "error":
                    raise RuntimeError("Chat stream reported an error")
                if kind == "done":
                    done = True
                    break
                content = event.get("content")
                if kind == "text" and isinstance(content, str) and remaining:
                    part = content[:remaining]
                    parts.append(part)
                    remaining -= len(part)
    answer = "".join(parts).strip()
    if not done or not answer:
        raise ValueError("incomplete or empty Chat response")
    if not remaining:
        return answer[:4000] + "\n（回复过长，已截断。）"
    return answer


class Gateway:
    def __init__(self, app_id: str, owner_id: str, *, import_enabled: bool = False,
                 chat_enabled: bool = False, chat_port: int = 8000,
                 group_config: GroupConfig | None = None) -> None:
        if not _id("cli", app_id) or not _id("ou", owner_id):
            raise ValueError("需要有效的飞书 App ID 和同一应用下的唯一所有者 open_id。")
        if chat_enabled and import_enabled:
            raise ValueError("飞书普通问答与 Harness 文本同步不能同时开启。")
        if group_config is not None and not chat_enabled:
            raise ValueError("飞书群聊问答需要同时启用 FEISHU_CHAT_ENABLED=1。")
        if not 1 <= chat_port <= 65535:
            raise ValueError("FEISHU_CHAT_PORT 必须为有效 TCP 端口。")
        self.app_id, self.owner_id = app_id, owner_id
        self.import_enabled = import_enabled
        self.chat_enabled = chat_enabled
        self.chat_port = chat_port
        self.group_config = group_config
        self.store = FeishuStore(app_id, owner_id)

    def help_text(self) -> str:
        return (HELP + "\n\n也可以直接发送文字提问，例如：南宁有什么好吃的？") if self.chat_enabled else HELP

    def accept(self, data: Any, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        msg = parse_event(data, self.app_id, self.owner_id, now, group_config=self.group_config)
        if msg is None:
            return False
        key = (self.app_id, self.owner_id, msg.chat_id, msg.message_id)
        if msg.chat_type == "group":
            with self.store.transaction() as tx:
                if tx.seen(key):
                    return False
                if msg.text == "帮助":
                    reply, task_id = GROUP_HELP, None
                elif tx.queue_question(key, msg.text, now, chat_type="group",
                                       sender_open_id=msg.sender_open_id):
                    return True
                else:
                    reply, task_id = "当前群聊提问较多，请稍后重新发送这条问题。", None
                tx.record_reply(key, task_id, reply, now, chat_type="group",
                                sender_open_id=msg.sender_open_id)
            return True
        action = parse_action(msg.text)
        with self.store.transaction() as tx:
            if tx.seen(key):
                return False
            if self.chat_enabled and action is None:
                if tx.queue_question(key, msg.text, now):
                    return True
                reply, task_id = "已有 3 个问题在等待或回答中，请稍后重新发送这条问题。", None
            elif self.import_enabled and action is None:
                if tx.queue_import(key, msg.text, msg.occurred_at, now):
                    return True
                reply, task_id = "Harness 同步积压已满，这条消息未同步。请稍后重新发送。", None
            else:
                reply, task_id = self._command(tx, msg.chat_id, action, now) if action else (HELP, None)
            tx.record_reply(key, task_id, reply, now)
        return True

    def _command(self, tx: FeishuTransaction, chat_id: str, action: Action, now: float) -> tuple[str, str | None]:
        scope = (self.app_id, self.owner_id, chat_id)
        if action.operation == "run":
            kind = action.kind
            if tx.active_count(scope) >= 3:
                return "已有 3 个未结束任务，请等待或取消后再试。", None
            task_id = str(uuid.uuid4())
            title = "飞书 · " + action.label
            tx.tasks.enqueue(f"harness:{kind}", title, {"title": title, "prompt": action.argument, "task_type": kind}, task_id=task_id, now=now)
            return f"已入队：{task_id}\n可发送「进度 {task_id}」或「取消 {task_id}」。基础任务的结果将回复到此私聊。", task_id
        if action.operation in {"进度", "取消"}:
            row = tx.owned_task(scope, action.argument)
            if row is None:
                return "找不到这个私聊发起的任务。", None
            if action.operation == "取消":
                status = tx.tasks.cancel(row["id"], now=now)
                return f"任务 {row['id']} · {STATUS[status]}", None
            return _task_text(row, include_result=True), None
        return self.help_text(), None

    def question_once(self, *, now: float | None = None) -> bool:
        if not self.chat_enabled:
            return False
        leased_at = time.time() if now is None else now
        row = self.store.lease_question(leased_at)
        if row is None:
            return False
        key = (self.app_id, self.owner_id, row["chat_id"], row["message_id"])
        if row["chat_type"] == "group":
            session_key = "/".join((*key[:3], row["sender_open_id"]))
            session_id = "feishu-group-chat:" + str(uuid.uuid5(uuid.NAMESPACE_URL, session_key))
        else:
            session_id = "feishu-chat:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join(key[:3])))
        if row["started_at"] is not None:
            # A previous worker may have already sent the request. Do not replay it.
            answer = "上次回答中断了，请重新发送这条问题。"
        else:
            try:
                answer = asyncio.run(request_chat(row["content"], session_id, port=self.chat_port))
            except TimeoutError:
                answer = "这次回答超时了，请稍后重新发送这条问题。"
            except Exception as exc:
                LOG.warning("飞书问答未完成（%s）", type(exc).__name__)
                answer = "这次没收到完整回答，请确认本机聊天服务正在运行，再重新发送问题。"
        self.store.finish_question(key, leased_at, answer, time.time() if now is None else now,
                                   chat_type=row["chat_type"], sender_open_id=row["sender_open_id"])
        return True

    def import_once(self, *, now: float | None = None) -> bool:
        if not self.import_enabled:
            return False
        from harness import ingest_feishu_dm

        now = time.time() if now is None else now
        row = self.store.lease_import(now)
        if row is None:
            return False
        key = (self.app_id, self.owner_id, row["chat_id"], row["message_id"])
        session = "feishu:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join(key[:3])))
        event_id = "feishu:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join(key)))
        try:
            ingest_feishu_dm(event_id, session, row["content"], row["occurred_at"])
        except Exception as exc:
            LOG.warning("飞书文本暂未同步，将重试（第 %s 次，%s）", row["attempts"] + 1, type(exc).__name__)
        else:
            self.store.mark_imported(key)
        return True

    def deliver_once(self, send: Callable[[str, str, str], None], *, now: float | None = None) -> bool:
        """Lease one durable reply; a stable provider UUID dedupes uncertain retry outcomes."""
        now = time.time() if now is None else now
        row = self.store.lease_reply(now)
        if row is None:
            return False
        phase = row["phase"]
        key = (self.app_id, self.owner_id, row["chat_id"], row["message_id"])
        text = row["reply"] if phase == "ack" else _task_text(row, include_result=True)
        if row["chat_type"] == "group" and row["sender_open_id"]:
            text = f'<at user_id="{row["sender_open_id"]}"></at> {text}'
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join((*key, phase))))
        try:
            send(row["message_id"], text, request_id)
        except Exception as exc:
            LOG.warning("飞书%s回执发送失败（第 %s 次，%s）", phase, row[f"{phase}_attempts"] + 1, type(exc).__name__)
        else:
            self.store.mark_sent(key, phase)
        return True


def _reply_sender(client: Any) -> Callable[[str, str, str], None]:
    from lark_oapi.api.im.v1 import ReplyMessageRequest, ReplyMessageRequestBody

    def send(message_id: str, text: str, request_id: str) -> None:
        body = ReplyMessageRequestBody.builder().msg_type("text").content(json.dumps({"text": text}, ensure_ascii=False)).uuid(request_id).build()
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        response = client.im.v1.message.reply(request)
        if not response.success():
            LOG.warning("飞书回复接口返回错误码 %s", response.code)
            raise RuntimeError("Feishu reply failed")
    return send


class GatewayLoops:
    """Wake on committed input; keep ingestion independent of slow reply HTTP calls."""

    def __init__(self, gateway: Gateway, send: Callable[[str, str, str], None]) -> None:
        self.gateway = gateway
        self.stop = threading.Event()
        self.lanes = [("飞书回执", lambda: gateway.deliver_once(send), threading.Event(), 0.35)]
        if gateway.import_enabled:
            self.lanes.append(("飞书文本同步", gateway.import_once, threading.Event(), 0.05))
        if gateway.chat_enabled:
            self.lanes.append(("飞书问答", gateway.question_once, threading.Event(), 0.05))
        self.threads = [threading.Thread(target=self._run, args=lane, daemon=True, name=lane[0])
                        for lane in self.lanes]

    def on_message(self, data: Any) -> None:
        if self.gateway.accept(data):
            for _, _, wake, _ in self.lanes:
                wake.set()

    def _run(self, name: str, work: Callable[[], bool], wake: threading.Event, pace: float) -> None:
        while not self.stop.is_set():
            # Clear before looking for work: input committed during the check still wakes the lane.
            wake.clear()
            try:
                worked = work()
            except Exception as exc:
                LOG.warning("%s暂不可用（%s：%s）", name, type(exc).__name__, exc)
                worked = False
            if worked:
                self.stop.wait(pace)
            else:
                # Polling is still needed for Worker completions and delayed retries.
                wake.wait(2.0)

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def close(self) -> None:
        self.stop.set()
        for _, _, wake, _ in self.lanes:
            wake.set()
        for thread in self.threads:
            thread.join(timeout=20)


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().with_name(".env"))
    if os.getenv("FEISHU_GATEWAY_ENABLED") != "1":
        print("飞书网关未启用：请先配置专用自建应用与本人权限。")
        return 0
    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    owner = os.getenv("FEISHU_OWNER_OPEN_ID", "").strip()
    if not secret or not _id("cli", app_id) or not _id("ou", owner):
        raise SystemExit("请在本机配置 FEISHU_APP_ID、FEISHU_APP_SECRET、FEISHU_OWNER_OPEN_ID。")
    if os.getenv("TASK_BROKER", "sqlite").strip().lower() != "sqlite":
        raise SystemExit("飞书网关首版仅支持 SQLite 任务队列。")
    try:
        import lark_oapi as lark
    except ImportError:
        raise SystemExit("缺少飞书 SDK：请安装 lark-oapi。") from None

    # task_queue may have been imported before loading the project's .env.
    if os.getenv("TASK_DB_PATH"):
        tasks.DB_PATH = os.environ["TASK_DB_PATH"]
    logging.basicConfig(level=logging.INFO)
    group_config = (_parse_group_config(os.getenv("FEISHU_BOT_OPEN_ID", ""),
                                        os.getenv("FEISHU_GROUP_CHAT_IDS", ""),
                                        os.getenv("FEISHU_GROUP_ALLOWED_SENDERS", ""))
                    if os.getenv("FEISHU_GROUP_ENABLED") == "1" else None)
    try:
        gateway = Gateway(app_id, owner, import_enabled=os.getenv("FEISHU_SYNC_DM_TEXT") == "1",
                          chat_enabled=os.getenv("FEISHU_CHAT_ENABLED") == "1",
                          chat_port=int(os.getenv("FEISHU_CHAT_PORT", "8000")),
                          group_config=group_config)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    LOG.info("飞书私聊问答：%s；群聊问答：%s", "已启用" if gateway.chat_enabled else "未启用",
             "已启用" if gateway.group_config else "未启用")
    api = lark.Client.builder().app_id(app_id).app_secret(secret).timeout(15).log_level(lark.LogLevel.WARNING).build()
    loops = GatewayLoops(gateway, _reply_sender(api))
    def _on_event(event_data: Any) -> None:
        log_group_event(event_data)
        loops.on_message(event_data)

    handler = lark.EventDispatcherHandler.builder("", "", lark.LogLevel.WARNING).register_p2_im_message_receive_v1(_on_event).build()
    socket = lark.ws.Client(app_id, secret, event_handler=handler, log_level=lark.LogLevel.WARNING)
    loops.start()
    try:
        socket.start()
    except KeyboardInterrupt:
        pass
    finally:
        loops.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
