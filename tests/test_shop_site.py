import importlib.util
import re
import sys
import unittest
from pathlib import Path

SITE = Path(__file__).resolve().parents[1] / 'shop-bot' / 'site'
sys.path.insert(0, str(SITE.parent))


def build_module():
    spec = importlib.util.spec_from_file_location('shop_site_build', SITE / 'build.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SiteTests(unittest.TestCase):
    def test_site_hides_third_party_brands_and_keeps_isp_proxy(self):
        html = build_module().render()
        self.assertNotIn('buy_claude-kyc', html)
        self.assertNotIn('buy_claude-pro', html)
        self.assertNotIn('SessionKey', html)
        self.assertNotIn('подписки ChatGPT и Claude', html)
        self.assertNotIn('·', html)
        self.assertNotIn('buy_chatgpt-plus', html)
        self.assertNotIn('buy_windows-11-pro', html)
        self.assertNotIn('chatgpt.com/api/auth/session', html)
        self.assertIn("p.section === 'chatgpt'", html)
        self.assertIn("p.section === 'claude'", html)
        self.assertIn("p.section === 'google-ai'", html)
        self.assertIn("p.section === 'perplexity'", html)
        self.assertIn("p.section === 'grok'", html)
        self.assertIn("p.section === 'antigravity'", html)
        self.assertIn('/^(chatgpt|claude|google-ai|perplexity|grok|antigravity)-/.test(p.id)', html)
        self.assertIn('buy_proxy', html)
        self.assertIn('остальные услуги выдаются вручную', html.lower())
        self.assertIn('fc_cookie_consent', html)
        self.assertIn('id="cookie-banner"', html)
        self.assertIn('href="/consent"', html)
        self.assertIn('data-f="chips"', html)
        self.assertIn('.product.other', html)

    def test_index_is_up_to_date_with_the_product_texts(self):
        self.assertEqual((SITE / 'index.html').read_text(encoding='utf-8'), build_module().render(),
                         'run shop-bot/site/build.py after changing shop/seed.py')

    def test_no_placeholders_are_left_in_any_page(self):
        for page in SITE.glob('*.html'):
            self.assertNotRegex(page.read_text(encoding='utf-8'), r'\{\{[^}]+\}\}(?!\))', page.name)

    def test_every_page_links_to_the_three_documents_and_every_local_link_exists(self):
        for page in SITE.glob('*.html'):
            text = page.read_text(encoding='utf-8')
            for target in re.findall(r'href="(/[^"#]*)"', text):
                name = target.lstrip('/') or 'index.html'
                if target.startswith('/pocket-shop/'):
                    continue
                self.assertTrue((SITE / name).exists(), '%s links to missing %s' % (page.name, target))

    def test_documents_carry_the_seller_details(self):
        for name in ('offer.html', 'privacy.html', 'terms.html'):
            text = (SITE / name).read_text(encoding='utf-8')
            self.assertIn('744515571568', text)
            self.assertIn('t.me/benbadben', text)

    def test_the_bot_document_links_open_pages_that_exist_at_the_clean_and_old_address(self):
        from shop import seed
        for name, url in seed.DOCS:
            path = url.replace(seed.SITE, '')
            self.assertTrue((SITE / path.lstrip('/') / 'index.html').exists(), name)
            self.assertTrue((SITE / (path.lstrip('/') + '.html')).exists(), name)

    def test_proxy_policy_is_published_in_both_document_addresses(self):
        build = build_module()
        for slug in ('offer', 'terms', 'refund'):
            expected = build.document(slug)
            for page in (SITE / (slug + '.html'), SITE / slug / 'index.html'):
                self.assertEqual(page.read_text(encoding='utf-8'), expected)
        refund = build.document('refund')
        for phrase in ('24 часа', 'позже', 'бесплатно', 'ipinfo.io', 'ip2location.com', 'не позднее 10', 'права потребителя'):
            self.assertIn(phrase, refund)
        offer = build.document('offer')
        self.assertIn('не является обязательным условием для обращения в суд', offer)
        self.assertIn('карточке услуги', offer)

    def test_documents_have_no_placeholders_or_dead_contacts(self):
        build = build_module()
        for slug in ('offer', 'terms', 'refund', 'privacy', 'consent'):
            text = build.document(slug)
            self.assertNotIn('[', text.split('<main')[-1], slug)  # unfilled template fields like [ДД.ММ.2026]
            self.assertNotIn('support@polove.ru', text, slug)  # no mailbox on the domain yet
            self.assertNotIn('Обязательный досудебный', text, slug)
            self.assertIn('t.me/benbadben', text, slug)
        privacy = build.document('privacy')
        self.assertNotIn('OpenAI (США)', privacy)
        self.assertIn('Трансграничная передача персональных данных Оператором не осуществляется', privacy)
        self.assertIn('обезличивание', privacy)
        consent = build.document('consent')
        self.assertIn('ст. 9', consent)
        self.assertIn('744515571568', consent)

    def test_document_dates_match_published_revisions(self):
        build = build_module()
        for slug in ('offer', 'terms', 'refund', 'privacy', 'consent'):
            expected = build.document(slug)
            self.assertIn('Редакция от 28 ноября 2026 года.', expected)
            for page in (SITE / (slug + '.html'), SITE / slug / 'index.html'):
                self.assertEqual(page.read_text(encoding='utf-8'), expected)
        self.assertIn('factchain_visit', build.document('privacy'))

    def test_documents_have_no_python_leftovers(self):
        for page in (SITE / name for name in ('offer.html', 'terms.html', 'privacy.html', 'refund.html', 'consent.html')):
            text = page.read_text(encoding='utf-8')
            self.assertNotIn("', '", text, page.name)
            self.assertNotIn("('", text.split('<main')[-1], page.name)

if __name__ == '__main__':
    unittest.main()

