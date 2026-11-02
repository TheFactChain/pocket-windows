"""JSON backend for the desktop EXE. Diagnostics never return profile credentials."""
import argparse
from datetime import datetime, timezone
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import queue
import re
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from runtime_config import POWERSHELL, PYTHON, QEMU
from advice import tip
import windows_guest_settings as windows_settings
import host_file_sharing as file_sharing
import launch_runtime as runtime
from runtime_config import (DEFAULTS, VIEWER_DEFAULTS, host_resources, load_settings, validate_settings,
                            load_viewer_settings, validate_viewer_settings)
from connection_profile import import_profile_uri
from profile_store import ProfileStore, StoreBusy, StoreError, SecretsUnavailable, _pinned_directory, _plain
from gateway_package import inspect_current

ENGINE_SHA256 = '93b16a220fdc7b6125ecd63758fa8cd45f0ec8329359ad27aa796325445f7738'
MIN_WINDOWS_BUILD = 19041  # Windows 10 2004; the same gate as Prepare-Host.ps1
WINDOWS_REQUIREMENT = 'Нужна Windows 10 (версия 2004 и новее) или Windows 11, x64, на процессоре x64.'
RUNTIME_FILES = (PYTHON + '/python.exe',
                 QEMU + '/qemu-system-x86_64.exe',
                 QEMU + '/share/edk2-x86_64-code.fd',
                 'scripts/launch_runtime.py', 'scripts/control_guest_install.py',
                 'scripts/runtime_network_plan.py', 'scripts/runtime_config.py',
                 'scripts/Start-Runtime.ps1', 'scripts/connection_profile.py',
                 'scripts/profile_store.py', 'scripts/gateway_controller.py',
                 'scripts/gateway_package.py', 'scripts/gateway_profile.py', 'scripts/host_network.py',
                 'scripts/session_carrier.py', 'scripts/file_snapshot.py', 'scripts/runtime_logs.py',
                 'scripts/windows_guest_settings.py',
                 'scripts/windows_hardware.py',
                 'scripts/host_file_sharing.py', 'scripts/file_share_carrier.py', 'scripts/clipboard_bridge.py',
                 'scripts/clipboard_files.py', 'scripts/clipboard_stage.py',
                 'scripts/window_branding.py', 'scripts/advice.py', QEMU + '/qemu-img.exe')
GUEST_FILES = ('images/workvm-empty.qcow2', 'state/workvm-vars.fd')
CHECK_INFO = {
    'windows_x64': ('Версия Windows', 'Нужна 64-разрядная Windows', 'retry', 'Проверить снова'),
    'whpx': ('Виртуализация', 'Нужен компонент виртуализации Windows', 'windows_features', 'Подготовить ПК'),
    'settings': ('Настройки', 'Нужно восстановить настройки', 'settings', 'Открыть настройки'),
    'runtime_state': ('Другие запуски', 'Нужно проверить состояние Windows и шлюза', 'retry', 'Проверить снова'),
    'memory': ('Память', 'Не хватает свободной памяти', 'settings', 'Настроить память'),
    'free_space': ('Место на диске', 'Не хватает места на диске', 'retry', 'Проверить снова'),
    'location': ('Расположение папки', 'Папку нужно перенести', 'retry', 'Проверить снова'),
    'runtime_files': ('Python и QEMU', 'Повреждены файлы программы', 'prepare', 'Восстановить файлы'),
    'application_files': ('Программа', 'Нужно распаковать полный комплект', 'retry', 'Проверить после распаковки'),
    'guest_files': ('Диск Windows', 'Не найден диск Windows или файл прошивки', 'retry', 'Проверить снова'),
    'engine_identity': ('QEMU', 'Повреждены файлы программы', 'prepare', 'Восстановить файлы'),
    'gateway_package': ('Шлюз', 'Шлюз нужно восстановить', 'repair_gateway', 'Восстановить шлюз'),
    'powershell': ('Средства Windows', 'Не найден Windows PowerShell', 'retry', 'Проверить снова'),
    'connection': ('Подключение', 'Добавь своё подключение', 'connection', 'Настроить подключение'),
}


def gib(mib):
    """Show memory and disk in gigabytes with a Russian decimal comma, as people read them."""
    return f'{mib / 1024:.1f}'.replace('.', ',').removesuffix(',0')


def host_facts():
    facts = {'windows': os.name == 'nt', 'x64': False,
             'windows_supported': False, 'firmware_enabled': None, 'boot_id': None,
             'whpx': False, 'ram_total_mib': 0, 'ram_available_mib': 0,
             'logical_processors': os.cpu_count() or 1, 'admin': False}
    facts.update(host_resources())
    if os.name != 'nt':
        return facts
    version = sys.getwindowsversion()
    facts['build'] = version.build
    facts['windows_supported'] = version.major == 10 and version.build >= MIN_WINDOWS_BUILD and version.product_type == 1
    if not facts['windows_supported']:
        return facts
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.IsProcessorFeaturePresent.argtypes = [wintypes.DWORD]
    kernel.IsProcessorFeaturePresent.restype = wintypes.BOOL
    facts['firmware_enabled'] = bool(kernel.IsProcessorFeaturePresent(21))
    class BootInformation(ctypes.Structure):
        _fields_ = [('identifier', ctypes.c_ubyte * 16), ('firmware', wintypes.DWORD),
                    ('flags', ctypes.c_ulonglong)]
    try:
        native_api = ctypes.WinDLL('ntdll')
        native_api.NtQuerySystemInformation.argtypes = [ctypes.c_int, wintypes.LPVOID, wintypes.ULONG,
                                                       ctypes.POINTER(wintypes.ULONG)]
        native_api.NtQuerySystemInformation.restype = ctypes.c_long
        boot, written = BootInformation(), wintypes.ULONG()
        if native_api.NtQuerySystemInformation(90, ctypes.byref(boot), ctypes.sizeof(boot), ctypes.byref(written)) == 0 and written.value >= 16:
            identifier = uuid.UUID(bytes_le=bytes(boot.identifier))
            if identifier.int:
                facts['boot_id'] = identifier.hex
    except (OSError, AttributeError):
        pass
    machine, native = wintypes.WORD(), wintypes.WORD()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.IsWow64Process2.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.WORD),
                                      ctypes.POINTER(wintypes.WORD)]
    kernel.IsWow64Process2.restype = wintypes.BOOL
    if kernel.IsWow64Process2(kernel.GetCurrentProcess(), ctypes.byref(machine), ctypes.byref(native)):
        facts['x64'] = native.value == 0x8664 and sys.maxsize > 2 ** 32
    facts['admin'] = bool(ctypes.windll.shell32.IsUserAnAdmin())
    try:
        whp = ctypes.WinDLL('WinHvPlatform.dll', winmode=0x800)
        present, written = wintypes.BOOL(), wintypes.UINT()
        whp.WHvGetCapability.argtypes = [ctypes.c_int, wintypes.LPVOID, wintypes.UINT,
                                        ctypes.POINTER(wintypes.UINT)]
        whp.WHvGetCapability.restype = ctypes.c_long
        facts['whpx'] = whp.WHvGetCapability(0, ctypes.byref(present), ctypes.sizeof(present),
                                            ctypes.byref(written)) == 0 and bool(present)
    except OSError:
        pass
    return facts


HOST_MESSAGES = {
    'ready': ('Виртуализация готова', 'Платформа гипервизора Windows доступна.', 'retry', 'Проверить снова'),
    'check_required': ('Нужно проверить настройки Windows', 'Проверь состояние платформы гипервизора Windows. Подготовка запускается только по кнопке.', 'windows_features', 'Проверить и подготовить'),
    'restart_required': ('Нужна перезагрузка ПК', 'Windows ожидает перезагрузку после подготовки виртуализации. Сохрани работу и перезагрузи ПК один раз.', 'retry', 'Проверить после перезагрузки'),
    'feature_pending': ('Windows завершает изменение компонента', 'Изменение платформы гипервизора ещё ожидает завершения. Повторная подготовка не запускается.', 'retry', 'Проверить состояние'),
    'outcome_unknown': ('Подготовка ещё не подтверждена', 'Операция подготовки может ещё выполняться. Дождись её завершения и проверь состояние; новый запрос прав не нужен.', 'retry', 'Проверить состояние'),
    'uac_cancelled': ('Подготовка отменена', 'Разрешение администратора не получено. Можно явно повторить подготовку.', 'windows_features', 'Повторить подготовку'),
    'hypervisor_disabled': ('Запуск гипервизора отключён', 'В BCD отключён запуск гипервизора (hypervisorlaunchtype Off). Проверь конфигурацию загрузки с администратором; приложение её не меняет.', 'host_guidance', 'Открыть инструкцию'),
    'virtualization_unavailable': ('Виртуализация недоступна Windows', 'Windows не подтверждает аппаратную виртуализацию. Проверь настройки UEFI/BIOS или ограничения внешней виртуальной машины; это не доказывает несовместимость процессора.', 'host_guidance', 'Открыть инструкцию'),
    'hypervisor_unavailable': ('Гипервизор Windows недоступен', 'Компонент включён, но Windows не предоставила гипервизор. Проверь загрузку Windows и ограничения системы.', 'host_guidance', 'Открыть инструкцию'),
    'unsupported_host': ('Эта система не поддерживается', WINDOWS_REQUIREMENT, 'host_guidance', 'Открыть требования'),
    'feature_missing': ('Компонент отсутствует в Windows', 'Платформа гипервизора Windows отсутствует в этой системе. Проверь редакцию и целостность Windows.', 'host_guidance', 'Открыть инструкцию'),
    'source_missing': ('Не найдены файлы компонента Windows', 'Windows не нашла исходные файлы платформы гипервизора. Восстанови хранилище компонентов Windows.', 'host_guidance', 'Открыть инструкцию'),
    'download_failed': ('Windows не загрузила компонент', 'Не удалось загрузить файлы компонента Windows. Проверь интернет и доступность Центра обновления Windows.', 'windows_features', 'Повторить подготовку'),
    'access_denied': ('Windows отказала в доступе', 'Не удалось изменить компонент: доступ запрещён. Проверь права администратора и политики Windows.', 'windows_features', 'Повторить подготовку'),
    'servicing_busy': ('Обслуживание Windows занято', 'Windows уже обслуживает компоненты. Дождись завершения обновлений и явно повтори проверку и подготовку.', 'windows_features', 'Проверить и подготовить'),
    'feature_query_failed': ('Не удалось проверить компонент Windows', 'Windows не вернула состояние платформы гипервизора. Повтори проверку настроек Windows.', 'windows_features', 'Повторить проверку'),
    'dism_failed': ('Windows не включила компонент', 'Обслуживание Windows завершилось ошибкой. Проверь код ошибки и восстанови компоненты Windows перед повтором.', 'windows_features', 'Повторить подготовку'),
    'feature_unavailable': ('Гипервизор пока недоступен', 'Предыдущая подготовка не подтвердила доступность гипервизора. Нужна новая проверка состояния Windows.', 'windows_features', 'Проверить и подготовить'),
    'unsafe_path': ('Недоступны файлы подготовки', 'Нельзя безопасно прочитать файлы подготовки. Распакуй полный комплект в обычную локальную папку.', 'retry', 'Проверить снова'),
    'invalid_result': ('Результат подготовки не подтверждён', 'Сохранённый результат повреждён или относится к другой операции. Готовность Windows не подтверждена.', 'retry', 'Проверить снова'),
    'error': ('Подготовка не завершилась', 'При подготовке возникла ошибка. Повтори проверку и приложи отчёт, если ошибка останется.', 'windows_features', 'Повторить проверку'),
    'engine_probe_failed': ('QEMU не запустил виртуализацию', 'WHPX доступен, но QEMU не прошёл проверку запуска. Это ошибка среды QEMU; повторное включение компонента Windows не требуется.', 'verify_host', 'Проверить QEMU снова'),
    'engine_probe_timeout': ('QEMU не ответил вовремя', 'WHPX доступен, но проверка QEMU превысила время ожидания. Гостевая Windows не запускалась.', 'verify_host', 'Проверить QEMU снова'),
    'engine_invalid': ('Повреждены файлы QEMU', 'Проверка QEMU не запускалась: файл движка отсутствует или не совпадает с комплектом.', 'prepare', 'Восстановить файлы'),
}


def _host_result(code, **fields):
    title, detail, action, label = HOST_MESSAGES[code]
    return dict(ok=code == 'ready', code=code, title=title, message=title, detail=detail,
                action=action, action_label=label, restart_required=code == 'restart_required', **fields)


def _host_json(path):
    """Bounded, pinned reads; no state directories are created by observation."""
    from file_snapshot import locked_read
    for parent in reversed(path.parents):
        _plain(parent)
    if not path.parent.exists():
        raise FileNotFoundError(str(path))
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Duplicate host state key')
            value[key] = item
        return value
    with _pinned_directory(path.parent, create=False):
        _plain(path)
        with locked_read(path) as stream:
            _plain(path)
            data = stream.read(16385)
            if len(data) > 16384:
                raise ValueError('Oversized host state')
            value = json.loads(data.decode('utf-8-sig'), object_pairs_hook=unique)
    if type(value) is not dict:
        raise ValueError('Invalid host state')
    return value


def _host_id(value):
    return type(value) is str and re.fullmatch('[0-9a-f]{32}', value) is not None


def _engine_identity(root):
    path = root / QEMU / 'qemu-system-x86_64.exe'
    for parent in (root / 'runtime', root / QEMU, path):
        _plain(parent)
    info = path.stat()
    return dict(device=info.st_dev, file_id=info.st_ino, size=info.st_size,
                modified=info.st_mtime_ns, changed=info.st_ctime_ns)


def _supported_host(host):
    return (host['windows'] and host['x64'] and host.get('windows_supported') is not False
            and host.get('build', MIN_WINDOWS_BUILD) >= MIN_WINDOWS_BUILD)


def host_preparation_status(root, host):
    """Fresh API availability wins; saved state explains failure, never establishes readiness."""
    if not _supported_host(host):
        return _host_result('unsupported_host')
    if host['whpx']:
        try:
            saved = _host_json(root / 'state/host-engine-probe.json')
            if (set(saved) == {'schema', 'boot_id', 'engine', 'code', 'detail'} and type(saved['schema']) is int
                    and saved['schema'] == 1 and _host_id(host.get('boot_id'))
                    and saved['boot_id'] == host['boot_id'] and saved['engine'] == _engine_identity(root)
                    and saved['code'] in ('engine_probe_failed', 'engine_probe_timeout')
                    and type(saved['detail']) is str and len(saved['detail']) <= 4096):
                from bug_report import Redactor
                return _host_result(saved['code'], probe_detail=Redactor(root).text(saved['detail']))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            pass
        return _host_result('ready')
    try:
        active = _host_json(root / 'state/host-prepare-active.json')
    except FileNotFoundError:
        return _host_result('check_required')
    except OSError as error:
        return _host_result('outcome_unknown' if getattr(error, 'winerror', None) in (32, 33) else 'invalid_result')
    except (ValueError, RuntimeError, TypeError):
        return _host_result('invalid_result')
    try:
        if (set(active) not in ({'schema', 'kind', 'operation_id'}, {'schema', 'kind', 'operation_id', 'boot_id'})
                or type(active['schema']) is not int or active['schema'] != 1 or active['kind'] != 'host-preparation'
                or not _host_id(active['operation_id']) or (active.get('boot_id') is not None and not _host_id(active['boot_id']))):
            raise ValueError('Invalid active preparation')
        boot = host.get('boot_id')
        if _host_id(boot) and _host_id(active.get('boot_id')) and boot != active['boot_id']:
            return _host_result('check_required')
        try:
            envelope = _host_json(root / 'state' / ('host-prepare-' + active['operation_id']) / 'result.json')
        except FileNotFoundError:
            return _host_result('outcome_unknown', operation_id=active['operation_id'])
        if set(envelope) != {'operation_id', 'result'} or envelope['operation_id'] != active['operation_id']:
            raise ValueError('Foreign preparation result')
        value = envelope['result']
        if (type(value) is not dict or type(value.get('schema')) is not int or value['schema'] not in (1, 2)
                or set(value) != ({'schema', 'ok', 'code', 'message', 'restart_required'} | ({'diagnostics'} if value['schema'] == 2 else set()))
                or type(value['ok']) is not bool or type(value['restart_required']) is not bool
                or type(value['code']) is not str or value['code'] not in HOST_MESSAGES
                or value['code'] in ('check_required', 'engine_probe_failed', 'engine_probe_timeout', 'engine_invalid')
                or type(value['message']) is not str or len(value['message']) > 4096):
            raise ValueError('Invalid preparation result')
        diagnostics = value.get('diagnostics', {})
        if value['schema'] == 2:
            if (type(diagnostics) is not dict or set(diagnostics) != {'feature_state', 'hypervisor_launch', 'firmware_enabled', 'whpx', 'boot_id', 'error_code', 'stage'}
                    or diagnostics['feature_state'] not in ('Enabled', 'Disabled', 'EnablePending', 'DisablePending', 'DisabledWithPayloadRemoved', 'PartiallyInstalled', 'Unknown', 'Absent')
                    or diagnostics['hypervisor_launch'] not in ('Auto', 'Off', 'Unknown')
                    or (diagnostics['firmware_enabled'] is not None and type(diagnostics['firmware_enabled']) is not bool)
                    or type(diagnostics['whpx']) is not bool
                    or (diagnostics['boot_id'] is not None and not _host_id(diagnostics['boot_id']))
                    or (diagnostics['error_code'] is not None and (type(diagnostics['error_code']) is not str or not re.fullmatch('[0-9a-fA-F]{8}', diagnostics['error_code'])))
                    or diagnostics['stage'] not in ('check', 'enable', 'complete')):
                raise ValueError('Invalid preparation diagnostics')
            if diagnostics['boot_id'] and active.get('boot_id') and diagnostics['boot_id'] != active['boot_id']:
                raise ValueError('Foreign preparation boot')
        code = value['code']
        if code == 'ready':
            code = 'hypervisor_unavailable'
        if code == 'restart_required' and not (_host_id(boot) and boot == active.get('boot_id')):
            code = 'feature_pending'
        result = _host_result(code, diagnostics=diagnostics, operation_id=active['operation_id'])
        if diagnostics.get('error_code'):
            result['detail'] += ' Код Windows: ' + diagnostics['error_code'] + '.'
        return result
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return _host_result('invalid_result')


def _qemu_init_probe(root):
    command = [str(root / QEMU / 'qemu-system-x86_64.exe'), '-machine', 'q35', '-accel', 'whpx',
               '-cpu', 'Westmere', '-smp', '1', '-m', '128', '-L', str(root / QEMU / 'share'), '-S', '-nodefaults', '-no-user-config',
               '-display', 'none', '-nic', 'none', '-serial', 'none', '-parallel', 'none', '-monitor', 'none', '-qmp', 'stdio']
    process = subprocess.Popen(command, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    errors = bytearray()
    inbox = queue.Queue(maxsize=64)
    overflow = threading.Event()

    def read_output():
        try:
            while line := process.stdout.readline(16385):
                try:
                    inbox.put_nowait(line)
                except queue.Full:
                    overflow.set()
        finally:
            try:
                inbox.put_nowait(None)
            except queue.Full:
                overflow.set()
            process.stdout.close()

    def read_errors():
        try:
            while chunk := process.stderr.read(4096):
                errors.extend(chunk[:max(0, 16384 - len(errors))])
        finally:
            process.stderr.close()

    readers = [threading.Thread(target=reader, daemon=True) for reader in (read_output, read_errors)]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + 12

    def receive():
        if overflow.is_set():
            raise ValueError('QEMU returned too many protocol messages')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, 12)
        try:
            line = inbox.get(timeout=remaining)
        except queue.Empty:
            raise subprocess.TimeoutExpired(command, 12) from None
        if line is None:
            raise ValueError('QEMU closed its protocol before confirming readiness')
        if len(line) > 16384:
            raise ValueError('QEMU returned an oversized protocol message')
        value = json.loads(line.decode('utf-8'))
        if type(value) is not dict:
            raise ValueError('QEMU returned an invalid protocol message')
        return value

    timed_out, ok, stopped = False, False, False
    failure = ''
    try:
        if type(receive().get('QMP')) is not dict:
            raise ValueError('QEMU did not send its protocol greeting')
        for execute, identifier in [('qmp_capabilities', 'capabilities'), ('query-status', 'status'), ('quit', 'quit')]:
            # Negotiation changes the QMP parser; wait for each reply before sending the next command.
            process.stdin.write((json.dumps(dict(execute=execute, id=identifier)) + '\n').encode())
            process.stdin.flush()
            while True:
                reply = receive()
                if 'event' in reply:
                    continue
                if reply.get('id') != identifier or 'error' in reply or 'return' not in reply:
                    raise ValueError('QEMU rejected or did not confirm ' + execute)
                break
            if execute == 'query-status':
                status = reply['return']
                if (type(status) is not dict or status.get('running') is not False
                        or status.get('status') not in ('prelaunch', 'paused')):
                    raise ValueError('QEMU did not remain paused during the readiness check')
        process.stdin.close()
        ok = process.wait(timeout=max(.01, deadline - time.monotonic())) == 0
    except subprocess.TimeoutExpired:
        timed_out = True
        failure = 'QEMU readiness check exceeded its time limit'
        process.kill()  # Only this child handle, never discovered VM processes.
        process.wait(timeout=5)
        stopped = True
    except (ValueError, TypeError, OSError) as error:
        failure = str(error)[:1024]
    finally:
        if not stopped and process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if not process.stdin.closed:
            process.stdin.close()
        for reader in readers:
            reader.join(timeout=2)
    from bug_report import Redactor
    detail = Redactor(root).text((failure + '\n' + errors.decode('utf-8', errors='replace')).strip())[:4096]
    return dict(ok=ok, code='ready' if ok else 'engine_probe_timeout' if timed_out else 'engine_probe_failed', detail=detail)


def verify_host(root, host=None):
    host = host_facts() if host is None else host
    if not host['whpx'] or not _supported_host(host):
        return host_preparation_status(root, host)
    from package_integrity import verify_initial
    integrity = verify_initial(root)
    if not integrity['ok']:
        return integrity
    try:
        identity = _engine_identity(root)
        from file_snapshot import locked_read
        with locked_read(root / QEMU / 'qemu-system-x86_64.exe') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != ENGINE_SHA256:
                return _host_result('engine_invalid')
            probe = _qemu_init_probe(root)
        if identity != _engine_identity(root):
            return _host_result('engine_invalid')
    except (OSError, ValueError, RuntimeError) as error:
        from bug_report import Redactor
        probe = dict(ok=False, code='engine_probe_failed', detail=Redactor(root).text(str(error))[:4096])
        try:
            identity = _engine_identity(root)
        except (OSError, ValueError, RuntimeError):
            return _host_result('engine_invalid')
    result = _host_result(probe['code'], probe_detail=probe.get('detail', '')[:4096])
    state = root / 'state'
    try:
        with _pinned_directory(state):
            target = state / 'host-engine-probe.json'
            _plain(target)
            runtime.atomic_json(target, dict(schema=1, boot_id=host.get('boot_id'), engine=identity,
                                           code=probe['code'], detail=result['probe_detail']))
    except (OSError, ValueError, RuntimeError):
        result['state_save_failed'] = True
    return result


MAX_ROOT_PATH = 180  # the updater and Python add about 135 characters below the folder, and Windows stops at 260


def volume_facts(root):
    """File system and drive type of the volume with the folder: the folder may sit on a flash drive that is FAT32 (no file over 4 GB) or on a share."""
    facts = {'fs': '', 'removable': False, 'remote': False}
    if os.name != 'nt':
        return facts
    anchor = os.path.splitdrive(str(root))[0] + '\\'
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    kernel.GetDriveTypeW.restype = wintypes.UINT
    kind = kernel.GetDriveTypeW(anchor)
    facts.update(removable=kind == 2, remote=kind == 4)  # DRIVE_REMOVABLE, DRIVE_REMOTE
    name = ctypes.create_unicode_buffer(32)
    kernel.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD, wintypes.LPDWORD,
                                             wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    if kernel.GetVolumeInformationW(anchor, None, 0, None, None, None, name, len(name)):
        facts['fs'] = name.value.upper()
    return facts


def location_check(root, volume):
    """(passed, detail) for the place of the product folder; every refusal says what to do."""
    if volume['fs'].startswith('FAT'):
        return False, ('Папка лежит на диске FAT32: файлы больше 4 ГБ там не помещаются, а диск Windows весит около 17 ГБ. '
                       'Отформатируй флешку в exFAT или NTFS либо перенеси папку на другой диск.')
    if volume['remote']:
        return False, 'Папка лежит на сетевом диске. Скопируй её на локальный диск или флешку.'
    length = len(str(root))
    if length > MAX_ROOT_PATH:
        return False, (f'Путь к папке слишком длинный ({length} знаков). Перенеси её ближе к корню диска, например в C:\\PocketWindows.')
    kind = 'съёмный диск' if volume['removable'] else 'локальный диск'
    return True, f"{kind.capitalize()}{', ' + volume['fs'] if volume['fs'] else ''}"


def preflight(root, host=None, *, full=True):
    root = root.resolve(strict=True)
    host = host_facts() if host is None else host
    checks = {}

    def check(name, passed, detail):
        title, _, action, label = CHECK_INFO[name]
        checks[name] = {'passed': bool(passed), 'detail': detail, 'title': title,
                        'action': action, 'action_label': label}
        if not passed:
            checks[name]['advice'] = tip(name)

    passed_x64 = _supported_host(host)
    check('windows_x64', passed_x64, 'Windows 10 / 11 x64' if passed_x64 else WINDOWS_REQUIREMENT)
    preparation = host_preparation_status(root, host)
    checks['whpx'] = dict(preparation, passed=preparation['ok'])
    try:
        settings = load_settings(root, host=host)
        check('settings', True, 'В порядке')
    except (OSError, ValueError):
        settings = dict(DEFAULTS)
        check('settings', False, 'Файл настроек повреждён. Открой настройки и сохрани их заново.')
    try:
        display_settings = windows_settings.load_settings(root)
    except (OSError, ValueError):
        display_settings = dict(windows_settings.DEFAULTS)
        check('settings', False, 'Некорректное разрешение Windows. Открой настройки и сохрани их заново.')
    try:
        viewer_settings = load_viewer_settings(root)
    except (OSError, ValueError):
        viewer_settings = dict(VIEWER_DEFAULTS)
        check('settings', False, 'Некорректные настройки окна. Открой настройки и сохрани их заново.')
    try:
        file_settings = file_sharing.load_settings(root)
    except (OSError, ValueError, RuntimeError):
        file_settings = file_sharing.validate_settings({})
        check('settings', False, 'Некорректный доступ к файлам ПК. Открой настройки и сохрани их заново.')
    already_running = False
    guests = {}
    states = {}
    recovery_available = False
    runtime_state = {'work': 'unknown', 'gateway': 'unknown', 'control_available': False}
    try:
        guests = runtime.discover_guests(root) if host['windows'] else {}
        already_running = set(guests) == {'gateway', 'work'}
        states = {role: runtime.read_json(Path(record['state'])) for role, record in guests.items()}
        known_states = {'starting', 'running', 'restarting', 'reconnecting', 'stopping', 'connection-failed',
                        'control-unavailable-guest-running', 'shutdown-unconfirmed', 'failed'}
        runtime_state.update({role: states[role].get('status') if role in states and states[role].get('status') in known_states
                             else 'unknown' if role in states else 'stopped'
                              for role in ('work', 'gateway')})
        usable = (not guests or already_running) and all(
            state.get('test_only') is not True and state.get('status') in
            ('starting', 'running', 'restarting', 'reconnecting', 'stopping') for state in states.values())
        check('runtime_state', usable, 'Дождись завершения текущего запуска или выключи Windows.' if not usable else
              'Windows работает' if already_running else 'Нет')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        check('runtime_state', False, 'Не удалось прочитать состояние Windows и шлюза. Проверь снова; если не поможет, сообщи о проблеме.')
    startup = {}
    supervisor_active = False
    try:
        active_path, active = runtime.active_receipt(root)
        supervisor = active.get('supervisor')
        supervisor_active = (runtime.valid_controller(root, supervisor)
            and runtime.same_identity(supervisor, runtime.process_identity(supervisor['pid'])))
        if active.get('phase') in ('starting', 'ready', 'restarting', 'stopping', 'stopped', 'error'):
            startup = {'receipt': active_path.relative_to(root).as_posix(),
                       'phase': active['phase'], 'supervisor_active': supervisor_active}
            error = active.get('gateway_error')
            if (active['phase'] == 'error' and error in CONNECTION_ERRORS and not supervisor_active
                    and (datetime.now(timezone.utc) - datetime.fromisoformat(active['observed_utc'])).total_seconds() < 3600):
                startup.update(gateway_error=error, gateway_error_message=CONNECTION_ERRORS[error])  # the last failed launch, for the connection line
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
        pass
    if not checks['runtime_state']['passed']:
        try:
            recovery_available = runtime.recovery_snapshot(root)['available']
            if supervisor_active and active.get('phase') not in ('error', 'stopped'):
                recovery_available = False
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            pass
        if recovery_available:
            checks['runtime_state'].update(action='recover_session', action_label='Завершить прерванный сеанс',
                detail='Windows и её контроллер уже завершились. Восстанови прерванный сеанс: при необходимости будет сброшен только одноразовый шлюз. Диск Windows и подключения сохранятся.')
    host_reserve = 512 if 0 < host['ram_total_mib'] <= 8192 else 1024
    required_memory = settings['work_memory_mib'] + settings['gateway_memory_mib'] + host_reserve
    memory_ok = already_running or host['ram_available_mib'] >= required_memory
    check('memory', memory_ok,
          'Занята Windows' if already_running else f"{gib(host['ram_available_mib'])} ГБ свободно" if memory_ok else
          f"Нужно {gib(required_memory)} ГБ свободной памяти, сейчас свободно {gib(host['ram_available_mib'])} ГБ. "
          'Закрой лишние приложения или уменьши память Windows в настройках.')
    free = shutil.disk_usage(root).free
    minimum_space, recommended_space = 5 * 1024 ** 3, 10 * 1024 ** 3
    check('free_space', free >= minimum_space,
          f'{gib(free // 1048576)} ГБ' if free >= minimum_space else
          f'Свободно {gib(free // 1048576)} ГБ, нужно хотя бы 5 ГБ для роста диска Windows. Освободи место на этом диске.')
    if minimum_space <= free < recommended_space:
        checks['free_space'].update(warning=True,
            detail=f'Свободно {gib(free // 1048576)} ГБ. Рекомендуется хотя бы 10 ГБ: диск Windows растёт при работе и обновлениях.')
    volume = {}
    try:
        volume = volume_facts(root)
        location_ok, location_detail = location_check(root, volume)
    except OSError:
        location_ok, location_detail = True, 'Не удалось определить тип диска'
    check('location', location_ok, location_detail)
    if location_ok and volume.get('fs') == 'EXFAT':
        checks['location'].update(warning=True,
            detail=location_detail + '. Перед отключением диска полностью выключи Windows в панели и дождись завершения сеанса.')
    gateway_version = None
    if full:
        missing = [name for name in RUNTIME_FILES if name.startswith('runtime/') and not (root / name).is_file()]
        check('runtime_files', not missing, 'Не хватает: ' + ', '.join(missing) + '. Их можно вернуть из резервной копии комплекта.'
              if missing else 'На месте')
        missing = [name for name in RUNTIME_FILES if name.startswith('scripts/') and not (root / name).is_file()]
        check('application_files', not missing,
              'Не хватает файлов приложения: ' + ', '.join(missing)
              if missing else 'На месте')
        missing_guests = [name for name in GUEST_FILES if not (root / name).is_file()]
        check('guest_files', not missing_guests,
              'Не найден диск Windows или файл прошивки: ' + ', '.join(missing_guests) + '. Распакуй полный ZIP Pocket Windows заново.'
              if missing_guests else 'На месте')
        engine = root / RUNTIME_FILES[1]
        valid_engine = False
        if engine.is_file():
            try:
                with engine.open('rb') as reader:
                    valid_engine = hashlib.file_digest(reader, 'sha256').hexdigest() == ENGINE_SHA256
            except OSError:
                pass
        check('engine_identity', valid_engine, 'Проверен' if valid_engine else
              'Файл QEMU отсутствует или повреждён. Его можно вернуть из резервной копии комплекта.')
        try:
            package = inspect_current(root)
            gateway_version = package['version']
            check('gateway_package', True, gateway_version)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            check('gateway_package', False, 'Не найдена исправная версия шлюза. Её можно восстановить из комплекта; подключения и Windows сохранятся.')
        powershell = POWERSHELL
        check('powershell', powershell.is_file(), 'Есть' if powershell.is_file() else 'Не найден встроенный Windows PowerShell. Без него Windows не запустится.')
    connection = {'selected_profile': None, 'applied_revision_id': None, 'verified': False}
    try:
        connection['selected_profile'] = ProfileStore(root / 'profiles').selected_summary()
        selected = connection['selected_profile']
        check('connection', selected is not None and not selected['needs_credentials'] and not selected.get('needs_correction'),
              'Исправь адрес сохранённого подключения в разделе «Подключения».' if selected and selected.get('needs_correction') else
              'Пароль выбранного подключения недоступен. Открой раздел «Подключения» и введи его заново.'
              if selected and selected['needs_credentials'] else 'Выбрано' if selected else
              tip('connection'))
        if selected is None:
            checks['connection'].update(setup_required=True, action_label='Добавить подключение')
        elif not checks['connection']['passed']:
            checks['connection']['advice'] = checks['connection']['detail']
    except (OSError, ValueError, RuntimeError):
        check('connection', False, 'Не удалось прочитать подключение. Открой раздел «Подключения» и проверь сохранённый профиль.')
        checks['connection']['advice'] = checks['connection']['detail']
    network_verified = False
    display_state = {'status': 'not_running'}
    if guests:
        try:
            runtime_state['control_available'] = all(runtime.controller_live(root, item) for item in guests.values())
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            runtime_state['control_available'] = False
        if 'work' in guests:
            try:
                work_state = runtime.read_json(Path(guests['work']['state']))
                display_state = {'status': 'pending'}
                display = work_state.get('windows_display', {})
                if display.get('status') in ('applied', 'failed') and display.get('generation') == work_state.get('generation'):
                    # Check against this session's selected standard mode, even after the panel setting changes.
                    requested = windows_settings.validate_request(display['requested']) if 'requested' in display else display_settings
                    receipt = windows_settings.validate_receipt(json.dumps(display.get('receipt')), requested, work_state.get('session_nonce'))
                    display_state['requested'] = {key: requested[key] for key in ('width', 'height')}
                    display_state = {'status': 'applied' if receipt['success'] else 'failed', 'receipt': receipt}
                elif display.get('status') == 'unconfirmed':
                    display_state = {'status': 'unconfirmed'}
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                display_state = {'status': 'unconfirmed', 'code': 'DISPLAY_STATUS_UNREADABLE'}
        if 'gateway' in guests:
            try:
                gateway_state = runtime.read_json(Path(guests['gateway']['state']))
                network_verified = runtime.gateway_ready(root, guests['gateway'])
                connection.update(applied_revision_id=gateway_state.get('profile_revision_id'),
                                  applied_profile_id=gateway_state.get('profile_id'))
                selected = connection['selected_profile']
                connection['verified'] = bool(network_verified and selected
                    and selected['profile_id'] == connection['applied_profile_id']
                    and selected['revision_id'] == connection['applied_revision_id'])
                if selected and connection['verified']:
                    selected['state'] = 'verified'
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
                network_verified = False
    force_stop = runtime.force_stop_offer(root, guests) if host['windows'] else None
    ok = all(item['passed'] for item in checks.values())
    blockers = [{'code': name, 'title': item['title'] if name == 'whpx' else CHECK_INFO[name][1], 'detail': item['detail'],
                 'advice': item.get('advice', ''),
                 'action': item['action'], 'action_label': item['action_label'],
                 'setup_required': item.get('setup_required', False)}
                for name, item in checks.items() if not item['passed']]
    return {'ok': ok, 'report_kind': 'preflight' if full else 'runtime_status',
            'message': (('Windows уже запущена.' if already_running else 'Всё готово к запуску Windows.')
                        if full else 'Состояние сеанса обновлено.') if ok else blockers[0]['title'],
            'root': str(root), 'settings': settings, 'windows_settings': display_settings, 'viewer_settings': viewer_settings,
            'file_settings': file_settings,
            'host_files': states.get('work', {}).get('host_files', {'status': 'off'}) if guests else {'status': 'off'},
            'clipboard': states.get('work', {}).get('clipboard', {'status': 'off'}) if guests else {'status': 'off'},
            'windows_display': display_state, 'host': host, 'checks': checks,
            'blockers': blockers, 'host_preparation': preparation, 'checked_utc': runtime.utc_now(),
            'already_running': already_running, 'network_verified': network_verified,
            'runtime': runtime_state, 'startup': startup, 'connection': connection,
            'force_stop': force_stop,
            'capabilities': {'stop': bool(guests),
                              'force_stop': force_stop is not None,
                              'recover_session': recovery_available,
                             'test_profile': bool(gateway_version) and not guests and checks['runtime_state']['passed'],
                             'prepare_host': (root / 'scripts/Prepare-Host.ps1').is_file()},
            'gateway_version': gateway_version,
            'network_acceptance_scope': 'current_session' if network_verified else 'unverified',
            'connection_error': 'CONNECTION_LOST' if runtime_state['gateway'] == 'reconnecting' else None,
            'network_warning': 'Связь восстанавливается. Windows продолжает работать; внешний интернет временно закрыт.' if runtime_state['gateway'] == 'reconnecting' and 'work' in guests else
                               '' if network_verified else 'Подключение будет проверено шлюзом перед запуском Windows.',
            'secret_values_exposed': False, 'network_requests_made': False}


def runtime_status(root, host=None):
    """Observe the session without repeating installation/integrity checks."""
    return preflight(root, host=host, full=False)


def show_desktop(root):
    work = runtime.discover_guests(root).get('work')
    identity = work.get('process') if work else None
    if not identity or not runtime.same_identity(identity, runtime.process_identity(identity['pid'])):
        return {'ok': False, 'message': 'Работающая Windows не найдена. Обнови состояние панели.'}
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user.SetForegroundWindow.argtypes = [wintypes.HWND]
    windows = []

    @callback_type
    def inspect(window, unused):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if pid.value == identity['pid'] and user.IsWindowVisible(window):
            windows.append(window)
        return True

    user.EnumWindows(inspect, 0)
    if not windows or not runtime.same_identity(identity, runtime.process_identity(identity['pid'])):
        return {'ok': False, 'message': 'Окно Windows ещё не появилось. Повтори через несколько секунд.'}
    if work.get('state') and runtime.read_json(Path(work['state'])).get('window_parked') is True:
        # Restoring it before the guest enables its tablet risks the QEMU window deadlock.
        return {'ok': False, 'message': 'Windows ещё загружается. Окно откроется само через несколько секунд.'}
    user.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    user.ShowWindowAsync(windows[0], 9)
    foreground = bool(user.SetForegroundWindow(windows[0]))
    return {'ok': True, 'message': 'Рабочий стол Windows открыт.' if foreground else
            'Окно Windows восстановлено. Выбери его на панели задач.'}


def mark_package_damaged(result):
    """A failed manifest check is one more problem row, not a page replaced by a raw error."""
    title, problem, action, label = CHECK_INFO['application_files']
    detail = 'Часть файлов комплекта повреждена или распакована не полностью. Распакуй полный ZIP Pocket Windows заново, в новую папку.'
    result['checks']['application_files'] = {'passed': False, 'detail': detail, 'title': title, 'action': action, 'action_label': label}
    result['blockers'] = [{'code': 'application_files', 'title': problem, 'detail': detail, 'action': action,
                           'action_label': label, 'setup_required': False},
                          *(item for item in result['blockers'] if item['code'] != 'application_files')]
    result.update(ok=False, message=problem)
    return result


def user_message(error, action):
    """Messages written for people are Russian; an English one is internal and goes to the report instead."""
    text = str(error)
    if re.search('[А-Яа-яЁё]', text):
        return text
    if action in ('diagnose', 'status'):
        return 'Проверка не завершилась. Подробности сохранены в отчёте, можно сообщить о проблеме.'
    return 'Действие не выполнено. Подробности сохранены в отчёте, можно сообщить о проблеме.'


def save_diagnostic_report(root, result):
    folder = root / 'logs'
    folder.mkdir(parents=True, exist_ok=True)
    if not folder.resolve().is_relative_to(root.resolve()):
        raise ValueError('Diagnostic directory escapes the project root')
    public = {key: result[key] for key in (
        'ok', 'message', 'checks', 'blockers', 'settings', 'host', 'host_preparation', 'checked_utc',
        'already_running', 'network_verified', 'network_acceptance_scope', 'network_warning', 'package_check', 'action_id')
        if key in result}
    runtime.atomic_json(folder / 'diagnostics-latest.json', public)
    return 'logs/diagnostics-latest.json'


def save_settings(root, value):
    if not isinstance(value, dict):
        raise ValueError('Нужен объект настроек.')
    value = dict(value)
    display = windows_settings.validate_settings(value.pop('windows')) if 'windows' in value else None
    viewer = validate_viewer_settings(value.pop('viewer')) if 'viewer' in value else None
    files = file_sharing.validate_saved_settings(root, value.pop('files')) if 'files' in value else None
    settings = validate_settings(value)
    with runtime.ProjectLock(root) as acquired:
        if not acquired:
            raise ValueError('Сейчас идёт запуск или работает Windows. Повтори после её выключения.')
        if runtime.engine_processes(root):
            raise ValueError('Сначала штатно выключи Windows. Настройки применятся при следующем запуске.')
        folder = root / 'config'
        folder.mkdir(parents=True, exist_ok=True)
        if not folder.resolve().is_relative_to(root.resolve()):
            raise ValueError('Settings directory escapes the project root')
        try:
            load_settings(root)
        except ValueError:
            backup = folder / ('runtime.invalid-' + uuid.uuid4().hex + '.json')
            with (folder / 'runtime.json').open('rb') as source, backup.open('xb') as target:
                shutil.copyfileobj(source, target)
        runtime.atomic_json(folder / 'runtime.json', settings)
        if display is not None:
            try:
                windows_settings.load_settings(root)
            except ValueError:
                backup = folder / ('windows.invalid-' + uuid.uuid4().hex + '.json')
                with (folder / 'windows.json').open('rb') as source, backup.open('xb') as target:
                    shutil.copyfileobj(source, target)
            try:
                runtime.atomic_json(folder / 'windows.json', display)
            except OSError as error:
                raise ValueError('Память и процессоры сохранены, но разрешение сохранить не удалось. Проверь доступ к папке и повтори сохранение.') from error
        if viewer is not None:
            try:
                load_viewer_settings(root)
            except ValueError:
                backup = folder / ('viewer.invalid-' + uuid.uuid4().hex + '.json')
                with (folder / 'viewer.json').open('rb') as source, backup.open('xb') as target:
                    shutil.copyfileobj(source, target)
            try:
                runtime.atomic_json(folder / 'viewer.json', viewer)
            except OSError as error:
                raise ValueError('Ресурсы сохранены, но настройки окна сохранить не удалось. Проверь доступ к папке и повтори сохранение.') from error
        if files is not None:
            with _pinned_directory(folder, create=False):
                path = folder / 'files.json'
                _plain(path)
                try:
                    file_sharing.load_settings(root)
                except ValueError:
                    backup = folder / ('files.invalid-' + uuid.uuid4().hex + '.json')
                    with path.open('rb') as source, backup.open('xb') as target:
                        shutil.copyfileobj(source, target)
                try:
                    runtime.atomic_json(path, files)
                except OSError as error:
                    raise ValueError('Ресурсы сохранены, но доступ к файлам сохранить не удалось. Проверь папку программы и повтори сохранение.') from error
    return settings


def windows_preferences(root):
    result = {'windows_settings': windows_settings.load_settings(root),
              'windows_disk': {'relative_path': 'images/workvm-empty.qcow2', 'resize_available': False}}
    try:
        _plain(root / 'images')
        _plain(root / 'images/workvm-empty.qcow2')
        with (root / 'images/workvm-empty.qcow2').open('rb') as source:
            header = source.read(32)
        if len(header) == 32 and header[:4] == b'QFI\xfb':
            result['windows_disk']['virtual_bytes'] = int.from_bytes(header[24:32], 'big')
    except OSError:
        pass
    return result


START_MESSAGES = {
    'ready': 'Шлюз и Windows запущены.',
    'stopped': 'Windows и шлюз уже завершились штатно.',
    'uac_cancelled': 'Запрос прав администратора отменён. Запусти снова и подтверди запрос Windows.',
    'execution_policy': 'Windows PowerShell запретил сценарий запуска. Политика не менялась; проверь её с владельцем ПК.',
    'elevation_failed': 'Запуск с правами администратора не подтвердился.',
    'missing_runtime': 'Не хватает файла программы. Проверь снова или распакуй полный ZIP заново.',
    'runtime_error': 'Запуск завершился ошибкой. Подробности в отчёте, сообщи о проблеме.',
    'supervisor_exited': 'Служба запуска остановилась раньше, чем Windows поднялась.',
    'startup_timeout': 'Запуск не подтвердился вовремя. Уже работающие части не останавливались.',
    'startup_pending': 'Запуск идёт дольше обычного. Проверь, не ждёт ли Windows подтверждения прав; работающие части не останавливались.',
    'result_channel_invalid': 'Ответ о запуске повреждён. Проверь снова; если повторится, распакуй полный ZIP заново.',
    'wrapper_failed': 'Сценарий запуска не вернул подтверждённый результат.',
}


def start(root):
    from package_integrity import verify_initial
    integrity = verify_initial(root)
    if not integrity['ok']:
        return integrity
    report = preflight(root)
    probe_failure_only = (report.get('checks', {}).get('whpx', {}).get('code') in
                          ('engine_probe_failed', 'engine_probe_timeout')
                          and [item['code'] for item in report.get('blockers', [])] == ['whpx'])
    if not report['ok'] and not probe_failure_only:
        return report
    if not report.get('already_running'):
        verified = verify_host(root)
        if not verified['ok']:
            return verified
        report = preflight(root)
        if not report['ok']:
            return report
    logs = root / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    if not logs.resolve().is_relative_to(root.resolve()):
        raise ValueError('Log directory escapes the project root')
    code = 'runtime_error'
    with _pinned_directory(logs):
        directory = logs / ('runtime-launch-' + uuid.uuid4().hex)
        directory.mkdir()
    receipt = runtime.safe_receipt_path(root, directory / 'receipt.json')
    # File handles keep a detached supervisor independent of the desktop backend's pipes.
    with (directory / 'supervisor.stdout.log').open('xb') as output, \
            (directory / 'supervisor.stderr.log').open('xb') as errors:
        process = subprocess.Popen(
            [str(root / PYTHON / 'python.exe'), '-X', 'utf8', '-I', '-S', '-B',
             str(root / 'scripts/launch_runtime.py'), '--project', str(root), '--receipt', str(receipt)],
            cwd=root, stdout=output, stderr=errors, stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        expected = runtime.process_identity(process.pid)
        deadline = time.monotonic() + 270
        while True:
            value = None
            try:
                if receipt.is_file():
                    if receipt.stat().st_size > 256 * 1024:
                        raise ValueError('Oversized startup receipt')
                    value = runtime.read_json(receipt)
            except (OSError, ValueError, RuntimeError):
                code = 'result_channel_invalid'
                break
            if value is not None:
                if (not isinstance(value, dict) or type(value.get('schema')) is not int
                        or value['schema'] != 1 or not runtime.same_path(value.get('project', ''), root)
                        or value.get('phase') not in ('starting', 'ready', 'stopped', 'error', 'stopping', 'restarting')):
                    code = 'result_channel_invalid'
                    break
                if value['phase'] in ('ready', 'stopped', 'error'):
                    if (not runtime.valid_controller(root, expected)
                            or not runtime.same_identity(expected, value.get('supervisor'))):
                        code = 'result_channel_invalid'
                    else:
                        code = 'runtime_error' if value['phase'] == 'error' or process.poll() not in (None, 0) else value['phase']
                    break
            if process.poll() is not None:
                code = 'supervisor_exited'
                break
            if time.monotonic() >= deadline:
                code = 'startup_timeout'
                break
            time.sleep(.2)
    name = receipt.relative_to(root).as_posix()
    message = START_MESSAGES[code]
    if code == 'runtime_error' and value and value.get('gateway_error') in CONNECTION_ERRORS:
        code = value['gateway_error']
        message = CONNECTION_ERRORS[code]
    result = {'ok': code in ('ready', 'stopped'), 'code': code,
              'message': message + '\n' + name, 'receipt': name, 'advice': tip(code)}
    if not result['ok'] and process.poll() is None:
        result['outcome_unknown'] = True
    result.update(network_verified=False,
                  network_acceptance_scope=report.get('network_acceptance_scope', 'none'),
                  network_warning=report.get('network_warning', 'Подключение текущего сеанса не подтверждено.'))
    if result.get('ok'):
        current = preflight(root, full=False)  # files were just verified above; only session state is new
        result.update({key: current[key] for key in ('network_verified', 'network_acceptance_scope',
                                                    'network_warning', 'connection', 'runtime') if key in current})
    return result


CONNECTION_ERRORS = {
    'SESSION_MEDIA_INVALID': 'Не удалось передать настройки шлюзу. Повтори запуск после его выключения.',
    'GATEWAY_VERSION_MISMATCH': 'Версия шлюза не совпадает с приложением. Восстанови компоненты шлюза.',
    'PROXY_CONFIG_INVALID': 'Шлюз отклонил конфигурацию подключения. Проверь протокол и параметры.',
    'NETWORK_DEVICES_UNAVAILABLE': 'Сетевые устройства шлюза не появились. Штатно заверши сеанс и повтори запуск.',
    'NETWORK_SETUP_FAILED': 'Не удалось подготовить изолированную сеть шлюза.',
    'NFT_RULES_FAILED': 'Шлюз не смог включить сетевую защиту. Восстанови шлюз.',
    'INTERFACE_SETUP_FAILED': 'Не удалось настроить сетевые устройства шлюза. Восстанови шлюз.',
    'ENDPOINT_ROUTE_FAILED': 'Не удалось настроить маршрут к серверу. Проверь адрес подключения.',
    'FORWARDING_SETUP_FAILED': 'Не удалось включить защищённую передачу данных через шлюз. Восстанови шлюз.',
    'IPV6_ADDRESS_FAILED': 'Шлюз не смог подготовить адреса изолированной сети. Восстанови шлюз в диагностике.',
    'PROXY_SERVICE_FAILED': 'Служба подключения не запустилась. Восстанови шлюз.',
    'CONNECTION_FAILED': 'Сервер не подтвердил подключение. Проверь адрес, порт, пароль и параметры TLS.',
    'CONNECTION_LOST': 'Подключение оборвалось. Прямой выход Windows в интернет остаётся закрыт.',
    'PROBE_FAILED': 'Проверочные адреса пока не ответили. Связь перепроверяется.',
    'HEALTH_TIMEOUT': 'Шлюз перестал подтверждать соединение. Прямой выход закрыт.',
    'STARTUP_TIMEOUT': 'Шлюз не подтвердил готовность вовремя.',
    'DIRECT_NETWORK_UNAVAILABLE': 'Не найдено прямое подключение к интернету. Подключи Ethernet или Wi-Fi и повтори запуск.',
}


def _connection_test_state(root, expected, view):
    from file_snapshot import locked_read
    if not runtime.valid_controller(root, expected):
        return None
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate test state field')
            result[key] = value
        return result
    candidates = []
    for path in (root / 'logs').glob('guest-gateway-boot-*/state.json'):
        try:
            path = runtime.safe_state_path(root, path)
            if not re.fullmatch('guest-gateway-boot-[0-9a-f]{32}', path.parent.name):
                continue
            with _pinned_directory(path.parent, create=False):
                _plain(path)
                with locked_read(path) as reader:
                    _plain(path)
                    raw = reader.read(65537)
                if len(raw) > 65536:
                    continue
                candidate = json.loads(raw, object_pairs_hook=unique)
            if (isinstance(candidate, dict) and type(candidate.get('schema')) is int and candidate['schema'] == 2
                    and candidate.get('test_only') is True and candidate.get('guest') == 'gateway-boot'
                    and candidate.get('nonce') == path.parent.name[len('guest-gateway-boot-'):]
                    and candidate.get('profile_id') == view['profile_id']
                    and candidate.get('profile_revision_id') == view['revision_id']
                    and runtime.same_identity(expected, candidate.get('controller'))):
                candidates.append(candidate)
                if len(candidates) > 1:
                    return None
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            continue
    return candidates[0] if len(candidates) == 1 else None


def test_connection(root, request):
    if not isinstance(request, dict) or set(request) - {'profile', 'profile_id'} or not request:
        raise ValueError('Supply a draft profile or one profile_id for a connection test')
    store = ProfileStore(root / 'profiles')
    draft = None
    if 'profile' in request:
        profile = store.prepare_draft(request['profile'], request.get('profile_id'))
        view = {'profile_id': uuid.uuid4().hex, 'revision_id': uuid.uuid4().hex}
        draft = json.dumps(view | {'profile': profile}, ensure_ascii=False, separators=(',', ':'))
        if len(draft.encode('utf-8')) > 65536:
            raise ValueError('Connection draft exceeds 64 KiB')
    else:
        view = store.get_view(request['profile_id'])
    if draft is None and view['needs_credentials']:
        return {'ok': False, 'code': 'credentials_needed', 'verified': False,
                'message': 'Пароль подключения недоступен. Введи его заново в разделе «Подключение».'}
    host = host_facts()
    settings = load_settings(root)
    if not host['windows'] or not host['x64'] or not host['whpx']:
        return {'ok': False, 'code': 'host_not_ready', 'message': 'Сначала подготовь этот ПК в разделе «Диагностика».'}
    if host['ram_available_mib'] < settings['gateway_memory_mib'] + 512:
        return {'ok': False, 'code': 'low_memory', 'message': 'Не хватает свободной памяти для проверки шлюза.'}
    with runtime.ProjectLock(root) as acquired, _pinned_directory(root / 'logs'):
        if not acquired or runtime.engine_processes(root):
            return {'ok': False, 'code': 'runtime_busy', 'message': 'Перед проверкой подключения штатно выключи Windows и шлюз.'}
        inspect_current(root)
        command = [str(root / PYTHON / 'python.exe'), '-X', 'utf8', '-I', '-S', '-B',
                   str(root / 'scripts/gateway_controller.py'), '--project', str(root)]
        command += ['--test-draft'] if draft is not None else ['--test-profile', view['profile_id']]
        process = subprocess.Popen(command, cwd=root, stdin=subprocess.PIPE if draft is not None else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW)
        expected = runtime.process_identity(process.pid)
        sent = threading.Event()
        writer = None
        if draft is not None:
            def send_draft():
                try:
                    process.stdin.write(draft)
                    process.stdin.flush()
                    sent.set()
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
            # Windows communicate() writes stdin synchronously before checking its timeout.
            writer = threading.Thread(target=send_draft, name='connection-test-draft', daemon=True)
            writer.start()
        try:
            process.wait(timeout=300)
        except subprocess.TimeoutExpired:
            return {'ok': False, 'code': 'test_pending',
                    'message': 'Проверка ещё не завершилась. Открой диагностику, чтобы увидеть состояние шлюза.',
                    'verified': False}
        if writer is not None:
            writer.join(timeout=1)
        state = _connection_test_state(root, expected, view)
        verified = bool(state and state.get('status') == 'exited' and process.returncode == 0 and state.get('connection_test_passed') is True
                        and (draft is None or sent.is_set())
                        and state.get('guest_shutdown') is True and state.get('carrier_removed') is True
                        and state.get('overlay_removed') is True
                        and not runtime.engine_processes(root))
        error = state.get('error') if state and isinstance(state.get('error'), str) else None
        code = 'connection_verified' if verified else error if error in CONNECTION_ERRORS else 'connection_failed'
        return {'ok': verified, 'code': code, 'advice': tip(code),
                'message': ('Черновик подключения проверен. Сохрани настройки, чтобы применить его при следующем запуске Windows.' if draft is not None else
                    'Подключение проверено. Оно применится при следующем запуске Windows.') if verified else
                    CONNECTION_ERRORS.get(error, 'Шлюз не подтвердил подключение. Открой диагностику.'),
                'profile_id': view['profile_id'], 'revision_id': view['revision_id'],
                'applied_revision_id': None, 'verified': verified}


def stop_runtime(root):
    process = subprocess.Popen([str(root / PYTHON / 'python.exe'), '-X', 'utf8', '-I', '-S', '-B',
        str(root / 'scripts/launch_runtime.py'), '--project', str(root), '--stop'], cwd=root,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', creationflags=subprocess.CREATE_NO_WINDOW)
    # The bridge owns the timeout and retains this operation while its pipes are drained.
    _stdout, _stderr = process.communicate()
    stopped = process.returncode == 0 and not runtime.engine_processes(root)
    return {'ok': stopped, 'code': 'stopped' if stopped else 'shutdown_not_confirmed',
            'message': 'Windows и шлюз выключены.' if stopped else
                'Штатное выключение не подтверждено. Windows и шлюз не останавливались принудительно. Открой «Проверка».'}


def repair_gateway(root):
    from gateway_package import repair_package, repair_cached
    from file_snapshot import locked_read
    import update_storage
    catalog = root / update_storage.CATALOG
    _plain(catalog)
    if catalog.exists():
        index_path, sha256, _ = update_storage.current_index(root)
        result = repair_cached(root, index_path, sha256)
        return {'ok': True, 'code': 'gateway_repaired', 'gateway_version': result['version'],
                'message': 'Шлюз восстановлен. Настройки подключений и данные Windows сохранены.'}
    missing = {'ok': False, 'code': 'package_missing',
               'message': 'Не найден пакет восстановления шлюза. Для восстановления нужен исходный ZIP этого выпуска. Данные Windows и подключений сохранены.'}
    if not (root / 'runtime').exists():
        return missing
    with _pinned_directory(root / 'runtime', create=False):
        catalog_path = root / 'runtime/gateway-recovery.json'
        _plain(catalog_path)
        package_path = root / 'runtime/gateway-recovery.zip'
        _plain(package_path)
        if not catalog_path.is_file() or not package_path.is_file():
            return missing
        with locked_read(catalog_path) as reader:
            catalog = json.loads(reader.read(8193))
        if (not isinstance(catalog, dict) or set(catalog) != {'schema', 'file', 'sha256'}
                or type(catalog['schema']) is not int or catalog['schema'] != 1
                or catalog['file'] != 'gateway-recovery.zip'):
            raise ValueError('Invalid gateway recovery catalog')
        result = repair_package(root, package_path, catalog['sha256'])
    return {'ok': True, 'code': 'gateway_repaired', 'gateway_version': result['version'],
            'message': 'Шлюз восстановлен. Настройки подключений и данные Windows сохранены.'}


PROFILE_ACTIONS = {
    'list-profiles': set(),
    'get-profile-view': {'profile_id'},
    'save-profile': {'profile_id', 'profile'},
    'select-profile': {'profile_id'},
    'delete-profile': {'profile_id'},
    'import-profile': {'uri', 'profile'},
    'export-profile': {'profile_id', 'destination', 'include_secrets'},
}


def read_request():
    body = sys.stdin.buffer.read(65537)
    if len(body) > 65536:
        raise ValueError('Request exceeds 64 KiB')

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Duplicate request field')
            result[key] = value
        return result

    try:
        value = json.loads(body, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError('Invalid JSON request') from None
    if not isinstance(value, dict):
        raise ValueError('Request object required')
    return value


def profile_action(root, action, request):
    if not isinstance(request, dict) or set(request) - PROFILE_ACTIONS[action]:
        raise ValueError('Unsupported request fields')
    store = ProfileStore(root / 'profiles')

    def public(view):
        # Only the session controller may later confirm application and connectivity.
        return view | {'state': 'pending' if view['selected'] else 'saved',
                       'applied_revision_id': None, 'verified': False,
                       'capabilities': {'tcp': True, 'udp': view['udp_supported']}}

    result = {'ok': True, 'schema': 1, 'code': 'saved'}
    if action == 'list-profiles':
        return result | {'profiles': [public(item) for item in store.list_profiles()],
                         'message': 'Подключения загружены.'}
    if action == 'get-profile-view':
        view = store.get_view(request['profile_id'])
        message = 'Настройки подключения загружены. Пароль не отображается.'
    elif action == 'save-profile':
        view = store.save(request['profile'], profile_id=request.get('profile_id'))
        message = 'Подключение сохранено. Работающий сеанс не изменён.'
    elif action == 'select-profile':
        view = store.select(request['profile_id'])
        message = 'Подключение выбрано для следующего запуска.'
    elif action == 'delete-profile':
        was_selected = store.delete(request['profile_id'])
        return result | {'code': 'deleted', 'was_selected': was_selected,
                         'message': 'Подключение удалено. Выбери другое для следующего запуска.' if was_selected
                         else 'Подключение удалено.'}
    elif action == 'import-profile':
        if ('uri' in request) == ('profile' in request):
            raise ValueError('Supply one connection link or exported profile')
        profile = import_profile_uri(request['uri']) if 'uri' in request else request['profile']
        view = store.save(profile)
        message = 'Подключение импортировано. Выбери его для следующего запуска.'
    elif action == 'export-profile':
        exported = store.export_to(request['profile_id'], request['destination'],
                                   include_secrets=request.get('include_secrets', False))
        return result | {'exported': exported, 'message': 'Подключение экспортировано.'}
    return result | {'profile': public(view), 'message': message}


def profile_error(error):
    if isinstance(error, StoreBusy):
        return 'Сейчас выполняется другое действие с подключениями. Повтори после его завершения.'
    if isinstance(error, SecretsUnavailable):
        return 'Пароль недоступен для этого пользователя Windows. Введи его заново в настройках подключения.'
    if isinstance(error, StoreError):
        if 'already exists' in str(error).lower():
            return 'Файл уже существует. Выбери новое имя для экспорта.'
        return 'Не удалось открыть или сохранить подключения. Проверь доступ к папке. Существующие данные сохранены.'
    messages = {
        'Hysteria2 authentication is required': 'Введи пароль Hysteria2.',
        'Port must be an integer between 1 and 65535': 'Порт должен быть числом от 1 до 65535.',
        'IPv6 endpoints are not supported in this version': 'В этой версии укажи адрес IPv4 или имя сервера.',
        'Invalid server name': 'Проверь имя сервера. Вводи адрес без протокола и пути.',
        'Invalid IPv4 address': 'Проверь адрес IPv4.',
        'Unsupported connection protocol': 'Выбери Hysteria2, SOCKS5, HTTP или HTTPS CONNECT.',
        'Enter credentials again when changing protocol or obfuscation':
            'При смене протокола или маскировки введи пароль заново.',
        'Request exceeds 64 KiB': 'Запрос слишком большой. Максимальный размер 64 КиБ.',
        'Profile does not exist': 'Подключение не найдено. Возможно, оно уже удалено.',
    }
    return messages.get(str(error),
        'Проверь поля подключения или формат импорта. Некорректные данные не сохранены.')


def _execute_action(args):
    try:
        root = args.root.resolve(strict=True)
        if args.action == 'verify-host':
            result = verify_host(root)
        elif args.action == 'test-profile':
            result = test_connection(root, read_request())
        elif args.action == 'stop':
            result = stop_runtime(root)
        elif args.action == 'recover-session':
            result = runtime.recover_session(root)
        elif args.action == 'force-stop':
            result = runtime.force_stop(root, read_request())
        elif args.action == 'repair-gateway':
            result = repair_gateway(root)
        elif args.action in PROFILE_ACTIONS:
            request = {} if args.action == 'list-profiles' else read_request()
            result = profile_action(root, args.action, request)
        elif args.action == 'collect-report':
            import bug_report
            request = read_request()
            try:
                diagnostics = preflight(root)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                diagnostics = None  # the package says the check did not run; the rest is still collected
            if diagnostics is not None:
                diagnostics['action_id'] = os.environ['POCKET_WINDOWS_ACTION_ID']
            result = {'ok': True, 'report': bug_report.collect(root, request, diagnostics),
                      'message': 'Отчёт собран.'}
            runtime.append_event(root, 'report', 'report_collected', report_id=result['report']['report_id'],
                                 bytes=result['report']['bytes'])
        elif args.action == 'show-desktop':
            result = show_desktop(root)
        elif args.action == 'status':
            result = runtime_status(root)
        elif args.action == 'diagnose':
            from package_integrity import verify_initial
            try:
                integrity = verify_initial(root)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                integrity = {'ok': False, 'code': 'package_damaged', 'detail': str(error),
                             'message': 'Файлы комплекта повреждены или распакованы не полностью.'}
            if integrity['ok'] or integrity.get('code') == 'busy':
                result = preflight(root) if integrity['ok'] else dict(integrity)
            else:
                result = mark_package_damaged(preflight(root))
            result['package_check'] = integrity
            result['action_id'] = os.environ['POCKET_WINDOWS_ACTION_ID']
            try:
                result['diagnostic_report'] = save_diagnostic_report(root, result)
            except (OSError, ValueError):
                result['diagnostic_report_error'] = 'Не удалось сохранить отчёт. Проверь доступ к папке программы.'
        elif args.action == 'get-settings':
            try:
                result = {'ok': True, 'settings': load_settings(root)}
            except ValueError:
                result = {'ok': True, 'settings': dict(DEFAULTS), 'recovery_required': True,
                          'message': 'Настройки повреждены. При сохранении исходный файл будет сохранён рядом.'}
            try:
                result.update(windows_preferences(root))
            except ValueError:
                result.update(windows_settings=dict(windows_settings.DEFAULTS), recovery_required=True,
                              message='Настройки разрешения повреждены. При сохранении исходный файл останется рядом.')
            try:
                result['viewer_settings'] = load_viewer_settings(root)
            except ValueError:
                result.update(viewer_settings=dict(VIEWER_DEFAULTS), recovery_required=True,
                              message='Настройки окна повреждены. При сохранении исходный файл останется рядом.')
            result['host'] = host_facts()
            try:
                result['file_settings'] = file_sharing.load_settings(root)
            except ValueError:
                result.update(file_settings=file_sharing.validate_settings({}), recovery_required=True,
                              message='Настройки файлов повреждены. При сохранении исходный файл останется рядом.')
        elif args.action == 'save-settings':
            result = {'ok': True, 'settings': save_settings(root, read_request()),
                      'message': 'Настройки сохранены для следующего запуска.'}
            result.update(windows_preferences(root))
            result['viewer_settings'] = load_viewer_settings(root)
            result['file_settings'] = file_sharing.load_settings(root)
        else:
            result = start(root)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        # Profile errors can quote a secret, so their raw text never leaves the process.
        private = args.action in PROFILE_ACTIONS or args.action == 'test-profile'
        result = {'ok': False, 'message': profile_error(error) if private else user_message(error, args.action)}
        if not private and result['message'] != str(error):
            result.update(code='internal_error', detail=str(error))
        if args.action == 'recover-session':
            result.update(code='recovery_refused', detail=str(error), message='Восстановление не подтверждено: Windows или служебные процессы ещё работают либо состояние файлов не удалось проверить. Ничего не остановлено. Проверь снова после завершения текущей операции.')
        elif args.action == 'force-stop':
            result.update(code='force_stop_refused', detail=str(error), message='Аварийное завершение не подтверждено. Сеанс мог измениться или служебные процессы ещё завершаются. Повтори проверку состояния; чужие процессы не останавливались.')
    result.setdefault('schema', 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--action', choices=['diagnose', 'status', 'verify-host', 'show-desktop', 'get-settings', 'save-settings', 'start', 'recover-session',
                                            'collect-report', 'stop', 'force-stop', 'test-profile', 'repair-gateway',
                                            *PROFILE_ACTIONS], required=True)
    args = parser.parse_args()
    previous = os.environ.get('POCKET_WINDOWS_ACTION_ID')
    action_id = previous if previous and re.fullmatch('[a-f0-9]{32}', previous) else uuid.uuid4().hex
    os.environ['POCKET_WINDOWS_ACTION_ID'] = action_id
    started, root = time.monotonic(), None
    try:
        try:
            root = args.root.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            pass
        logged = root is not None and args.action not in ('status', 'get-settings', 'list-profiles')
        if logged:
            runtime.append_event(root, 'backend', 'action_started', action=args.action)
        try:
            result = _execute_action(args)
            result['action_id'] = action_id
            if not result.get('ok') and not result.get('advice'):
                advice = tip(result.get('code', ''))
                if advice:
                    result['advice'] = advice
            print(json.dumps(result, ensure_ascii=True), flush=True)
            if logged:
                runtime.append_event(root, 'backend', 'action_finished', action=args.action, ok=bool(result.get('ok')),
                                     result_code=result.get('code'), duration_ms=int((time.monotonic() - started) * 1000))
            return 0 if result['ok'] else 1
        except Exception as error:
            if logged:
                runtime.append_event(root, 'backend', 'action_error', action=args.action, result_code=type(error).__name__)
            raise
    finally:
        if previous is None:
            os.environ.pop('POCKET_WINDOWS_ACTION_ID', None)
        else:
            os.environ['POCKET_WINDOWS_ACTION_ID'] = previous


if __name__ == '__main__':
    raise SystemExit(main())
