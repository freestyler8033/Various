import csv
import os
import re
import subprocess
import time
from ctypes import Structure, WinDLL, byref, c_uint, sizeof
from ctypes.wintypes import DWORD, HWND
from datetime import datetime

MODEL = "xingchi/gpt-6.3-astra"
INTERVAL = 600          # пауза между проверками, 10 минут
MAX_ATTEMPTS = 2        # 1..3 попытки на один цикл проверки
ATTEMPT_TIMEOUT = 30    # таймаут одного запуска opencode (сек)
RETRY_DELAY = 2         # пауза между попытками внутри одного цикла
LOG_FILE = "api_monitor.csv"

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CODES = re.compile(r"\b([45]\d\d)\b")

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


def flash_taskbar(count: int = 0):
    """Мигает окном консоли на панели задач, пока оно не получит фокус."""
    if os.name != "nt":
        return
    user32 = WinDLL("user32", use_last_error=True)
    kernel32 = WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.restype = HWND
    hwnd = kernel32.GetConsoleWindow()
    if not hwnd:
        return
    info = FLASHWINFO(
        cbSize=sizeof(FLASHWINFO),
        hwnd=hwnd,
        dwFlags=FLASHW_ALL | FLASHW_TIMERNOFG,
        uCount=count,
        dwTimeout=0,
    )
    user32.FlashWindowEx(byref(info))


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
    )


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


def check(timeout: int = ATTEMPT_TIMEOUT):
    started = time.time()
    cmd = f'opencode run -m {MODEL} "hi"'
    try:
        p = subprocess.Popen(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=(os.name != "nt"),
        )
        timed_out = False
        try:
            out, _ = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(p)
            out, _ = p.communicate()
        out = " ".join(ANSI.sub("", out or "").split())
        low = out.lower()
        codes = sorted(set(CODES.findall(out)))
        stu = "temporarily unavailable" in low

        if stu:
            status = "STU"
        elif codes:
            status = "HTTP_ERROR"
        elif timed_out:
            status = "TIMEOUT"
        elif p.returncode != 0:
            status = "ERROR"
        else:
            status = "OK"
        note = out[:300]
        extra = ",".join(codes)
    except Exception as e:
        status, note, extra = "EXCEPTION", str(e)[:300], ""
    return status == "OK", status, extra, round(time.time() - started, 1), note


def check_with_threshold(max_attempts: int = MAX_ATTEMPTS):
    attempts = max(1, min(max_attempts, 10))
    last_result = (False, "ERROR", "", 0.0, "")
    for attempt in range(1, attempts + 1):
        ok, status, codes, latency, note = check(timeout=ATTEMPT_TIMEOUT)
        last_result = (ok, status, codes, latency, note)
        if ok:
            return ok, status, codes, latency, note, attempt
        if (
            status == "HTTP_ERROR"
            and codes
            and all(c.startswith("4") and c != "429" for c in codes.split(","))
        ):
            break
        if attempt < attempts:
            time.sleep(RETRY_DELAY)
    ok, status, codes, latency, note = last_result
    return ok, status, codes, latency, note, attempts


def main():
    new_file = not os.path.exists(LOG_FILE)
    was_ok = False
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "ok", "status", "codes", "latency_s", "attempts", "note"])
        while True:
            ok, status, codes, latency, note, attempts = check_with_threshold()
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

            if ok and not was_ok:
                flash_taskbar()
                send_sticky_toast(
                    title=f"OpenCode доступен ({MODEL})",
                    message=f"Ответ получен в {now_str}, задержка {latency} с, попыток: {attempts}",
                    tag="opencode_available",
                    group="api_monitor",
                )
            was_ok = ok

            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
