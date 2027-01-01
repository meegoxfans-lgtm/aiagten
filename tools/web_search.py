"""Keyword search with public, keyless providers and bounded fallback."""

import asyncio
import html
import json
import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from xml.etree import ElementTree

import httpx

from tool_registry import ChatToolDefinition, tool_registry

_TIMEOUT = 4.0
_MAX_PAGE_BYTES = 512 * 1024


def _plain(value: str) -> str:
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', value)).split())


def _link(value: str) -> str:
    value = urljoin('https://html.duckduckgo.com/', html.unescape(value.strip())) if value.startswith('//') else value.strip()
    try:
        parts = urlsplit(value)
        if parts.hostname in {'duckduckgo.com', 'html.duckduckgo.com', 'lite.duckduckgo.com'} and parts.path.rstrip('/') == '/l':
            value = (parse_qs(parts.query).get('uddg') or [''])[0]
            parts = urlsplit(value)
        if (parts.scheme in {'http', 'https'} and parts.hostname and not parts.username and not parts.password
                and not any(c.isspace() or c in '<>\\' for c in value)):
            return value
    except ValueError:
        pass
    return ''


async def _fetch(url: str, params: dict[str, str]) -> str:
    async with asyncio.timeout(_TIMEOUT):
        async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=True, max_redirects=3,
                                     headers={'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.7'}) as client:
            async with client.stream('GET', url, params=params) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_PAGE_BYTES:
                        raise ValueError('search response too large')
                    body.extend(chunk)
                return body.decode(response.encoding or 'utf-8', errors='replace')


async def _bing(query: str) -> list[dict[str, str]]:
    page = await _fetch('https://www.bing.com/search', {'q': query, 'format': 'rss', 'setlang': 'zh-CN'})
    if '<!DOCTYPE' in page.upper() or '<!ENTITY' in page.upper():
        raise ValueError('invalid RSS')
    root = ElementTree.fromstring(page)
    if root.tag != 'rss' or root.find('./channel') is None:
        raise ValueError('expected RSS feed')
    return [{'title': item.findtext('title', ''), 'url': item.findtext('link', ''),
             'snippet': item.findtext('description', ''), 'published': item.findtext('pubDate', '')}
            for item in root.findall('./channel/item')]


async def _duckduckgo(query: str) -> list[dict[str, str]]:
    page = await _fetch('https://html.duckduckgo.com/html/', {'q': query, 'kl': 'cn-zh'})
    if re.search(r'anomaly-modal|challenge-form', page, re.I) or 'result__a' not in page and 'no-results' not in page:
        raise ValueError('unrecognized or challenged search page')
    pieces = re.split(r'<a\b(?=[^>]*\bclass=["\'][^"\']*\bresult__a\b)([^>]*)>(.*?)</a>', page, flags=re.I | re.S)
    results = []
    for attrs, title, remaining in zip(pieces[1::3], pieces[2::3], pieces[3::3]):
        href = re.search(r'\bhref\s*=\s*(["\'])(.*?)\1', attrs, re.S | re.I)
        snippet = re.search(r'<(a|div)\b[^>]*class=["\'][^"\']*\bresult__snippet\b[^>]*>(.*?)</\1>', remaining, re.S | re.I)
        if href:
            results.append({'title': title, 'url': html.unescape(href[2]), 'snippet': snippet[2] if snippet else ''})
    return results


def _normalize(items: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    output, seen = [], set()
    for item in items:
        title, url = _plain(item['title'])[:160], _link(item['url'])
        if not title or not url or url in seen:
            continue
        seen.add(url)
        output.append({'title': title, 'url': url, 'snippet': _plain(item['snippet'])[:250],
                       'published': _plain(item.get('published', ''))[:64]})
        if len(output) >= limit:
            break
    return output


async def execute(args: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    query = args.get('query')
    if not isinstance(query, str) or not (query := ' '.join(query.split())) or len(query) > 300:
        return {'ok': False, 'error': '请输入 1–300 字的搜索关键词。', 'results': []}
    limit = args.get('maxResults', 5)
    if type(limit) is not int or not 1 <= limit <= 10:
        return {'ok': False, 'error': '结果数量必须为 1–10 的整数。', 'results': []}
    empty_provider = None
    for name, search in (('bing', _bing), ('duckduckgo', _duckduckgo)):
        try:
            items = _normalize(await search(query), limit)
        except (httpx.HTTPError, TimeoutError, ValueError, ElementTree.ParseError):
            continue
        if items:
            return {'ok': True, 'engine': name, 'query': query, 'count': len(items), 'results': items}
        empty_provider = name
    if empty_provider:
        return {'ok': True, 'engine': empty_provider, 'query': query, 'count': 0, 'results': []}
    return {'ok': False, 'query': query, 'error': '搜索服务暂时不可用，请稍后再试。', 'results': []}


def render_result(result: str) -> str:
    """Render search excerpts, not a model's interpretation of live facts."""
    try:
        data = json.loads(result)
    except (TypeError, ValueError):
        return '搜索服务暂时不可用，请稍后再试。'
    if not isinstance(data, dict) or not data.get('ok'):
        return '搜索服务暂时不可用，请稍后再试。'
    results = data.get('results') or []
    if not results:
        return '没有搜到相关网页。可以换个关键词，或加上联赛、球队或日期再试。'

    def escape(text: str) -> str:
        return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', text)

    lines = ['找到以下网页（比分和新闻以原链接为准）：']
    for index, item in enumerate(results[:5], 1):
        url = _link(item['url']).replace('(', '%28').replace(')', '%29')
        if not url:
            continue
        title = escape(item['title'])
        detail = escape(item.get('snippet', ''))
        lines.append(f'{index}. [{title}]({url})' + (f' — {detail}' if detail else ''))
    return '\n\n'.join(lines)


def register() -> None:
    tool_registry.register(ChatToolDefinition(
        name='web_search',
        description='按关键词搜索公开网页、新闻、比分与赛事；返回来源链接和搜索摘要。',
        parameters={'type': 'object', 'properties': {
            'query': {'type': 'string', 'minLength': 1, 'maxLength': 300},
            'maxResults': {'type': 'integer', 'minimum': 1, 'maximum': 10, 'default': 5},
        }, 'required': ['query']},
        execute=execute,
        format_input=lambda args: f"搜索: {args.get('query', '')}",
        format_output=lambda result: json.dumps(result, ensure_ascii=False),
        planning_category='information',
        decision_weight=0.8,
        keywords=['搜索', '新闻', '比分', '比赛', '成绩', '最新', '赛程', '赛果', 'search', 'score', 'news'],
    ))
