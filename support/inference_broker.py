"""A new support-only broker. Existing Hermes services/configuration are never changed."""
import hmac
import json
import os
import re
import sys
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import pii_shield  # noqa: E402

MODELS = {'gpt-6.1-terra', 'gpt-6.2-sol'}
UPSTREAM = 'https://chatgpt.com/backend-api/codex/responses'
ALLOWED_TOOLS = {
    'check_my_proxies',
    'inspect_report',
    'web_search',
}
TOP_KEYS = {'model', 'stream', 'instructions', 'input', 'tools', 'tool_choice', 'reasoning', 'store', 'text'}
_SCHEMA_NAME = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')


def _validate_text_format(raw_text):
    if not isinstance(raw_text, dict) or set(raw_text) != {'format'}:
        raise ValueError('invalid text config')
    fmt = raw_text.get('format')
    if not isinstance(fmt, dict) or not set(fmt).issubset({'type', 'name', 'schema', 'strict', 'description'}):
        raise ValueError('invalid text.format')
    if fmt.get('type') != 'json_schema':
        raise ValueError('only json_schema text.format is allowed')
    name = fmt.get('name')
    schema = fmt.get('schema')
    strict = fmt.get('strict', True)
    if (not isinstance(name, str) or not _SCHEMA_NAME.fullmatch(name)
            or not isinstance(schema, dict) or schema.get('type') != 'object'
            or type(strict) is not bool):
        raise ValueError('invalid json_schema definition')
    if len(json.dumps(schema, ensure_ascii=False).encode('utf-8')) > 16384:
        raise ValueError('json_schema too large')
    clean_fmt = {'type': 'json_schema', 'name': name, 'schema': schema, 'strict': strict}
    if 'description' in fmt:
        if not isinstance(fmt['description'], str) or len(fmt['description']) > 300:
            raise ValueError('invalid json_schema description')
        clean_fmt['description'] = fmt['description']
    return {'format': clean_fmt}


def prepare_request(body):
    if not isinstance(body, dict) or body.get('model') not in MODELS or body.get('stream') is not True:
        raise ValueError('only streaming support models are allowed')
    raw_tools = body.get('tools')
    checked_tools = None
    if raw_tools:
        if not isinstance(raw_tools, list) or len(raw_tools) > len(ALLOWED_TOOLS):
            raise ValueError('invalid tools list')
        checked_tools, seen = [], set()
        for item in raw_tools:
            name = item.get('name') if isinstance(item, dict) else None
            if not isinstance(item, dict) or item.get('type') != 'function' or name not in ALLOWED_TOOLS or name in seen:
                raise ValueError('disallowed tool requested')
            seen.add(name)
            checked_tools.append(item)
    clean = {k: body[k] for k in ('model', 'stream', 'instructions', 'input') if k in body}
    if 'input' in clean:
        if os.environ.get('ALLOW_UPSTREAM_IMAGES', '0') != '1':
            clean['input'], _ = pii_shield.strip_upstream_images(clean['input'])
        clean['input'] = pii_shield.scrub_json(clean['input'])
    clean['store'] = False
    clean['reasoning'] = {'effort': 'medium'}
    clean.setdefault('instructions', 'Answer the support request.')
    if 'text' in body and body['text'] is not None:
        clean['text'] = _validate_text_format(body['text'])
    if checked_tools:
        clean['tools'] = checked_tools
        clean['tool_choice'] = 'auto'
    return clean


def make_app(key):
    import asyncio
    import aiohttp
    from aiohttp import web
    from hermes_cli.auth import resolve_codex_runtime_credentials
    from agent.codex_headers import codex_cloudflare_headers
    slots = asyncio.Semaphore(2)

    async def forward(request):
        if not key or not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + key):
            return web.Response(status=403)
        try:
            body = prepare_request(await request.json())
        except (ValueError, TypeError, json.JSONDecodeError):
            return web.Response(status=400)
        async with slots:
            stream = None
            try:
                cred = await asyncio.to_thread(resolve_codex_runtime_credentials)
                token = cred['api_key']
                headers = codex_cloudflare_headers(token)
                headers.update({'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'Accept': 'text/event-stream'})
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=130, connect=20), trust_env=True) as session:
                    async with session.post(UPSTREAM, json=body, headers=headers, allow_redirects=False) as response:
                        if response.status != 200:
                            print('support upstream HTTP %d' % response.status, flush=True)
                            if 400 <= response.status < 500 and response.status not in (401, 403, 429):
                                return web.Response(status=response.status, text='upstream rejected request')
                            return web.Response(status=502, text='model unavailable')
                        stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store'})
                        await stream.prepare(request)
                        async for chunk in response.content.iter_any():
                            await stream.write(chunk)
                        await stream.write_eof()
                        return stream
            except Exception as error:
                print('support broker failed: ' + type(error).__name__, flush=True)
                if stream is not None and stream.prepared:
                    try:
                        await stream.write(b'data: {"type":"error","error":"upstream_failed"}\n\n')
                        await stream.write_eof()
                    except Exception:
                        pass
                    return stream
                return web.Response(status=502, text='model unavailable')

    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.router.add_post('/v1/responses', forward)
    return app


if __name__ == '__main__':
    from aiohttp import web
    key = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'support-inference-key').read_text().strip()
    web.run_app(make_app(key), host='127.0.0.1', port=8793, access_log=None)
