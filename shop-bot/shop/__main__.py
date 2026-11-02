"""Entry point: python -m shop. Long polling for Telegram plus the loopback web server for providers and the Launcher."""
import asyncio
import logging
import time

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web

from . import config, db, emoji, net, seed, store
from .bot import Shop
from .web import make_app


async def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
    cfg = config.load()
    if not cfg['token'] or not cfg['bot_username'] or not cfg['support_chat'] or not cfg['admins']:
        raise SystemExit('Нужны bot-token (systemd credential), SHOP_BOT_USERNAME, SHOP_SUPPORT_CHAT и SHOP_ADMIN_IDS.')
    cfg['data'].mkdir(parents=True, exist_ok=True)
    conn = db.connect(str(cfg['data'] / 'shop.sqlite'))
    store.seed_products(conn, seed.PRODUCTS, int(time.time()))  # texts from the repository; prices and visibility stay with the owner
    providers = config.build_providers(cfg)
    if not providers:
        logging.warning('No payment provider is configured: payment is the transfer by hand%s.' % ('' if cfg['sbp_phone'] else ' (not set either: buying is off)'))
    bot = Bot(cfg['token'], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    bot.session.middleware(net.Resilient(cfg['support_chat']))  # outermost: repeats a call that hit a limit or a network error
    bot.session.middleware(emoji.Fancy())
    shop = Shop(bot, conn, providers, cfg)
    dispatcher = Dispatcher()
    dispatcher.include_router(shop.router)
    host, _, port = cfg['listen'].rpartition(':')
    runner = web.AppRunner(make_app(conn, providers, shop.announce, shop.link_key, shop.urls()))
    await runner.setup()
    await web.TCPSite(runner, host, int(port)).start()
    await shop.setup_profile()
    background = asyncio.create_task(shop.background())
    try:
        await dispatcher.start_polling(bot)
    finally:
        background.cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
