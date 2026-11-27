"""Entry point: python -m shop. Long polling for Telegram plus the loopback web server for providers and the Launcher."""
import asyncio
import logging
import time
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web
from aiohttp.web_log import AccessLogger

from . import config, db, emoji, net, office_auth, seed, store
from .bot import Shop
from .proxy_subscription import PATH as SUBSCRIPTION_PATH
from .web import make_app


class ShopAccessLogger(AccessLogger):
    def log(self, request, response, elapsed):
        # The Happ URL is a credential, even if the request failed.
        if not request.path.startswith(SUBSCRIPTION_PATH):
            super().log(request, response, elapsed)


async def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    cfg = config.load()
    if not cfg['token'] or not cfg['bot_username'] or not cfg['support_chat'] or not cfg['admins']:
        raise SystemExit('Нужны bot-token (systemd credential), SHOP_BOT_USERNAME, SHOP_SUPPORT_CHAT и SHOP_ADMIN_IDS.')
    cfg['data'].mkdir(parents=True, exist_ok=True)
    conn = db.connect(str(cfg['data'] / 'shop.sqlite'))
    store.seed_catalog(conn, seed.SECTIONS, seed.PRODUCTS, int(time.time()))  # adds what is new; the owner's edits stay
    cfg['banners'] = Path(__file__).resolve().parent.parent / 'assets'
    pictures = cfg['data'] / 'emoji'
    providers = config.build_providers(cfg)
    if not providers:
        logging.warning('No payment provider is configured: payment is the transfer by hand%s.' % ('' if cfg['sbp_phone'] else ' (not set either: buying is off)'))
    bot = Bot(cfg['token'], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(net.Resilient(cfg['support_chat']))  # outermost: repeats a call that hit a limit or a network error
    bot.session.middleware(emoji.Fancy())
    await emoji.load_android_icons(bot)
    await emoji.load_brand_icons(bot, folder=pictures)
    shop = Shop(bot, conn, providers, cfg)
    dispatcher = Dispatcher()
    office = None
    if cfg['office_owner']:
        if cfg['office_owner'] not in cfg['admins']:
            logging.error('SHOP_ADMIN_OWNER is not an existing shop admin. Web admin is disabled.')
        else:
            try:
                office = office_auth.Settings(cfg['office_owner'], cfg['office_client_id'], cfg['telegram_oidc_secret'],
                                              cfg['office_origin'], shop.link_key, cfg['bot_username'])
            except ValueError:
                logging.error('Invalid Telegram login configuration. Web admin is disabled.')
    if office and not office.client_id:
        dispatcher.include_router(office_auth.telegram_router(conn, office))
    dispatcher.include_router(shop.router)

    async def office_order(action, order):
        oid = order['id']
        try:
            if action == 'accept_review':
                await shop.tell_paid(order)
            await shop.edit_card(store.order(conn, oid))
            await shop.finish_or_refresh(order, 'done' if action == 'deliver' else action)
        except Exception:
            logging.exception('Order state saved, notification will be retried by the shop')
    host, _, port = cfg['listen'].rpartition(':')
    runner = web.AppRunner(make_app(conn, providers, shop.announce, shop.link_key, shop.urls(), cfg.get('support_report_key', ''), cfg['bot_username'], pictures,
                                   member_check=shop.channel_member, youproxy_key=cfg.get('youproxy_api_key', ''),
                                   office=office, uploads=cfg['data'] / 'storefront', banners=cfg['banners'],
                                   on_order=office_order, agent_key=cfg.get('support_agent_key', '')), access_log_class=ShopAccessLogger)
    await runner.setup()
    await web.TCPSite(runner, host, int(port)).start()
    await shop.setup_profile()
    logos = [row[0] for row in conn.execute("SELECT logo FROM products UNION SELECT logo FROM sections")]
    logos.extend(iid for iid, _ in emoji.UI_ICONS.values())
    logos.extend(item['id'] for item in emoji.BRAND_ICONS)
    pictures_task = asyncio.create_task(emoji.save_pictures(bot, logos, pictures))
    background = asyncio.create_task(shop.background())
    assistant_background = asyncio.create_task(shop.assistant_background())
    cleaner_task = None
    cleaner_bot = None
    if cfg.get('cleaner_token'):
        from aiogram import F, Router as CleanerRouter
        cleaner_bot = Bot(cfg['cleaner_token'])
        cleaner_dp = Dispatcher()
        cr = CleanerRouter()
        cr.message.register(shop.on_topic_service_message, F.chat.id == cfg['support_chat'],
                            F.forum_topic_edited | F.forum_topic_closed | F.forum_topic_reopened)
        cleaner_dp.include_router(cr)
        cleaner_task = asyncio.create_task(cleaner_dp.start_polling(cleaner_bot, handle_signals=False))
    try:
        await dispatcher.start_polling(bot)
    finally:
        background.cancel()
        assistant_background.cancel()
        pictures_task.cancel()
        if cleaner_task:
            cleaner_task.cancel()
        if cleaner_bot:
            await cleaner_bot.session.close()
        await runner.cleanup()
        await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
