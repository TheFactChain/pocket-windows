import importlib.util
import inspect
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/runtime_config.py'
config = None
if SCRIPT.exists():
    spec = importlib.util.spec_from_file_location('runtime_config', SCRIPT)
    config = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(config)


class RuntimeConfigTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(config, 'Portable settings implementation is missing')

    def test_updater_work_names_accept_only_short_and_legacy_labels(self):
        for name in ('u-' + 'a' * 16, 'app-updater-' + 'b' * 32):
            self.assertTrue(config.updater_work_name(name))
        for name in (None, 1, 'u-' + 'A' * 16, 'u-' + 'a' * 15,
                     'u-' + 'a' * 17, 'u-' + 'a' * 16 + '\n',
                     'app-updater-' + 'b' * 31, 'state/u-' + 'a' * 16,
                     '../u-' + 'a' * 16, 'u-' + 'a' * 16 + '/py',
                     'pocket-windows-updater-' + 'a' * 32, 'a' * 32):
            self.assertFalse(config.updater_work_name(name), name)

    def test_initial_resources_follow_host_without_writing_config(self):
        for ram, cpus, expected in ((8192, 4, (4096, 512, 2)),
                                    (16384, 8, (4096, 1024, 4)),
                                    (32768, 16, (8192, 1024, 4))):
            with self.subTest(ram=ram), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch.object(config, 'host_resources', create=True,
                                      return_value={'ram_total_mib': ram, 'logical_processors': cpus}):
                root = Path(temporary)
                settings = config.load_settings(root)
                self.assertEqual(tuple(settings[key] for key in ('work_memory_mib', 'gateway_memory_mib', 'vcpus')), expected)
                self.assertEqual(settings['lan_port'], 31861)
                self.assertEqual(list(root.iterdir()), [])

    def test_explicit_resources_survive_a_move_to_a_different_host(self):
        with tempfile.TemporaryDirectory() as temporary, \
                mock.patch.object(config, 'host_resources', create=True,
                                  return_value={'ram_total_mib': 8192, 'logical_processors': 4}):
            root = Path(temporary)
            path = root / 'config/runtime.json'
            path.parent.mkdir()
            value = {'schema': 1, 'work_memory_mib': 3072, 'gateway_memory_mib': 768, 'vcpus': 3}
            path.write_text(json.dumps(value))
            before = path.read_bytes()
            settings = config.load_settings(root)
            self.assertEqual(tuple(settings[key] for key in ('work_memory_mib', 'gateway_memory_mib', 'vcpus')), (3072, 768, 3))
            self.assertEqual(path.read_bytes(), before)

    def test_public_config_cannot_contain_profile_or_secret_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'config').mkdir()
            (root / 'config/runtime.json').write_text(json.dumps({'password': 'fixture'}))
            with self.assertRaisesRegex(ValueError, 'Unknown runtime setting'):
                config.load_settings(root)

    def test_configured_port_and_memory_are_loaded_relative_to_any_root(self):
        with tempfile.TemporaryDirectory(prefix='portable space ') as temporary:
            root = Path(temporary)
            (root / 'config').mkdir()
            value = {'schema': 1, 'lan_port': 32861, 'work_memory_mib': 3072}
            (root / 'config/runtime.json').write_text(json.dumps(value))
            settings = config.load_settings(root)
            self.assertEqual(settings['lan_port'], 32861)
            self.assertEqual(settings['work_memory_mib'], 3072)

    def test_invalid_or_boolean_integer_values_are_rejected(self):
        for key, value in [('lan_port', True), ('lan_port', 80), ('vcpus', 0),
                           ('work_memory_mib', 0), ('schema', 2)]:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / 'config').mkdir()
                (root / 'config/runtime.json').write_text(json.dumps({key: value}))
                with self.assertRaises(ValueError):
                    config.load_settings(root)

    def test_network_arguments_accept_a_configured_loopback_port(self):
        network_file = SCRIPT.with_name('runtime_network_plan.py')
        spec = importlib.util.spec_from_file_location('network_plan', network_file)
        network = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(network)
        self.assertIn('lan_port', inspect.signature(network.arguments).parameters,
                      'Network plan still has a fixed personal session port')
        result = network.arguments('gateway', 'logs/test', lan_port=32861)
        self.assertIn('addr.port=32861', ' '.join(result))
        self.assertNotIn('addr.port=31861', ' '.join(result))
        self.assertNotIn('hostfwd', ' '.join(result))
        self.assertNotIn('filter-dump', ' '.join(result))
        self.assertNotIn('pcap', ' '.join(result))

    def test_a_held_lan_port_is_replaced_by_a_free_dynamic_one(self):
        import socket
        with socket.socket() as holder:
            holder.bind(('127.0.0.1', 0))
            held = holder.getsockname()[1]
            chosen = config.pick_lan_port(held)
            self.assertNotEqual(chosen, held)
            self.assertTrue(49152 <= chosen <= 65535)
        self.assertEqual(config.pick_lan_port(held), held)  # free again: the configured port is kept


if __name__ == '__main__':
    unittest.main()
