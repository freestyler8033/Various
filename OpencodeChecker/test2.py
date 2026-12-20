import csv
import os
import re
import subprocess
import time
from datetime import datetime

MODEL = "xingchi/gpt-6.3-astra"
INTERVAL = 600        # пауза между проверками, 10 минут
TIMEOUT = 90          # сколько ждать ответа opencode
LOG_FILE = "api_monitor.csv"

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CODES = re.compile(r"\b([45]\d\d)\b")


def kill_tree(p):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                       capture_output=True)
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except Exception:
            p.kill()


def check():
    started = time.time()
    cmd = f'opencode run -m {MODEL} "hi"'
    try:
        p = subprocess.Popen(
            cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            start_new_session=(os.name != "nt"),
        )
        timed_out = False
        try:
            out, _ = p.communicate(timeout=TIMEOUT)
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


def main():
    new_file = not os.path.exists(LOG_FILE)
    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["time", "ok", "status", "codes", "latency_s", "note"])
        while True:
            ok, status, codes, latency, note = check()
            w.writerow([datetime.now().isoformat(timespec="seconds"),
                        ok, status, codes, latency, note])
            f.flush()
            print(datetime.now().strftime("%H:%M:%S"), status, codes, latency)
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()