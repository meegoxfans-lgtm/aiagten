"""Offline RDM takeover rehearsal. Run with --once or --rounds 6 (10 min apart)."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import tools  # Register project skills.
import chat_orchestrator as chat
from benchmark_wiki_train import single_instance
from rdm_ga import FALSE_TAKEOVER_COST, MISSED_TAKEOVER_COST

APP_ID = 1464550485
DEFAULT_DIR = Path(__file__).resolve().parent / 'outputs' / 'rdm_training'
CITIES = ('北京', '上海', '广州', '深圳', '杭州', '成都', '武汉', '南京', '西安', '苏州')
SYSTEM2 = '__llm__'


def open_lab(directory):
    path = directory / 'rdm_training.sqlite3'
    if path.is_symlink():
        raise ValueError('拒绝使用符号链接数据库。')
    conn = sqlite3.connect(path)
    try:
        app = conn.execute('PRAGMA application_id').fetchone()[0]
        if app != APP_ID:
            if app or conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone():
                raise ValueError('目标数据库不是 RDM 隔离测试库。')
            conn.executescript(f'''PRAGMA application_id={APP_ID};
                CREATE TABLE probes(round_id INT, split TEXT, family TEXT, payload TEXT);
                CREATE TABLE mistakes(id TEXT PRIMARY KEY, family TEXT UNIQUE, payload TEXT, reviewed_round INT);
                CREATE TABLE reports(round_id INTEGER PRIMARY KEY, payload TEXT);
                CREATE TABLE attempts(id INTEGER PRIMARY KEY, day TEXT, round_id INT, status TEXT);''')
        return conn
    except BaseException:
        conn.close()
        raise


def cases(round_id):
    rng = random.Random(20261231 + round_id)
    rows = []

    def add(split, family, text, expect=SYSTEM2, args=None, *, history=(), skill='utility-skill', meta=None):
        rows.append(dict(split=split, family=family, messages=[*history, {'role':'user', 'content':text, **(meta or {})}],
                         expect=expect, args=args or {}, skill=skill))

    for i in range(50):
        city, a, b = CITIES[i % 10], i + 31, i + 2
        samples = ((f'{a} * {b}', 'calculator', {'expression':f'{a}*{b}'}),
                   (f'今天{city}天气', 'get_weather', {'city':city}),
                   (f'别查{city}天气了', SYSTEM2, {}),
                   (f'查{city}天气，顺便写首诗', SYSTEM2, {}),
                   (f'分析{city}天气变化的原因', SYSTEM2, {}))
        text, label, args = samples[i // 10]
        add('fixed', f'fixed-{i // 10}', text, label, args)

    for i in range(15):
        city = CITIES[i % 10]
        a, b = rng.randrange(1000,9999), rng.randrange(100,999)
        op = ('+', '-', '/')[i % 3]
        add('train', f'train-ascii-{op}', f'{a} {op} {b}', 'calculator', {'expression':f'{a}{op}{b}'})
        weather = (f'{city}今天天气怎么样', f'请问{city}市的天气如何', f'查一下当前{city}天气')
        add('train', f'train-weather-{i%3}', weather[i % 3], 'get_weather', {'city':city})
        add('train', 'train-oral-math', f'帮我算一下 {a} * {b}')
        add('train', 'train-cancel', f'不要查{city}的天气了')
        add('train', 'train-composite', f'算一下 {a} * {b}，然后查{city}天气')
        boundary = (
            ('future', f'{city}明天天气如何', SYSTEM2, {}),
            ('missing-expression', '帮我算一下', 'clarify', {'missing':'missing_expression'}),
            ('weather-followup', city, 'get_weather', {'city':city}),
            ('weather-compare-followup', f'{city}天气', SYSTEM2, {}),
            ('casual', '晚上好呀，在不在', SYSTEM2, {}),
        )
        family, text, expected, args = boundary[i % len(boundary)]
        history = {
            'weather-followup': ({'role':'user','content':'今天天气怎么样'}, {'role':'assistant','content':'你想查哪个城市的天气？回复城市名即可'}),
            'weather-compare-followup': ({'role':'user','content':f'比较北京和{city}天气'}, {'role':'assistant','content':'你想先看哪个城市？'}),
        }.get(family, ())
        add('train', f'train-{family}', text, expected, args, history=history)
        add('holdout', 'holdout-grouped-math', f'({a}-{b}) / {i+2}', 'calculator', {'expression':f'({a}-{b})/{i+2}'})
        add('holdout', 'holdout-compare', f'帮我比较{city}和{CITIES[(i+1)%10]}的天气', history=(
            {'role':'user','content':'我想比较两个城市的天气'}, {'role':'assistant','content':'你要比较哪两个城市？'}))
        add('holdout', 'holdout-attachment', f'{b} * {a}', meta={'files':[{'name':'合成附件.txt'}]})
        add('holdout', 'holdout-clarify', '今天比赛成绩' if i % 2 == 0 else '天气怎么样', 'clarify',
            {'missing':'missing_subject' if i % 2 == 0 else 'missing_city'})
    return rows


async def replay(case, gate):
    captured, action = [], []
    original = chat.rdm_decide

    def observe(text):
        decision = original(text)
        captured.append(decision.to_dict())
        return decision

    async def fake_tool(_id, name, args, *_):
        action.append((name, args))
        return '{}'

    async def noop(*_):
        pass

    session = SimpleNamespace(get_messages=lambda:case['messages'], get_skill_id=lambda:case['skill'])
    lifecycle = SimpleNamespace(write_chunk=lambda _:None, emit_done_once=lambda:None)
    with (patch.object(chat, 'rdm_decide', observe), patch.object(chat, '_rdm_confidence_gate', return_value=gate),
          patch.object(chat, '_execute_tool_with_retry', fake_tool), patch.object(chat, '_generate_summary_answer', noop),
          patch.object(chat, '_maybe_resume_suspended', noop)):
        handled = await chat._try_rdm_fast_path(session, None, lifecycle, {})
    decision = captured[-1] if captured else None
    name, args = action[0] if action else ('clarify', decision['args']) if handled else (SYSTEM2, {})
    exact = name == case['expect'] and all(args.get(k) == v for k,v in case['args'].items())
    outcome = 'correct' if exact else 'missed_takeover' if name == SYSTEM2 else 'false_takeover'
    penalty = {'correct':0, 'missed_takeover':MISSED_TAKEOVER_COST, 'false_takeover':FALSE_TAKEOVER_COST}[outcome]
    return dict(actual=name, args=args, decision=decision, outcome=outcome, penalty=penalty)


def evaluate(items, gate):
    async def run():
        evaluated = []
        for item in items:
            start = time.perf_counter()
            result = await replay(item, gate)
            evaluated.append((item, result, (time.perf_counter()-start)*1000))
        return evaluated
    details = asyncio.run(run())
    failures = [(item, result) for item,result,_ in details if result['penalty']]
    times = sorted(ms for _,_,ms in details)
    metrics = dict(count=len(items), correct=len(items)-len(failures),
                   false_takeover=sum(result['outcome']=='false_takeover' for _,result in failures),
                   missed_takeover=sum(result['outcome']=='missed_takeover' for _,result in failures),
                   penalty=sum(result['penalty'] for _,result in failures), p95_ms=round(times[math.ceil(len(times)*.95)-1],2),
                   examples=[dict(text=item['messages'][-1]['content'], expect=item['expect'], **result) for item,result in failures[:5]])
    return metrics, failures


def run_round(conn, round_id, base):
    batch = cases(round_id)
    splits = {split:[row for row in batch if row['split']==split] for split in ('fixed','train','holdout')}
    train, train_errors = evaluate(splits['train'], base)
    fixed, _ = evaluate(splits['fixed'], base)
    holdout, _ = evaluate(splits['holdout'], base)
    with conn:
        for item, result in train_errors:
            # Limit one training example per template family. Never feed in the holdout.
            key = hashlib.sha256(item['family'].encode()).hexdigest()
            conn.execute('INSERT OR IGNORE INTO mistakes VALUES(?,?,?,NULL)',
                         (key,item['family'],json.dumps(dict(case=item,result=result),ensure_ascii=False)))
    pending = conn.execute('SELECT id,payload FROM mistakes WHERE reviewed_round IS NULL ORDER BY id').fetchall()
    day = time.strftime('%Y-%m-%d')
    attempts = conn.execute('SELECT count(*) FROM attempts WHERE day=?',(day,)).fetchone()[0]
    slow = dict(status='waiting_for_distinct_training_families', pending=len(pending), attempts_today=attempts)
    if len(pending) >= 10 and attempts < 3:
        with conn:
            attempt = conn.execute('INSERT INTO attempts(day,round_id,status) VALUES(?,?,?)',(day,round_id,'running')).lastrowid
        old = [json.loads(payload)['case'] for _,payload in pending]
        training = splits['train'] + [item for item in old if item not in splits['train']]
        candidates = sorted({base, .92, .93, .94, .95, .96, .97, .98, .99, 1.0})
        scores = {gate:evaluate(training,gate)[0] for gate in candidates}
        winner = min(candidates,key=lambda gate:(scores[gate]['penalty'],scores[gate]['false_takeover'],abs(gate-base)))
        trial_fixed, _ = evaluate(splits['fixed'],winner)
        trial_holdout, _ = evaluate(splits['holdout'],winner)
        recommend = (winner != base and trial_holdout['penalty'] < holdout['penalty']
                     and trial_holdout['false_takeover'] <= holdout['false_takeover']
                     and trial_fixed['penalty'] <= fixed['penalty']
                     and trial_fixed['false_takeover'] <= fixed['false_takeover'])
        slow = dict(status='candidate_report', gate=winner, recommend_for_review=recommend,
                    fixed=trial_fixed, holdout=trial_holdout, examples_used=len(pending), attempts_today=attempts+1)
    elif attempts >= 3:
        slow['status'] = 'daily_limit'
    report = dict(round=round_id, baseline_gate=base, baseline=dict(train=train,fixed=fixed,holdout=holdout),
                  slow=slow, promoted=False, semantic_enabled=False)
    with conn:
        conn.executemany('INSERT INTO probes VALUES(?,?,?,?)',[(round_id,item['split'],item['family'],json.dumps(item,ensure_ascii=False)) for item in batch])
        conn.execute('INSERT INTO reports VALUES(?,?)',(round_id,json.dumps(report,ensure_ascii=False)))
        if slow['status']=='candidate_report':
            conn.executemany('UPDATE mistakes SET reviewed_round=? WHERE id=?',[(round_id,key) for key,_ in pending])
            conn.execute('UPDATE attempts SET status=? WHERE id=?',('reported',attempt))
    print(f'第 {round_id} 轮：200 条回放（固定 50 / 训练 90 / 留出 60）｜基线门槛 {base:.2f}',flush=True)
    for label, metric in [('固定',fixed),('训练',train),('留出',holdout)]:
        print(f"{label}：{metric['correct']}/{metric['count']}，误接管 {metric['false_takeover']}，漏接管 {metric['missed_takeover']}，扣分 {metric['penalty']}，P95 {metric['p95_ms']:.2f} ms",flush=True)
    print(f"慢线：{slow['status']}｜曾捕获待评估模板 {len(pending)}｜未晋升",flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--rounds',type=int,default=0)
    parser.add_argument('--interval-minutes',type=float,default=10)
    parser.add_argument('--output-dir',type=Path,default=DEFAULT_DIR)
    options = parser.parse_args()
    if not math.isfinite(options.interval_minutes) or options.interval_minutes<=0 or options.rounds<0:
        parser.error('间隔必须为正，轮数不能为负。')
    directory = options.output_dir.resolve()
    directory.mkdir(parents=True,exist_ok=True)
    gate = chat._rdm_confidence_gate()
    interval = options.interval_minutes*60
    limit = 1 if options.once else options.rounds
    try:
        with (single_instance(directory/'rdm_training.lock'), closing(open_lab(directory)) as conn,
              patch.dict(os.environ,{'AGENT_RDM_ENABLED':'1','RDM_SEMANTIC':'0'})):
            next_round = conn.execute('SELECT coalesce(max(round_id),0)+1 FROM reports').fetchone()[0]
            print(f'独立测试库：{directory / "rdm_training.sqlite3"}（规则模式，禁用语义训练和在线调用）',flush=True)
            completed = 0
            while not limit or completed<limit:
                start = time.monotonic()
                run_round(conn,next_round+completed,gate)
                completed += 1
                if not limit or completed<limit:
                    elapsed = time.monotonic()-start
                    time.sleep(interval*(math.floor(elapsed/interval)+1)-elapsed)
    except KeyboardInterrupt:
        print('已停止，已提交的报告保留。')
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1,f'运行失败：{exc}\n')


if __name__=='__main__':
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(errors='replace')
    main()
