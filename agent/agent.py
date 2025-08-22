import os
import sys
import asyncio
import json
import signal
import pty
import termios
import fcntl
import struct
import websockets
import psutil
import base64
import pathlib
import shutil
import requests
import subprocess
from datetime import datetime
import threading

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
    _playwright_ok = True
except Exception:
    _playwright_ok = False

# -------- Remote login assistant state --------
_login_thread = None
_login_running = False
_login_status = "idle"
_login_error = None
_login_screenshot = None

_email_event = threading.Event()
_otp_event = threading.Event()
_email_value = None
_otp_value = None
_email_submitted = False
_otp_submitted = False

def _set_login_status(status, error=None, screenshot=None):
    global _login_status, _login_error, _login_screenshot
    _login_status = status
    _login_error = error
    _login_screenshot = screenshot

def _wait_evt(evt, timeout_s):
    return evt.wait(timeout=timeout_s)

def _run_login_flow():
    global _login_running, _email_value, _otp_value
    try:
        if not _playwright_ok:
            _set_login_status("error", error="playwright_not_installed")
            return
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            try:
                _set_login_status("opening")
                page.goto("http://localhost:3000", timeout=120_000)

                _set_login_status("click_login")
                selectors = [
                    "button:has-text('Login')",
                    "button:has-text('Sign in')",
                    "button:has-text('Sign In')",
                    "text=Login",
                ]
                clicked = False
                for sel in selectors:
                    try:
                        btn = page.wait_for_selector(sel, timeout=5_000)
                        btn.click()
                        clicked = True
                        break
                    except Exception:
                        continue
                if not clicked:
                    raise RuntimeError("login_button_not_found")

                _set_login_status("waiting_email")
                if not _wait_evt(_email_event, 300):
                    _set_login_status("error", error="email_timeout")
                    return

                _set_login_status("fill_email")
                email_selectors = [
                    "input[type=email]",
                    "input[name=email]",
                    "input[autocomplete=email]",
                ]
                email_input = None
                for sel in email_selectors:
                    try:
                        email_input = page.wait_for_selector(sel, timeout=5_000)
                        break
                    except Exception:
                        continue
                if not email_input:
                    raise RuntimeError("email_input_not_found")
                email_input.fill((_email_value or "").strip())

                _set_login_status("click_continue")
                cont_selectors = [
                    "button:has-text('Continue')",
                    "button:has-text('Next')",
                    "text=Continue",
                ]
                cont_clicked = False
                for sel in cont_selectors:
                    try:
                        cont_btn = page.wait_for_selector(sel, timeout=5_000)
                        cont_btn.click()
                        cont_clicked = True
                        break
                    except Exception:
                        continue
                if not cont_clicked:
                    raise RuntimeError("continue_not_found")

                try:
                    screenshot = "/root/login_after_continue_web.png"
                    page.screenshot(path=screenshot, full_page=True)
                    _set_login_status("after_continue", screenshot=screenshot)
                except Exception:
                    pass

                try:
                    _set_login_status("maybe_click_send_code")
                    send_selectors = [
                        "button:has-text('Send code')",
                        "button:has-text('Send Code')",
                        "button:has-text('Send email')",
                        "button:has-text('Send Email')",
                        "text=Send code",
                        "text=Send Email",
                        "button:has-text('Resend code')",
                        "button:has-text('Resend Code')",
                    ]
                    for sel in send_selectors:
                        btn = page.query_selector(sel)
                        if btn:
                            btn.click()
                            break
                except Exception:
                    pass

                _set_login_status("waiting_for_code_screen")
                try:
                    page.wait_for_selector("text=Enter verification code", timeout=90_000)
                except PlaywrightTimeoutError:
                    screenshot = "/root/login_magic_link_web.png"
                    page.screenshot(path=screenshot, full_page=True)
                    _set_login_status("magic_link", screenshot=screenshot)
                    return

                _set_login_status("waiting_otp")
                if not _wait_evt(_otp_event, 300):
                    _set_login_status("error", error="otp_timeout")
                    return

                _set_login_status("fill_otp")
                otp_selectors = [
                    "input[inputmode=numeric]",
                    "input[autocomplete='one-time-code']",
                    "input[type=tel]",
                ]
                otp_input = None
                for sel in otp_selectors:
                    try:
                        otp_input = page.wait_for_selector(sel, timeout=5_000)
                        break
                    except Exception:
                        continue
                if not otp_input:
                    raise RuntimeError("otp_input_not_found")
                otp_input.type((_otp_value or "").strip(), delay=50)
                page.keyboard.press("Enter")

                try:
                    _set_login_status("waiting_success")
                    page.wait_for_selector("text=/successfully logged in|dashboard|Logout/i", timeout=120_000)
                    screenshot = "/root/final_login_success_web.png"
                    page.screenshot(path=screenshot, full_page=True)
                    _set_login_status("success", screenshot=screenshot)
                except PlaywrightTimeoutError as e:
                    screenshot = "/root/login_failed_web.png"
                    page.screenshot(path=screenshot, full_page=True)
                    _set_login_status("failed", error=str(e), screenshot=screenshot)
            except Exception as e:
                screenshot = "/root/login_error_web.png"
                try:
                    page.screenshot(path=screenshot, full_page=True)
                except Exception:
                    pass
                _set_login_status("error", error=str(e), screenshot=screenshot)
            finally:
                context.close()
                browser.close()
    finally:
        _login_running = False


MANAGER_URL = os.getenv("MANAGER_URL") or "http://localhost:8080"
AGENT_NAME = os.getenv("AGENT_NAME") or os.uname().nodename
AGENT_REG_KEY = os.getenv("AGENT_REG_KEY") or "changeme"


def _http_to_ws(url: str) -> str:
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return url


async def run_agent():
    ws_url = _http_to_ws(MANAGER_URL) + "/ws/agent"
    while True:
        try:
            async with websockets.connect(ws_url, max_size=2**22) as ws:
                hello = {"kind": "hello", "key": AGENT_REG_KEY, "name": AGENT_NAME}
                await ws.send(json.dumps(hello))
                # Active PTYs: pty_id -> master_fd
                loop = asyncio.get_running_loop()
                active = {}

                def set_pty_size(fd: int, rows: int, cols: int) -> None:
                    try:
                        size = struct.pack('HHHH', rows, cols, 0, 0)
                        fcntl.ioctl(fd, termios.TIOCSWINSZ, size)
                    except Exception:
                        pass

                async def handle_ws_msg(msg: str):
                    try:
                        data = json.loads(msg)
                    except Exception:
                        return
                    kind = data.get('kind')
                    # ---- Remote file manager, exec, IP/VPN RPCs ----
                    if kind in (
                        'fm_list','fm_read','fm_write','fm_mkdir','fm_delete','fm_rename','fm_move','exec',
                        'public_ip','vpn_status','vpn_on','vpn_off','vpn_set_config'
                    ):
                        req_id = data.get('req_id')
                        # helper: check path within allowed roots
                        roots = ['/root', '/home/ubuntu']
                        def in_roots(path: str) -> bool:
                            try:
                                rp = os.path.realpath(path)
                                for r in roots:
                                    if os.path.commonpath([rp, r]) == r:
                                        return True
                            except Exception:
                                pass
                            return False
                        # fm_list
                        if kind == 'fm_list':
                            base = data.get('path') or '/root'
                            base = base if os.path.isabs(base) else os.path.join('/root', base)
                            base = os.path.realpath(base)
                            from datetime import datetime
                            import stat as statmod
                            if not in_roots(base):
                                await ws.send(json.dumps({'req_id': req_id, 'error': 'path_out_of_root'}))
                                return
                            def entry_info(pth: str):
                                try:
                                    st = os.lstat(pth)
                                    is_dir = os.path.isdir(pth)
                                    size = None if is_dir else st.st_size
                                    mtime = datetime.fromtimestamp(st.st_mtime).isoformat(timespec='seconds')
                                    mode = statmod.filemode(st.st_mode)
                                    return {'name': os.path.basename(pth) or '/', 'path': pth, 'is_dir': is_dir, 'size': size, 'mtime': mtime, 'mode': mode}
                                except Exception as e:
                                    return {'name': os.path.basename(pth) or '/', 'path': pth, 'is_dir': False, 'error': str(e)}
                            out = {'path': base, 'entries': []}
                            try:
                                if os.path.isdir(base):
                                    entries = [entry_info(os.path.join(base, name)) for name in os.listdir(base)]
                                    entries.sort(key=lambda e: (not e.get('is_dir', False), e.get('name','').lower()))
                                    out['entries'] = entries
                                else:
                                    out['info'] = entry_info(base)
                                # breadcrumb
                                crumbs = []
                                cur = base
                                while in_roots(cur):
                                    crumbs.append({'name': os.path.basename(cur) or '/', 'path': cur})
                                    parent = os.path.dirname(cur)
                                    if parent == cur:
                                        break
                                    cur = parent
                                out['breadcrumb'] = list(reversed(crumbs))
                                await ws.send(json.dumps({'req_id': req_id, 'data': out}))
                            except PermissionError:
                                await ws.send(json.dumps({'req_id': req_id, 'error': 'permission_denied'}))
                            return
                        # fm_read
                        if kind == 'fm_read':
                            path = data.get('path')
                            if not in_roots(path or ''):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            try:
                                with open(path, 'rb') as f:
                                    b = f.read()
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'data_b64': base64.b64encode(b).decode('ascii')}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # fm_write
                        if kind == 'fm_write':
                            path = data.get('path')
                            if not in_roots(path or ''):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            b64 = data.get('data_b64','')
                            try:
                                b = base64.b64decode(b64)
                                os.makedirs(os.path.dirname(path), exist_ok=True)
                                with open(path, 'wb') as f:
                                    f.write(b)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # fm_mkdir
                        if kind == 'fm_mkdir':
                            base = data.get('path')
                            name = data.get('name')
                            target = os.path.join(base or '/root', name or '')
                            if not in_roots(target):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            try:
                                os.makedirs(target, exist_ok=False)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # fm_delete
                        if kind == 'fm_delete':
                            path = data.get('path')
                            if not in_roots(path or ''):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            try:
                                if os.path.isdir(path) and not os.path.islink(path):
                                    shutil.rmtree(path)
                                else:
                                    os.remove(path)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # fm_rename
                        if kind == 'fm_rename':
                            path = data.get('path')
                            new_name = data.get('new_name')
                            new_path = os.path.join(os.path.dirname(path or ''), new_name or '')
                            if not in_roots(path or '') or not in_roots(new_path):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            try:
                                os.rename(path, new_path)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # fm_move
                        if kind == 'fm_move':
                            srcs = data.get('srcs') or []
                            dest_dir = data.get('dest_dir')
                            if not in_roots(dest_dir or ''):
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'path_out_of_root'}))
                                return
                            try:
                                for s in srcs:
                                    if not in_roots(s or ''):
                                        raise RuntimeError('path_out_of_root')
                                    shutil.move(s, os.path.join(dest_dir, os.path.basename(s)))
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # exec
                        if kind == 'exec':
                            cmd = data.get('cmd')
                            try:
                                p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=300)
                                await ws.send(json.dumps({'req_id': req_id, 'stdout': p.stdout, 'stderr': p.stderr, 'code': p.returncode}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'error': str(e)}))
                            return
                        # public_ip
                        if kind == 'public_ip':
                            try:
                                ip = requests.get('https://api.ipify.org', timeout=10).text.strip()
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'ip': ip}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        # vpn status
                        if kind == 'vpn_status':
                            try:
                                r = subprocess.run('ip link show wg0', shell=True, capture_output=True, text=True)
                                on = (r.returncode == 0)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'on': on}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        if kind == 'vpn_on':
                            try:
                                subprocess.run(['wg-quick','up','wg0'], check=True)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        if kind == 'vpn_off':
                            try:
                                subprocess.run(['wg-quick','down','wg0'], check=True)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                        if kind == 'vpn_set_config':
                            try:
                                cfg = data.get('config','')
                                os.makedirs('/etc/wireguard', exist_ok=True)
                                with open('/etc/wireguard/wg0.conf','w') as f:
                                    f.write(cfg)
                                os.chmod('/etc/wireguard/wg0.conf', 0o600)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                            except Exception as e:
                                await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                    # ---- Gensyn controls & remote login ----
                    if kind in ('gensyn_status','gensyn_start','gensyn_stop','peer_info','login_start','login_email','login_otp','login_status','login_shot'):
                        req_id = data.get('req_id')
                        RL_DIR = '/root/rl-swarm'
                        LOG_PATH = '/root/rl-swarm/logs/swarm_launcher.log'
                        try:
                            if kind == 'gensyn_status':
                                # screen status
                                try:
                                    r = subprocess.run('screen -ls', shell=True, capture_output=True, text=True)
                                    running = 'gensyn' in r.stdout
                                except Exception:
                                    running = False
                                # api check
                                api_alive = False
                                try:
                                    res = requests.get('http://localhost:3000', timeout=3)
                                    api_alive = (res.status_code == 200)
                                except Exception:
                                    pass
                                # log status
                                joining = None; starting = None; last_ts = None
                                try:
                                    if os.path.exists(LOG_PATH):
                                        with open(LOG_PATH,'r') as f:
                                            lines = f.readlines()[-100:]
                                        for line in reversed(lines):
                                            if '] - ' in line:
                                                try:
                                                    ts_str = line.split(']')[0][1:]
                                                    ts = datetime.strptime(ts_str.split(',')[0], '%Y-%m-%d %H:%M:%S')
                                                    msg = line.split('] - ',1)[-1].strip()
                                                    if last_ts is None:
                                                        last_ts = ts.isoformat(timespec='seconds')
                                                    if (joining is None) and ('Joining round' in msg):
                                                        joining = msg
                                                    if (starting is None) and ('Starting round' in msg):
                                                        starting = msg
                                                except Exception:
                                                    continue
                                except Exception:
                                    pass
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'running': running, 'api_alive': api_alive, 'last_activity': last_ts, 'joining': joining, 'starting': starting}))
                                return
                            if kind == 'gensyn_start':
                                # default: non-fresh start; restore login data if available
                                cmd = (
                                    "cd /root/rl-swarm && "
                                    "screen -dmS gensyn bash -c 'python3 -m venv .venv && source .venv/bin/activate && ./run_rl_swarm.sh'"
                                )
                                subprocess.run(cmd, shell=True, check=True)
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                                return
                            if kind == 'gensyn_stop':
                                try:
                                    subprocess.run('screen -S gensyn -X quit', shell=True, check=True)
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                                except Exception as e:
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                                return
                            if kind == 'peer_info':
                                # discover latest training log name to determine peer name
                                def discover_peer_name() -> str | None:
                                    try:
                                        import glob
                                        log_dir = '/root/rl-swarm/logs'
                                        log_files = glob.glob(f"{log_dir}/training_*.log")
                                        if not log_files:
                                            return None
                                        log_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                                        fname = os.path.basename(log_files[0])
                                        if fname.startswith('training_') and fname.endswith('.log'):
                                            return fname[len('training_'):-len('.log')].replace('_',' ')
                                    except Exception:
                                        return None
                                    return None
                                peer_name = discover_peer_name()
                                if not peer_name:
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'peer_not_found'}))
                                    return
                                try:
                                    from urllib.parse import quote_plus
                                    api_url = f"https://dashboard.gensyn.ai/api/v1/peer?name={quote_plus(peer_name)}"
                                    r = requests.get(api_url, timeout=10)
                                    if r.status_code != 200:
                                        await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'peer_api_error'}))
                                        return
                                    d = r.json()
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'peer_name': peer_name, 'peerId': d.get('peerId'), 'reward': d.get('reward'), 'score': d.get('score'), 'online': d.get('online', False), 'rewardTimestamp': d.get('rewardTimestamp'), 'scoreTimestamp': d.get('scoreTimestamp')}))
                                except Exception as e:
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                                return
                            if kind == 'login_start':
                                if not _login_running:
                                    # reset events
                                    _email_event.clear(); _otp_event.clear()
                                    _email_value = None; _otp_value = None
                                    _email_submitted = False; _otp_submitted = False
                                    _set_login_status('starting')
                                    def _launch():
                                        global _login_running
                                        _login_running = True
                                        _run_login_flow()
                                    t = threading.Thread(target=_launch, daemon=True)
                                    t.start()
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                                return
                            if kind == 'login_email':
                                _email_value = data.get('email')
                                _email_submitted = True
                                _email_event.set()
                                _set_login_status('email_submitted')
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                                return
                            if kind == 'login_otp':
                                _otp_value = data.get('otp')
                                _otp_submitted = True
                                _otp_event.set()
                                _set_login_status('otp_submitted')
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True}))
                                return
                            if kind == 'login_status':
                                data_out = {
                                    'running': _login_running,
                                    'status': _login_status,
                                    'error': _login_error,
                                    'screenshot': _login_screenshot,
                                    'email': _email_value,
                                    'email_submitted': _email_submitted,
                                    'otp_submitted': _otp_submitted,
                                }
                                await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'data': data_out}))
                                return
                            if kind == 'login_shot':
                                path = _login_screenshot
                                try:
                                    if path and os.path.exists(path):
                                        with open(path, 'rb') as f:
                                            b = f.read()
                                        await ws.send(json.dumps({'req_id': req_id, 'ok': True, 'data_b64': base64.b64encode(b).decode('ascii')}))
                                    else:
                                        await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': 'no_screenshot'}))
                                except Exception as e:
                                    await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                                return
                        except Exception as e:
                            await ws.send(json.dumps({'req_id': req_id, 'ok': False, 'error': str(e)}))
                            return
                    if kind == 'spawn_pty':
                        pty_id = data.get('pty_id')
                        cols = int(data.get('cols') or 80)
                        rows = int(data.get('rows') or 24)
                        pid, master_fd = pty.fork()
                        if pid == 0:
                            try:
                                os.environ.setdefault('TERM', 'xterm-256color')
                                shell = os.environ.get('SHELL', '/bin/bash')
                                os.execvp(shell, [shell, '-l'])
                            except Exception:
                                os._exit(1)
                        set_pty_size(master_fd, rows, cols)

                        def on_readable():
                            try:
                                out = os.read(master_fd, 1024)
                                if not out:
                                    return
                                asyncio.ensure_future(ws.send(json.dumps({'kind':'pty_output','pty_id': pty_id, 'data': out.decode('utf-8','ignore')})))
                            except Exception:
                                pass

                        loop.add_reader(master_fd, on_readable)
                        active[pty_id] = master_fd
                    elif kind == 'pty_input':
                        pty_id = data.get('pty_id')
                        text = data.get('data','')
                        fd = active.get(pty_id)
                        if fd is not None:
                            try:
                                os.write(fd, text.encode('utf-8','ignore'))
                            except Exception:
                                pass
                    elif kind == 'pty_resize':
                        pty_id = data.get('pty_id')
                        cols = int(data.get('cols') or 80)
                        rows = int(data.get('rows') or 24)
                        fd = active.get(pty_id)
                        if fd is not None:
                            set_pty_size(fd, rows, cols)
                    elif kind == 'pty_kill':
                        pty_id = data.get('pty_id')
                        fd = active.pop(pty_id, None)
                        if fd is not None:
                            try:
                                loop.remove_reader(fd)
                            except Exception:
                                pass
                            try:
                                os.close(fd)
                            except Exception:
                                pass
                            await ws.send(json.dumps({'kind': 'pty_exit', 'pty_id': pty_id}))

                while True:
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=30)
                        await handle_ws_msg(msg)
                    except asyncio.TimeoutError:
                        # periodic metrics push
                        try:
                            mem = psutil.virtual_memory()
                            cpu = psutil.cpu_percent(interval=None)
                            await ws.send(json.dumps({ 'kind': 'metrics', 'metrics': { 'cpu': f"{cpu}%", 'mem': f"{mem.percent}%" } }))
                        except Exception:
                            pass
                        await ws.send("ping")
        except Exception:
            await asyncio.sleep(3)


def main():
    try:
        asyncio.run(run_agent())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()


