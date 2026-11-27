"""The deployed support reference covers the network and handoff contract."""
import unittest
from pathlib import Path


KNOWLEDGE = Path(__file__).resolve().parents[1] / 'support' / 'knowledge.md'


class SupportKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.text = KNOWLEDGE.read_text(encoding='utf-8')

    def test_store_policy_in_installed_reference(self):
        for phrase in ('12 часов', 'позже', 'замен', 'неиспользованные дни', 'полный возврат', 'не являются недостатком',
                       'совместим', 'ipinfo.io', 'ip2location.com', 'старых заказ', 'подтверждает сотрудник', 'не домашнее'):
            with self.subTest(phrase=phrase): self.assertIn(phrase, self.text.lower())
        self.assertNotRegex(self.text, r'(?i)жилой или хостинговый')

    def test_reference_numbers_match_the_published_documents(self):
        legal = (KNOWLEDGE.parents[1] / 'shop-bot' / 'site' / 'legal.py').read_text(encoding='utf-8')
        for document, reference in (('12 (двенадцати) часов', '12 часов'), ('10 (десяти) календарных дней', '10 календарных дней'),
                                    ('1 (одна) техническая замена', '1 техническая замена'),
                                    ('до 3 (трёх) рабочих дней', 'до 3 рабочих дней'), ('48 (сорока восьми) часов', '48 часов'),
                                    ('не менее 99 %', '99 %'), ('более 2 часов подряд', '2 часов подряд'),
                                    ('более чем с 2 клиентских устройств', 'более чем с 2 устройств')):
            with self.subTest(term=reference):
                self.assertIn(document, legal)
                self.assertIn(reference, self.text)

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
        self.assertRegex(self.text, r'(?i)isp-прокси.{0,80}автоматическ')
        self.assertRegex(self.text, r'(?i)остальные товары.{0,80}вручную')


if __name__ == '__main__':
    unittest.main()
