"""Helpers for tests that move a seeded database back to its historical schema."""
def remove_office_schema(conn):
    for table, col in (('products', 'receipt_title'), ('products', 'site_visible'), ('orders', 'receipt_title')):
        if any(row[1] == col for row in conn.execute(f'PRAGMA table_info({table})')):
            conn.execute(f'ALTER TABLE {table} DROP COLUMN {col}')
    conn.execute('ALTER TABLE users DROP COLUMN receipt_email')
    conn.execute('ALTER TABLE orders DROP COLUMN receipt_email')
    conn.execute('DROP TABLE shop_refunds')
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shop_news'").fetchone():
        conn.execute('ALTER TABLE shop_news DROP COLUMN recipient_count')
    conn.execute('DROP TABLE metric_settings')
    conn.execute('DROP TABLE metric_session_origins')
    conn.execute('DROP INDEX payments_applied_order')
    for column in ('applied', 'received_at', 'received_currency'):
        conn.execute('ALTER TABLE payments DROP COLUMN ' + column)
    for name in ('shop_office_vendor_cost', 'shop_office_pairs', 'shop_office_sessions',
                 'metric_proxy_terms', 'metric_events', 'metric_buyers', 'metric_links', 'metric_sessions',
                 'shop_flow_versions', 'shop_flows', 'shop_stock_moves', 'shop_stock_holds', 'shop_inventory'):
        conn.execute('DROP TABLE ' + name)
    conn.execute('ALTER TABLE orders DROP COLUMN cost_snapshot_kop')
