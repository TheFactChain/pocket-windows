"""Telegram Android Icons for interface symbols, Unicode fallbacks and separate product logos."""
import asyncio
import json
import logging
import re
from pathlib import Path

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageCaption, EditMessageMedia, EditMessageText, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardMarkup

IDS = json.loads(Path(__file__).with_name('custom_emoji.json').read_text(encoding='utf-8'))
DRESSED = ('🤖', '🧠', '⚡️', '💻', '💎', '💬', '🛍', '✅', '💰', '💳', '📝', '🔎', '💡', '🎉', '🎁', '📆', '🛒', '💼', '🔥', '👑', '🎟',
           '❗️', '👤', '✍️', '🗑', '👁', '➕', '➖', '📁', '🔒', '⬅️', '🔄', 'ℹ️', '📦', '⚙️', '❌', '⏲', '🗓', '⭐️', '👋', '📖', '🤝',
           '📈', '🔗', '🏷', '🌐', '📎', '🆕', '📣', '🏠')
PATTERN = re.compile('|'.join(re.escape(char[0]) + '️?' for char in DRESSED))
UI_ICONS = {char.rstrip('️'): (IDS[char], char) for char in DRESSED if char in IDS}
BRAND_PACK = 'app_set'
BRAND_ICONS = []
TAG = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', re.S)
enabled = True


async def load_android_icons(bot):
    """Resolve official Telegram IDs from the supplied pack. Prefer its first sticker for each alt."""
    try:
        pack = await bot.get_sticker_set(name='TgAndroidIcons')
    except Exception:
        logging.getLogger(__name__).warning('Telegram Android Icons not loaded')
        return
    icons = {}
    for sticker in pack.stickers:
        if sticker.emoji and sticker.custom_emoji_id:
            icons.setdefault(sticker.emoji.rstrip('️'), (sticker.custom_emoji_id, sticker.emoji))
    if icons:
        for symbol, alternate in (('🛍', '📦'), ('🛒', '💰')):
            if alternate in icons:
                icons.setdefault(symbol, icons[alternate])
        UI_ICONS.update(icons)


async def load_brand_icons(bot, pack_name=BRAND_PACK, folder=None):
    """Load brand custom emoji pack (app_set) for product logos and admin IconPicker."""
    target = Path(folder) / (pack_name + '.json') if folder is not None else None
    try:
        pack = await bot.get_sticker_set(name=pack_name)
    except Exception:
        logging.getLogger(__name__).warning('Brand emoji pack %s not loaded', pack_name)
        if target is not None and target.is_file():
            try:
                BRAND_ICONS[:] = json.loads(target.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                logging.getLogger(__name__).warning('Brand emoji manifest not read', exc_info=True)
        return
    loaded = []
    seen = set()
    for index, sticker in enumerate(pack.stickers):
        cid = getattr(sticker, 'custom_emoji_id', None)
        if not cid or cid in seen:
            continue
        seen.add(cid)
        alt = getattr(sticker, 'emoji', None) or ''
        loaded.append({'index': index, 'id': cid, 'emoji': alt, 'label': '%s #%d' % (pack_name, index + 1)})
    if loaded:
        BRAND_ICONS[:] = loaded
        if target is not None:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                part = target.with_suffix('.part.json')
                part.write_text(json.dumps(loaded, ensure_ascii=False, indent=2), encoding='utf-8')
                part.replace(target)
            except OSError:
                logging.getLogger(__name__).warning('Brand emoji manifest not saved', exc_info=True)


def icon_id(char):
    """Id for a button icon, or None when premium emoji are off or the character has none. A bare id is taken as it is."""
    if not enabled or not char:
        return None
    return char if char.isdigit() else UI_ICONS.get(char.rstrip('️'), (None, ''))[0]


def _tag(match):
    icon = UI_ICONS.get(match.group().rstrip('️'))
    return '<tg-emoji emoji-id="%s">%s</tg-emoji>' % icon if icon else match.group()


def dress(text):
    if not enabled or not text:
        return text
    # Already tagged parts (logos) stay as they are; only the plain text between them is dressed.
    parts = re.split(r'(<tg-emoji emoji-id="\d+">.*?</tg-emoji>)', text, flags=re.S)
    return ''.join(part if part.startswith('<tg-emoji') else
                   PATTERN.sub(_tag, part)
                   for part in parts)


def undress(text):
    return TAG.sub(r'\1', text) if text else text


def plain_markup(markup):
    """The same keyboard without colours and icons."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    return InlineKeyboardMarkup(inline_keyboard=[[button.model_copy(update={'style': None, 'icon_custom_emoji_id': None}) for button in row]
                                                 for row in markup.inline_keyboard])


def _html(method, media=None):
    """Tags mean something only in HTML: a message sent with parse_mode=None must not get them."""
    return getattr(media if media is not None else method, 'parse_mode', None) is not None


def _with_text(method, change):
    """The same request with its text or caption passed through change()."""
    if isinstance(method, (SendMessage, EditMessageText)):
        return method.model_copy(update={'text': change(method.text)}) if _html(method) else method
    if isinstance(method, (SendPhoto, EditMessageCaption)):
        return method.model_copy(update={'caption': change(method.caption)}) if _html(method) else method
    if isinstance(method, EditMessageMedia) and _html(method, method.media):
        return method.model_copy(update={'media': method.media.model_copy(update={'caption': change(method.media.caption)})})
    return method


class Fancy(BaseRequestMiddleware):
    """Dresses texts and captions of outgoing messages. If Telegram rejects the result (for example the owner's Premium ended),
    the same request is repeated plain and premium emoji stay off until the bot restarts."""
    KINDS = (SendMessage, EditMessageText, SendPhoto, EditMessageCaption, EditMessageMedia)

    async def __call__(self, make_request, bot, method):
        global enabled
        if not isinstance(method, self.KINDS):
            return await make_request(bot, method)
        if enabled:
            try:
                return await make_request(bot, _with_text(method, dress))
            except TelegramBadRequest as error:
                if not re.search(r'emoji|entit|DOCUMENT_INVALID|style|icon', str(error), re.I):
                    raise
                enabled = False
        plain = _with_text(method, undress)
        if hasattr(plain, 'reply_markup'):
            plain = plain.model_copy(update={'reply_markup': plain_markup(plain.reply_markup)})
        return await make_request(bot, plain)


async def save_pictures(bot, ids, folder):
    """PNG of each logo for the Launcher and the site: Telegram keeps a 128 px still of every custom emoji (webp), ffmpeg turns it
    into PNG, which every Windows can show. Already saved ones are skipped, so this costs nothing after the first start."""
    folder.mkdir(parents=True, exist_ok=True)
    missing = sorted({i for i in ids if i and i.isdigit() and not (folder / (i + '.png')).is_file()})
    for start in range(0, len(missing), 200):
        try:
            stickers = await bot.get_custom_emoji_stickers(custom_emoji_ids=missing[start:start + 200])
        except Exception:
            logging.getLogger(__name__).warning('custom emoji pictures not fetched', exc_info=True)
            return
        for sticker in stickers:
            if not sticker.thumbnail:
                continue
            raw, png = folder / (sticker.custom_emoji_id + '.webp'), folder / (sticker.custom_emoji_id + '.png')
            try:
                await bot.download(sticker.thumbnail.file_id, destination=raw)
                part = png.with_suffix('.part.png')
                process = await asyncio.create_subprocess_exec('ffmpeg', '-loglevel', 'error', '-y', '-i', str(raw), str(part))
                if await process.wait() == 0 and part.is_file() and part.stat().st_size > 0:
                    part.replace(png)  # only a whole picture gets the final name, a broken one is fetched again next start
                else:
                    part.unlink(missing_ok=True)
            except Exception:
                logging.getLogger(__name__).warning('picture of %s not saved', sticker.custom_emoji_id, exc_info=True)
            finally:
                raw.unlink(missing_ok=True)
