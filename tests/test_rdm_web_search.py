"""RDM 搜索候选、搜索工具及编排层保守快路径回归。"""

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import os
import sys




FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILURES.append(name)


def main() -> None:
    from rdm import decide

    # 赛果/比分仍可识别为搜索候选，不代表编排层允许直接执行。
    d = decide("今天男篮比赛成绩")
    check("男篮比赛成绩 → web_search", d.choice == "web_search", str(d.to_dict()))
    check("查询参数带整句", d.args.get("query", "").strip() != "", str(d.args))
    check("未升级 LLM", not d.escalated)

    d = decide("昨晚CBA比分是多少")
    check("CBA比分 → web_search", d.choice == "web_search", str(d.to_dict()))

    d = decide("最新的科技新闻")
    check("科技新闻 → web_search", d.choice == "web_search", str(d.to_dict()))

    d = decide("世界杯赛况怎么样")
    check("赛况 → web_search", d.choice == "web_search", str(d.to_dict()))

    # 口语衬字被清理，但检索词本身原样保留（改写交给系统 2）
    d = decide("帮我查一下今天中超赛果")
    q = d.args.get("query", "")
    check("衬字清理（帮我查一下），赛果不改写", "帮我查一下" not in q and "中超" in q and "赛果" in q, q)

    # 回归：天气/时间/换算不受影响
    d = decide("北京今天天气怎么样")
    check("天气仍走 get_weather", d.choice == "get_weather", str(d.to_dict()))

    d = decide("现在几点了")
    check("时间仍走 datetime", d.choice == "datetime", str(d.to_dict()))

    d = decide("5公里等于多少英里")
    check("换算仍走 unit_convert", d.choice == "unit_convert", str(d.to_dict()))

    # 闲聊不误入工具
    d = decide("你好呀")
    check("闲聊不误入 web_search", d.choice != "web_search", str(d.to_dict()))

    # web_search 工具注册且 schema 完整
    import tools  # noqa: F401
    from tool_registry import tool_registry

    t = tool_registry.get("web_search")
    check("web_search 已注册", t is not None)
    check("query 参数必填", t is not None and t.parameters.get("required") == ["query"])

    check("昨晚不会被改成今天", "昨晚" in decide("昨晚CBA比分是多少").args.get("query", "")
          and "今日" not in decide("昨晚CBA比分是多少").args.get("query", ""))
    check("男篮不会强行变成 CBA", "男篮" in decide("今天男篮比赛成绩").args.get("query", ""))
    check("球队名无需追问", decide("湖人比赛成绩").choice == "web_search")
    check("明确 URL 不走关键词快路径", decide("读取 https://example.org 的科技新闻").choice != "web_search")
    import asyncio
    asyncio.run(run_tool_checks(check))
    print(f"\n失败 {len(FAILURES)} 项" if FAILURES else "\n结果: 全部通过")
    sys.exit(1 if FAILURES else 0)


async def run_tool_checks(check):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock, patch
    import httpx
    import chat_orchestrator as chat
    from tools import web_search as web

    index = '''<div><a href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2Fscore" class="result__a">比赛 &amp; 赛果</a><a class="result__snippet">球队 <b>获胜</b></a></div>'''
    mock_fetch = AsyncMock(side_effect=[httpx.ConnectError('offline'), index])
    with patch.object(web, '_fetch', mock_fetch):
        result = await web.execute({'query': ' 今日   比分 '}, {})
    check('首选不可用时回退，并规范化来源链接', result.get('engine') == 'duckduckgo' and result['results'][0]['url'] == 'https://example.org/score')
    check('摘要可直接展示', '球队 获胜' in web.render_result(json.dumps(result, ensure_ascii=False)))
    check('非法结果数直接拒绝', not (await web.execute({'query': '比分', 'maxResults': 'x'}, {}))['ok'])
    with patch.object(web, '_fetch', AsyncMock(side_effect=['<rss><channel/></rss>', '<div class="anomaly-modal">'])):
        empty = await web.execute({'query': '无结果'}, {})
    check('真正空结果和服务异常分开', empty['ok'] and empty['count'] == 0)
    with patch.object(web, '_fetch', AsyncMock(side_effect=httpx.ConnectError('internal endpoint'))):
        failed = await web.execute({'query': '新闻'}, {})
    check('全部不可用时不暴露底层错误', not failed['ok'] and 'internal' not in failed['error'])

    from contextlib import nullcontext
    from tools.calculator import execute as calculate

    def user(text, **fields):
        return {'role': 'user', 'content': text, **fields}

    async def run(messages, *, decision=None, env=None, context=None, system2=False, skill='utility-skill'):
        chunks = []
        lifecycle = SimpleNamespace(write_chunk=chunks.append, emit_done_once=lambda: None)
        answer = SimpleNamespace(content='系统 2 已接管', tool_calls=[])
        model = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(message=answer)]))
        session = SimpleNamespace(get_messages=lambda: messages, get_skill_id=lambda: skill, invoke_model=model)

        async def tool_result(_call_id, name, args, *_):
            payload = await calculate(args, {}) if name == 'calculator' else {'city': args.get('city')}
            return json.dumps(payload, ensure_ascii=False)

        with (patch.dict(os.environ, {'AGENT_RDM_ENABLED': '1', 'AGENT_RDM_CONFIDENCE_GATE': '', **(env or {})}),
              patch.object(chat, 'rdm_decide', return_value=decision) if decision else nullcontext(),
              patch.object(chat, '_execute_tool_with_retry', AsyncMock(side_effect=tool_result)) as tool,
              patch.object(chat, '_generate_summary_answer', AsyncMock()),
              patch.object(chat, '_maybe_resume_suspended', AsyncMock())):
            if system2:
                await chat._do_orchestrate(session, None, context or {}, lifecycle)
                handled = False
            else:
                handled = await chat._try_rdm_fast_path(session, None, lifecycle, context or {})
        calls = [(call.args[1], call.args[2]) for call in tool.await_args_list]
        return handled, calls, chunks, model

    done, calls, chunks, model = await run([user('128 * 36')])
    check('纯算式直接调用计算器，真实工具结果为 4608', done and calls == [('calculator', {'expression': '128*36'})]
          and '4608' in str(chunks) and not model.await_count)
    done, calls, _, _ = await run([user('查一下杭州市今天的天气')])
    check('明确的单城市当日天气直调', done and calls == [('get_weather', {'city': '杭州'})])
    done, calls, chunks, _ = await run([user('今天比赛成绩')])
    check('明确缺赛事的单句只追问，不调用工具', done and not calls and '你想查哪项比赛' in str(chunks))
    done, calls, chunks, _ = await run([user('今天比赛成绩')], env={'AGENT_RDM_CONFIDENCE_GATE': '0.96'})
    check('固定追问也受门槛约束，0.95 不通过 0.96', not done and not calls and not chunks)
    weather_prompt = chat._build_clarify_text('missing_city', ['上海'])
    done, calls, _, _ = await run([user('天气怎么样'), {'role': 'assistant', 'content': weather_prompt}, user('上海')])
    check('接续明确的天气追问，单城市仍走快路径', done and calls == [('get_weather', {'city': '上海'})])

    for score, env_value, expected in [(0.86, '', False), (0.94, '', False), (0.95, '', True),
                                        (0.92, '0.92', True), (0.94, '0.85', False),
                                        (0.94, 'nan', False), (0.95, 'invalid', True),
                                        (float('nan'), '', False), (1.01, '', False)]:
        d = SimpleNamespace(choice='calculator', confidence=score, args={'expression': '128*36'}, escalated=False, reason='test')
        done, calls, _, _ = await run([user('128 * 36')], decision=d, env={'AGENT_RDM_CONFIDENCE_GATE': env_value})
        check(f'门槛配置 {env_value or "默认"}：{score} 是否放行 = {expected}', done == expected and bool(calls) == expected)

    for text, choice, args in [
        ('128 * 36，再查杭州天气', 'calculator', {'expression': '128*36'}),
        ('如果人生是128 * 36，你会怎么理解？', 'calculator', {'expression': '128*36'}),
        ('-128 * 36', 'calculator', {'expression': '128*36'}),
        ('2(3+4)', 'calculator', {'expression': '2(3+4)'}),
        ('2026-12-31', 'calculator', {'expression': '2026-12-31'}),
        ('2026/12/31', 'calculator', {'expression': '2026/12/31'}),
        ('北京明天天气', 'get_weather', {'city': '北京'}),
        ('北京天气和上海天气', 'get_weather', {'city': '北京'}),
        ('北京' + ' ' * 80 + '天气', 'get_weather', {'city': '北京'}),
        ('天气怎么样？再帮我写诗', 'clarify', {'missing': 'missing_city'}),
        ('现在几点', 'datetime', {}),
        ('操作外部工具', 'external_tool', {}),
    ]:
        d = SimpleNamespace(choice=choice, confidence=1.0, args=args, escalated=False, reason='test')
        done, calls, chunks, _ = await run([user(text)], decision=d)
        check(f'满分仍不放行：{text}', not done and not calls and not chunks)

    for msg, context, env in [
        (user('128 * 36', files=[{'name': '订单.pdf'}]), {}, {}),
        (user('128 * 36', structured={'chips': [{'type': 'link'}]}), {}, {}),
        (user('128 * 36', structured={'rawText': '128 * 36，再查天气'}), {}, {}),
        (user('128 * 36'), {'interruption': {'userMessage': '128 * 36'}}, {}),
        (user('128 * 36'), {}, {'AGENT_RDM_ENABLED': '0'}),
    ]:
        done, calls, _, _ = await run([msg], context=context, env=env)
        check(f'绕过快路径：{msg}, {context}, {env}', not done and not calls)

    followup = chat._build_clarify_text('missing_subject', ['CBA', 'NBA'])
    for messages in ([user('今天男篮比赛结果')], [user('今天比赛成绩'), {'role': 'assistant', 'content': followup}, user('NBA')],
                     [user('128 * 36，再查杭州天气')],
                     [user('帮我查下今天北京天气，顺便根据天气写一首诗')],
                     [user('别查天气了')]):
        _, calls, chunks, model = await run(messages, system2=True, skill='reader-skill')
        check(f'系统 2 收到完整上下文：{messages[-1]["content"]}', not calls and '系统 2 已接管' in str(chunks)
              and model.await_count == 1 and model.await_args.kwargs['messages'] == messages)

    question = '今天中国男篮的比赛安排'
    calls = [SimpleNamespace(id=f'call-{i}', function=SimpleNamespace(name=name, arguments=chat.json.dumps(args)))
             for i, (name, args) in enumerate([
                 ('datetime', {}), ('web_search', {'query': '中国男篮 国家队'}),
                 ('web_search', {'query': '  中国男篮   国家队  '}), ('web_search', {'query': 'FIBA China schedule'}),
                 ('web_search', {'query': '第三组关键词'}), ('calculator', {'expression': '1+1'}),
             ])]
    def response(content='', tool_calls=None):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))])

    session = SimpleNamespace(get_messages=lambda: [user(question)], get_skill_id=lambda: 'utility-skill',
                              get_system_prompt=lambda: 'test', invoke_model=AsyncMock(side_effect=[
                                  response(tool_calls=calls),
                                  response('["中国男篮 2026-12-31 赛程", "China men\'s basketball December 31 2026 schedule"]'),
                                  response('公开赛程中未查到当天比赛。'),
                              ]))
    writer = SimpleNamespace(write_chunk=Mock())
    with patch.object(chat, '_try_rdm_fast_path', AsyncMock(return_value=False)), \
         patch.object(chat, '_execute_tool_with_retry', AsyncMock(side_effect=lambda _, name, *args: '{"currentTime":"2026-12-31"}' if name == 'datetime' else '{"results":[]}')) as execute:
        await chat._do_orchestrate(session, writer, {}, chat.StreamLifecycle(writer))
    summary_args = session.invoke_model.await_args.kwargs
    summary_prompt = summary_args['messages'][-1]['content']
    result_chunks = [c.args[0] for c in writer.write_chunk.call_args_list]
    execute_names = [c.args[1] for c in execute.await_args_list]
    check('混合赛程与日期工具：去重、限制搜索次数及批量调用上限',
          execute_names == ['datetime', 'web_search', 'web_search']
          and '中国男篮' in execute.await_args_list[1].args[2]['query']
          and 'China' in execute.await_args_list[2].args[2]['query'])
    check('赛程最终按原题综合，时钟不覆盖正文', summary_args['tools'] == [] and question in summary_prompt
          and '[datetime]' in summary_prompt and '[web_search]' in summary_prompt
          and [c['content'] for c in result_chunks if c['type'] == 'text'] == ['公开赛程中未查到当天比赛。']
          and result_chunks[-1]['type'] == 'done')


if __name__ == "__main__":
    main()
