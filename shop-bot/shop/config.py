"""Settings from the environment; secrets only from systemd credentials (CREDENTIALS_DIRECTORY), never from the repository."""
import os
from pathlib import Path

CREDENTIALS = ('bot-token', 'antilopay-secret-id', 'antilopay-private-key', 'antilopay-callback-key',
               'lava-api-key', 'lava-webhook-key', 'payanyway-code', 'support-report-key', 'support-agent-key',
               'youproxy-api-key', 'telegram-oidc-secret', 'cleaner-bot-token')


def credential(name):
    folder = os.environ.get('CREDENTIALS_DIRECTORY')
    if not folder:
        return ''
    path = Path(folder) / name
    return path.read_text(encoding='utf-8').strip() if path.is_file() else ''


def load(environ=os.environ):
    """Everything the bot needs. Providers that are not fully configured are simply absent."""
    cfg = {
        'data': Path(environ.get('SHOP_DATA', '/var/lib/pocket-shop')),
        'listen': environ.get('SHOP_LISTEN', '127.0.0.1:8791'),
        'bot_username': environ.get('SHOP_BOT_USERNAME', ''),
        'office_owner': int(environ.get('SHOP_ADMIN_OWNER', '0') or 0),
        'office_origin': environ.get('SHOP_ADMIN_ORIGIN', 'https://shop.polove.ru').rstrip('/'),
        'office_client_id': environ.get('SHOP_TELEGRAM_OIDC_ID', ''),
        'support_chat': int(environ.get('SHOP_SUPPORT_CHAT', '0') or 0),
        'admins': {int(item) for item in environ.get('SHOP_ADMIN_IDS', '').replace(' ', '').split(',') if item},
        'terms_gate': True,  # after the channel check a buyer accepts the current documents once (again when they change)
        'overdue_minutes': int(environ.get('SHOP_OVERDUE_MINUTES', '30')),
        'nudge_minutes': int(environ.get('SHOP_NUDGE_MINUTES', '15')),
        'topic_keep_days': int(environ.get('SHOP_TOPIC_KEEP_DAYS', '30')),
        'topic_limit': int(environ.get('SHOP_TOPIC_LIMIT', '400')),  # live topics in the group; above it the oldest closed ones are deleted early
        'assistant_url': environ.get('SHOP_ASSISTANT_URL', ''),
        'support_mode': environ.get('SHOP_SUPPORT_MODE', 'hybrid').strip().lower() or 'hybrid',
        'bug_admin': int(environ.get('SHOP_BUG_ADMIN_ID', '0') or 0),
        'sbp_phone': environ.get('SHOP_SBP_PHONE', ''),  # transfers by hand: the number of the owner's card in SBP
        'sbp_bank': environ.get('SHOP_SBP_BANK', 'Т-Банк'),
        'token': credential('bot-token'),
        'antilopay_project': environ.get('SHOP_ANTILOPAY_PROJECT', ''),
        'lava_offer': environ.get('SHOP_LAVA_OFFER', ''),
        'isp_preflight': environ.get('SHOP_ISP_PREFLIGHT', '1') == '1',
        'payanyway_account': environ.get('SHOP_PAYANYWAY_ACCOUNT', ''),
        'payanyway_methods': environ.get('SHOP_PAYANYWAY_METHODS', 'card,sbpc2b'),
    }
    cfg.update({name.replace('-', '_'): credential(name) for name in CREDENTIALS if name != 'bot-token'})
    return cfg


def build_providers(cfg):
    from .providers import Antilopay, Lava, PayAnyWay, rsa_signer, rsa_verifier
    found = {}
    if cfg['payanyway_account'] and cfg['payanyway_code']:
        found['payanyway'] = PayAnyWay(cfg['payanyway_account'], cfg['payanyway_code'], cfg['payanyway_methods'])
    if cfg['antilopay_project'] and cfg['antilopay_secret_id'] and cfg['antilopay_private_key'] and cfg['antilopay_callback_key']:
        found['antilopay'] = Antilopay(cfg['antilopay_project'], cfg['antilopay_secret_id'],
                                       rsa_signer(cfg['antilopay_private_key']), rsa_verifier(cfg['antilopay_callback_key']))
    if cfg['lava_offer'] and cfg['lava_api_key'] and cfg['lava_webhook_key']:
        found['lava'] = Lava(cfg['lava_api_key'], cfg['lava_offer'], cfg['lava_webhook_key'])
    return found
