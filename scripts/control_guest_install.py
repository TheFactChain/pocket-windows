"""Agent CLI for the two owned QEMU guests. QMP is stdio, never a TCP listener."""
import argparse
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import secrets
import subprocess
import sys
import threading
import time
import uuid
sys.path.insert(0,str(Path(__file__).resolve().parent))
from runtime_config import QEMU
from runtime_network_plan import arguments as network_arguments
from collections import deque
from runtime_logs import start_capped_drain, CappedWriter
from runtime_config import load_settings, load_viewer_settings, DISPLAY_UPDATE_MS
import launch_runtime as runtime
import windows_guest_settings as windows_settings
import windows_hardware
import host_file_sharing as file_sharing

ENGINE_SHA256 = '93b16a220fdc7b6125ecd63758fa8cd45f0ec8329359ad27aa796325445f7738'

def sha(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()

def work_reset_proof(root, report, events, exit_code):
    if type(exit_code) is not int or exit_code != 0:
        return None
    if not any(event.get('event') == 'SHUTDOWN' and event.get('data', {}).get('guest') is True
               and event.get('data', {}).get('reason') == 'guest-reset'
               and type(event.get('generation')) is int and event['generation'] == report['generation'] for event in events):
        return None
    identity=report['process']
    if runtime.same_identity(identity, runtime.process_identity(identity['pid'])):
        return None
    return {'generation':report['generation'],'process':identity,'exit_code':0,'reason':'guest-reset','gone':True}


def work_stop_requested(directory, nonce, controller):
    path=directory/'stop-session.json'
    if not path.exists():
        return False
    marker=runtime.read_json(path)
    if (set(marker) != {'session_nonce','controller'} or marker['session_nonce'] != nonce
            or not runtime.same_identity(controller,marker['controller'])):
        raise RuntimeError('Windows stop marker does not match this controller session')
    return True


parser=argparse.ArgumentParser()
parser.add_argument('--project',required=True)
parser.add_argument('--guest',choices=['work-install','work-resume','work-boot','gateway-install','gateway-boot'],required=True)
parser.add_argument('--gateway-stage',action='store_true',help='Attach the verified read-only gateway delivery; initially no NIC')
parser.add_argument('--network',choices=['none','isolated-lan','gateway'],default='none')
parser.add_argument('--work-test-media',action='store_true')
args=parser.parse_args()
root=Path(args.project).resolve(strict=True)
settings=load_settings(root)
if args.guest != 'work-boot':
    assert ctypes.windll.shell32.IsUserAnAdmin(), 'Use the authorized administrator CLI; no automatic elevation.'
engine=root/ QEMU / 'qemu-system-x86_64.exe'
assert sha(engine)==ENGINE_SHA256
work=args.guest.startswith('work-')
install=args.guest.endswith('-install')
assert not args.gateway_stage or args.guest=='gateway-boot'
assert not args.gateway_stage or args.network=='none'
assert args.network=='none' or (not install and args.guest in ['work-boot','gateway-boot'])
assert not args.work_test_media or (args.guest=='work-boot' and args.network=='isolated-lan')
disk=root/('images/workvm-empty.qcow2' if work else 'images/gateway-empty.qcow2')
if install:
    expected='eaa46320059414ffe5fa8941b16a68db96d78d7c4a36c8c5e20f020e40e825e1' if work else 'ded3a0fd54d8a86852317ee1b5d4dbcf4832bd628fcc60bdcef0a3db33c15caa'
    assert sha(disk)==expected,'Refusing to install over a non-empty/changed guest disk.'
stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
output=root/'logs'/('guest-'+args.guest+'-'+stamp)
output.mkdir(parents=True,exist_ok=False)
arguments=['-name','WindowsClaude-'+args.guest,'-machine','q35' if work else 'pc','-accel','whpx','-cpu',windows_hardware.CPU_MODEL if work else 'Westmere','-smp',str(settings['vcpus']),'-m',str(settings['work_memory_mib'] if work else settings['gateway_memory_mib']),'-L',QEMU + '/share','-nic','none','-display','sdl,gl=off','-vga','std','-serial','none','-parallel','none','-monitor','none','-qmp','stdio']
if work:
    arguments += windows_hardware.arguments()
    firmware=root/'state/workvm-vars.fd'
    if not firmware.exists():
        original=root/ QEMU / 'share/edk2-i386-vars.fd'
        with firmware.open('xb') as file:file.write(original.read_bytes())
    arguments+=['-drive','if=pflash,unit=0,format=raw,readonly=on,file=' + QEMU + '/share/edk2-x86_64-code.fd','-drive','if=pflash,unit=1,format=raw,file=state/workvm-vars.fd','-drive','if=ide,index=0,format=qcow2,discard=unmap,file=images/workvm-empty.qcow2']
    if install or args.guest=='work-resume':
        iso=root/'build/tiny11-normal-26300.9457-ru-RU-20261019T223332091Z/tiny11-packonly-20261019T231246022Z.iso'
        assert sha(iso)=='cad59a1a6303b8a89ac18f9353e1cff44212f5836c83473a345dfe7e199d7743'
        control=root/'state/install-control/windows-answer.img'
        if install:assert sha(control)=='a79d8fb7bf7a32f05b766b0d7e418ad1579be51805a77567d1f47fc2db19ec8f'
        arguments+=['-cdrom',str(iso.relative_to(root)),'-boot','once=d,order=c,strict=on' if install else 'order=c,strict=on','-device','qemu-xhci,id=xhci','-drive','if=none,id=answers,format=raw,file=state/install-control/windows-answer.img','-device','usb-storage,drive=answers,removable=on']
    else:arguments+=['-boot','order=c,strict=on']
else:
    arguments+=['-drive','if=virtio,format=qcow2,file=images/gateway-empty.qcow2']
    if install:
        assert (root/'state/install-control/debian-initrd.gz').is_file()
        arguments+=['-cdrom','downloads/debian-13.7.0-amd64-netinst.iso','-kernel','state/install-control/debian-vmlinuz','-initrd','state/install-control/debian-initrd.gz','-append','auto=true priority=critical preseed/file=/preseed.cfg netcfg/enable=false locale=en_US.UTF-8 keyboard-configuration/xkb-keymap=us --- quiet','-boot','order=c,strict=on']
    else:arguments+=['-boot','order=c,strict=on']
assert arguments[arguments.index('-nic')+1]=='none'
assert not any(x in arguments for x in ['-netdev','-net','-virtfs','-fsdev','-vnc','-spice'])
lan_port=settings['lan_port']
if args.network!='none':
    if args.guest == 'work-boot':
        gateway = runtime.discover_guests(root).get('gateway')
        assert gateway and runtime.gateway_ready(root, gateway), 'Gateway connection must be freshly verified before Windows starts'
        lan_port = runtime.read_json(Path(gateway['state'])).get('lan_port', lan_port)  # the gateway picked a free port for this session
    else:
        accepted=json.loads((root/'state/gateway-network-accepted.json').read_text(encoding='utf-8'))
        assert accepted['native_tests_passed'] and accepted['wan_bypass_packets']==0
    assert args.network==('isolated-lan' if work else 'gateway')
    arguments+=network_arguments('work' if work else 'gateway',output.relative_to(root).as_posix(),lan_port=lan_port)
if args.work_test_media:
    media=root/'state/windows-network-test.img'
    prepared=json.loads((root/'logs/windows-network-test-media.json').read_text(encoding='utf-8'))
    assert sha(media)==prepared['sha256']
    arguments+=['-device','qemu-xhci,id=wctestusb','-drive','if=none,id=wctest,format=raw,file=state/windows-network-test.img',
                '-device','usb-storage,drive=wctest,bus=wctestusb.0,removable=on']
if args.gateway_stage:
    manifest=json.loads((root/'logs/gateway-delivery-prepared.json').read_text())
    delivery=root/'private/gohost-user1/gateway-delivery.tar'
    assert manifest['delivery_relative_path']=='private/gohost-user1/gateway-delivery.tar'
    assert sha(delivery)==manifest['archive_sha256']
    arguments[arguments.index('if=virtio,format=qcow2,file=images/gateway-empty.qcow2')]='if=none,id=wcroot,format=qcow2,file=images/gateway-empty.qcow2'
    arguments+=['-device','virtio-blk-pci,drive=wcroot,bootindex=1']
    arguments[arguments.index('-serial')+1]='file:'+str((output/'stage-serial.log').relative_to(root)).replace('\\','/')
    arguments+=['-drive','if=none,id=wcdelivery,format=raw,readonly=on,file=private/gohost-user1/gateway-delivery.tar',
                '-device','virtio-blk-pci,drive=wcdelivery,serial=WCDELIVERY']
elif not work:
    arguments[arguments.index('-serial')+1]='file:'+(output/'runtime-serial.log').relative_to(root).as_posix()
env=runtime.qemu_environment(root)
# A fullscreen guest must not minimise itself when the pointer goes to another monitor.
env['SDL_VIDEO_MINIMIZE_ON_FOCUS_LOSS']='0'
work_reboot_session = args.guest == 'work-boot' and args.network == 'isolated-lan'
normal_runtime = work_reboot_session and not args.work_test_media
session_nonce=uuid.uuid4().hex if work_reboot_session else None
files_session = None
clipboard = clipboard_port = None
clipboard_state = {'status': 'off', 'code': 'CLIPBOARD_OFF', 'last_transfer_utc': None}
pointer_thread = threading.Thread()  # replaced once Windows runs; not started yet
display_settings = None
if normal_runtime:
    viewer_settings = load_viewer_settings(root)
    # The monitor under the cursor only sizes and places the window; Windows keeps one standard size.
    try:
        host_display = windows_settings.host_display()
    except OSError:
        host_display = None
    display_settings = windows_settings.load_settings(root)
    medium = output / 'display-settings'
    medium.mkdir()
    windows_settings.write_settings(medium, display_settings, session_nonce)
    arguments += windows_settings.media_arguments(medium.relative_to(root).as_posix())
    # QEMU's SDL front end retitles its window from the vCPU thread when the guest switches the
    # pointer between the PS/2 mouse and the tablet; that SendMessage deadlocks with the UI thread
    # waiting for the QEMU lock. Without the PS/2 controller the pointer only ever becomes the
    # absolute tablet (handled by parking the window below); the keyboard moves to USB.
    arguments[arguments.index('-machine') + 1] = 'q35,i8042=off'
    arguments += ['-device', 'usb-tablet,id=wcabspointer,bus=wcsettingsusb.0',
                  '-device', 'usb-kbd,id=wckeyboard,bus=wcsettingsusb.0']
    arguments += windows_settings.vga_arguments(display_settings)
    arguments += ['-chardev', 'ringbuf,id=wcdisplay,size=8192']
    arguments[arguments.index('-serial') + 1] = 'chardev:wcdisplay'
    if viewer_settings.get('share_clipboard', False):
        import clipboard_bridge
    env['WCP_REFRESH_MS'] = str(DISPLAY_UPDATE_MS)  # read by the patched SDL engine
    # SDL's close button otherwise cuts guest power without an ACPI shutdown.
    arguments[arguments.index('-display') + 1] = ('sdl,gl=off,window-close=off'
        + (',full-screen=on' if viewer_settings['start_fullscreen'] else ''))
    setup = root / 'state/display-setup'
    if setup.exists():
        from profile_store import _plain
        _plain(setup)
        for name in ('SETUP.JSN', 'GUESTSET.EXE', 'RUNSETUP.CMD'):
            path = setup / name
            _plain(path)
            if not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError('Invalid display setup medium')
        arguments += windows_settings.media_arguments('state/display-setup', 'WCPSETUP')
generation=1
previous_generations=[]
controller_identity=runtime.process_identity(os.getpid())
if work_reboot_session:
    arguments.append('-no-reboot')
stderr_writer = CappedWriter(output/'stderr.txt') if work_reboot_session else None
stderr = subprocess.PIPE if work_reboot_session else (output/'stderr.txt').open('w',encoding='utf-8')
if args.guest == 'work-boot' and args.network == 'isolated-lan':
    assert runtime.gateway_ready(root, gateway), 'Gateway stopped or changed before Windows startup'


def work_startup_info():
    if not normal_runtime:
        return None
    startup = subprocess.STARTUPINFO()
    startup.dwFlags = subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0  # Keep the first SDL window hidden until its product icon is assigned.
    return startup


def spawn_generation():
    global process, report, stderr_drain, inbox, qmp_events, qmp_reader, sequence
    if '-S' not in arguments:
        arguments.append('-S')
    if work_reboot_session:
        while True:
            with runtime.work_session_lock(output):
                if work_stop_requested(output,session_nonce,controller_identity):
                    return False
                if runtime.gateway_ready(root,gateway):
                    process=subprocess.Popen([str(engine),*arguments],cwd=root,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=stderr,text=True,encoding='utf-8',creationflags=subprocess.CREATE_NO_WINDOW,startupinfo=work_startup_info())
                    break
                if generation == 1:
                    raise RuntimeError('The original gateway is not verified for Windows startup')
            if not runtime.record_live(root,gateway) or not runtime.controller_live(root,gateway):
                raise RuntimeError('The original gateway controller was lost; Windows was not restarted')
            time.sleep(.5)
    else:
        process=subprocess.Popen([str(engine),*arguments],cwd=root,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=stderr,text=True,encoding='utf-8',creationflags=subprocess.CREATE_NO_WINDOW,startupinfo=work_startup_info())
    stderr_drain=start_capped_drain(process.stderr.buffer,stderr_writer) if work_reboot_session else None
    report={'normal_runtime':normal_runtime,'schema':1,'process':runtime.process_identity(process.pid),
        'controller':controller_identity,'started_utc':datetime.now(timezone.utc).isoformat(),
        'guest':args.guest,'pid':process.pid,'arguments':arguments,'network':args.network,
        'host_network_changed':False,'credentials_created':False,'captures':[],'status':'starting'}
    if work_reboot_session:
        report.update(session_nonce=session_nonce,generation=generation,previous_generations=list(previous_generations))
    if display_settings is not None:
        report['windows_display'] = {'status': 'pending', 'requested': display_settings}
    if files_session is not None:
        report['host_files'] = dict(files_session.public, generation=generation)
        files_session.last_receipt_at = None
        files_session.first_receipt_at = None
        files_session.receipt_started_at = time.monotonic()
    if normal_runtime:
        report['clipboard'] = dict(clipboard.public() if clipboard is not None else clipboard_state)
    report['writers']=[report['process'],report['controller']]
    report['telemetry']=runtime.CONTROLLER_TELEMETRY
    inbox=queue.Queue();qmp_events=deque(maxlen=64);sequence=0
    save()
    runtime.controller_event(output,'generation_started',generation=report.get('generation'),qemu_pid=process.pid)
    qmp_reader=threading.Thread(target=read_qmp,daemon=True)
    qmp_reader.start()
    return True

def save():
    report['observed_utc']=datetime.now(timezone.utc).isoformat()
    runtime.atomic_json(output/'state.json', report)
    print(json.dumps({'state':str(output/'state.json'),'pid':process.pid,'status':report['status']}),flush=True)
    runtime.note_controller_status(output,report)
controls=queue.Queue()
def read_qmp():
    try:
        for line in process.stdout:
            try:
                message=json.loads(line)
                if 'event' in message:
                    allowed={'reason','device','node-name','operation','action','nospace','error','guest','offset'}
                    event={'observed_utc':datetime.now(timezone.utc).isoformat(),'event':message['event'],'data':{k:v for k,v in message.get('data',{}).items() if k in allowed}}
                    stamp=message.get('timestamp',{})
                    if isinstance(stamp,dict) and isinstance(stamp.get('seconds'),int) and isinstance(stamp.get('microseconds'),int):
                        # QEMU's own time of the event, kept apart from when the host read it; an odd value never loses the event.
                        try:event['qemu_utc']=datetime.fromtimestamp(stamp['seconds']+stamp['microseconds']/1e6,timezone.utc).isoformat()
                        except (OverflowError,OSError,ValueError):event['qemu_utc']=None
                    if work_reboot_session:
                        event['generation']=report['generation']
                    event['data']={key: value[:512] if isinstance(value,str) else value for key,value in event['data'].items()}
                    qmp_events.append(event)
                    runtime.atomic_json(output/'qmp-events.json', list(qmp_events))
                    runtime.record_qmp_event(output,event)
                    if normal_runtime and message['event'] == 'SHUTDOWN':
                        clear_work_taskbar()
                else:
                    inbox.put(message)
            except Exception as error:
                runtime.controller_error('qmp_bad_lines',error) # one bad line or failed side effect must not stop the reader
    finally:
        inbox.put({'eof':True}) # always wake command(), or every later call waits its full timeout
def read_controls():
    for line in sys.stdin:
        try:controls.put(json.loads(line))
        except ValueError:print('{"error":"Invalid control JSON"}',flush=True)
threading.Thread(target=read_controls,daemon=True).start()
def command(name,parameters=None):
    global sequence
    sequence+=1;payload={'execute':name,'id':sequence}
    if parameters:payload['arguments']=parameters
    process.stdin.write(json.dumps(payload)+'\n');process.stdin.flush()
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        msg=inbox.get(timeout=max(.01,deadline-time.monotonic()))
        if msg.get('id')==sequence:
            if 'error' in msg:raise RuntimeError('QMP '+name+': '+json.dumps(msg['error']))
            return msg.get('return')
        if msg.get('eof'):raise RuntimeError('QEMU exited before QMP response')
    raise TimeoutError(name)
def capture(label):
    path=output/(label+'.png')
    # QEMU's monitor file writer needs an ASCII relative path on this Windows build.
    try:command('screendump',{'filename':path.relative_to(root).as_posix(),'format':'png'})
    except RuntimeError as error:
        report.setdefault('capture_errors',[]).append(str(error));save();return
    report['captures'].append({'path':str(path),'elapsed':round(time.monotonic()-begin,2),'sha256':sha(path)})
    save()
    print(json.dumps({'capture':str(path)}),flush=True)


def read_display_receipt():
    global display_buffer
    try:
        data = command('ringbuf-read', {'device': 'wcdisplay', 'size': 4096, 'format': 'utf8'})
        if report.get('status') == 'control-unavailable-guest-running':
            current = command('query-status')
            if not isinstance(current, dict) or current.get('status') not in ('running', 'paused'):
                raise ValueError('Guest status is not confirmed')
            report['status'] = current['status']
            save()
        if not isinstance(data, str):
            raise ValueError('Invalid display channel')
        display_buffer += data
        if len(display_buffer) > 8192:
            raise ValueError('Display response is too large')
        while '\n' in display_buffer:
            line, display_buffer = display_buffer.split('\n', 1)
            if not line.strip().startswith('{'):
                continue  # firmware and boot text share COM1 with the receipt; only a JSON line is an answer
            receipt = windows_settings.validate_receipt(line.strip(), display_settings, session_nonce)
            report['windows_display'] = {'status': 'applied' if receipt['success'] else 'failed',
                                         'receipt': receipt, 'generation': generation, 'requested': display_settings}
            save()
    except (OSError, ValueError, RuntimeError, TimeoutError, queue.Empty) as error:
        if isinstance(error, (OSError, TimeoutError, queue.Empty)):
            report['status'] = 'control-unavailable-guest-running'
        display_buffer = ''
        report['windows_display'] = {'status': 'unconfirmed', 'requested': display_settings}
        save()


def protect_work_window():
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetSystemMenu.argtypes = [wintypes.HWND, wintypes.BOOL]
    user.GetSystemMenu.restype = wintypes.HMENU
    user.EnableMenuItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
    user.DrawMenuBar.argtypes = [wintypes.HWND]
    found = []
    def visit(window, unused):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if pid.value == process.pid:
            menu = user.GetSystemMenu(window, False)
            if menu:
                user.EnableMenuItem(menu, 0xF060, 1)  # Gray SC_CLOSE; Stop uses the controller's ACPI action.
                user.DrawMenuBar(window)
                found.append(window)
        return True
    user.EnumWindows(callback_type(visit), 0)
    return bool(found)


def place_work_window(work_area):
    """Centre the window once on the monitor it was sized for (physical pixels; async, never blocks).
    Returns True when a restored, non-maximized window was moved, so a still-minimized one is retried."""
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    previous = user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    moved = []
    try:
        def visit(window, unused):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if pid.value == process.pid and user.IsWindowVisible(window) and not user.IsIconic(window) and not user.IsZoomed(window):
                outer = wintypes.RECT()
                if not user.GetWindowRect(window, ctypes.byref(outer)):
                    return True
                left, top, right, bottom = work_area
                x = left + max(0, (right - left - (outer.right - outer.left)) // 2)
                y = top + max(0, (bottom - top - (outer.bottom - outer.top)) // 2)
                if (outer.left, outer.top) != (x, y):
                    if not user.SetWindowPos(window, None, x, y, 0, 0, 0x0001 | 0x0004 | 0x0010 | 0x4000):
                        return True
                    if not user.GetWindowRect(window, ctypes.byref(outer)):
                        return True
                # A monitor transfer can queue SDL's fit before final centring.
                if ((outer.left, outer.top) == (x, y)
                        and outer.right - outer.left <= right - left
                        and outer.bottom - outer.top <= bottom - top):
                    moved.append(window)
            return True
        user.EnumWindows(callback_type(visit), 0)
    finally:
        if previous:
            user.SetThreadDpiAwarenessContext(ctypes.c_void_p(previous))
    return bool(moved)


WINDOW_TITLE = 'Pocket Windows'
branding_icons = {}


def prepare_taskbar_icon(directory):
    import base64
    import struct
    import tempfile
    import window_branding
    from profile_store import _pinned_directory, _plain
    frames = [(size, base64.b64decode(data)) for size, data in sorted(window_branding.FRAMES.items())]
    offset = 6 + 16 * len(frames)
    data = bytearray(struct.pack('<HHH', 0, 1, len(frames)))
    for size, frame in frames:
        data += struct.pack('<BBBBHHII', size % 256, size % 256, 0, 0, 1, 32, len(frame), offset)
        offset += len(frame)
    data += b''.join(frame for size, frame in frames)
    path = directory / 'window-icon.ico'
    with _pinned_directory(directory, create=False):
        _plain(path)
        if not path.exists() or path.read_bytes() != data:
            with tempfile.TemporaryDirectory(prefix='window-icon-', dir=directory) as temporary:
                prepared = Path(temporary) / 'window.ico'
                prepared.write_bytes(data)
                _plain(path)
                os.replace(prepared, path)
    return path


def set_taskbar_identity(window, root, icon, *, clear=False):
    """Give the Shell its own icon and relaunch target before the SDL window is shown."""
    from ctypes import wintypes
    class Key(ctypes.Structure):
        _fields_ = [('format', ctypes.c_ubyte * 16), ('pid', wintypes.DWORD)]
    class Variant(ctypes.Structure):
        _fields_ = [('vt', wintypes.USHORT), ('reserved', wintypes.USHORT * 3),
                    ('pointer', ctypes.c_void_p), ('tail', ctypes.c_void_p)]
    def guid(value):
        return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)
    def checked(result):
        if result < 0:
            raise OSError(f'Window taskbar properties: HRESULT 0x{result & 0xffffffff:08x}')
    shell, ole = ctypes.WinDLL('shell32'), ctypes.WinDLL('ole32')
    shell.SHGetPropertyStoreForWindow.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    initialized = ole.CoInitializeEx(None, 2)
    if initialized != -2147417850:  # RPC_E_CHANGED_MODE: the caller already initialized COM.
        checked(initialized)
    store = ctypes.c_void_p()
    try:
        checked(shell.SHGetPropertyStoreForWindow(window,
            ctypes.byref(guid('886d8eeb-8cf2-4446-8d02-cdba1dbdcf99')), ctypes.byref(store)))
        vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(Key), ctypes.POINTER(Variant))(vtable[6])
        release = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtable[2])
        try:
            app_id = 'PocketWindows.Desktop.' + hashlib.sha256(os.path.normcase(str(root)).encode('utf-8')).hexdigest()[:16]
            fmt = guid('9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3')
            # The ID comes last so Explorer sees a complete group; each portable copy stays separate.
            for number, text in ((2, f'"{root / "Launcher.exe"}"'), (3, str(icon) + ',0'),
                                 (4, WINDOW_TITLE), (5, app_id)):
                value = Variant()
                if not clear:
                    buffer = ctypes.create_unicode_buffer(text)
                    value.vt = 31  # VT_LPWSTR; SetValue copies this borrowed string.
                    value.pointer = ctypes.cast(buffer, ctypes.c_void_p).value
                checked(set_value(store, ctypes.byref(Key(fmt, number)), ctypes.byref(value)))
            return app_id
        finally:
            release(store)
    finally:
        if initialized >= 0:
            ole.CoUninitialize()


def clear_work_taskbar():
    from ctypes import wintypes
    window = report.get('window_taskbar_window')
    if not window:
        return
    user = ctypes.WinDLL('user32')
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    owner = wintypes.DWORD()
    user.GetWindowThreadProcessId(window, ctypes.byref(owner))
    if owner.value != process.pid:
        report['window_taskbar_cleanup'] = 'window-already-closed'
        return
    try:
        set_taskbar_identity(window, root, taskbar_icon, clear=True)
        report['window_taskbar_cleanup'] = 'cleared'
    except OSError as error:
        report['window_taskbar_cleanup'] = str(error)


def brand_work_window():
    """Give QEMU's window the product icon and name from outside, without touching the engine. Every message goes through
    SendMessageTimeout, so a busy SDL thread costs at most a short wait; SDL may restore its own caption, so this repeats."""
    import base64
    import window_branding
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPVOID,
                                         wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user.CreateIconFromResourceEx.argtypes = [ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
                                              ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user.CreateIconFromResourceEx.restype = wintypes.HANDLE
    if not branding_icons:
        for role, metric in (('small', 49), ('big', 11)):  # SM_CXSMICON, SM_CXICON
            wanted = user.GetSystemMetrics(metric)
            size = min(window_branding.FRAMES, key=lambda frame: (abs(frame - wanted), frame))
            data = base64.b64decode(window_branding.FRAMES[size])
            branding_icons[role] = user.CreateIconFromResourceEx(data, len(data), True, 0x00030000, size, size, 0)
    found = []
    def visit(window, unused):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if pid.value == process.pid:
            kind = ctypes.create_unicode_buffer(64)
            user.GetClassNameW(window, kind, len(kind))
            if kind.value == 'SDL_app':
                found.append(window)
        return True
    user.EnumWindows(callback_type(visit), 0)
    result = ctypes.c_size_t()
    for window in found:
        if not report.get('window_icon_set'):
            try:
                report['window_taskbar_id'] = set_taskbar_identity(window, root, taskbar_icon)
                report['window_taskbar_window'] = int(window)
            except OSError:
                return False
            for kind, role in ((0, 'small'), (1, 'big')):
                if not branding_icons.get(role) or not user.SendMessageTimeoutW(window, 0x0080, kind, branding_icons[role], 0x0002, 200, ctypes.byref(result)):  # WM_SETICON
                    return False
            report['window_icon_set'] = True
        title = ctypes.create_unicode_buffer(256)
        user.GetWindowTextW(window, title, 256)
        if title.value != WINDOW_TITLE:
            if not user.SendMessageTimeoutW(window, 0x000C, 0, ctypes.cast(ctypes.c_wchar_p(WINDOW_TITLE), wintypes.LPVOID), 0x0002, 200, ctypes.byref(result)):  # WM_SETTEXT
                return False
    return bool(found)


def release_pointer_in_fullscreen():
    """SDL confines the pointer to its window when the guest goes fullscreen. Let it leave, so the second monitor stays
    reachable and the desktop behaves like this very PC. Only a borderless window of the guest is affected."""
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user.GetClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
    user.ClipCursor.argtypes = [ctypes.POINTER(wintypes.RECT)]
    user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    while 'process' in globals() and process.poll() is None:
        try:
            window = user.GetForegroundWindow()
            pid = wintypes.DWORD()
            if window:
                user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if window and pid.value == process.pid and user.GetWindowLongPtrW(window, -16) & 0x00C00000 != 0x00C00000:
                clip = wintypes.RECT()
                left, top = user.GetSystemMetrics(76), user.GetSystemMetrics(77)  # virtual desktop origin
                width, height = user.GetSystemMetrics(78), user.GetSystemMetrics(79)
                if (user.GetClipCursor(ctypes.byref(clip)) and (clip.left > left or clip.top > top
                        or clip.right < left + width or clip.bottom < top + height)):
                    user.ClipCursor(None)
        except OSError:
            pass
        time.sleep(0.05)


def show_work_window(command_code):
    """ShowWindowAsync never waits for QEMU's UI thread. 7 = minimized without focus, 9 = restore."""
    if not brand_work_window():
        return False
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    found = []
    def visit(window, unused):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(window, ctypes.byref(pid))
        if pid.value == process.pid:
            kind = ctypes.create_unicode_buffer(64)
            user.GetClassNameW(window, kind, len(kind))
            if kind.value == 'SDL_app' and user.ShowWindowAsync(window, command_code):
                found.append(window)
        return True
    user.EnumWindows(callback_type(visit), 0)
    return bool(found)


def pointer_settled():
    """True once the guest has switched QEMU to the absolute USB tablet (it never switches back)."""
    return any(isinstance(mouse, dict) and mouse.get('absolute') is True and mouse.get('current') is True
               for mouse in command('query-mice') or [])


def observe_work_window():
    """Read physical geometry only. SDL owns sizing from its actual DisplaySurface, not the requested mode."""
    from ctypes import wintypes
    user = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
                                         wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    previous = user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    try:
        windows = []
        def visit(window, unused):
            pid = wintypes.DWORD()
            user.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if pid.value == process.pid and user.IsWindowVisible(window):
                windows.append(window)
            return True
        user.EnumWindows(callback_type(visit), 0)
        for window in windows:
            result = ctypes.c_size_t()
            if not user.SendMessageTimeoutW(window, 0, 0, None, 0x0002, 200, ctypes.byref(result)):
                continue
            style = user.GetWindowLongPtrW(window, -16)
            if style & 0x00C00000 != 0x00C00000 or user.IsIconic(window) or user.IsZoomed(window) or report.get('window_parked') is True:
                continue
            client, outer = wintypes.RECT(), wintypes.RECT()
            if not user.GetClientRect(window, ctypes.byref(client)) or not user.GetWindowRect(window, ctypes.byref(outer)):
                continue
            display = windows_settings.host_display(window)
            fits = (0 < outer.right - outer.left <= display['work'][0]
                    and 0 < outer.bottom - outer.top <= display['work'][1])
            geometry = {'owner': 'qemu-sdl', 'window': int(window), 'monitor': list(display['monitor']),
                        'client': [client.right, client.bottom],
                        'outer': [outer.left, outer.top, outer.right, outer.bottom], 'fits_work_area': fits}
            if report.get('window_geometry') != geometry:
                report['window_geometry'] = geometry
                save()
            return fits
        return False
    finally:
        if previous:
            user.SetThreadDpiAwarenessContext(ctypes.c_void_p(previous))


def read_file_receipt():
    global files_buffer
    state = report['host_files']
    recovery = {key: files_session.public[key] for key in ('recovery_required', 'recovery_log_failed',
                'recovery_channel_failed', 'recovery_log', 'recovery_latest') if key in files_session.public}
    if any(state.get(key) != value for key, value in recovery.items()):
        state.update(recovery)
        save()
    if not files_session.healthy():
        code = 'RECOVERY_CHANNEL_FAILED' if files_session.public.get('recovery_channel_failed') else 'FILE_SERVER_STOPPED'
        if state['status'] != 'failed' or state.get('code') != code:
            state.update(status='failed', code=code)
            save()
        return
    if files_session.medium is None:
        return
    try:
        data = command('ringbuf-read', {'device': 'wcfilesreceipt', 'size': 16384, 'format': 'utf8'})
        if not isinstance(data, str) or len(files_buffer) + len(data) > 32768:
            raise ValueError('Invalid file-sharing channel')
        files_buffer += data
        while '\n' in files_buffer:
            line, files_buffer = files_buffer.split('\n', 1)
            receipt = file_sharing.validate_receipt(line.strip(), files_session.config)
            if receipt['code'] != file_sharing.LINK_REQUEST and getattr(files_session, 'first_receipt_at', None) is None:
                files_session.first_receipt_at = time.monotonic()
            if receipt['schema'] == 2:
                if receipt['serial'] <= state.get('last_serial', 0):
                    continue
                state['last_serial'] = receipt['serial']
                files_session.last_receipt_at = time.monotonic()
                state['confirmed_utc'] = datetime.now(timezone.utc).isoformat()
            if receipt['code'] == file_sharing.LINK_REQUEST and files_session.network:
                # The guest has a static, gateway-free address on this NIC; only now may Windows see it.
                command('set_link', {'name': 'wcfilesnic', 'up': True})
                state.update(status='connecting' if state['share_count'] else files_session.public['status'], link='up', receipt=receipt)
            else:
                state.update(status=(('partial' if state.get('unavailable') else 'ready') if state['share_count'] else files_session.public['status'])
                             if receipt['success'] else 'failed', code=receipt['code'], receipt=receipt)
                first = getattr(files_session, 'first_receipt_at', None)
                if (receipt['schema'] == 1 and first is not None and time.monotonic() - first > 12
                        and state['share_count']):
                    state.update(status='unconfirmed', code='GUEST_STATUS_STALE')
            save()
        seen = getattr(files_session, 'last_receipt_at', None)
        if seen is None:
            seen = getattr(files_session, 'first_receipt_at', None)
        started = getattr(files_session, 'receipt_started_at', None)
        expired = seen is not None and time.monotonic() - seen > 12
        missing = seen is None and started is not None and time.monotonic() - started > 120
        if (expired or missing) and state['share_count']:
            if state['status'] != 'unconfirmed' or state.get('code') != 'GUEST_STATUS_STALE':
                state.update(status='unconfirmed', code='GUEST_STATUS_STALE')
                save()
    except (OSError, ValueError, RuntimeError, TimeoutError, queue.Empty) as error:
        files_buffer = ''
        # Count read failures in the saved state, so a lost receipt is visible later.
        state.update(receipt_errors=state.get('receipt_errors', 0) + 1, last_receipt_error=type(error).__name__)
        if state['status'] != 'unconfirmed':
            state['status'] = 'unconfirmed'
            save()


def read_clipboard_status():
    state = dict(clipboard.public() if clipboard is not None else clipboard_state)
    files = report.get('host_files', {})
    receipt = files.get('receipt', {})
    guest = receipt.get('clipboard', {})
    if state['status'] in ('ready', 'waiting', 'connecting') and guest.get('status') in ('failed', 'unconfirmed'):
        state.update(status=guest['status'], code='GUEST_' + guest['code'])
    seen = getattr(files_session, 'last_receipt_at', None)
    if seen is None:
        seen = getattr(files_session, 'first_receipt_at', None)
    started = getattr(files_session, 'receipt_started_at', None)
    if state['status'] in ('ready', 'waiting', 'connecting') and seen is not None and time.monotonic() - seen > 12:
        state.update(status='unconfirmed', code='GUEST_STATUS_STALE')
    if state['status'] in ('ready', 'waiting', 'connecting') and seen is None and started is not None and time.monotonic() - started > 120:
        state.update(status='unconfirmed', code='GUEST_STATUS_MISSING')
    if report.get('clipboard') != state:
        report['clipboard'] = state
        save()


def handle_control(control):
    action=None
    try:
        if not isinstance(control,dict):raise ValueError('Control message must be an object')
        action=control.get('action')
        if action=='capture':capture('manual-'+str(len(report['captures'])))
        elif action=='status':report['qmp_status']=command('query-status');save()
        elif action=='diagnose':
            report['qmp_status']=command('query-status');report['current_blocks']=command('query-block');report['block_statistics']=command('query-blockstats');save()
        elif action=='input-status':
            report['input_devices']=command('query-mice');report['pci_devices']=command('query-pci');save()
        elif action=='gateway-nics':
            assert args.gateway_stage and not work and report['network']=='none'
            assert 'WC_FIREWALL_READY' in (output/'stage-serial.log').read_text(encoding='utf-8',errors='replace')
            try:
                command('netdev_add',{'type':'stream','id':'wclan','server':True,'addr':{'type':'inet','host':'127.0.0.1','port':str(settings['lan_port']),'numeric':True,'ipv4':True,'ipv6':False}})
                command('netdev_add',{'type':'user','id':'wcwan','ipv6':False,'net':'10.0.2.0/24','host':'10.0.2.2'})
                command('device_add',{'driver':'virtio-net-pci','id':'wcnicwan','netdev':'wcwan','mac':'52:54:00:77:00:01'})
                command('device_add',{'driver':'virtio-net-pci','id':'wcniclan','netdev':'wclan','mac':'52:54:00:77:00:02'})
                report['network']='gateway-LAN-loopback-stream-and-user-NAT';report['network_filters']=command('query-rx-filter')
            except RuntimeError as error:
                report['network']='partial-gateway-hotplug';report['network_error']=str(error)
            save()
        elif action in ('gateway-wan-off','gateway-wan-on'):
            assert not work and report['network']!='none'
            command('set_link',{'name':'wcnicwan','up':action=='gateway-wan-on'});save()
        elif action=='powerdown':
            if work_reboot_session:
                with runtime.work_session_lock(output):
                    runtime.atomic_json(output/'stop-session.json',{'session_nonce':session_nonce,'controller':controller_identity})
                report['stop_requested']=True
            if process.poll() is None:
                command('system_powerdown')
            report['acpi_powerdown_requested_utc']=datetime.now(timezone.utc).isoformat();save()
        elif action=='keys':
            keys=control['keys'];assert all(isinstance(k,str) and len(k)<20 for k in keys)
            command('send-key',{'keys':[{'type':'qcode','data':k} for k in keys],'hold-time':100})
        elif action=='sequence':
            for step in control['steps']:
                command('send-key',{'keys':[{'type':'qcode','data':k} for k in step['keys']],'hold-time':80})
                time.sleep(min(2,max(.12,step.get('delay',.15))))
        elif action=='pause':command('stop');report['status']='paused';save()
        elif action=='resume':command('cont');report['status']='running';save()
        else:raise ValueError('Unsupported controller action')
    except Exception as error:
        if isinstance(error, (OSError, TimeoutError, queue.Empty)):
            report['status'] = 'control-unavailable-guest-running'
        report.setdefault('control_errors',[]).append({'action':str(action)[:64],'error':(type(error).__name__+': '+str(error))[:512]})
        report['control_errors']=report['control_errors'][-64:]
        save()

try:
    if normal_runtime:
        taskbar_icon = prepare_taskbar_icon(root / 'state')
        if viewer_settings.get('share_clipboard', False):
            try:
                clipboard = clipboard_bridge.Bridge(0, secrets.token_hex(16), clipboard_bridge.WindowsClipboard())
                clipboard.start()
                clipboard_port = clipboard.port
            except (OSError, ValueError, RuntimeError):
                if clipboard is not None:
                    clipboard.stop()
                clipboard = None
                clipboard_state = {'status': 'failed', 'code': 'CLIPBOARD_START_FAILED', 'last_transfer_utc': None}
        files_session = file_sharing.Session(root, session_nonce, clipboard_port=clipboard_port,
                                             clipboard_nonce=clipboard.nonce if clipboard is not None else None)
        arguments += files_session.arguments
        # SDL's DirectSound driver avoids slow retries when no capture endpoint exists.
        env['SDL_AUDIODRIVER'] = 'directsound'
        # Append after the existing devices so their PCI addresses stay stable.
        arguments += ['-audiodev', 'sdl,id=wcaudio,in.voices=1,out.voices=1',
                      '-device', 'intel-hda,id=wcsound',
                      '-device', 'hda-micro,id=wcaudioout,bus=wcsound.0,audiodev=wcaudio']
    while True:
        if not spawn_generation():
            report.update(status='exited',stop_requested=True)
            save()
            break
        begin=time.monotonic()
        resume_attempted=False
        try:
            greeting=inbox.get(timeout=15);assert 'QMP' in greeting,'Missing QMP greeting'
            command('qmp_capabilities')
            initial_state=command('query-status')
            if not isinstance(initial_state,dict) or initial_state.get('running') is not False or initial_state.get('status') not in ('prelaunch','paused'):
                resume_attempted=True  # Unexpected runstate cannot be treated as a safely unstarted guest.
                raise RuntimeError('Windows did not start paused; network setup refused')
            report['qemu_version']=greeting['QMP']['version']
            report['input_devices']=command('query-mice')
            report['blocks']=command('query-block');report['network_filters']=command('query-rx-filter')
            if args.network=='none':assert report['network_filters']==[],'Unexpected NIC'
            if files_session is not None and files_session.network:
                # Unplugged until the guest helper confirms static setup, so Windows never takes
                # a DHCP default route or DNS from the restricted file network.
                try:
                    command('set_link',{'name':'wcfilesnic','up':False})
                    report['host_files']['link']='down'
                except (RuntimeError,TimeoutError,queue.Empty):
                    report['host_files'].update(status='failed',code='LINK_CONTROL_FAILED',link='unknown')
                    raise
            if normal_runtime:
                # QEMU's SDL grabs the mouse and retitles its window from the vCPU thread when the guest
                # first enables the tablet with the host cursor over the window; that SendMessage deadlocks
                # with the UI thread. A minimized window never has the cursor, so keep it parked until then.
                report['window_parked']=show_work_window(7)
            resume_attempted=True  # A timed-out cont may already have started the guest.
            command('cont');report['status']='running';save()
            if normal_runtime and not pointer_thread.is_alive():
                pointer_thread = threading.Thread(target=release_pointer_in_fullscreen, name='pointer-release', daemon=True)
                pointer_thread.start()
            # Capture only on explicit request, so a user's local password entry is never polled.
            targets=iter([]);target=next(targets,None)
            display_buffer = ''
            files_buffer = ''
            display_poll = time.monotonic() + 5
            protected_window = False
            while process.poll() is None:
                if normal_runtime and not protected_window:
                    protected_window = protect_work_window()
                if normal_runtime and report.get('window_parked') is False:
                    report['window_parked'] = show_work_window(7)  # The SDL window appeared after cont.
                if report.get('window_parked') is True and time.monotonic() >= display_poll:
                    try:
                        settled = pointer_settled() or time.monotonic() - begin >= 240
                    except (RuntimeError, TimeoutError, queue.Empty):
                        settled = False
                    if settled and show_work_window(9):
                        report['window_parked'] = 'released'
                        save()
                if normal_runtime and time.monotonic() >= display_poll:
                    if display_settings is not None:
                        read_display_receipt()
                        if time.monotonic() - begin >= 120 and report['windows_display']['status'] == 'pending':
                            report['windows_display'] = {'status': 'unconfirmed', 'requested': display_settings}
                            save()
                    display_poll = time.monotonic() + 3
                    if files_session is not None:
                        read_file_receipt()
                    read_clipboard_status()
                    try:
                        window_ready = observe_work_window()
                        brand_work_window()
                    except OSError:
                        window_ready = False
                    # SDL sizes the window; the controller only centres it once.
                    if (report.get('window_parked') == 'released' and not report.get('window_placed') and window_ready
                            and host_display and host_display.get('monitor')):
                        try:
                            report['window_placed'] = place_work_window(host_display['monitor'])
                            if report['window_placed']:
                                save()
                        except OSError:
                            report['window_placed'] = False
                if target is not None and time.monotonic()-begin>=target:
                    capture('boot-'+str(target))
                    if work and install and target==2:
                        command('send-key',{'keys':[{'type':'qcode','data':'spc'}],'hold-time':100})
                        report['dvd_boot_key_sent']=True;save()
                    target=next(targets,None)
                for control_file in output.glob('control-*.json'):
                    try:controls.put(json.loads(control_file.read_text(encoding='utf-8')));control_file.unlink()
                    except (ValueError,OSError):pass
                try:control=controls.get(timeout=.2)
                except queue.Empty:continue
                handle_control(control)
            process.wait(timeout=15)
        except Exception as error:
            report['error']=type(error).__name__+': '+str(error)
        finally:
            if not resume_attempted and process.poll() is None:
                # This owned -S process has never received cont and cannot have guest writes.
                try:
                    command('quit')
                    process.wait(timeout=15)
                except (RuntimeError,TimeoutError,queue.Empty,OSError,subprocess.TimeoutExpired):
                    process.terminate()
                    process.wait(timeout=15)
            if process.poll() is None:
                report['status']='control-unavailable-guest-running'
                try:save()
                except OSError:pass
                # Keep stdio and the process alive until the guest shuts down itself.
                # Controller errors must never turn into a hard power cut of its disk.
                process.wait()
            qmp_reader.join(timeout=2)
            if qmp_reader.is_alive():
                report['error']='Previous QMP reader has not settled; Windows retained'
            if stderr_drain:
                stderr_drain.close()
            if not qmp_reader.is_alive():
                for pipe in (process.stdin, process.stdout):
                    try:
                        pipe.close()
                    except OSError:
                        pass  # The exited guest's pipe must not prevent its terminal state from being saved.
            reset=work_reset_proof(root,report,list(qmp_events),process.returncode) if work_reboot_session and not report.get('error') else None
            if (work_reboot_session and not reset and not report.get('error') and not any(
                    event.get('event') == 'SHUTDOWN' and event.get('data',{}).get('guest') is True
                    and event.get('data',{}).get('reason') == 'guest-shutdown'
                    and event.get('generation') == generation for event in qmp_events)):
                report['error']='Windows exit reason was not confirmed; gateway retained'
            report['status']='restarting' if reset else 'exited'
            report['exit_code']=process.returncode
            if reset:
                report['reset_proof']=reset
            save()
            runtime.controller_event(output,'generation_ended',generation=report.get('generation'),
                                     result='reset' if reset else 'exited',exit_code=process.returncode,message=report.get('error'))
        if not reset:
            break
        # The old QEMU exited itself; the lifecycle lock serializes Stop with the next spawn.
        time.sleep(.5)
        if work_stop_requested(output,session_nonce,controller_identity):
            report.update(status='exited',stop_requested=True)
            save()
            break
        if generation >= 64:
            report.update(status='exited',error='Windows reboot safety limit reached; gateway retained')
            save()
            break
        previous_generations.append(reset)
        generation+=1
except Exception:
    if (work_reboot_session and 'report' in globals() and 'reset_proof' in report
            and process.pid == report['pid'] and process.poll() is not None):
        report.update(status='exited',error='Windows restart failed; gateway retained')
        save()
    raise
finally:
    if clipboard is not None:
        clipboard.stop()
    if files_session is not None:
        files_session.close(guest_stopped='process' not in globals() or process.poll() is not None)
    if stderr_writer:
        stderr_writer.close()
    elif stderr != subprocess.PIPE:
        stderr.close()
if report.get('error') or process.returncode:raise SystemExit(1)
