"""Tests use synthetic clipboard text, an explicit temp log and an isolated Harness database."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch

import harness_sensor as sensor




class SensorTests(unittest.TestCase):
    def test_endpoint_is_loopback_and_fixed_path(self):
        self.assertEqual(sensor.endpoint('http://127.0.0.1:8013'), 'http://127.0.0.1:8013/api/harness/signals')
        self.assertEqual(sensor.endpoint('http://[::1]:8000'), 'http://[::1]:8000/api/harness/signals')
        for url in ('http://example.com', 'http://127.0.0.1.example.com', 'http://localhost@127.0.0.1',
                    'file:///etc/hosts', 'http://127.0.0.1/private', 'http://127.0.0.1/?token=x'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                sensor.endpoint(url)
        self.assertIsNone(sensor.NoRedirect().redirect_request(None, None, 307, '', {}, 'https://example.com'))

    def test_signal_schema_priority_and_sensitive_filter(self):
        signal = sensor.make_signal('紧急：会议改期', 'desktop_clipboard', 'clipboard_note')
        self.assertEqual((signal['priority'], signal['event_type']), (3, 'clipboard_todo'))
        self.assertIn('occurred_at', signal)
        for text in ('token: dummy-123', '密码：样本', 'Authorization: Bearer fixture', 'https://user:fixture@localhost'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                sensor.make_signal(text, 'desktop_cli', 'manual_message')

    def test_clipboard_needs_confirmation_and_does_not_echo_contents(self):
        for answer, count in [('no', 0), ('yes', 1)]:
            with (patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value=answer) as ask,
                  patch.object(sensor, 'read_clipboard', return_value='示例会议内容'),
                  patch.object(sensor, 'post_signal', return_value='stored') as post, redirect_stdout(io.StringIO()) as out):
                self.assertEqual(sensor.main(['clipboard']), 0)
                self.assertEqual(post.call_count, count)
                self.assertNotIn('示例会议内容', out.getvalue() + ask.call_args.args[0])
        with (patch('sys.stdin.isatty', return_value=False), patch.object(sensor, 'read_clipboard') as read,
              redirect_stderr(io.StringIO())):
            self.assertEqual(sensor.main(['clipboard']), 1)
            read.assert_not_called()

    def test_log_only_complete_alerts_and_dry_run(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'sample.log'
            path.write_bytes(b'INFO ordinary\nERROR token: hidden\nERROR disk full\nCRITICAL interrupted')
            first = sensor.log_signals(path, 5)
            self.assertEqual([signal['content'] for signal in first], ['ERROR disk full'])
            self.assertEqual(first[0]['event_id'], sensor.log_signals(path, 5)[0]['event_id'])
            with patch.object(sensor, 'post_signal', return_value='stored') as post, redirect_stdout(io.StringIO()):
                self.assertEqual(sensor.main(['log', str(path)]), 0)
                post.assert_not_called()
                self.assertEqual(sensor.main(['log', str(path), '--send']), 0)
                self.assertEqual(post.call_count, 1)

    def test_watch_clipboard_only_new_matching_content(self):
        values = ['旧待办', '旧待办', '普通 https://example.com/', '会议 https://meet.google.com/abc',
                  '会议 https://meet.google.com/abc', '会议 https://zoom.us/j/123?pwd=fixture',
                  '待办：明天跟进', '报错：磁盘满了']
        with (patch.object(sensor, 'read_clipboard', side_effect=values),
              patch.object(sensor, 'post_signal', return_value='stored') as post,
              redirect_stdout(io.StringIO()) as out):
            watch = sensor.DesktopWatch(clipboard=True, log_path=None)
            for _ in values[1:]:
                watch.poll(sensor.DEFAULT_URL)
            self.assertEqual([c.args[1]['event_type'] for c in post.call_args_list],
                             ['clipboard_link', 'clipboard_todo', 'clipboard_error_log'])
            self.assertNotIn('磁盘', out.getvalue())

    def test_watch_log_ignores_existing_and_partial_lines_and_handles_rotation(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'app.log'
            path.write_bytes(b'ERROR old\nERROR existing fragment')
            tail = sensor.LogFollower(path)
            self.assertEqual(tail.poll(), [])
            with path.open('ab') as f:
                f.write(b' continued\nINFO ordinary\nERROR new\nERROR still')
            self.assertEqual([s['content'] for s in tail.poll()], ['ERROR new'])
            self.assertEqual(tail.poll(), [])
            with path.open('ab') as f:
                f.write(b' writing\nERROR token: fixture\n')
            self.assertEqual([s['content'] for s in tail.poll()], ['ERROR still writing'])
            path.rename(path.with_suffix('.old'))
            self.assertEqual(tail.poll(), [])
            path.write_bytes(b'ERROR rotated\n')
            self.assertEqual([s['content'] for s in tail.poll()], ['ERROR rotated'])

    def test_watch_needs_confirmation_and_preserves_retry_event_id(self):
        with (patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='no'),
              patch.object(sensor, 'read_clipboard') as read, redirect_stdout(io.StringIO())):
            self.assertEqual(sensor.main(['watch', '--clipboard']), 0)
            read.assert_not_called()
        with (patch.object(sensor, 'read_clipboard', side_effect=['', '待办：跟进', '待办：跟进']),
              patch.object(sensor, 'post_signal', side_effect=[TimeoutError(), 'duplicate']) as post,
              patch.object(sensor.time, 'monotonic', side_effect=[0, 0, 10]),
              redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO())):
            watch = sensor.DesktopWatch(clipboard=True, log_path=None)
            watch.poll(sensor.DEFAULT_URL)
            watch.poll(sensor.DEFAULT_URL)
            self.assertEqual(post.call_args_list[0].args[1]['event_id'], post.call_args_list[1].args[1]['event_id'])
            self.assertFalse(watch.pending)

    def test_desktop_events_do_not_enter_model_summary(self):
        import harness
        with patch.dict(os.environ, {'HARNESS_USE_LLM': '1', 'DEEPSEEK_API_KEY': 'fixture'}):
            self.assertTrue(harness._use_summary_model([{'source': 'example'}]))
            for source in ('desktop_clipboard', 'local_log', 'desktop_cli'):
                self.assertFalse(harness._use_summary_model([{'source': 'example'}, {'source': source}]))

    def test_real_router_accepts_sources_and_deduplicates(self):
        import harness
        import task_queue
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            path = Path(temp)
            with (patch.object(harness, 'DB_PATH', str(path / 'harness.sqlite3')),
                  patch.object(harness, '_SCHEMA_READY_PATH', None),
                  patch.object(task_queue, 'DB_PATH', str(path / 'tasks.sqlite3')),
                  patch.dict(os.environ, {'HARNESS_USE_LLM': '0'})):
                app = FastAPI()
                app.include_router(harness.router)
                with TestClient(app) as client:
                    signals = [sensor.make_signal('例行检查笔记', 'desktop_cli', 'manual_message'),
                               sensor.make_signal('下周日程更新', 'desktop_clipboard', 'clipboard_note'),
                               sensor.make_signal('ERROR disk full', 'local_log', 'log_alert'),
                               dict(source='my_program', modality='system', event_type='job_completed',
                                    content='离线任务完成', event_id='test-job-123', priority=1, payload={'job': 'demo'})]
                    for signal in signals:
                        response = client.post(sensor.SIGNALS_PATH, json=signal)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertTrue(response.json()['signalStored'])
                    self.assertTrue(client.post(sensor.SIGNALS_PATH, json=signals[-1]).json()['duplicate'])
                    with harness._connect() as conn:
                        self.assertEqual(conn.execute('SELECT COUNT(*) FROM harness_signals').fetchone()[0], 4)

    def test_http_acknowledgement(self):
        with patch.object(sensor.urllib.request, 'build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            for body, result in [({'signalStored': True}, 'stored'), ({'duplicate': True}, 'duplicate')]:
                response.read.return_value = json.dumps(body).encode()
                self.assertEqual(sensor.post_signal(sensor.DEFAULT_URL, {}), result)
            response.read.return_value = b'{}'
            with self.assertRaisesRegex(ValueError, '未确认'):
                sensor.post_signal(sensor.DEFAULT_URL, {})


if __name__ == '__main__':
    unittest.main()
