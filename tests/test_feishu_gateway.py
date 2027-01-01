"""Offline validation of owner-only Feishu controls and durable replies."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import feishu_gateway as fg
import task_queue as tq



NOW = 1_800_000_000


def event(text, message_id="om_test", *, owner="ou_owner", chat="oc_dm", app="cli_test", chat_type="p2p", kind="text", sender="user", age=0, mentions=()):
    return NS(header=NS(app_id=app), event=NS(sender=NS(sender_type=sender, sender_id=NS(open_id=owner)),
              message=NS(chat_type=chat_type, message_type=kind, chat_id=chat, message_id=message_id,
                         create_time=str((NOW - age) * 1000), content=json.dumps({"text": text}),
                         mentions=mentions)))


class GatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.object(tq, "DB_PATH", str(Path(tmp) / "test.sqlite3")))
        self.gateway = fg.Gateway("cli_test", "ou_owner")
        self.replies = []

    def accept(self, text, msg="om_test", **kwargs):
        return self.gateway.accept(event(text, msg, **kwargs), now=NOW)

    def drain(self, now=NOW):
        while self.gateway.deliver_once(lambda *args: self.replies.append(args), now=now):
            pass

    def test_rejects_group_non_owner_spoofed_app_bot_non_text_and_stale(self):
        for params in ({"owner": "ou_other"}, {"app": "cli_other"}, {"chat_type": "group"},
                       {"kind": "image"}, {"sender": "bot"}, {"age": 901}, {"age": -61}, {"chat": "invalid"}):
            with self.subTest(params=params):
                self.assertFalse(self.accept("运行 记忆总结 项目", **params))
        self.drain()
        self.assertEqual(self.replies, [])
        self.assertEqual(tq.list_tasks(), [])

    def test_unsupported_and_missing_configuration(self):
        self.assertFalse(self.gateway.accept(NS(), now=NOW))
        invalid = event("运行 记忆总结 项目")
        invalid.event.message.content = "not json"
        self.assertFalse(self.gateway.accept(invalid, now=NOW))
        for i, text in enumerate(("运行 shell whoami", "/exec whoami", "运行 事件简报 " + "x" * 1001, "运行 记忆总结")):
            self.assertTrue(self.accept(text, f"om_bad{i}"))
        self.drain()
        self.assertEqual(len(self.replies), 4)
        self.assertTrue(all(r[1] == fg.HELP for r in self.replies))
        self.assertEqual(tq.list_tasks(), [])
        with self.assertRaises(ValueError):
            fg.Gateway("cli_test", "")

    def test_concurrent_duplicates_and_restart_create_one_task(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(lambda _: self.accept("运行 记忆总结 项目"), range(10))), 1)
        self.gateway = fg.Gateway("cli_test", "ou_owner")
        self.assertFalse(self.accept("运行 记忆总结 项目"))
        self.assertEqual(len(tq.list_tasks()), 1)
        self.drain()
        task = tq.list_tasks()[0]
        self.assertTrue(self.replies[0][1].startswith(f"已入队：{task['id']}"))
        self.assertEqual(task['payload']['prompt'], '项目')

    def test_existing_reply_ledger_is_reused_on_restart(self):
        self.assertTrue(self.accept("帮助", "om_existing"))
        self.drain()
        self.assertEqual(len(self.replies), 1)
        self.gateway = fg.Gateway("cli_test", "ou_owner")
        self.assertFalse(self.accept("帮助", "om_existing"))
        self.drain()
        self.assertEqual(len(self.replies), 1)

    def test_receipt_failure_rolls_back_task_events_and_cancel(self):
        import sqlite3

        with tq.task_transaction() as tx:
            tx.connection.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON feishu_dm_commands
                BEGIN SELECT RAISE(ABORT,'simulated receipt failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.accept("运行 记忆总结 项目", "om_start")
        self.assertEqual(tq.list_tasks(), [])
        self.assertEqual(tq.events_after(0), [])
        with tq.task_transaction() as tx:
            tx.connection.execute("DROP TRIGGER fail_receipt")
        self.assertTrue(self.accept("运行 记忆总结 项目", "om_start"))
        task_id = tq.list_tasks()[0]["id"]
        with tq.task_transaction() as tx:
            tx.connection.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON feishu_dm_commands
                BEGIN SELECT RAISE(ABORT,'simulated receipt failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.accept(f"取消 {task_id}", "om_cancel")
        self.assertEqual(tq.get_task(task_id)["status"], tq.STATUS_PENDING)
        self.assertEqual(len(tq.events_after(0)), 1)

    def test_progress_cancel_and_app_owner_chat_scope(self):
        self.accept("运行 事件简报 客户", "om_start")
        task_id = tq.list_tasks()[0]["id"]
        local = tq.enqueue("harness:event_digest", "web")
        self.accept(f"取消 {local}", "om_local")
        self.accept(f"取消 {task_id}", "om_cross", chat="oc_other")
        self.assertTrue(fg.Gateway("cli_other", "ou_owner").accept(event(f"取消 {task_id}", app="cli_other"), now=NOW))
        self.assertTrue(fg.Gateway("cli_test", "ou_second").accept(event(f"取消 {task_id}", owner="ou_second"), now=NOW))
        self.assertEqual(tq.get_task(task_id)["status"], tq.STATUS_PENDING)
        self.accept(f"进度 {task_id}", "om_progress")
        self.accept(f"取消 {task_id}", "om_cancel")
        self.drain()
        replies = {m: text for m, text, _ in self.replies if m != "om_start"}
        self.assertIn("找不到", replies["om_local"])
        self.assertIn("找不到", replies["om_cross"])
        self.assertIn("排队中", replies["om_progress"])
        self.assertIn("已取消", replies["om_cancel"])
        self.assertEqual(tq.get_task(local)["status"], tq.STATUS_PENDING)

    def test_terminal_reply_and_preview(self):
        self.accept("运行 事件简报 客户")
        task = tq.claim_next("test-worker")
        self.assertIsNotNone(task)
        tq.complete(task["id"], "test-worker", {"text": "结果" + "x" * 4500})
        self.drain()
        self.assertEqual(len(self.replies), 2)
        self.assertEqual([reply[0] for reply in self.replies], ["om_test", "om_test"])
        self.assertIn("已入队", self.replies[0][1])
        self.assertIn("结果", self.replies[1][1])
        self.assertIn("已截断", self.replies[1][1])
        self.assertNotEqual(self.replies[0][2], self.replies[1][2])

    def test_real_harness_worker_in_isolated_db(self):
        import harness
        import worker

        db = str(Path(tq.DB_PATH).with_name("harness.sqlite3"))
        with patch.object(harness, "DB_PATH", db):
            self.accept("运行 记忆总结 离线样例")
            task = tq.claim_next("harness-worker")
            asyncio.run(worker.execute_task(task, "harness-worker"))
        self.drain()
        self.assertEqual(tq.get_task(task["id"])["status"], tq.STATUS_COMPLETED)
        self.assertEqual(len(self.replies), 2)
        self.assertIn("个人记忆总结：离线样例", self.replies[1][1])

    def test_private_text_opt_in_and_commands_not_imported(self):
        import harness
        from contextlib import closing

        self.assertTrue(self.accept("普通消息", "om_disabled"))
        self.assertFalse(self.gateway.import_once(now=NOW))
        self.gateway = fg.Gateway("cli_test", "ou_owner", import_enabled=True)
        self.assertFalse(self.accept("不保存群消息", "om_group", chat_type="group"))
        self.assertFalse(self.accept("不保存他人消息", "om_other", owner="ou_other"))
        self.assertFalse(self.accept("普通消息", "om_disabled"))
        self.assertTrue(self.accept("明天跟进项目", "om_first", age=25))
        self.assertFalse(self.accept("重复投递", "om_first"))
        self.assertTrue(self.accept("明天跟进项目", "om_second"))
        for i, command in enumerate(("帮助", "进度", "取消：任务", "运行 shell whoami", "/exec name")):
            self.assertTrue(self.accept(command, f"om_cmd{i}"))
        db = str(Path(tq.DB_PATH).with_name("harness.sqlite3"))
        with patch.object(harness, "DB_PATH", db), patch.dict("os.environ", {"HARNESS_USE_LLM": "1", "DEEPSEEK_API_KEY": "offline-stub"}):
            self.assertTrue(self.gateway.import_once(now=NOW))
            self.assertTrue(self.gateway.import_once(now=NOW))
            self.assertFalse(self.gateway.import_once(now=NOW))
            with closing(harness._connect()) as conn:
                rows = conn.execute("SELECT e.*,s.occurred_at FROM harness_events e JOIN harness_signals s ON s.event_id=e.id ORDER BY s.occurred_at").fetchall()
                self.assertEqual([r["content"] for r in rows], ["明天跟进项目", "明天跟进项目"])
                self.assertEqual(rows[0]["occurred_at"], NOW - 25)
                self.assertEqual(rows[0]["source"], "feishu")
                self.assertEqual(rows[0]["session_id"], rows[1]["session_id"])
            with patch.object(harness, "DAILY_CALL_BUDGET", 0), patch("deepseek.chat_completion", side_effect=AssertionError("unexpected model call")) as model:
                result = asyncio.run(harness.process_events(force=True))
                model.assert_not_called()
            self.assertEqual(result["eventCount"], 2)
            self.assertEqual(result["modelCalls"], 0)
            self.assertTrue(all(row["action"] == "follow_up" for row in result["decisions"]))
        self.drain()
        self.assertFalse(any(r[0] in {"om_first", "om_second"} for r in self.replies))
        bus = [e for e in tq.events_after(0) if e["event_type"] == "event_received"]
        self.assertEqual(len(bus), 2)
        self.assertNotIn("明天跟进项目", json.dumps(bus, ensure_ascii=False))

    def test_feishu_digest_feedback_stays_out_of_model_learning(self):
        import harness
        from contextlib import closing

        self.gateway = fg.Gateway("cli_test", "ou_owner", import_enabled=True)
        self.assertTrue(self.accept("这是普通简报素材"))
        db = str(Path(tq.DB_PATH).with_name("harness.sqlite3"))
        with patch.object(harness, "DB_PATH", db):
            self.assertTrue(self.gateway.import_once(now=NOW))
            harness.create_rule_record("将普通简报素材放到简报", "digest", ["普通简报素材"], ["feishu"])
            asyncio.run(harness.process_events(force=True))
            digest = asyncio.run(harness.flush_digest(force=True))
            self.assertTrue(digest["flushed"])
            with closing(harness._connect()) as conn, conn:
                conn.execute("UPDATE harness_proactive_outputs SET reviewed_at=? WHERE id=?", (NOW, digest["digestId"]))
            with patch.object(harness, "_learn_feedback_with_model", side_effect=AssertionError("private digest leaked")) as model:
                self.assertEqual(asyncio.run(harness.run_daily_rule_learning())["status"], "no_feedback")
                model.assert_not_called()

    def test_import_retry_after_commit_does_not_duplicate(self):
        import harness
        from contextlib import closing

        self.gateway = fg.Gateway("cli_test", "ou_owner", import_enabled=True)
        self.assertTrue(self.accept("要同步的内容"))
        db = str(Path(tq.DB_PATH).with_name("harness.sqlite3"))
        with patch.object(harness, "DB_PATH", db):
            with patch.object(tq, "publish_system_event", side_effect=OSError), self.assertLogs(fg.LOG, "WARNING"):
                self.assertTrue(self.gateway.import_once(now=NOW))
            self.gateway = fg.Gateway("cli_test", "ou_owner", import_enabled=True)
            self.assertFalse(self.gateway.import_once(now=NOW + 10))
            self.assertTrue(self.gateway.import_once(now=NOW + 46))
            self.assertFalse(self.gateway.import_once(now=NOW + 46))
            with closing(harness._connect()) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM harness_events").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM harness_signals").fetchone()[0], 1)
        with closing(tq._connect()) as conn:
            self.assertEqual(tuple(conn.execute("SELECT imported,content FROM feishu_dm_imports").fetchone()), (1, ""))

    def test_followup_preview_is_allowlisted_and_read_only(self):
        import harness
        import worker
        from contextlib import closing

        db = str(Path(tq.DB_PATH).with_name("harness.sqlite3"))
        self.gateway = fg.Gateway("cli_test", "ou_owner", import_enabled=True)
        command = "查看待跟进事项"
        self.assertFalse(self.accept(command, owner="ou_other"))
        self.assertFalse(self.accept(command, chat_type="group"))
        self.assertTrue(self.accept(command))
        self.assertFalse(self.accept(command))
        self.assertFalse(self.gateway.import_once(now=NOW))
        with patch.object(harness, "DB_PATH", db):
            with closing(harness._connect()) as conn, conn:
                conn.executemany("INSERT INTO followup_items(id,title,details,due_at,status,priority,created_at,updated_at) VALUES(?,?,?,?,?,1,?,?)",
                                 [(str(i), f"事项{i}", "私密备注", NOW+i, "open", NOW, NOW) for i in range(11)]
                                 + [("closed", "已关闭事项", "", NOW-1, "done", NOW, NOW)])
            task = tq.claim_next("preview-worker")
            self.assertEqual(task["kind"], "harness:followup_list")
            asyncio.run(worker.execute_task(task, "preview-worker"))
            with closing(harness._connect()) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM followup_items WHERE status='open'").fetchone()[0], 11)
        self.drain()
        text = self.replies[1][1]
        self.assertIn("事项0 ·", text)
        self.assertIn("事项9 ·", text)
        self.assertIn("还有更多事项", text)
        for hidden in ("事项10 ·", "私密备注", "已关闭事项"):
            self.assertNotIn(hidden, text)

    def test_delivery_failure_retries_with_stable_uuid(self):
        self.accept("帮助")
        attempts = []
        def fail(*args):
            attempts.append(args)
            raise TimeoutError
        with self.assertLogs(fg.LOG, "WARNING"):
            self.assertTrue(self.gateway.deliver_once(fail, now=NOW))
        self.assertFalse(self.gateway.deliver_once(fail, now=NOW + 10))
        self.gateway = fg.Gateway("cli_test", "ou_owner")
        self.drain(NOW + 46)
        self.assertEqual(attempts, self.replies)

    def test_active_limit_and_no_failed_error_leak(self):
        for i in range(4):
            self.accept("运行 记忆总结 项目", f"om_task{i}")
        self.assertEqual(len(tq.list_tasks()), 3)
        task = tq.claim_next("test-worker")
        tq.fail(task["id"], "test-worker", "sensitive stack trace", retryable=False)
        self.drain()
        self.assertTrue(any("已有 3 个" in r[1] for r in self.replies))
        self.assertTrue(any("查看错误详情" in r[1] for r in self.replies))
        self.assertFalse(any("sensitive stack trace" in r[1] for r in self.replies))


    def test_question_routes_only_owner_text_and_keeps_commands(self):
        from contextlib import closing
        from unittest.mock import AsyncMock

        self.gateway = fg.Gateway("cli_test", "ou_owner", chat_enabled=True)
        self.assertFalse(self.accept("普通问题", owner="ou_other"))
        self.assertFalse(self.accept("普通问题", chat_type="group"))
        self.assertFalse(self.accept("普通问题", kind="image"))
        self.assertTrue(self.accept("普通问题"))
        self.assertFalse(self.accept("普通问题"))
        self.assertTrue(self.accept("追问", "om_next"))
        self.assertTrue(self.accept("另一私聊", "om_other", chat="oc_other"))
        self.assertTrue(self.accept("超过上限", "om_full"))
        self.assertTrue(self.accept("帮助", "om_help"))
        self.drain()
        self.assertEqual([r[0] for r in self.replies], ["om_full", "om_help"])
        self.assertIn(fg.HELP, self.replies[1][1])
        with patch.object(fg, "request_chat", new=AsyncMock(side_effect=["回答一", "回答二", "回答三"])) as chat:
            self.assertTrue(self.gateway.question_once(now=NOW))
            self.assertTrue(self.gateway.question_once(now=NOW+1))
            self.assertTrue(self.gateway.question_once(now=NOW+2))
            self.assertFalse(self.gateway.question_once(now=NOW+3))
        calls = chat.await_args_list
        self.assertEqual([c.args[0] for c in calls], ["普通问题", "追问", "另一私聊"])
        self.assertTrue(calls[0].args[1].startswith("feishu-chat:"))
        self.assertEqual(calls[0].args[1], calls[1].args[1])
        self.assertNotEqual(calls[1].args[1], calls[2].args[1])
        self.drain(NOW + 3)
        self.assertEqual([r[1] for r in self.replies[2:]], ["回答一", "回答二", "回答三"])
        with closing(tq._connect()) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM feishu_dm_imports").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM feishu_dm_questions WHERE finished=1 AND content='' ").fetchone()[0], 3)
        with self.assertRaises(ValueError):
            fg.Gateway("cli_test", "ou_owner", chat_enabled=True, import_enabled=True)

    def test_question_timeout_and_expired_lease_do_not_replay(self):
        from unittest.mock import AsyncMock

        self.gateway = fg.Gateway("cli_test", "ou_owner", chat_enabled=True)
        self.accept("中断的请求")
        self.accept("超时的请求", "om_next")
        self.gateway.store.lease_question(NOW)
        self.assertFalse(self.gateway.question_once(now=NOW + 119))
        with patch.object(fg, "request_chat", new=AsyncMock(side_effect=TimeoutError)) as chat:
            self.assertTrue(self.gateway.question_once(now=NOW + 120))
            chat.assert_not_called()
            self.assertTrue(self.gateway.question_once(now=NOW + 121))
            chat.assert_awaited_once()
        self.drain(NOW + 122)
        self.assertIn("中断", self.replies[0][1])
        self.assertIn("超时", self.replies[1][1])


class ChatBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_done_required_and_internal_events_are_not_forwarded(self):
        import httpx

        real_client = httpx.AsyncClient
        for lines, expected in [
            ('{"type":"start"}\n{"type":"reasoning","content":"hidden"}\n{"type":"text","content":"42"}\n{"type":"done"}\n', "42"),
            ('{"type":"text","content":"partial"}\n', None),
            ('{"type":"start"}\n{"type":"done"}\n', None),
            ('{"type":"text","content":"partial"}\n{"type":"error"}\n{"type":"done"}\n', None),
        ]:
            def handle(request):
                self.assertEqual(str(request.url), "http://127.0.0.1:8000/api/chat")
                self.assertEqual(json.loads(request.content), {"skill": "feishu-chat", "sessionId": "feishu-chat:test",
                                                             "messages": [{"role": "user", "content": "test"}]})
                return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, text=lines)

            with patch.object(httpx, "AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw)):
                if expected is None:
                    with self.assertRaises((RuntimeError, ValueError)):
                        await fg.request_chat("test", "feishu-chat:test")
                else:
                    self.assertEqual(await fg.request_chat("test", "feishu-chat:test"), expected)

    async def test_feishu_profile_does_not_upgrade_or_enter_agents(self):
        import chat_orchestrator as co
        import tools  # noqa: F401 - initialize the production skill registry
        from chat_service import resolve_skill
        from skill_registry import skill_registry
        from unittest.mock import AsyncMock, Mock
        self.assertEqual(resolve_skill("feishu-chat", "查看 README.md https://example.com"), "feishu-chat")
        expected = {"calculator", "datetime", "unit_convert", "get_weather", "web_search"}
        if tools._fs_enabled():
            expected |= {"feishu_list_files", "feishu_read_file", "feishu_search_files"}
        self.assertEqual(set(skill_registry.get("feishu-chat").tool_names), expected)
        session = Mock()
        session.get_skill_id.return_value = "feishu-chat"
        with patch.object(co, "_try_agent_entry", new=AsyncMock()) as agent, \
             patch.object(co, "_try_workflow_entry", new=AsyncMock()) as workflow, \
             patch.object(co, "_do_orchestrate", new=AsyncMock()) as chat:
            await co.orchestrate_chat(session, Mock(), {})
        agent.assert_not_called()
        workflow.assert_not_called()
        chat.assert_awaited_once()


class GatewayLoopTests(unittest.TestCase):
    def test_blocked_reply_does_not_block_import(self):
        reply_started, release_reply, imported = (threading.Event() for _ in range(3))
        pending = threading.Event()

        def send_once(_send):
            reply_started.set()
            release_reply.wait(5)
            return False

        def import_once():
            if not pending.is_set():
                return False
            pending.clear()
            imported.set()
            return True

        def accept(_event):
            pending.set()
            return True

        loops = fg.GatewayLoops(NS(chat_enabled=False, import_enabled=True, deliver_once=send_once, import_once=import_once, accept=accept), lambda *_: None)
        loops.start()
        try:
            self.assertTrue(reply_started.wait(3))
            loops.on_message(object())
            self.assertTrue(imported.wait(3))
            self.assertFalse(release_reply.is_set())
        finally:
            release_reply.set()
            loops.close()
        self.assertTrue(all(not thread.is_alive() for thread in loops.threads))

    def test_sync_off_never_starts_ingestion(self):
        gateway = NS(chat_enabled=False, import_enabled=False, deliver_once=lambda _: False, accept=lambda _: False)
        loops = fg.GatewayLoops(gateway, lambda *_: None)
        self.assertEqual(len(loops.threads), 1)
        loops.start()
        try:
            loops.on_message(object())
        finally:
            loops.close()
        self.assertFalse(loops.threads[0].is_alive())


BOT_OPEN_ID = "ou_bot"
GROUP_CHAT = "oc_group1"
GROUP_CONFIG = fg.GroupConfig(frozenset({GROUP_CHAT}), frozenset({"ou_member1", "ou_member2"}), BOT_OPEN_ID)


def group_mention(key="@_user_1", open_id=BOT_OPEN_ID):
    return {"key": key, "id": {"open_id": open_id}}


class GroupGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.object(tq, "DB_PATH", str(Path(tmp) / "test.sqlite3")))
        self.gateway = fg.Gateway("cli_test", "ou_owner", chat_enabled=True, group_config=GROUP_CONFIG)
        self.replies = []

    def accept(self, text, msg="om_group", **kwargs):
        base = dict(chat_type="group", chat=GROUP_CHAT, owner="ou_member1", mentions=[group_mention()])
        base.update(kwargs)
        return self.gateway.accept(event(text, msg, **base), now=NOW)

    def drain(self, now=NOW):
        while self.gateway.deliver_once(lambda *args: self.replies.append(args), now=now):
            pass

    def test_group_requires_whitelist_mention_and_allowed_sender(self):
        disabled = fg.Gateway("cli_test", "ou_owner", chat_enabled=True)
        self.assertFalse(disabled.accept(event("@_user_1 你好", "om_off", chat_type="group", chat=GROUP_CHAT,
                                               owner="ou_member1", mentions=[group_mention()]), now=NOW))
        for params in ({"chat": "oc_other"}, {"owner": "ou_stranger"}, {"mentions": []},
                       {"mentions": [group_mention(open_id="ou_another_bot")]}, {"kind": "image"},
                       {"sender": "bot"}, {"age": 901}, {"app": "cli_other"}, {"chat": "invalid"}):
            with self.subTest(params=params):
                self.assertFalse(self.accept("@_user_1 你好", "om_bad", **params))
        self.assertTrue(self.accept("@_user_1 你好", "om_ok"))
        self.drain()
        self.assertEqual(self.replies, [])

    def test_group_strips_mentions_and_disables_control_commands(self):
        from unittest.mock import AsyncMock

        self.assertTrue(self.accept("@_user_1 运行 记忆总结 项目", "om_cmd"))
        self.assertTrue(self.accept("@_user_1 帮助", "om_help"))
        self.assertEqual(tq.list_tasks(), [])
        with patch.object(fg, "request_chat", new=AsyncMock(return_value="群回答")) as chat:
            self.assertTrue(self.gateway.question_once(now=NOW))
            self.assertEqual(chat.await_args.args[0], "运行 记忆总结 项目")
            self.assertTrue(chat.await_args.args[1].startswith("feishu-group-chat:"))
        self.drain()
        texts = [r[1] for r in self.replies]
        self.assertIn('<at user_id="ou_member1"></at> ' + fg.GROUP_HELP, texts)
        self.assertIn('<at user_id="ou_member1"></at> 群回答', texts)

    def test_group_session_quota_and_receipt_isolation(self):
        from unittest.mock import AsyncMock

        for i, sender in enumerate(("ou_member1", "ou_member2", "ou_member1")):
            self.assertTrue(self.accept("@_user_1 问题", f"om_g{i}", owner=sender))
        self.assertTrue(self.accept("群满额", "om_gfull"))
        self.assertFalse(self.accept("@_user_1 问题", "om_g0"))
        self.assertTrue(self.gateway.accept(event("私聊可用", "om_dm"), now=NOW))
        with patch.object(fg, "request_chat", new=AsyncMock(side_effect=["答1", "答2", "答3", "私聊答"])) as chat:
            for _ in range(4):
                self.assertTrue(self.gateway.question_once(now=NOW))
            self.assertFalse(self.gateway.question_once(now=NOW + 3))
        group_sessions = [c.args[1] for c in chat.await_args_list[:3]]
        self.assertEqual(len(set(group_sessions)), 2)
        self.assertTrue(chat.await_args_list[3].args[1].startswith("feishu-chat:"))
        self.drain(NOW + 3)
        replies = {r[0]: r[1] for r in self.replies}
        self.assertEqual(replies["om_gfull"], '<at user_id="ou_member1"></at> 当前群聊提问较多，请稍后重新发送这条问题。')
        self.assertIn('<at user_id="ou_member2"></at> 答2', replies.values())
        self.assertIn("私聊答", replies["om_dm"])

    def test_group_event_diagnostic_logs_only_ids(self):
        data = event("@_user_1 敏感正文不要记录", "om_diag", chat_type="group", chat=GROUP_CHAT,
                     owner="ou_member1", mentions=[group_mention()])
        with self.assertLogs(fg.LOG, level="INFO") as logs:
            fg.log_group_event(data)
        line = "\n".join(logs.output)
        self.assertIn(GROUP_CHAT, line)
        self.assertIn("ou_member1", line)
        self.assertIn(BOT_OPEN_ID, line)
        self.assertNotIn("敏感正文", line)
        with patch.object(fg.LOG, "info") as info:
            fg.log_group_event(event("私聊", "om_dm", chat_type="p2p"))
        info.assert_not_called()

    def test_group_config_validation(self):
        for args in (("", GROUP_CHAT, "ou_member1"), (BOT_OPEN_ID, "", "ou_member1"),
                     (BOT_OPEN_ID, GROUP_CHAT, ""), (BOT_OPEN_ID, "invalid", "ou_member1")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                fg._parse_group_config(*args)
        with self.assertRaises(ValueError):
            fg.Gateway("cli_test", "ou_owner", group_config=GROUP_CONFIG)


if __name__ == "__main__":
    unittest.main(verbosity=2)
