"""Rehearse the shop upgrade and optional ISP imports on a private SQLite copy."""

import argparse
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time

from . import config, db, seed, store, youproxy


def check(database, order_ids=(), key='', *, now=None):
    now = int(time.time()) if now is None else now
    source_uri = Path(database).resolve(strict=True).as_uri() + '?mode=ro'
    with tempfile.TemporaryDirectory(prefix='pocket-shop-preflight-') as directory:
        path = Path(directory) / 'shop.sqlite'
        with closing(sqlite3.connect(source_uri, uri=True)) as source, closing(sqlite3.connect(path)) as copy:
            source.backup(copy)
            old_version = copy.execute('PRAGMA user_version').fetchone()[0]
        with closing(db.connect(path)) as conn:
            store.seed_catalog(conn, seed.SECTIONS, seed.PRODUCTS, now)
            if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite не прошла проверку целостности.')
            if conn.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise ValueError('В базе есть записи с нарушенными связями.')
            products = [row for row in store.active_products(conn) if row['sku'] in seed.PROXY_KINDS]
            if [(row['sku'], row['price_kop'], row['period_days']) for row in products] != [(youproxy.SKU, 99000, 30)]:
                raise ValueError('Проверь каталог: в продаже должен быть только ISP за 990 ₽ на 30 дней.')
            for order_id in dict.fromkeys(order_ids):
                rows = youproxy.fetch_order(key, order_id)
                youproxy.import_order(conn, rows, now)
            inventory = youproxy.inventory(conn, now)
            if order_ids and not all(inventory.get(country) for country in ('USA', 'DEU')):
                raise ValueError('Для запуска нужны свободные ISP-адреса в США и Германии.')
            return old_version, inventory


def main():
    parser = argparse.ArgumentParser(description='Проверить обновление магазина на временной копии базы.')
    parser.add_argument('--database', type=Path, required=True, help='Путь к текущему shop.sqlite')
    parser.add_argument('--isp-order', action='append', default=[], help='Точный orderId партии YouProxy. Можно указать несколько раз.')
    parser.add_argument('--youproxy-key-file', type=Path, help='Файл systemd credential. Ключ в команду передавать не нужно.')
    args = parser.parse_args()
    if args.youproxy_key_file and not args.isp_order:
        parser.error('--youproxy-key-file используется вместе с --isp-order.')
    try:
        key = ''
        if args.isp_order:
            key = args.youproxy_key_file.read_text(encoding='utf-8').strip() if args.youproxy_key_file else config.credential('youproxy-api-key')
        old_version, inventory = check(args.database, args.isp_order, key)
    except (OSError, sqlite3.Error, RuntimeError, ValueError) as error:
        parser.exit(1, 'Проверка остановлена. %s\n' % error)
    print('Миграция на копии прошла: схема %d → %d.' % (old_version, db.VERSION))
    if args.isp_order:
        for country, count in inventory.items():
            print('%s: %d IP' % (youproxy.COUNTRIES[country], count))
    else:
        print('Проверена база. Для проверки партий YouProxy укажи --isp-order.')


if __name__ == '__main__':
    main()
