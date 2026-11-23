"""The shop owner's Telegram login, with a short one-use pairing code when OAuth is not configured."""
import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from aiohttp import BasicAuth, ClientError, ClientSession, ClientTimeout, web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .db import tx

ISSUER = 'https://oauth.telegram.org'
PREFIX = '/pocket-shop/v1/admin'
SESSION_COOKIE = '__Secure-factchain_owner'
STATE_COOKIE = '__Secure-factchain_login'
STATE_TTL = 300
SESSION_TTL = 8 * 3600


@dataclass(frozen=True)
class Settings:
    owner: int
    client_id: str
    client_secret: str
    origin: str
    key: bytes
    bot_username: str = ''

    def __post_init__(self):
        origin = urlsplit(self.origin)
        if (self.owner <= 0 or origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
                or origin.path or origin.query or origin.fragment or len(self.key) < 24
                or bool(self.client_id) != bool(self.client_secret) or self.client_id and not self.client_id.isascii()
                or self.bot_username and not re.fullmatch(r'[A-Za-z0-9_]{5,32}', self.bot_username)):
            raise ValueError('Некорректные настройки входа владельца.')

    @property
    def redirect(self):
        return self.origin + PREFIX + '/callback'


def _b64(data):
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def _decode(data):
    if not isinstance(data, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', data):
        raise ValueError('Некорректная подпись Telegram.')
    return base64.b64decode(data + '=' * (-len(data) % 4), altchars=b'-_', validate=True)


def _digest(string):
    return hashlib.sha256(string.encode('utf-8')).hexdigest()


def _sign(cfg, purpose, value):
    return _b64(hmac.digest(cfg.key, (purpose + ':' + value).encode('utf-8'), 'sha256'))


def csrf(cfg, token):
    return _sign(cfg, 'csrf', token)


def _same(first, second):
    return isinstance(first, str) and isinstance(second, str) and hmac.compare_digest(first.encode(), second.encode())


def verify(token, jwks, client_id, nonce, now):
    """Verify the signed Telegram identity (different from its per-application OIDC subject)."""
    try:
        if not isinstance(token, str) or len(token) > 16000:
            raise ValueError()
        head, claims, signature = token.split('.')
        header = json.loads(_decode(head))
        if header['alg'] != 'RS256':
            raise ValueError()
        key, = [key for key in jwks['keys'] if key.get('kid') == header['kid'] and key.get('kty') == 'RSA'
                and key.get('use', 'sig') == 'sig' and key.get('alg', 'RS256') == 'RS256']
        n, e = (int.from_bytes(_decode(key[field]), 'big') for field in ('n', 'e'))
        if not 2048 <= n.bit_length() <= 8192:
            raise ValueError()
        rsa.RSAPublicNumbers(e, n).public_key().verify(
            _decode(signature), (head + '.' + claims).encode('ascii'), padding.PKCS1v15(), hashes.SHA256())
        data = json.loads(_decode(claims))
        if (data['iss'] != ISSUER or data['aud'] not in (client_id, [client_id]) or not _same(data['nonce'], nonce)
                or type(data['exp']) is not int or data['exp'] <= now or type(data['iat']) is not int
                or not now - STATE_TTL <= data['iat'] <= now + 30 or type(data['id']) is not int or data['id'] <= 0):
            raise ValueError()
        return data['id']
    except (ValueError, KeyError, TypeError, AttributeError, InvalidSignature):
        raise ValueError('Не удалось подтвердить вход через Telegram.') from None


def create_session(conn, cfg, now):
    token = secrets.token_urlsafe(32)
    with tx(conn):
        conn.execute('DELETE FROM shop_office_sessions WHERE expires<=?', (now,))
        conn.execute('INSERT INTO shop_office_sessions VALUES (?,?,?)', (_digest(token), cfg.owner, now + SESSION_TTL))
    return token


def current(conn, cfg, token, now):
    if not cfg or not token or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return None
    row = conn.execute('SELECT owner FROM shop_office_sessions WHERE digest=? AND expires>?',
                       (_digest(token), now)).fetchone()
    return cfg.owner if row and row['owner'] == cfg.owner else None


def _cookie(response, name, value, ttl):
    response.set_cookie(name, value, path=PREFIX, secure=True, httponly=True, samesite='Lax', max_age=ttl)


def _signed_in(conn, cfg, now):
    response = web.HTTPFound('/admin/')
    _cookie(response, SESSION_COOKIE, create_session(conn, cfg, now), SESSION_TTL)
    response.del_cookie(STATE_COOKIE, path=PREFIX)
    response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})
    return response


def _pair(conn, cfg, now):
    pair_id = secrets.token_urlsafe(16)
    secret = secrets.token_urlsafe(32)
    code = '%06d' % secrets.randbelow(10**6)
    with tx(conn):
        conn.execute('DELETE FROM shop_office_pairs WHERE expires<=?', (now,))
        conn.execute('INSERT INTO shop_office_pairs(id,digest,code,owner,expires) VALUES (?,?,?,?,?)',
                     (pair_id, _digest(secret), code, cfg.owner, now + STATE_TTL))
    return pair_id, secret


def _browser_pair(conn, cfg, cookie, now):
    if not re.fullmatch(r'[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}', cookie):
        return None
    pair_id, secret = cookie.split('.')
    row = conn.execute('SELECT * FROM shop_office_pairs WHERE id=? AND owner=? AND expires>?',
                       (pair_id, cfg.owner, now)).fetchone()
    return row if row and _same(row['digest'], _digest(secret)) else None


def approval(conn, cfg, pair_id, telegram_id, now, *, confirm=False):
    if not cfg or telegram_id != cfg.owner:
        return None
    with tx(conn):
        row = conn.execute('SELECT code FROM shop_office_pairs WHERE id=? AND owner=? AND expires>? AND approved=0',
                           (pair_id, telegram_id, now)).fetchone()
        if row and confirm:
            conn.execute('UPDATE shop_office_pairs SET approved=1 WHERE id=?', (pair_id,))
        return row['code'] if row else None


def telegram_router(conn, cfg):
    from aiogram import F, Router
    from .ui import kb
    router = Router(name='factchain.office')

    @router.message(F.chat.type == 'private', F.text.regexp(r'^/start(?:@[A-Za-z0-9_]+)? adm_[A-Za-z0-9_-]{22}$'))
    async def request_login(message):
        pair = message.text.rsplit(' ', 1)[1][4:]
        code = approval(conn, cfg, pair, message.from_user.id, int(time.time()))
        if code:
            await message.answer('🔒 <b>Вход в админку FactChain Store</b>\n\nКод браузера <code>%s</code>. '
                                 'Сверь его с кодом на сайте и подтверди вход, который начал сам.' % code,
                                 reply_markup=kb([('Подтвердить вход', 'adm:' + pair, 'primary', '🔒')]))

    @router.callback_query(F.data.regexp(r'^adm:[A-Za-z0-9_-]{22}$'))
    async def confirm_login(query):
        pair = query.data[4:]
        private = query.message and query.message.chat.type == 'private'
        code = approval(conn, cfg, pair, query.from_user.id, int(time.time()), confirm=True) if private else None
        await query.answer('Вход подтверждён. Вернись в браузер.' if code else 'Запрос входа истёк.', show_alert=True)
        if code:
            await query.message.edit_text('✅ Вход подтверждён. Нажми «Открыть админку» в браузере.')

    return router


async def _exchange(cfg, code, verifier, nonce, now):
    async with ClientSession(timeout=ClientTimeout(total=10)) as client:
        async with client.post(ISSUER + '/token', data={
            'grant_type': 'authorization_code', 'code': code, 'redirect_uri': cfg.redirect,
            'client_id': cfg.client_id, 'code_verifier': verifier},
            auth=BasicAuth(cfg.client_id, cfg.client_secret), allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError('Telegram отклонил запрос входа.')
            token = (await response.json())['id_token']
        async with client.get(ISSUER + '/.well-known/jwks.json', allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError('Не удалось проверить подпись Telegram.')
            return verify(token, await response.json(), cfg.client_id, nonce, now)


def add_routes(app, conn, cfg):
    created_minute = [0, 0]

    async def login(request):
        now = int(time.time())
        if not cfg:
            return web.json_response({'error': 'Админка ещё не включена.'}, status=503)
        if current(conn, cfg, request.cookies.get(SESSION_COOKIE), now):
            return web.HTTPFound('/admin/')
        if cfg.client_id:
            state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
            sealed = '.'.join((state, verifier, nonce, str(now)))
            params = {'client_id': cfg.client_id, 'redirect_uri': cfg.redirect, 'response_type': 'code',
                      'scope': 'openid profile', 'state': state, 'nonce': nonce,
                      'code_challenge': _b64(hashlib.sha256(verifier.encode()).digest()), 'code_challenge_method': 'S256'}
            response = web.HTTPFound(ISSUER + '/auth?' + urlencode(params))
            _cookie(response, STATE_COOKIE, sealed + '.' + _sign(cfg, 'oidc', sealed), STATE_TTL)
            return response
        if not cfg.bot_username:
            return web.json_response({'error': 'Telegram-вход ещё не настроен.'}, status=503)
        cookie = request.cookies.get(STATE_COOKIE, '')
        pair = _browser_pair(conn, cfg, cookie, now)
        if pair is None:
            if created_minute[0] != now // 60:
                created_minute[:] = [now // 60, 0]
            created_minute[1] += 1
            if created_minute[1] > 30:
                return web.Response(status=429, text='Слишком много запросов входа. Попробуй через минуту.',
                                    headers={'Cache-Control': 'no-store', 'Retry-After': '60'})
            pair_id, secret = _pair(conn, cfg, now)
            cookie = pair_id + '.' + secret
            pair = _browser_pair(conn, cfg, cookie, now)
        href = 'https://t.me/%s?start=adm_%s' % (cfg.bot_username, pair['id'])
        response = web.Response(content_type='text/html', text='''<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Вход в FactChain Store</title><style>body{font:16px system-ui;color:#241c1a;background:#f7f2eb;margin:0;padding:8vh 1.2rem}
main{max-width:28rem;margin:auto;background:#fffdf9;border:1px solid #e7dcd0;padding:2rem;border-radius:1rem}
a{color:#a72525;display:inline-block;padding:.6rem}code{font-size:2.5rem;letter-spacing:.15em}</style>
<main><h1>Вход владельца</h1><p>Сверь код в Telegram и подтверди вход.</p>
<p><code>%s</code></p><p><a href="%s" target="_blank" rel="noopener noreferrer">Открыть Telegram</a></p>
<a href="%s/finish">Открыть админку после подтверждения</a></main></html>''' %
                                (html.escape(pair['code']), html.escape(href, quote=True), PREFIX))
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                                 'X-Frame-Options': 'DENY'})
        _cookie(response, STATE_COOKIE, cookie, max(1, pair['expires'] - now))
        return response

    async def finish(request):
        if not cfg or cfg.client_id:
            return web.Response(status=404)
        now = int(time.time())
        with tx(conn):
            row = _browser_pair(conn, cfg, request.cookies.get(STATE_COOKIE, ''), now)
            if not row or not row['approved']:
                return web.Response(status=409, text='Подтверди код в Telegram и повтори попытку.',
                                    headers={'Cache-Control': 'no-store'})
            conn.execute('DELETE FROM shop_office_pairs WHERE id=?', (row['id'],))
        return _signed_in(conn, cfg, now)

    async def callback(request):
        if not cfg or not cfg.client_id:
            return web.Response(status=404)
        now = int(time.time())
        try:
            state, verifier, nonce, started, signature = request.cookies.get(STATE_COOKIE, '').split('.')
            sealed = '.'.join((state, verifier, nonce, started))
            if (not _same(signature, _sign(cfg, 'oidc', sealed)) or not _same(request.query.get('state'), state)
                    or not 0 <= now - int(started) <= STATE_TTL):
                raise ValueError()
            code = request.query['code']
            if len(code) > 4096:
                raise ValueError()
            owner = await _exchange(cfg, code, verifier, nonce, now)
        except (ClientError, TimeoutError, ValueError, KeyError, TypeError):
            return web.Response(status=403, text='Не удалось подтвердить вход через Telegram.',
                                headers={'Cache-Control': 'no-store'})
        if owner != cfg.owner:
            return web.Response(status=403, text='Эта админка доступна владельцу.',
                                headers={'Cache-Control': 'no-store'})
        return _signed_in(conn, cfg, now)

    async def logout(request):
        token = request.cookies.get(SESSION_COOKIE)
        if not current(conn, cfg, token, int(time.time())):
            return web.json_response({'error': 'Войди как владелец.'}, status=401)
        if request.headers.get('Origin') != cfg.origin or not _same(request.headers.get('X-CSRF-Token'), csrf(cfg, token)):
            return web.json_response({'error': 'Проверка запроса не пройдена.'}, status=403)
        with tx(conn):
            conn.execute('DELETE FROM shop_office_sessions WHERE digest=?', (_digest(token),))
        response = web.json_response({'ok': True}, headers={'Cache-Control': 'no-store'})
        response.del_cookie(SESSION_COOKIE, path=PREFIX)
        return response

    app.add_routes([web.get(PREFIX + '/login', login), web.get(PREFIX + '/finish', finish),
                    web.get(PREFIX + '/callback', callback), web.post(PREFIX + '/logout', logout)])
