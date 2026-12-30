"""Owner-only Feishu DM gateway for the local SQLite task queue."""
from __future__ import annotations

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
MAX_EVENT_AGE = 900
FOLLOWUP_COMMAND = "查看待跟进事项"
CONTROL_WORDS = {"运行", "进度", "取消", "帮助", FOLLOWUP_COMMAND}


def _id(prefix: str, value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(prefix + r"_[a-zA-Z0-9_-]{1,128}", value) is not None


@dataclass(frozen=True)
class DirectMessage:
    chat_id: str
    message_id: str
    text: str
    occurred_at: float


def parse_event(data: Any, app_id: str, owner_id: str, now: float) -> DirectMessage | None:
    """Only called by the application-authenticated SDK event dispatcher."""
    try:
        header, sender, message = data.header, data.event.sender, data.event.message
        if (header.app_id != app_id or sender.sender_type != "user" or sender.sender_id.open_id != owner_id
                or message.chat_type != "p2p" or message.message_type != "text"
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
        return DirectMessage(message.chat_id, message.message_id, text.strip(), occurred_at)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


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


class Gateway:
    def __init__(self, app_id: str, owner_id: str, *, import_enabled: bool = False) -> None:
        if not _id("cli", app_id) or not _id("ou", owner_id):
            raise ValueError("需要有效的飞书 App ID 和同一应用下的唯一所有者 open_id。")
        self.app_id, self.owner_id = app_id, owner_id
        self.import_enabled = import_enabled
        self.store = FeishuStore(app_id, owner_id)

    def accept(self, data: Any, *, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        msg = parse_event(data, self.app_id, self.owner_id, now)
        if msg is None:
            return False
        key = (self.app_id, self.owner_id, msg.chat_id, msg.message_id)
        action = parse_action(msg.text)
        with self.store.transaction() as tx:
            if tx.seen(key):
                return False
            if self.import_enabled and action is None:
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
        return HELP, None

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
                LOG.warning("%s暂不可用（%s）", name, type(exc).__name__)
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
    gateway = Gateway(app_id, owner, import_enabled=os.getenv("FEISHU_SYNC_DM_TEXT") == "1")
    api = lark.Client.builder().app_id(app_id).app_secret(secret).timeout(15).log_level(lark.LogLevel.WARN).build()
    loops = GatewayLoops(gateway, _reply_sender(api))
    handler = lark.EventDispatcherHandler.builder("", "", lark.LogLevel.WARN).register_p2_im_message_receive_v1(loops.on_message).build()
    socket = lark.ws.Client(app_id, secret, event_handler=handler, log_level=lark.LogLevel.WARN)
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
