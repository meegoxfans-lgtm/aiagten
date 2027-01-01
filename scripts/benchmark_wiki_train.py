"""Run isolated Wiki recall tuning every ten minutes; standard library only.

Examples: python benchmark_wiki_train.py --once
          python benchmark_wiki_train.py --interval-minutes 10 --rounds 6
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import statistics
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import wiki_recall as wiki

APP_ID = 1464550484  # Dedicated lab database; refuse an existing unrelated database.
SEED = 20261231
DEFAULT_DIR = Path(__file__).resolve().parent / 'outputs' / 'wiki_training'
CATEGORIES = ('title', 'long', 'body', 'short', 'quote', 'homonym', 'personal', 'mixed', 'pending', 'unrelated')
SYLLABLES = '青白星岚竹海风松岩云雪川桥亭湖霜银秋春夏暮林舟月禾汐露杉荷枫桐'


@contextmanager
def single_instance(path: Path):
    with path.open('a+b') as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if sys.platform == 'win32':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit('已有运行器占用该测试目录。') from exc
        yield


def open_lab(directory: Path) -> sqlite3.Connection:
    path = directory / 'wiki_training.sqlite3'
    if path.is_symlink():
        raise ValueError('不使用符号链接指向的数据库。')
    conn = sqlite3.connect(path)
    try:
        app_id = conn.execute('PRAGMA application_id').fetchone()[0]
        if app_id != APP_ID:
            if app_id or conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                raise ValueError('目标数据库不是独立的合成测试库。')
            conn.executescript(f'''
                PRAGMA application_id={APP_ID};
                CREATE TABLE memory_entries(id TEXT PRIMARY KEY,title TEXT,summary TEXT,details TEXT,confirmed INT,updated_at INT);
                CREATE TABLE cases(round_id INT, split TEXT, family TEXT, question TEXT UNIQUE, expected TEXT);
                CREATE TABLE reports(round_id INT PRIMARY KEY, payload TEXT);
            ''')
        wiki.ensure_index(conn)
        if not conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', ('wiki_memory_fts',)).fetchone():
            raise RuntimeError('SQLite 未提供 FTS5 trigram 索引。')
        return conn
    except BaseException:
        conn.close()
        raise


def sample(round_id: int, category: str, index: int):
    ordinal = round_id * 200 + CATEGORIES.index(category) * 20 + index
    theme = ''.join(SYLLABLES[(ordinal // len(SYLLABLES)**k + SEED + k*5) % len(SYLLABLES)] for k in (2, 1, 0))
    tag = f'{ordinal:06x}'
    title = f'{theme}专题{tag}'
    detail = f'{theme}彩排记录{tag}'
    other = f'{theme}个人交接{tag}'
    # Separate template wording per split; keep negatives and positives in each split.
    variant = index % 2 if index < 14 else 2
    templates = {
        'title': (f'请问{title}的进展', f'还记得{title}吗', f'之前{title}做到了哪一步？'),
        'long': (f'我想重新梳理一下{title}的后续安排', f'上次讨论的{title}下一步找谁', f'如果下周再办{title}，先和谁对齐？'),
        'body': (f'方便帮我查询{detail}', f'想麻烦你查一下{detail}', f'麻烦你检索一下{detail}，好吗'),
        'quote': (f'{title}的售价和市场报价是什么', f'查一下{title}的现行市价', f'网上卖的{title}有什么零售报价'),
        'homonym': (f'介绍一下{title}字体设计风格', f'{title}是否有同名小说出版', f'外部有和{title}同名的电影吗？'),
        'personal': (f'我的项目{title}的字体设计风格是什么', f'我的笔记里{title}的市场报价是多少', f'回顾我们之前记录的{title}的公开报价'),
        'mixed': (f'先介绍{title}字体设计风格，再整理{other}的进展', f'请问{other}的进展，然后介绍{title}的商品款式', f'先查{title}的市场报价；再帮我整理{other}进展'),
        'pending': (f'还记得{title}吗', f'请问{title}的进展', f'{title}的个人安排是什么'),
        'unrelated': (f'说明{theme}陨石编号{tag}的用途', f'分析{theme}沙丘编号{tag}', f'聊一聊{theme}气象台编号{tag}'),
    }
    if category == 'short':
        # Allocate names without collisions for up to 4096 rounds (over 28 days).
        first, second = divmod(round_id * 20 + index, 512)
        title = chr(0x7000 + first) + chr(0x5200 + second)
        query = (f'麻烦说说{title}吗', f'能说说{title}呢', f'方便聊聊{title}吗')[variant]
    else:
        query = templates[category][variant]
    expected = [] if category in ('quote', 'homonym', 'pending', 'unrelated') else [other if category == 'mixed' else title]
    entries = [(f'{ordinal}:0', title, '合成测试摘要', detail if category == 'body' else '', int(category != 'pending'), ordinal)]
    if category == 'mixed':
        entries.append((f'{ordinal}:1', other, '合成个人交接记录', '', 1, ordinal))
    return query, expected, entries


def insert_round(conn, round_id):
    indexes = range(20) if round_id else (0, 1, 14, 15)
    cases = []
    with conn:
        for family in CATEGORIES:
            for index in indexes:
                query, expected, entries = sample(round_id, family, index)
                conn.executemany('INSERT INTO memory_entries VALUES(?,?,?,?,?,?)', entries)
                split = 'fixed' if not round_id else 'train' if index < 14 else 'holdout'
                cases.append((round_id, split, family, query, json.dumps(expected, ensure_ascii=False)))
        conn.executemany('INSERT INTO cases VALUES(?,?,?,?,?)', cases)


def evaluate(path, cases, config: tuple[int, int, int]):
    body, quote, short = config
    changes = {
        '_QUERY_LEAD': wiki._QUERY_LEAD,
        '_PUBLIC_ASPECT': re.compile(wiki._PUBLIC_ASPECT.pattern + r'|(?:现行)?市价|零售报价') if quote else wiki._PUBLIC_ASPECT,
        '_SHORT_SPOKEN': re.compile(r'(?:能说说|可以说说|麻烦说说|方便聊聊)$') if short else wiki._SHORT_SPOKEN,
    }
    if body:
        # Let politeness wrappers and lookup verbs alternate, e.g. “想麻烦你查”。
        base = wiki._QUERY_LEAD.pattern
        changes['_QUERY_LEAD'] = re.compile(base.replace('^(?:(?:', '^(?:(?:方便|麻烦|你|一下|', 1))
    stats = dict(cases=len(cases), exact=0, positive_cases=0, complete_positive=0, missed_cases=0, false_injection_cases=0)
    failures, times = [], []
    with patch.multiple(wiki, **changes):
        for family, query, expected in cases:
            start = time.perf_counter()
            tail = wiki.recall_tail(str(path), query)
            times.append((time.perf_counter() - start) * 1000)
            actual = {item['标题'] for item in json.loads(tail.splitlines()[-1])} if tail else set()
            missing, extra = expected - actual, actual - expected
            stats['positive_cases'] += bool(expected)
            stats['complete_positive'] += bool(expected and not missing)
            stats['exact'] += not (missing or extra)
            stats['missed_cases'] += bool(missing)
            stats['false_injection_cases'] += bool(extra)
            if (missing or extra) and len(failures) < 8:
                failures.append(dict(family=family, query=query, expected=sorted(expected), actual=sorted(actual)))
    stats['strict_rate'] = round(stats['exact'] / len(cases), 4)
    stats['hit_rate'] = round(stats['complete_positive'] / stats['positive_cases'], 4)
    stats['p50_ms'] = round(statistics.median(times), 3)
    stats['p95_ms'] = round(sorted(times)[math.ceil(len(times) * .95)-1], 3)
    stats['examples'] = failures
    return stats


def score(result):
    return result['false_injection_cases'], result['missed_cases'], -result['exact']


def run_once(directory, conn):
    path = directory / 'wiki_training.sqlite3'
    if not conn.execute('SELECT 1 FROM cases WHERE round_id=0').fetchone():
        insert_round(conn, 0)
    round_id = conn.execute('SELECT COALESCE(MAX(round_id),0)+1 FROM cases').fetchone()[0]
    if round_id > 4096:
        raise RuntimeError('本测试目录已达到 4096 轮容量，请改用新的目录。')
    insert_round(conn, round_id)

    def cases(key, used_round=round_id):
        return [(f, q, set(json.loads(e))) for f, q, e in conn.execute(
            'SELECT family,question,expected FROM cases WHERE round_id=? AND split=? ORDER BY rowid', (used_round, key))]

    train = cases('train')
    trials = {(a,b,c): evaluate(path, train, (a,b,c)) for a in (0,1) for b in (0,1) for c in (0,1)}
    winner = min(trials, key=lambda candidate: (*score(trials[candidate]), sum(candidate)))
    base = (0,0,0)
    holdout, fixed = cases('holdout'), cases('fixed', 0)
    base_hold, picked_hold = evaluate(path, holdout, base), evaluate(path, holdout, winner)
    base_fixed, picked_fixed = evaluate(path, fixed, base), evaluate(path, fixed, winner)
    recommend = (winner != base and score(picked_hold) < score(base_hold)
                 and picked_fixed['false_injection_cases'] <= base_fixed['false_injection_cases']
                 and picked_fixed['missed_cases'] <= base_fixed['missed_cases'])
    output = dict(round=round_id, added_cases=200, total_training_cases=conn.execute('SELECT count(*) FROM cases WHERE round_id>0').fetchone()[0],
                  training_cases=len(train), trial_count=len(trials), candidate=dict(zip(('body_prefix', 'market_veto', 'short_spoken'), winner)),
                  train_baseline=trials[base], train_candidate=trials[winner], holdout_baseline=base_hold, holdout_candidate=picked_hold,
                  fixed_baseline=base_fixed, fixed_candidate=picked_fixed, recommend_for_review=recommend, promoted=False)
    encoded = json.dumps(output, ensure_ascii=False)
    with conn:
        conn.execute('INSERT INTO reports VALUES (?,?)', (round_id, encoded))
    print(f"第 {round_id} 轮 | 新增 200 条 / 累计 {output['total_training_cases']} 条 | 训练 140 / 留出 60 / 固定 40", flush=True)
    for label, result in [('留出基线', base_hold), ('留出候选', picked_hold), ('固定基线', base_fixed), ('固定候选', picked_fixed)]:
        print(f"{label}：严格 {result['exact']}/{result['cases']}，命中 {result['hit_rate']:.1%}，漏召回 {result['missed_cases']}，误注入 {result['false_injection_cases']}，P95 {result['p95_ms']:.2f} ms", flush=True)
    print(f"候选 {output['candidate']}；{'建议人工复核' if recommend else '保留基线'}，未自动上线。结果库：{path}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once', action='store_true', help='执行一轮后退出')
    parser.add_argument('--interval-minutes', type=float, default=10, help='轮与轮的启动间隔，默认 10 分钟')
    parser.add_argument('--rounds', type=int, default=0, help='运行多少轮后退出，0 表示持续运行')
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_DIR, help='独立的测试输出目录')
    params = parser.parse_args()
    if not math.isfinite(params.interval_minutes) or params.interval_minutes <= 0 or params.rounds < 0:
        parser.error('间隔必须为正数，轮数不能为负。')
    directory = params.output_dir.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    interval = params.interval_minutes * 60
    limit = 1 if params.once else params.rounds
    try:
        with single_instance(directory / 'wiki_training.lock'), closing(open_lab(directory)) as conn:
            rounds = 0
            while not limit or rounds < limit:
                started = time.monotonic()
                run_once(directory, conn)
                rounds += 1
                if not limit or rounds < limit:
                    elapsed = time.monotonic() - started
                    # Skip elapsed start slots instead of running overlapping or catch-up rounds.
                    time.sleep(interval * (math.floor(elapsed / interval) + 1) - elapsed)
    except KeyboardInterrupt:
        print('\n已停止。已提交到独立测试库的数据会保留。')
    except (ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        parser.exit(1, f'运行失败：{exc}\n')


if __name__ == '__main__':
    if sys.stdout.encoding and hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    main()
