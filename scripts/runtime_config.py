"""Non-secret runtime settings; saved resource choices take precedence over host defaults."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path

# The one place that names the bundled runtime versions (the launcher's Bridge.PythonDir mirrors PYTHON).
PYTHON = 'runtime/python-3.12.14'
QEMU = 'runtime/qemu-11.1.0'
POWERSHELL = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'

# direct_ru: Russian sites go around the proxy (TCP to Russian addresses only, enforced inside the gateway).
DEFAULTS = {'schema': 1, 'work_memory_mib': 4096, 'gateway_memory_mib': 1024,
            'vcpus': 2, 'lan_port': 31861, 'direct_ru': True}
PUBLIC_DEFAULTS = {key: value for key, value in DEFAULTS.items()
                   if key not in ('work_memory_mib', 'gateway_memory_mib', 'vcpus')}
RANGES = {'work_memory_mib': (1024, 32768), 'gateway_memory_mib': (256, 4096),
          'vcpus': (1, 32), 'lan_port': (1024, 65535)}
VIEWER_DEFAULTS = {'schema': 1, 'start_fullscreen': False, 'remember_window': True, 'share_clipboard': True}
DISPLAY_UPDATE_MS = 16  # picture update period of the SDL window, ~62 Hz: the guest display never exceeds about 60


def host_resources():
    facts = {'ram_total_mib': 0, 'ram_available_mib': 0, 'logical_processors': os.cpu_count() or 2}
    if os.name != 'nt':
        return facts
    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('load', wintypes.DWORD),
                    *[(name, ctypes.c_ulonglong) for name in (
                        'total', 'available', 'page_total', 'page_available',
                        'virtual_total', 'virtual_available', 'extended_available')]]
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MemoryStatus)]
    kernel.GlobalMemoryStatusEx.restype = wintypes.BOOL
    if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        facts.update(ram_total_mib=memory.total // 1048576, ram_available_mib=memory.available // 1048576)
    return facts


def resource_defaults(host):
    total = host.get('ram_total_mib', 0)
    cpus = host.get('logical_processors', 2)
    return {'work_memory_mib': 8192 if total >= 24576 else 4096,
            'gateway_memory_mib': 512 if 0 < total <= 8192 else 1024,
            'vcpus': max(2, min(4, cpus // 2))}


def pick_lan_port(preferred):
    """The preferred port when nothing holds it, else a free one from the dynamic range: a second copy of the folder or another program may own 31861."""
    import random
    import socket
    for port in [preferred] + [random.randint(49152, 65535) for _ in range(30)]:
        with socket.socket() as probe:
            try:
                probe.bind(('127.0.0.1', port))  # without SO_REUSEADDR Windows refuses a held or reserved port
            except OSError:
                continue
        return port
    raise RuntimeError('No free local port for the Windows network')


def validate_viewer_settings(value):
    if not isinstance(value, dict) or set(value) - set(VIEWER_DEFAULTS):
        raise ValueError('Unknown viewer setting')
    result = VIEWER_DEFAULTS | value
    if type(result['schema']) is not int or result['schema'] != 1:
        raise ValueError('Unsupported viewer settings schema')
    if any(type(result[key]) is not bool for key in ('start_fullscreen', 'remember_window', 'share_clipboard')):
        raise ValueError('Boolean viewer settings required')
    return result


def load_viewer_settings(root):
    from file_snapshot import locked_read
    from profile_store import _pinned_directory, _plain

    folder = root / 'config'
    with _pinned_directory(root, create=False):
        if not folder.exists():
            return dict(VIEWER_DEFAULTS)
        with _pinned_directory(folder, create=False):
            path = folder / 'viewer.json'
            _plain(path)
            if not path.exists():
                return dict(VIEWER_DEFAULTS)
            with locked_read(path) as source:
                value = source.read(16385)
            if len(value) > 16384:
                raise ValueError('Viewer settings file is too large')
            return validate_viewer_settings(json.loads(value))


def load_settings(root, *, host=None):
    path = root / 'config/runtime.json'
    value = {}
    if path.exists():
        if path.stat().st_size > 64 * 1024:
            raise ValueError('Runtime settings file is too large')
        value = json.loads(path.read_text(encoding='utf-8'))
    settings = validate_settings(value)
    if any(key not in value for key in ('work_memory_mib', 'gateway_memory_mib', 'vcpus')):
        for key, initial in resource_defaults(host_resources() if host is None else host).items():
            if key not in value:
                settings[key] = initial
    return settings


def validate_settings(value):
    if not isinstance(value, dict):
        raise ValueError('Runtime settings object required')
    if set(value) - set(DEFAULTS):
        raise ValueError('Unknown runtime setting; profiles and secrets must be separate')
    result = DEFAULTS | value
    if type(result['schema']) is not int or result['schema'] != 1:
        raise ValueError('Unsupported runtime settings schema')
    for key, (low, high) in RANGES.items():
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError('Invalid runtime setting: ' + key)
    if type(result['direct_ru']) is not bool:
        raise ValueError('Invalid runtime setting: direct_ru')
    return result


def updater_work_name(value):
    import re
    return type(value) is str and re.fullmatch(r'(u-[a-f0-9]{16}|app-updater-[a-f0-9]{32})', value) is not None


def long_paths_enabled():
    if os.name != 'nt':
        return True
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\FileSystem') as key:
            value, kind = winreg.QueryValueEx(key, 'LongPathsEnabled')
            return kind == winreg.REG_DWORD and value == 1
    except OSError:
        return False
