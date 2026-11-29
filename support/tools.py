"""Strict read-only toolset for the Pocket Windows / FactChain Store support agent."""
import http.client
import json
import os
import re
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ALLOWED_TOOLS = {
    'check_my_proxies',
    'inspect_report',
    'web_search',
}

TOOL_SCHEMAS = [
    {
        'type': 'function', 'name': 'check_my_proxies',
        'description': 'Проверить статус и геолокацию (ipinfo.io, ip2location.com) прокси текущего покупателя.',
        'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False},
    },
    {
        'type': 'function', 'name': 'inspect_report',
        'description': 'Прочитать нужную часть приложенного диагностического отчёта или ZIP-архива.',
        'parameters': {
            'type': 'object',
            'properties': {'query': {'type': 'string', 'description': 'Имя файла или ключевое слово (например digest.txt, events, stderr)'}},
            'required': ['query'], 'additionalProperties': False,
        },
    },
    {
        'type': 'function', 'name': 'web_search',
        'description': 'Поиск технической документации по редким ошибкам Windows/WSL/Hyper-V/QEMU/Pocket (без персональных данных).',
        'parameters': {
            'type': 'object',
            'properties': {'query': {'type': 'string', 'description': 'Короткий технический запрос на английском (например Windows 0x80370102 WHPX)'}},
            'required': ['query'], 'additionalProperties': False,
        },
    },
]

PII_SCRUB = re.compile(
    r'[\w.+-]+@[\w.-]+|@\w+|\b(?:\d{1,3}\.){3}\d{1,3}\b|'
    r'(?<![0-9a-zA-Z])\+\d[\d\s()-]{6,}\d|(?<![0-9a-zA-Z])\d[\d\s()-]{8,}\d|'
    r'(?<![0-9a-zA-Z])\d{7,}\b|\b(?!0x)[0-9a-f]{8,}\b|'
    r'(?:sk-|ghp_|Bearer\s+)\S+|[^\s/@:]+:[^\s/@:]+@',
    re.I,
)
ALLOWED_WEB_HOSTS = {'learn.microsoft.com', 'github.com', 'docs.claude.com', 'support.anthropic.com', 'help.openai.com'}


def scrub_query(query):
    clean = PII_SCRUB.sub(' ', str(query or ''))
    clean = re.sub(r'[^\w\s.\-+/]', ' ', clean)
    return ' '.join(clean.split())[:140]


def _web_search(query):
    clean = scrub_query(query)
    if not clean or len(clean) < 3:
        return {'results': [], 'note': 'empty query'}
    if os.environ.get('SUPPORT_PUBLIC_WEB', '1') != '1':
        return {'results': [], 'note': 'web search disabled'}
    host = 'learn.microsoft.com'
    conn = http.client.HTTPSConnection('127.0.0.1', 10808, timeout=5)
    conn.set_tunnel(host, 443)
    sources = []
    try:
        params = urlencode({'search': clean, 'locale': 'en-us', '$top': 4})
        conn.request('GET', '/api/search?' + params)
        resp = conn.getresponse()
        if resp.status == 200:
            items = json.loads(resp.read(256 * 1024)).get('results', [])
            for item in items[:4] if isinstance(items, list) else []:
                url = item.get('url') if isinstance(item, dict) else None
                parsed = urlsplit(url) if isinstance(url, str) else None
                if parsed and parsed.scheme == 'https' and parsed.netloc in ALLOWED_WEB_HOSTS:
                    sources.append({
                        'title': str(item.get('title', ''))[:180],
                        'url': url[:400],
                        'excerpt': str(item.get('description', ''))[:450],
                    })
    except (OSError, ValueError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return {'query': clean, 'results': sources}


def _loopback_proxy_check(ticket_id):
    key = os.environ.get('SUPPORT_SHOP_KEY', '')
    if not key:
        cred_dir = os.environ.get('CREDENTIALS_DIRECTORY')
        if cred_dir:
            p = Path(cred_dir) / 'support-agent-key'
            if p.is_file():
                key = p.read_text(encoding='utf-8').strip()
    if not key or not ticket_id:
        return None
    conn = http.client.HTTPConnection('127.0.0.1', 8791, timeout=26)
    try:
        body = json.dumps({'ticket_id': ticket_id}).encode('utf-8')
        conn.request('POST', '/pocket-shop/v1/support/proxy-check', body=body,
                     headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
        resp = conn.getresponse()
        if resp.status == 200:
            return json.loads(resp.read(65536))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()
    return None


def execute_tool(name, args, context, kb_dir, state):
    if name not in ALLOWED_TOOLS:
        raise ValueError('forbidden tool: %s' % name)
    args = args if isinstance(args, dict) else {}
    state['tools_called'].append(name)

    if name == 'check_my_proxies':
        existing = context.get('proxy_check')
        if existing:
            return existing
        live = _loopback_proxy_check(context.get('ticket_id'))
        if live is not None:
            context['proxy_check'] = live
            return live
        return {'error': 'proxy_check_unavailable', 'note': 'Проверка прокси временно недоступна; не утверждай, что у клиента нет прокси.'}

    if name == 'inspect_report':
        q = str(args.get('query', 'digest')).lower()
        hits = []
        for rep in context.get('reports', []):
            for item in rep.get('logs', []):
                src = str(item.get('source', ''))
                txt = str(item.get('text', ''))
                if q in src.lower() or q in txt.lower() or src == 'digest.txt':
                    hits.append({
                        'report_id': rep.get('report_id'),
                        'release_id': rep.get('release_id'),
                        'received_at': rep.get('received_at'),
                        'source': src,
                        'text': txt[:3500],
                    })
                    if len(hits) >= 3:
                        break
            if len(hits) >= 3:
                break
        return {'matches': hits} if hits else {'matches': [], 'note': 'Приложенных отчётов не найдено.'}

    if name == 'web_search':
        return _web_search(args.get('query', ''))

    raise ValueError('unhandled tool')
