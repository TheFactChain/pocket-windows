"""The deployed support reference covers the network and handoff contract."""
import unittest
from pathlib import Path


KNOWLEDGE = Path(__file__).resolve().parents[1] / 'support' / 'knowledge.md'


class SupportKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.text = KNOWLEDGE.read_text(encoding='utf-8')

    def test_store_policy_in_installed_reference(self):
        for phrase in ('12 часов', 'позже', 'замен', 'частичн', 'полный', 'геолокац',
                       'совместим', 'права покупателя по закону', 'старых заказ'):
            with self.subTest(phrase=phrase): self.assertIn(phrase, self.text.lower())

    def test_reference_is_an_installable_skill(self):
        self.assertTrue(self.text.startswith('---\n'))
        header, body = self.text[4:].split('\n---\n', 1)
        self.assertRegex(header, r'(?m)^name: pocket-windows-support$')
        self.assertRegex(header, r'(?m)^description: .+')
        self.assertIn('Pocket Windows', body)

    def test_ru_direct_is_conditional_not_a_guarantee_by_site_name(self):
        route = self.text.split('## Сеть и российские сайты', 1)[1].split('\n## ', 1)[0]
        for term in ('Российские сайты напрямую', 'TCP', 'IPv4', 'UDP', 'QUIC', 'DNS', 'VK', 'Rutube', 'CDN'):
            with self.subTest(term=term):
                self.assertIn(term, route)
        self.assertRegex(route, r'(?i)нельзя.{0,100}(?:названи|гарантир)|(?:названи|гарантир).{0,100}нельзя')
        self.assertRegex(route, r'(?i)выключен.{0,100}прокси')

    def test_uncertainty_and_media_do_not_reintroduce_old_refusals(self):
        self.assertNotIn('Даниил', self.text)
        self.assertNotIn('не являются основанием вызова владельца', self.text)
        for term in ('Claude', 'YouTube', 'квоты', 'расшифровк', 'старшему', 'личн', 'подтверждённ'):
            with self.subTest(term=term):
                self.assertIn(term, self.text)
        role = self.text.split('## Роль и границы помощи', 1)[1].split('\n## ', 1)[0]
        self.assertNotRegex(role, r'(?i)системн\w* администратор\w*|сисадмин')
        self.assertRegex(self.text, r'(?i)неизвест\w*.{0,140}старшему')
        self.assertRegex(self.text, r'(?i)YouTube.{0,120}поддержива')


if __name__ == '__main__':
    unittest.main()
