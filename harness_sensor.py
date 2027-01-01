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
from collections import deque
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
LOG_ALERT = re.compile(r'\b(?:error|exception|fatal|critical|alert)\b|报错|报警|宕机', re.I)
MEETING = re.compile(r'会议|开会|\bmeeting\b', re.I)
TODO = re.compile(r'待办|跟进|提醒|\btodo\b', re.I)
HTTP_LINK = re.compile(r'https?://[^\s<>"\']+', re.I)
PRIVATE_QUERY = re.compile(r'(?:^|[?&#])(?:pwd|passcode|password|token|access_token|auth|key|api_key|secret|signature|sig)=', re.I)
MEETING_HOSTS = {'meeting.tencent.com', 'voovmeeting.com', 'meet.google.com', 'teams.microsoft.com', 'zoom.us'}
MAX_PENDING = 40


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
        return ''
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


def clipboard_watch_signal(text: str) -> dict | None:
    text = text.strip()
    if not 1 <= len(text) <= MAX_TEXT or SENSITIVE.search(text):
        return None
    links = [link.rstrip('。，；）)]') for link in HTTP_LINK.findall(text)]
    meeting_link = False
    for link in links:
        try:
            url = urllib.parse.urlsplit(link)
            host = url.hostname or ''
        except ValueError:
            return None
        if url.username is not None or url.password is not None:
            return None
        if PRIVATE_QUERY.search(urllib.parse.unquote(link)):
            return None
        meeting_link |= any(host == allowed or host.endswith('.' + allowed) for allowed in MEETING_HOSTS)
    if links and (MEETING.search(text) or meeting_link):
        kind = 'clipboard_link'
    elif LOG_ALERT.search(text):
        kind = 'clipboard_error_log'
    elif TODO.search(text):
        kind = 'clipboard_todo'
    else:
        return None
    signal = make_signal(text, 'desktop_clipboard', kind)
    signal['event_type'] = kind
    return signal


class LogFollower:
    """Only read bytes added after startup; preserve incomplete lines between polls."""

    def __init__(self, path: Path):
        self.path = path.absolute()
        if not self.path.is_file():
            raise ValueError('请指定一个现有的普通日志文件。')
        with self.path.open('rb') as stream:
            info = self._stat(stream)
            self.identity = (info.st_dev, info.st_ino)
            self.offset = info.st_size
            stream.seek(max(0, self.offset - 1))
            self.skip_fragment = self.offset > 0 and stream.read(1) != b'\n'

    @staticmethod
    def _stat(stream):
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('日志来源必须是普通文件。')
        return info

    def poll(self) -> list[dict]:
        try:
            with self.path.open('rb') as stream:
                info = self._stat(stream)
                identity = (info.st_dev, info.st_ino)
                if identity != self.identity or info.st_size < self.offset:
                    self.identity, self.offset, self.skip_fragment = identity, 0, False
                stream.seek(self.offset)
                data = stream.read(TAIL_BYTES)
        except FileNotFoundError:  # A rotated file may briefly be absent.
            return []
        if not data:
            return []
        boundary = data.rfind(b'\n')
        if boundary < 0:
            if len(data) >= TAIL_BYTES:
                self.offset += len(data)
                self.skip_fragment = True
            return []
        signals = []
        for line in data[:boundary].split(b'\n'):
            self.offset += len(line) + 1
            if self.skip_fragment:
                self.skip_fragment = False
                continue
            try:
                text = line.decode('utf-8-sig').strip()
                if LOG_ALERT.search(text) and not PRIVATE_QUERY.search(urllib.parse.unquote(text)):
                    signals.append(make_signal(text, 'local_log', 'log_alert'))
            except ValueError:
                continue
        return signals


class DesktopWatch:
    def __init__(self, *, clipboard: bool, log_path: Path | None):
        self.clipboard = clipboard
        initial = read_clipboard() if clipboard else ''
        self.clipboard_digest = self._digest(initial)
        self.log = LogFollower(log_path) if log_path is not None else None
        self.pending: deque[dict] = deque()
        self.retry_at = 0.0
        self.failures = 0

    @staticmethod
    def _digest(text: str) -> bytes:
        return hashlib.sha256(text.encode('utf-8', errors='replace')).digest()

    def poll(self, url: str) -> None:
        collected = []
        if self.clipboard:
            text = read_clipboard()
            digest = self._digest(text)
            if digest != self.clipboard_digest:
                self.clipboard_digest = digest
                signal = clipboard_watch_signal(text)
                if signal is not None:
                    collected.append(signal)
        if self.log is not None:
            collected.extend(self.log.poll())
        room = MAX_PENDING - len(self.pending)
        self.pending.extend(collected[:room])
        if len(collected) > room:
            print(f'本地待发队列已满，跳过 {len(collected) - room} 条新信号。', file=sys.stderr)
        if time.monotonic() < self.retry_at:
            return
        for _ in range(min(5, len(self.pending))):
            try:
                result = post_signal(url, self.pending[0])
            except urllib.error.HTTPError as exc:
                if 400 <= exc.code < 500 and exc.code not in (408, 429):
                    self.pending.popleft()
                    print(f'接口拒绝信号（HTTP {exc.code}），已跳过。', file=sys.stderr)
                    continue
                self._backoff()
                break
            except (OSError, http.client.HTTPException, ValueError):
                self._backoff()
                break
            self.pending.popleft()
            self.failures = 0
            self.retry_at = 0.0
            print('Harness 已接收信号。' if result == 'stored' else 'Harness 已接收过该信号。')

    def _backoff(self) -> None:
        self.failures = min(self.failures + 1, 6)
        self.retry_at = time.monotonic() + min(60, 2 ** self.failures)
        print(f'本机接口暂不可用；保留 {len(self.pending)} 条待发信号并延后重试。', file=sys.stderr)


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
    watch = commands.add_parser('watch', help='显式开启前台监听，只采集新内容')
    watch.add_argument('--clipboard', action='store_true', help='持续检查新复制的会议链接、待办和报错')
    watch.add_argument('--log', type=Path, help='只跟踪指定 UTF-8 日志新追加的告警')
    watch.add_argument('--interval', type=int, default=3, choices=range(1, 61), metavar='1–60')
    args = parser.parse_args(argv)
    sent = duplicates = 0
    watcher = None
    try:
        url = endpoint(args.url)
        if args.source == 'watch':
            if not args.clipboard and args.log is None:
                raise ValueError('请显式指定 --clipboard 和/或 --log。')
            if not sys.stdin.isatty():
                raise ValueError('自动采集只允许在交互终端前台运行。')
            print(f'将把符合条件的新内容自动保存到 {url}；不会回填旧内容。')
            sources = ['剪贴板'] if args.clipboard else []
            if args.log is not None:
                sources.append(f'单个日志文件 {args.log}')
            if input(f"监听：{', '.join(sources)}。请勿复制或选择敏感资料，输入 yes 启动：").strip() != 'yes':
                print('已取消，未读取或发送。')
                return 0
            watcher = DesktopWatch(clipboard=args.clipboard, log_path=args.log)
            print('开始监听，按 Ctrl+C 停止。')
            while True:
                time.sleep(args.interval)
                watcher.poll(url)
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
        if watcher is not None:
            print(f'已停止，丢弃内存中 {len(watcher.pending)} 条未确认信号。', file=sys.stderr)
            return 0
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
