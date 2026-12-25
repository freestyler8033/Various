import atexit
import base64
import csv
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from ctypes import POINTER, Structure, WinDLL, byref, c_uint, sizeof
from ctypes.wintypes import DWORD, HWND
from datetime import datetime

MODEL = "xingchi/gpt-6.3-astra"
INTERVAL = 60          # пауза между проверками в секундах
MAX_ATTEMPTS = 3        # сколько запросов к модели делает opencode до обрыва
CHECK_TIMEOUT = 60      # общий таймаут одной проверки (сек)
SERVER_TIMEOUT = 60     # сколько ждать запуска opencode serve (сек)
LOG_FILE = "api_monitor.csv"
SESSION_FILE = "api_monitor_session.txt"  # ID постоянной сессии
SESSION_TITLE = "api-monitor"

# --- Win32 FlashWindowEx ---
FLASHW_CAPTION = 1
FLASHW_TRAY = 2
FLASHW_ALL = FLASHW_CAPTION | FLASHW_TRAY
FLASHW_TIMERNOFG = 12


class FLASHWINFO(Structure):
    _fields_ = [
        ("cbSize", c_uint),
        ("hwnd", HWND),
        ("dwFlags", DWORD),
        ("uCount", c_uint),
        ("dwTimeout", DWORD),
    ]


def flash_taskbar():
    """Мигает окном консоли на панели задач, пока оно не получит фокус."""
    if os.name != "nt":
        return
    user32 = WinDLL("user32", use_last_error=True)
    kernel32 = WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.restype = HWND
    hwnd = kernel32.GetConsoleWindow()
    user32.IsWindowVisible.argtypes = [HWND]
    if not hwnd or not user32.IsWindowVisible(hwnd):
        # В Windows Terminal GetConsoleWindow указывает на скрытое окно.
        if sys.stdout.isatty():
            print('\a', end='', flush=True)
            return 'BEL (зависит от настроек терминала)'
        return 'нет видимой консоли'
    user32.FlashWindowEx.argtypes = [POINTER(FLASHWINFO)]
    info = FLASHWINFO(
        cbSize=sizeof(FLASHWINFO),
        hwnd=hwnd,
        dwFlags=FLASHW_ALL | FLASHW_TIMERNOFG,
        uCount=0xFFFFFFFF,
        dwTimeout=0,
    )
    user32.FlashWindowEx(byref(info))
    return 'FlashWindowEx'


def send_sticky_toast(
    title: str,
    message: str,
    tag: str = "opencode_available",
    group: str = "api_monitor",
):
    """Заменяет тост с тем же Tag+Group (без дублей) и использует scenario=reminder."""
    if os.name != "nt":
        return
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$title = $env:TOAST_TITLE
$msg = $env:TOAST_MSG
$tag = $env:TOAST_TAG
$group = $env:TOAST_GROUP

[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null

$appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'

$xmlStr = @"
<toast scenario="reminder">
  <visual>
    <binding template="ToastGeneric">
      <text></text>
      <text></text>
    </binding>
  </visual>
</toast>
"@

$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($xmlStr)
$texts = $xml.GetElementsByTagName("text")
$texts.Item(0).AppendChild($xml.CreateTextNode($title)) | Out-Null
$texts.Item(1).AppendChild($xml.CreateTextNode($msg)) | Out-Null

$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
try {
    [Windows.UI.Notifications.ToastNotificationManager]::History.Remove($tag, $group, $appId)
} catch {}

$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = $tag
$toast.Group = $group
$notifier.Show($toast)
"""
    env = os.environ.copy()
    env["TOAST_TITLE"] = title
    env["TOAST_MSG"] = message
    env["TOAST_TAG"] = tag
    env["TOAST_GROUP"] = group
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        env=env,
        capture_output=True,
        timeout=15,
        check=True,
    )


def notify(title, message):
    try:
        print('Панель задач:', flash_taskbar())
    except Exception as e:
        print('Ошибка мигания:', e)
    try:
        send_sticky_toast(title, message)
    except Exception as e:
        print('Ошибка уведомления Windows:', e)


def kill_tree(p):
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(p.pid)],
            capture_output=True,
        )
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            p.kill()


class OpenCode:
    """Один фоновый `opencode serve` и одна постоянная сессия в нём."""

    def __init__(self):
        self.proc = None
        self.url = ""
        self.auth = ""
        self.v2 = None
        # без системного прокси: сервер локальный
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def api(self, method: str, path: str, body=None, timeout=15):
        req = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={"Content-Type": "application/json", "Authorization": self.auth},
        )
        with self.http.open(req, timeout=timeout) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        exe = shutil.which("opencode")
        if not exe:
            raise RuntimeError("opencode не найден в PATH")
        if self.v2 is None:
            version = subprocess.check_output([exe, '--version'], timeout=10, text=True)
            self.v2 = version.strip().split()[-1].lstrip('v').startswith('2.')
        if self.v2:
            return
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        password = secrets.token_hex(16)
        env = os.environ.copy()
        env["OPENCODE_SERVER_USERNAME"] = "opencode"
        env["OPENCODE_SERVER_PASSWORD"] = password
        self.auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        self.url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen(
            [exe, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=(os.name != "nt"),
        )
        deadline = time.time() + SERVER_TIMEOUT
        while time.time() < deadline:
            try:
                self.api('GET', '/session/status')
                return
            except OSError:
                time.sleep(0.5)
        self.stop()
        raise RuntimeError("opencode serve не запустился")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            kill_tree(self.proc)
        self.proc = None

    def session_id(self) -> str:
        """Берёт сохранённую сессию, новую создаёт только если прежней нет."""
        try:
            with open(SESSION_FILE, encoding="utf-8") as f:
                sid = f.read().strip()
        except FileNotFoundError:
            sid = ""
        if sid:
            try:
                self.api("GET", f"/session/{sid}")
                return sid
            except urllib.error.HTTPError as e:
                if e.code not in (400, 404):
                    raise
        sid = self.api("POST", "/session", {"title": SESSION_TITLE})["id"]
        with open(SESSION_FILE, "w", encoding="utf-8") as f:
            f.write(sid)
        return sid


def check_v2(oc, started):
    # Общий сервис OpenCode знает настроенных провайдеров. Завершаем только свой CLI.
    exe = shutil.which('opencode')
    oc.proc = subprocess.Popen(
        [exe, 'run', '--archived', '--format', 'json', '--title', SESSION_TITLE,
         '--model', MODEL, 'Reply only with OK.'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding='utf-8', errors='replace',
    )
    try:
        output, errors = oc.proc.communicate(timeout=CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        oc.stop()
        return False, 'TIMEOUT', '', round(time.time() - started, 1), 'Время ожидания истекло', 1
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    text = ' '.join(e['part']['text'] for e in events if e.get('type') == 'text').strip()
    error = next((e for e in events if e.get('type') == 'error'), None)
    ok = oc.proc.returncode == 0 and bool(text) and error is None
    note = text if ok else str(error or errors or output or 'Нет ответа')
    status = 'OK' if ok else ('STU' if 'temporarily unavailable' in note.lower() else 'ERROR')
    return ok, status, '', round(time.time() - started, 1), ' '.join(note.split())[:300], 1


def check(oc: OpenCode):
    started = time.time()
    status, code, note, attempts = "TIMEOUT", "", "", 1
    try:
        oc.start()
        if oc.v2:
            return check_v2(oc, started)
        sid = oc.session_id()
        base = f"/session/{sid}"
        old = {m["info"]["id"] for m in oc.api("GET", f"{base}/message")}
        provider, model = MODEL.split("/", 1)
        oc.api("POST", f"{base}/prompt_async", {
            "model": {"providerID": provider, "modelID": model},
            "parts": [{"type": "text", "text": "hi"}],
        })

        finished = False
        deadline = time.time() + CHECK_TIMEOUT
        while time.time() < deadline:
            state = oc.api("GET", "/session/status").get(sid)
            if state and state["type"] == "retry":
                # attempt = N значит, что N запросов уже провалились
                attempts, note = state["attempt"], state["message"]
                if attempts >= MAX_ATTEMPTS:
                    status = "STU" if "temporarily unavailable" in note.lower() else "ERROR"
                    break
            elif not state:
                new = [m for m in oc.api("GET", f"{base}/message")
                       if m["info"]["id"] not in old and m["info"]["role"] == "assistant"]
                if new:
                    info = new[-1]["info"]
                    error = info.get("error")
                    if error:
                        data = error.get("data", {})
                        code = str(data.get("statusCode", ""))
                        note = data.get("message", error.get("name", ""))
                        if "temporarily unavailable" in note.lower():
                            status = "STU"
                        else:
                            status = "HTTP_ERROR" if code else "ERROR"
                        finished = True
                        break
                    if info.get("time", {}).get("completed"):
                        status = "OK"
                        note = " ".join(
                            p.get("text", "") for p in new[-1]["parts"] if p["type"] == "text"
                        )
                        finished = True
                        break
            time.sleep(0.5)

        if not finished:
            oc.api("POST", f"{base}/abort")  # обрываем внутри самого opencode
            time.sleep(1)

        # чистим свои сообщения, чтобы контекст сессии не рос
        for m in reversed(oc.api("GET", f"{base}/message")):
            if m['info']['id'] not in old:
                oc.api("DELETE", f"{base}/message/{m['info']['id']}")
    except Exception as e:
        if status != 'OK':
            status, note = "EXCEPTION", str(e)
        else:
            print('Ошибка очистки сессии:', e)
        oc.stop()  # на следующем цикле сервер поднимется заново
    note = " ".join(note.split())[:300]
    return status == "OK", status, code, round(time.time() - started, 1), note, attempts


def main():
    new_file = not os.path.exists(LOG_FILE)
    oc = OpenCode()
    atexit.register(oc.stop)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "ok", "status", "codes", "latency_s", "attempts", "note"])
        while True:
            ok, status, codes, latency, note, attempts = check(oc)
            now_str = datetime.now().strftime("%H:%M:%S")
            w.writerow([
                datetime.now().isoformat(timespec="seconds"),
                ok,
                status,
                codes,
                latency,
                attempts,
                note,
            ])
            f.flush()
            print(f"{now_str} {status} [{codes}] {latency}s (attempts={attempts})")

            if ok:
                notify(
                    title=f"OpenCode доступен ({MODEL})",
                    message=f"Ответ получен в {now_str}, задержка {latency} с, попыток: {attempts}",
                )
                return

            time.sleep(INTERVAL)


if __name__ == "__main__":
    if sys.argv[1:] == ['--test-notify']:
        print('Сверните окно CMD. Тест через 5 секунд...', flush=True)
        time.sleep(5)
        notify('OpenCode: тест', 'Проверка мигания панели задач и уведомлений Windows.')
    else:
        main()
