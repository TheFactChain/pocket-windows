"""Premium emoji. Telegram shows the animated version of an emoji that has an id; a client that cannot show it sees the plain
character inside the tag. The table is Telegram's own list of emoji allowed for topic icons. Texts in the code stay plain:
`dress` turns the chosen ones into tags just before sending, and `Fancy` takes them back if Telegram ever refuses them."""
import json
import re
from pathlib import Path

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import InlineKeyboardMarkup

IDS = json.loads(Path(__file__).with_name('custom_emoji.json').read_text(encoding='utf-8'))
DRESSED = ('🤖', '🧠', '⚡️', '💻', '💎', '💬', '🛍', '✅', '💰', '📝', '🔎', '💡', '🎉', '📆', '🛒', '💼', '🔥', '👑', '🎟')
PATTERN = re.compile('|'.join(re.escape(char[0]) + '️?' for char in DRESSED))
BY_BASE = {char.rstrip('️'): IDS[char] for char in DRESSED}
enabled = True


def icon_id(char):
    """Id for a button icon, or None when premium emoji are off or the character has none."""
    return IDS.get(char) if enabled else None


def dress(text):
    if not enabled or '<tg-emoji' in text:
        return text
    return PATTERN.sub(lambda m: '<tg-emoji emoji-id="%s">%s</tg-emoji>' % (BY_BASE[m.group().rstrip('️')], m.group()), text)


def plain_markup(markup):
    """The same keyboard without colours and icons."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    return InlineKeyboardMarkup(inline_keyboard=[[button.model_copy(update={'style': None, 'icon_custom_emoji_id': None}) for button in row]
                                                 for row in markup.inline_keyboard])


class Fancy(BaseRequestMiddleware):
    """Dresses texts of outgoing messages. If Telegram rejects the result (for example the owner's Premium ended),
    the same request is repeated plain and premium emoji stay off until the bot restarts."""

    async def __call__(self, make_request, bot, method):
        global enabled
        if enabled and isinstance(method, (SendMessage, EditMessageText)):
            fancy = method.model_copy(update={'text': dress(method.text)})
            try:
                return await make_request(bot, fancy)
            except TelegramBadRequest as error:
                if not re.search(r'emoji|entit|DOCUMENT_INVALID|style|icon', str(error), re.I):
                    raise
                enabled = False
                method = method.model_copy(update={'reply_markup': plain_markup(method.reply_markup)})
        return await make_request(bot, method)
