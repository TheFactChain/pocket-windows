"""A new support-only broker. Existing Hermes services/configuration are never changed."""
import hmac
import os
from pathlib import Path

MODELS = {'gpt-6.1-terra', 'gpt-6.2-sol'}
UPSTREAM = 'https://chatgpt.com/backend-api/codex/responses'


def prepare_request(body):
    if not isinstance(body, dict) or body.get('model') not in MODELS or body.get('stream') is not True or body.get('tools'):
        raise ValueError('only tool-free streaming support models are allowed')
    body = dict(body, store=False, reasoning={'effort': 'medium'})
    body.setdefault('instructions', 'Answer the support request.')
    for field in ('temperature', 'top_p', 'max_output_tokens', 'max_tokens', 'frequency_penalty', 'presence_penalty', 'tools', 'tool_choice', 'parallel_tool_calls'):
        body.pop(field, None)
    return body


def make_app(key):
    import asyncio
    import json
    import aiohttp
    from aiohttp import web
    from hermes_cli.auth import resolve_codex_runtime_credentials
    from agent.codex_headers import codex_cloudflare_headers
    slots = asyncio.Semaphore(1)

    async def forward(request):
        if not key or not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + key):
            return web.Response(status=403)
        try:
            body = prepare_request(await request.json())
        except (ValueError, TypeError, json.JSONDecodeError):
            return web.Response(status=400)
        async with slots:
            try:
                # The installed resolver serializes OAuth rotation with the owner's existing lock; no token copy or independent refresh chain.
                cred = await asyncio.to_thread(resolve_codex_runtime_credentials)
                token = cred['api_key']
                headers = codex_cloudflare_headers(token)
                headers.update({'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json', 'Accept': 'text/event-stream'})
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=140, connect=20), trust_env=True) as session:
                    async with session.post(UPSTREAM, json=body, headers=headers, allow_redirects=False) as response:
                        if response.status != 200:
                            print('support upstream HTTP %d' % response.status, flush=True)
                            return web.Response(status=502, text='model unavailable')
                        stream = web.StreamResponse(headers={'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store'})
                        await stream.prepare(request)
                        async for chunk in response.content.iter_any():
                            await stream.write(chunk)
                        await stream.write_eof()
                        return stream
            except Exception as error:
                print('support broker failed: ' + type(error).__name__, flush=True)
                return web.Response(status=502, text='model unavailable')

    app = web.Application(client_max_size=2 * 1024 * 1024)
    app.router.add_post('/v1/responses', forward)
    return app


if __name__ == '__main__':
    from aiohttp import web
    key = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'support-inference-key').read_text().strip()
    web.run_app(make_app(key), host='127.0.0.1', port=8793, access_log=None)
