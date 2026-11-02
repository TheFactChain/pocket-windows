"""Inline keyboards from plain tuples."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import emoji


def button(text, target, style=None, icon=None):
    """A button: callback_data or, for https://, a link. style is 'success', 'primary' or 'danger'; icon is an emoji with a premium id."""
    extra = {'style': style} if style else {}
    if icon and emoji.icon_id(icon):
        extra['icon_custom_emoji_id'] = emoji.icon_id(icon)
    elif icon:
        text = '%s %s' % (icon, text)
    if target.startswith('https://'):
        return InlineKeyboardButton(text=text, url=target, **extra)
    return InlineKeyboardButton(text=text, callback_data=target, **extra)


def kb(*rows):
    """Rows of (text, target[, style[, icon]]) buttons; None when there are no buttons at all."""
    rows = [row for row in rows if row]
    return InlineKeyboardMarkup(inline_keyboard=[[button(*item) for item in row] for row in rows]) if rows else None
