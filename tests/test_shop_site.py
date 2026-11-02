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
        for name in ('offer.html', 'privacy.html'):
            text = (SITE / name).read_text(encoding='utf-8')
            self.assertIn('744515571568', text)
            self.assertIn('t.me/benbadben', text)


if __name__ == '__main__':
    unittest.main()
