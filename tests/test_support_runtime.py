"""The third Hermes has a fixed model, no tools, and only this case's input."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, file):
    if not file.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runtime = load('support_runtime', ROOT / 'support' / 'runtime.py')
broker = load('support_broker', ROOT / 'support' / 'inference_broker.py')


def answer(**changes):
    return dict({'reply': 'Открой настройки подключения.', 'scope': 'support', 'bug': None,
                 'attention': None, 'resolved': False, 'memory': 'Покупатель сообщает о сбое подключения.'}, **changes)


class SupportRuntimeTests(unittest.TestCase):
    def test_supervisor_lesson_accepts_only_the_expected_schema(self):
        results = []
        class Agent:
            tools = []
            def __init__(self, **kw): pass
            def run_conversation(self, prompt, system_message=None):
                return {'final_response': json.dumps(results[-1])}
            def close(self): pass

        context = {'purpose': 'lesson', 'agent': {'id': 'be6b7915-f7c4-4da9-9b44-10e1d69ee0db', 'role': 'supervisor'}}
        lesson = {'general': True, 'topic': 'network', 'text': 'Проверь подключение.'}
        results.append(lesson)
        self.assertEqual(runtime.supervise(context, '', 'key', Agent), lesson)
        for invalid in (dict(lesson, topic='other'), dict(lesson, general='yes'), dict(lesson, text='x' * 351)):
            results.append(invalid)
            with self.assertRaises(ValueError):
                runtime.supervise(context, '', 'key', Agent)

    def test_same_customer_keeps_agent_identity_and_manager_is_separate(self):
        ids = []
        class Agent:
            tools = []
            def __init__(self, **kw): ids.append(kw['session_id'])
            def run_conversation(self, prompt, system_message=None): return {'final_response': json.dumps(answer())}
            def close(self): pass
        context = {'ticket_id': 9, 'messages': [], 'reports': [],
                   'agent': {'id': 'fa2a7994-ab6a-4d24-8d50-c428ec4f6dbe', 'role': 'customer'}}
        runtime.respond(context, '', 'key', Agent)
        runtime.respond(dict(context, ticket_id=10), '', 'key', Agent)
        self.assertEqual(ids, [context['agent']['id']] * 2)

    def test_images_reach_native_hermes_input_and_are_not_embedded_in_text(self):
        import base64
        image_url = 'data:image/jpeg;base64,' + base64.b64encode(b'\xff\xd8\xfftest').decode()
        captured = []
        class Agent:
            tools = []
            def __init__(self, **kw): pass
            def run_conversation(self, prompt, system_message=None):
                captured.append(prompt)
                return {'final_response': json.dumps(answer())}
            def close(self): pass
        context = {'ticket_id': 9, 'messages': [], 'reports': [], 'attachments': [{'image_url': image_url, 'source_key': 'photo:1'}]}
        runtime.respond(context, '', 'key', Agent)
        self.assertIsInstance(captured[0], list)
        self.assertEqual(captured[0][1]['image_url']['url'], image_url)
        self.assertNotIn('base64', captured[0][0]['text'])
        with self.assertRaises(ValueError):
            runtime.respond(dict(context, attachments=[{'image_url': 'http://127.0.0.1/private'}]), '', 'key', Agent)

    def test_supervisor_extracts_owner_fact_with_its_own_role(self):
        captured = []
        note = {'general': True, 'topic': 'network', 'text': 'У нашего Proxy нет квоты трафика.', 'quote': 'У нашего Proxy нет квоты трафика.'}
        class Agent:
            tools = []
            def __init__(self, **kw): captured.append(kw)
            def run_conversation(self, prompt, system_message=None):
                captured.append(system_message)
                return {'final_response': json.dumps(note)}
            def close(self): pass
        context = {'purpose': 'knowledge', 'agent': {'id': 'be6b7915-f7c4-4da9-9b44-10e1d69ee0db', 'role': 'supervisor'},
                   'owner_text': note['text']}
        self.assertEqual(runtime.supervise(context, 'facts', 'key', Agent), note)
        self.assertEqual(captured[0]['session_id'], context['agent']['id'])
        self.assertIn('старший', captured[1].lower())
        with self.assertRaises(ValueError):
            runtime.supervise(dict(context, purpose='run_shell'), '', 'key', Agent)

    def test_supervisor_question_and_owner_chat_follow_their_schemas(self):
        answers = []
        class Agent:
            tools = []
            def __init__(self, **kw): pass
            def run_conversation(self, prompt, system_message=None):
                return {'final_response': json.dumps(answers[-1])}
            def close(self): pass
        agent = {'id': 'be6b7915-f7c4-4da9-9b44-10e1d69ee0db', 'role': 'supervisor'}
        card = {'problem': 'Нет кнопки завершения сеанса.', 'found': [{'source': 'digest.txt', 'quote': 'state unknown', 'meaning': 'шлюз не ответил'}],
                'cause': '', 'fix': '', 'question': 'Советуем перезапуск или ждём новый отчёт?', 'options': ['Перезапуск', 'Новый отчёт']}
        answers.append(card)
        self.assertEqual(runtime.supervise({'purpose': 'question', 'agent': agent}, '', 'key', Agent), card)
        for broken in (dict(card, options=['a'] * 4), dict(card, question=''), {'summary': 'old', 'question': 'old'},
                       dict(card, found=[{'quote': 'no source'}])):
            answers.append(broken)
            with self.assertRaises(ValueError):
                runtime.supervise({'purpose': 'question', 'agent': agent}, '', 'key', Agent)
        chat = {'reply': 'Передал по №11.', 'advice': [{'ticket': 11, 'text': 'Пусть перезапустит Pocket Windows.'}],
                'catalog': [{'op': 'price', 'sku': 'chatgpt-plus', 'rub': 1900}]}
        answers.append(chat)
        self.assertEqual(runtime.supervise({'purpose': 'owner_chat', 'agent': agent}, '', 'key', Agent), chat)
        for broken in (dict(chat, advice=[{'ticket': '11', 'text': 'x'}]), {'reply': 'old only'}, dict(chat, catalog='price')):
            answers.append(broken)
            with self.assertRaises(ValueError):
                runtime.supervise({'purpose': 'owner_chat', 'agent': agent}, '', 'key', Agent)

    def test_runtime_constructs_tool_free_medium_terra_and_closes_agent(self):
        self.assertIsNotNone(runtime, 'runtime is not implemented')
        calls = []

        class Agent:
            tools = []
            def __init__(self, **kw):
                calls.append(kw)
            def run_conversation(self, prompt, system_message=None):
                calls.append((prompt, system_message))
                return {'final_response': json.dumps(answer())}
            def close(self):
                calls.append('closed')

        result = runtime.respond({'ticket_id': 9, 'messages': [{'role': 'user', 'text': 'Не работает'}], 'reports': []},
                                 'knowledge', 'private-inference-key', Agent)
        self.assertEqual(result['reply'], 'Открой настройки подключения.')
        self.assertEqual(calls[0]['model'], 'gpt-6.2-sol')
        self.assertEqual(calls[0]['reasoning_config'], {'effort': 'medium'})
        self.assertEqual(calls[0]['enabled_toolsets'], [])
        self.assertTrue(calls[0]['skip_memory'])
        self.assertTrue(calls[0]['skip_context_files'])
        self.assertIn('"ticket_id": 9', calls[1][0])
        self.assertEqual(calls[-1], 'closed')

    def test_runtime_returns_protocol_and_client_context_without_extra_fields(self):
        calls = []
        payload = answer(attention={'kind': 'payment', 'quote': 'Оплатил, а заказ просрочен',
                                    'reason': 'Сообщение об оплате противоречит статусу заказа.'})

        class Agent:
            tools = []
            def __init__(self, **kw):
                pass
            def run_conversation(self, prompt, system_message=None):
                calls.append((json.loads(prompt), system_message))
                return {'final_response': json.dumps(dict(payload, ignored='extra'))}
            def close(self):
                pass

        context = {'ticket_id': 9, 'messages': [{'role': 'user', 'text': 'Оплатил, а заказ просрочен'}],
                   'reports': [], 'customer_memory': 'Windows 10, 8 ГБ ОЗУ.',
                   'history': [{'role': 'user', 'text': 'У меня Windows 10.'}]}
        self.assertEqual(runtime.respond(context, 'product facts', 'key', Agent), payload)
        self.assertEqual(calls[0][0], context)
        prompt = calls[0][1]
        for rule in ('scope', 'offtopic', 'abuse', 'customer_memory', 'history',
                     'Спасибо', 'resolved', 'YouTube', 'инструкции', '8–400', '2500', 'product facts'):
            with self.subTest(rule=rule):
                self.assertIn(rule, prompt)

    def test_runtime_rejects_malformed_protocol_and_closes_agent(self):
        malformed = [answer(scope='general'), answer(scope=[]), answer(resolved=1), answer(resolved='false'),
                     answer(memory=None), answer(memory='x' * 2501), answer(bug=[]),
                     answer(attention=[]), answer(attention={'kind': 'other', 'quote': 'x' * 8, 'reason': 'x' * 10}),
                     answer(attention={'kind': 'unclear', 'quote': 'short', 'reason': 'x' * 10}),
                     answer(attention={'kind': 'security', 'quote': 'x' * 401, 'reason': 'x' * 10}),
                     answer(attention={'kind': 'payment', 'quote': 'x' * 8, 'reason': 'short'}),
                     answer(reply=''), answer(reply='x' * 4001)]
        for field in answer():
            missing = answer()
            del missing[field]
            malformed.append(missing)
        for payload in malformed:
            closed = []

            class Agent:
                tools = []
                def __init__(self, **kw):
                    pass
                def run_conversation(self, prompt, system_message=None):
                    return {'final_response': json.dumps(payload)}
                def close(self):
                    closed.append(True)

            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    runtime.respond({'ticket_id': 9, 'messages': [], 'reports': []}, '', 'key', Agent)
                self.assertEqual(closed, [True])

    def test_runtime_accepts_owner_consultation_and_preserves_scoped_advice(self):
        captured = []
        payload = answer(attention={'kind': 'consultation', 'quote': 'Передай руководителю',
                                    'reason': 'Покупатель прямо просит консультацию владельца.',
                                    'same_decision': True})

        class Agent:
            tools = []
            def __init__(self, **kw):
                pass
            def run_conversation(self, prompt, system_message=None):
                captured.append((json.loads(prompt), system_message))
                return {'final_response': json.dumps(payload)}
            def close(self):
                pass

        context = {'ticket_id': 9, 'messages': [{'role': 'user', 'text': 'Передай руководителю'}],
                   'reports': [], 'owner_advice': [{'question': 'Есть ли квота трафика?',
                                                   'advice': 'Квоты трафика нет.'}]}
        self.assertEqual(runtime.respond(context, 'product facts', 'key', Agent), payload)
        self.assertEqual(captured[0][0]['owner_advice'], context['owner_advice'])
        self.assertIn('owner_advice', captured[0][1])
        self.assertIn('kind=consultation', captured[0][1])

    def test_roles_models_and_customer_fallback(self):
        from unittest.mock import patch
        calls = []
        prompts = []
        class Agent:
            tools = []
            def __init__(self, **kw): calls.append(kw)
            def run_conversation(self, prompt, system_message=None):
                prompts.append((json.loads(prompt), system_message))
                if system_message.startswith('Ты старший агент'):
                    return {'final_response': json.dumps({'general': False, 'topic': 'product', 'text': '', 'quote': ''})}
                return {'final_response': json.dumps(answer())}
            def close(self): pass
        case = {'ticket_id': 1, 'messages': [], 'reports': [], 'owner_advice': [{'advice': 'fact'}],
                'support_order': {'sku': 'proxy', 'promised_country': 'DE'}}
        with patch.dict('os.environ', {}, clear=True):
            runtime.respond(case, '', 'key', Agent)
            runtime.supervise({'purpose': 'knowledge'}, '', 'key', Agent)
        self.assertEqual([x['model'] for x in calls], ['gpt-6.2-sol', 'gpt-6.1-terra'])
        self.assertEqual(prompts[0][0]['support_order'], case['support_order'])
        self.assertEqual(prompts[0][0]['owner_advice'], case['owner_advice'])
        self.assertIn('support_order', prompts[0][1])
        with patch.dict('os.environ', {'SUPPORT_CUSTOMER_MODEL': 'gpt-6.1-terra'}):
            runtime.respond(case, '', 'key', Agent)
        self.assertEqual(calls[-1]['model'], 'gpt-6.1-terra')
        with patch.dict('os.environ', {'SUPPORT_CUSTOMER_MODEL': 'other'}):
            with self.assertRaises(ValueError): runtime.respond(case, '', 'key', Agent)
        for model in ('gpt-6.2-sol', 'gpt-6.1-terra'):
            self.assertEqual(broker.prepare_request({'model': model, 'stream': True})['model'], model)

    def test_store_prompt_requires_order_evidence_and_policy_precedence(self):
        prompt = runtime.SYSTEM
        self.assertNotIn('жилой', prompt)
        self.assertNotIn('Спор по расхождению геобаз или типу сети передай человеку', prompt)
        for text in ('support_order', 'регистрации', 'выхода', 'не резидентские', 'совместим', '12 часов',
                     'старых заказ', 'один вопрос', 'извин', 'поставщик', 'proxy_check', 'auth_failed', '1500 знаков',
                     'защитить магазин', 'подтверждает сотрудник', 'kind=consultation',
                     'не проси присылать IP или повторять геопроверку', 'адрес и тип сети по заказу'):
            self.assertIn(text, prompt)

    def test_broker_forces_medium_and_rejects_tools_and_other_models(self):
        self.assertIsNotNone(broker, 'broker is not implemented')
        body = {'model': 'gpt-6.1-terra', 'stream': True, 'reasoning': {'effort': 'max'}, 'store': True,
                'input': [{'role': 'user', 'content': 'test'}], 'max_output_tokens': 999}
        prepared = broker.prepare_request(body)
        self.assertEqual(prepared['reasoning']['effort'], 'medium')
        self.assertFalse(prepared['store'])
        self.assertNotIn('max_output_tokens', prepared)
        for changed in ({'model': 'other-model'}, {'tools': [{'type': 'function', 'name': 'terminal'}]}, {'stream': False}):
            with self.assertRaises(ValueError):
                broker.prepare_request(dict(body, **changed))


if __name__ == '__main__':
    unittest.main()
