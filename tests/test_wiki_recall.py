import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import tools  # Registers the skills.
import chat_orchestrator as chat
import harness
import wiki_recall
from chat_session import ChatSession




class IndexTests(unittest.TestCase):
    def test_backfill_live_writes_ranking_and_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "wiki.sqlite3")
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE memory_entries(id TEXT PRIMARY KEY, title TEXT, summary TEXT, details TEXT, confirmed INT, updated_at INT)")
                conn.execute("INSERT INTO memory_entries VALUES ('a','蓝莓项目','A','',1,1)")
                conn.commit()
                wiki_recall.ensure_index(conn)
                wiki_recall.ensure_index(conn)
                self.assertIn('蓝莓项目', wiki_recall.recall_tail(path, '还记得之前蓝莓项目的进展吗'))
                with conn:
                    conn.executemany("INSERT INTO memory_entries VALUES (?,?,?,?,?,?)", [
                        ('b', '蓝莓项目其二', 'B' * 400, '', 1, 2),
                        ('c', '蓝莓项目其三', 'C', '', 1, 3),
                        ('d', '其他项目', '', '蓝莓项目', 1, 4),
                        ('e', '蓝莓项目私密候选', '未确认', '', 0, 5),
                    ])
                rows = json.loads(wiki_recall.recall_tail(path, '蓝莓项目').splitlines()[-1])
                self.assertEqual(len(rows), 3)
                self.assertTrue(all(row['标题'].startswith('蓝莓项目') for row in rows))
                self.assertEqual(len(next(row['摘要'] for row in rows if '其二' in row['标题'])), 160)
                self.assertEqual(wiki_recall.recall_tail(path, '完全无关'), '')
                self.assertEqual(wiki_recall.recall_tail(path, '蓝莓'), '')
                with conn:
                    conn.execute("UPDATE memory_entries SET confirmed=1 WHERE id='e'")
                    conn.execute("UPDATE memory_entries SET title='青柠计划' WHERE id='a'")
                    conn.execute("DELETE FROM memory_entries WHERE id='b'")
                tail = wiki_recall.recall_tail(path, '蓝莓项目')
                self.assertIn('私密候选', tail)
                self.assertNotIn('其二', tail)
                self.assertIn('青柠计划', wiki_recall.recall_tail(path, '青柠计划'))
                with conn:
                    conn.execute("UPDATE memory_entries SET confirmed=0 WHERE id='e'")
                    conn.execute("INSERT INTO memory_entries VALUES ('short','王林','联系人','',1,10)")
                self.assertNotIn('私密候选', wiki_recall.recall_tail(path, '蓝莓项目'))
                self.assertIn('青柠计划', wiki_recall.recall_tail(path, '青柠计划下一步该找谁？'))
                self.assertIn('联系人', wiki_recall.recall_tail(path, '请问王林的联系方式'))
                self.assertIn('联系人', wiki_recall.recall_tail(path, '能说说王林吗？'))
                self.assertEqual(wiki_recall.recall_tail(path, '能说说王林湾的天气吗？'), '')
                self.assertEqual(wiki_recall.recall_tail(path, '海王林场的天气'), '')
                with conn:
                    conn.execute("INSERT INTO memory_entries VALUES ('duplicate','王林','同名','',1,11)")
                self.assertEqual(wiki_recall.recall_tail(path, '请问王林的联系方式'), '')
                self.assertEqual(wiki_recall.recall_tail(path, '能说说王林吗'), '')
                with conn:
                    conn.execute("DROP TABLE wiki_memory_fts")
                self.assertIn('青柠计划', wiki_recall.recall_tail(path, '青柠计划下周的安排'))

    def test_lookup_prefix_and_homonym_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'wiki.sqlite3')
            with closing(sqlite3.connect(path)) as conn:
                conn.execute('CREATE TABLE memory_entries(id TEXT PRIMARY KEY,title TEXT,summary TEXT,details TEXT,confirmed INT,updated_at INT)')
                conn.executemany('INSERT INTO memory_entries VALUES (?,?,?,?,?,?)', [
                    ('a', '值班交接', '', '凌晨换班记录', 1, 1),
                    ('b', 'Orchid', '项目说明', '', 1, 2),
                    ('c', '海岛木屋', '个人项目', '', 1, 3),
                ])
                conn.commit()
                wiki_recall.ensure_index(conn)
            self.assertIn('值班交接', wiki_recall.recall_tail(path, '帮我查询凌晨换班记录'))
            self.assertIn('值班交接', wiki_recall.recall_tail(path, '请帮我查找一下：凌晨换班记录'))
            self.assertIn('值班交接', wiki_recall.recall_tail(path, '可不可以帮我查一下凌晨换班记录'))
            self.assertIn('海岛木屋', wiki_recall.recall_tail(path, '我的笔记里海岛木屋的市场报价是多少'))
            self.assertIn('海岛木屋', wiki_recall.recall_tail(path, '海岛木屋的价格是多少'))
            for text in ('介绍一下Orchid字体设计风格', 'Orchid是否有同名小说出版', '介绍一下海岛木屋的商品款式和材质',
                         '海岛木屋的售价和市场报价是什么'):
                with self.subTest(text=text):
                    self.assertEqual(wiki_recall.recall_tail(path, text), '')
            self.assertIn('Orchid', wiki_recall.recall_tail(path, '我的项目 Orchid 的字体设计风格是什么'))
            mixed = wiki_recall.recall_tail(path, '先介绍Orchid字体设计风格，再整理海岛木屋的进展')
            self.assertIn('海岛木屋', mixed)
            self.assertNotIn('Orchid', mixed)
            self.assertIn('Orchid', wiki_recall.recall_tail(path, '查一下我们的项目Orchid，以及同名小说是否出版'))

    def test_unavailable_database_fails_open(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'missing.db'
            self.assertEqual(wiki_recall.recall_tail(str(path), '蓝莓项目'), '')
            self.assertFalse(path.exists())


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_system2_retrieves_and_keeps_tail_out_of_history(self):
        messages = [{'role': 'user', 'content': '蓝莓项目'}]
        session = ChatSession('utility-skill', messages)
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='好', tool_calls=[]))])
        context = {'wiki_query': '蓝莓项目'}
        tail = '\n\n## 个人 Wiki 参考\n测试摘要'
        with (patch.dict(chat.os.environ, {'CHAT_WIKI_RECALL_ENABLED': '1'}),
              patch.object(chat, '_try_rdm_fast_path', AsyncMock(side_effect=[True, False, False])),
              patch.object(chat, '_maybe_resume_suspended', AsyncMock()),
              patch.object(harness, 'recall_chat_wiki', return_value=tail) as recall,
              patch('chat_session.chat_completion', AsyncMock(return_value=response)) as model):
            await chat._do_orchestrate(session, None, context, Mock())
            recall.assert_not_called()
            await chat._do_orchestrate(session, None, context, Mock())
            recall.assert_called_once_with('蓝莓项目')
            self.assertEqual(model.await_args.kwargs['messages'][0]['content'], session.get_system_prompt() + tail)
            self.assertEqual(session.get_messages(), messages)
            await chat._do_orchestrate(session, None, {}, Mock())
            # 无显式 wiki_query 时从会话最新用户消息派生检索（增强行为），tail 仍不进历史。
            self.assertEqual(model.await_args.kwargs['messages'][0]['content'], session.get_system_prompt() + tail)

    async def test_disabled_feishu_and_timeout(self):
        ordinary = ChatSession('utility-skill', [])
        feishu = ChatSession('feishu-chat', [])
        with patch.object(harness, 'recall_chat_wiki') as recall:
            with patch.dict(chat.os.environ, {'CHAT_WIKI_RECALL_ENABLED': '0'}):
                self.assertEqual(await chat._system2_wiki_tail(ordinary, {'wiki_query': '蓝莓项目'}), '')
            with patch.dict(chat.os.environ, {'CHAT_WIKI_RECALL_ENABLED': '1'}):
                self.assertEqual(await chat._system2_wiki_tail(feishu, {'wiki_query': '蓝莓项目'}), '')
                recall.assert_not_called()
                with patch.object(chat.asyncio, 'to_thread', AsyncMock(side_effect=TimeoutError)):
                    self.assertEqual(await chat._system2_wiki_tail(ordinary, {'wiki_query': '蓝莓项目'}), '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
