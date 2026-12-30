"""Opt-in local sources for the Harness signal API (Python standard library)."""
from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

SIGNALS_PATH = '/api/harness/signals'
DEFAULT_URL = 'http://127.0.0.1:8000' + SIGNALS_PATH
MAX_TEXT = 4000
TAIL_BYTES = 65536
SENSITIVE = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{12,}|'
    r'\b(?:password|passwd|secret|token|api[-_ ]?key|authorization|cookie|session[-_]?id)\s*[\"\']?\s*[:=：]\s*\S|'
    r'(?:密码|密钥|访问令牌)\s*[:=：]\s*\S|\bBearer\s+\S|https?://[^/\s]+:[^/\s]+@', re.I)
URGENT = re.compile(r'紧急|立刻|马上|报警|宕机|截止|\b(?:ddl|urgent|asap|fatal|critical)\b', re.I)
ACTION = re.compile(r'会议|日程|待办|跟进|提醒|https?://|\btodo\b', re.I)
LOG_ALERT = re.compile(r'\b(?:error|exception|fatal|critical|alert)\b|报警|宕机', re.I)


def endpoint(raw: str) -> str:
    url = urllib.parse.urlsplit(raw)
    host = url.hostname
    if url.scheme not in {'http', 'https'} or not host or url.username is not None or url.password is not None:
        raise ValueError('请使用本机 HTTP/HTTPS 地址，不要在地址中填账号或密码。')
    try:
        port = url.port
        is_local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        if host != 'localhost':
            raise ValueError('采集器只允许发送到本机回环地址。') from None
        port = url.port
        is_local = True
    if not is_local or port == 0 or url.query or url.fragment or url.path not in ('', '/', SIGNALS_PATH):
        raise ValueError('只允许本机 Harness 信号接口，例如 ' + DEFAULT_URL)
    return urllib.parse.urlunsplit((url.scheme, url.netloc, SIGNALS_PATH, '', ''))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_signal(url: str, signal: dict) -> str:
    request = urllib.request.Request(endpoint(url), method='POST',
                                     data=json.dumps(signal, ensure_ascii=False).encode('utf-8'),
                                     headers={'Content-Type': 'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=5) as response:
        try:
            result = json.loads(response.read(65536))
        except ValueError:
            raise ValueError('本机接口返回的不是有效信号确认。') from None
    if isinstance(result, dict):
        if result.get('signalStored') is True:
            return 'stored'
        if result.get('duplicate') is True:
            return 'duplicate'
    raise ValueError('接口未确认信号已保存。')


def make_signal(text: str, source: str, event_type: str, *, event_id: str | None = None) -> dict:
    text = text.strip()
    if not 1 <= len(text) <= MAX_TEXT:
        raise ValueError(f'内容须为 1–{MAX_TEXT} 字符。')
    if SENSITIVE.search(text):
        raise ValueError('检测到可能的密码、令牌或密钥，未发送。')
    if source == 'desktop_clipboard':
        if re.search(r'https?://', text, re.I):
            event_type = 'clipboard_link'
        elif LOG_ALERT.search(text):
            event_type = 'clipboard_error_log'
        elif ACTION.search(text):
            event_type = 'clipboard_todo'
    return dict(event_id=event_id or uuid.uuid4().hex, source=source, modality='text',
                event_type=event_type, content=text, occurred_at=time.time(),
                priority=3 if URGENT.search(text) else 2 if source == 'local_log' or ACTION.search(text) else 1)


def read_clipboard() -> str:
    try:
        import tkinter as tk
    except ImportError:
        raise ValueError('此 Python 没有 Tk，剪贴板不可用；可改用手动输入。') from None
    try:
        root = tk.Tk()
    except tk.TclError:
        raise ValueError('当前环境无法打开桌面剪贴板。') from None
    try:
        root.withdraw()
        return root.clipboard_get()
    except tk.TclError:
        raise ValueError('剪贴板没有可读取的文本。') from None
    finally:
        root.destroy()


def log_signals(path: Path, limit: int) -> list[dict]:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError('日志来源必须是一个普通文件，不支持目录或通配符。')
    with path.open('rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('日志来源必须是普通文件。')
        offset = max(0, info.st_size - TAIL_BYTES)
        stream.seek(offset)
        data = stream.read(TAIL_BYTES)
    if offset:
        skipped, sep, data = data.partition(b'\n')
        offset += len(skipped) + len(sep)
    signals = []
    # Exclude the final fragment: a writer may still be appending that line.
    for fragment in data.split(b'\n')[:-1]:
        line = fragment + b'\n'
        pos, offset = offset, offset + len(line)
        try:
            text = line.decode('utf-8-sig').strip()
        except UnicodeDecodeError:
            continue
        if not LOG_ALERT.search(text):
            continue
        identity = f'{path}:{info.st_dev}:{info.st_ino}:{pos}'.encode('utf-8') + b'\0' + line
        event_id = 'local-log-' + hashlib.sha256(identity).hexdigest()
        try:
            signals.append(make_signal(text, 'local_log', 'log_alert', event_id=event_id))
        except ValueError:
            continue
    return signals[-limit:]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default=os.getenv('HARNESS_API_URL') or DEFAULT_URL)
    commands = parser.add_subparsers(dest='source', required=True)
    commands.add_parser('message', help='交互输入一条消息，不进入终端命令历史')
    commands.add_parser('clipboard', help='读取一次剪贴板，确认后发送')
    log = commands.add_parser('log', help='读取指定 UTF-8 日志末尾的告警行')
    log.add_argument('path', type=Path)
    log.add_argument('--limit', type=int, choices=range(1, 21), default=5, metavar='1–20')
    log.add_argument('--send', action='store_true', help='提交筛选出的告警；默认只报告数量')
    args = parser.parse_args(argv)
    sent = duplicates = 0
    try:
        url = endpoint(args.url)
        if args.source == 'message':
            signals = [make_signal(input('输入要上报的消息：'), 'desktop_cli', 'manual_message')]
        elif args.source == 'clipboard':
            if not sys.stdin.isatty():
                raise ValueError('剪贴板上报必须在交互终端确认。')
            signal = make_signal(read_clipboard(), 'desktop_clipboard', 'clipboard_note')
            # Never print raw clipboard content into terminal logs.
            if input(f"将发送 {len(signal['content'])} 字到 {url}。请先确认剪贴板内容适合上报；输入 yes 确认：").strip() != 'yes':
                print('已取消，未发送。')
                return 0
            signals = [signal]
        else:
            if not str(args.path).strip() or args.path.is_dir():
                raise ValueError('请指定单个日志文件。')
            signals = log_signals(args.path, args.limit)
            if not args.send:
                print(f'符合条件的告警：{len(signals)} 条。未发送；确认后可加 --send。')
                return 0
        for signal in signals:
            if post_signal(url, signal) == 'duplicate':
                duplicates += 1
            else:
                sent += 1
        print(f'Harness 已保存 {sent} 条信号，跳过重复 {duplicates} 条。')
        return 0
    except (EOFError, KeyboardInterrupt):
        print(f'已取消；取消前接口已确认 {sent} 条。', file=sys.stderr)
    except urllib.error.HTTPError as exc:
        print(f'上报失败（HTTP {exc.code}，此前接口已确认 {sent} 条）。', file=sys.stderr)
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError):
        print(f'无法确认上报结果；请检查本机 Harness 服务。此前接口已确认 {sent} 条。', file=sys.stderr)
    except OSError:
        print(f'无法读取本地来源或连接 Harness；此前接口已确认 {sent} 条。', file=sys.stderr)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
