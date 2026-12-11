import os
import re
import sys
import time
import socket
import shutil
import signal
import threading
import subprocess
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(PROJECT_ROOT, "backend")
SERVER_PY = os.path.join(BACKEND_DIR, "server.py")
PUBLIC_URL_FILE = os.path.join(PROJECT_ROOT, "live_public_url.txt")
PAGES_URL_FILE = os.path.join(PROJECT_ROOT, "dist_pages", "live_public_url.txt")
LOCK_FILE = os.path.join(PROJECT_ROOT, "host_24x7.lock")
LOG_FILE = os.path.join(PROJECT_ROOT, "host_24x7.log")
PORT = int(os.environ.get("THAIFLEET_PORT", "8095"))
MAX_LOG_BYTES = 1_500_000

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
STOP_EVENT = threading.Event()
LOG_LOCK = threading.Lock()
SYNC_LOCK = threading.Lock()
CURRENT_PUBLIC_URL = ""
CURRENT_URL_LOCK = threading.Lock()


def log(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    with LOG_LOCK:
        try:
            print(line, flush=True)
        except Exception:
            pass
        try:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > MAX_LOG_BYTES:
                bak = LOG_FILE + ".bak"
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(LOG_FILE, bak)
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def find_exe(name: str, fallbacks: list) -> str:
    found = shutil.which(name)
    if found and os.path.exists(found):
        return found
    for p in fallbacks:
        if p and os.path.exists(p):
            return p
    return ""


CLOUDFLARED = find_exe(
    "cloudflared",
    [
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
        os.path.join(PROJECT_ROOT, "cloudflared.exe"),
    ],
)
GIT_EXE = find_exe(
    "git",
    [
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
    ],
)


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                creationflags=CREATE_NO_WINDOW,
                text=True,
                errors="ignore",
            )
            return str(pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_singleton_lock() -> bool:
    if os.path.exists(LOCK_FILE):
        try:
            old_pid = int(open(LOCK_FILE, "r", encoding="utf-8").read().strip())
            if old_pid != os.getpid() and is_pid_alive(old_pid):
                log(f"Another host_24x7.py instance is already running (PID {old_pid}). Exiting.")
                return False
        except Exception:
            pass
    try:
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    return True


def http_health_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "ThaiFleetWatchdog/2.7"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def internet_ready() -> bool:
    for host, port in [("1.1.1.1", 443), ("github.com", 443)]:
        try:
            with socket.create_connection((host, port), timeout=3):
                return True
        except Exception:
            pass
    return False


def push_live_url_to_pages(pub_url: str):
    def _worker():
        with SYNC_LOCK:
            try:
                with open(PUBLIC_URL_FILE, "w", encoding="utf-8") as f:
                    f.write(pub_url)
                os.makedirs(os.path.dirname(PAGES_URL_FILE), exist_ok=True)
                with open(PAGES_URL_FILE, "w", encoding="utf-8") as f:
                    f.write(pub_url)
            except Exception as ex:
                log(f"[Sync] Failed writing live_public_url.txt: {ex}")
                return

            if not GIT_EXE:
                log("[Sync] git.exe not found; cannot push to GitHub.")
                return

            for attempt in range(1, 6):
                if STOP_EVENT.is_set():
                    return
                try:
                    subprocess.run(
                        [GIT_EXE, "add", "live_public_url.txt", "dist_pages/live_public_url.txt"],
                        cwd=PROJECT_ROOT,
                        creationflags=CREATE_NO_WINDOW,
                        capture_output=True,
                        timeout=15,
                    )
                    subprocess.run(
                        [GIT_EXE, "commit", "-m", f"Auto-sync live tunnel URL {pub_url}"],
                        cwd=PROJECT_ROOT,
                        creationflags=CREATE_NO_WINDOW,
                        capture_output=True,
                        timeout=15,
                    )
                    res = subprocess.run(
                        [GIT_EXE, "push", "origin", "main"],
                        cwd=PROJECT_ROOT,
                        creationflags=CREATE_NO_WINDOW,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if res.returncode == 0:
                        log(f"[Sync] OK pushed {pub_url} -> https://roman-try.pages.dev (attempt {attempt})")
                        return
                    # Try pull --rebase if remote moved ahead
                    log(f"[Sync] push failed (attempt {attempt}): {res.stderr.strip()[:160]}")
                    subprocess.run(
                        [GIT_EXE, "pull", "--rebase", "origin", "main"],
                        cwd=PROJECT_ROOT,
                        creationflags=CREATE_NO_WINDOW,
                        capture_output=True,
                        timeout=25,
                    )
                except Exception as ex:
                    log(f"[Sync] error (attempt {attempt}): {ex}")
                time.sleep(attempt * 5)

    threading.Thread(target=_worker, daemon=True).start()


def web_watchdog():
    local_health = f"http://127.0.0.1:{PORT}/api/health"
    py_exe = sys.executable
    if py_exe.lower().endswith("pythonw.exe"):
        cand = os.path.join(os.path.dirname(py_exe), "python.exe")
        if os.path.exists(cand):
            py_exe = cand

    server_proc = None
    while not STOP_EVENT.is_set():
        if http_health_ok(local_health, timeout=3.0):
            time.sleep(6)
            continue

        if server_proc and server_proc.poll() is None:
            # Give it a moment if it just started
            time.sleep(4)
            if http_health_ok(local_health, timeout=3.0):
                continue
            try:
                server_proc.terminate()
                server_proc.wait(timeout=4)
            except Exception:
                try:
                    server_proc.kill()
                except Exception:
                    pass

        log(f"[Web] Starting ThaiFleet backend server on 0.0.0.0:{PORT} ...")
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            server_proc = subprocess.Popen(
                [py_exe, SERVER_PY],
                cwd=BACKEND_DIR,
                env=env,
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as ex:
            log(f"[Web] Launch failed: {ex}")
        time.sleep(4)

    if server_proc and server_proc.poll() is None:
        try:
            server_proc.terminate()
        except Exception:
            pass


def tunnel_watchdog():
    global CURRENT_PUBLIC_URL
    if not CLOUDFLARED:
        log("[Tunnel] ERROR: cloudflared.exe not found!")
        return

    url_pat = re.compile(r"(https://[a-z0-9\-]+\.trycloudflare\.com)")
    local_health = f"http://127.0.0.1:{PORT}/api/health"

    while not STOP_EVENT.is_set():
        # Wait for local backend + internet (crucial right after Windows reboot!)
        while not STOP_EVENT.is_set() and (not http_health_ok(local_health, timeout=2.5) or not internet_ready()):
            time.sleep(3)
        if STOP_EVENT.is_set():
            break

        log("[Tunnel] Starting cloudflared quick tunnel ...")
        cf_proc = None
        try:
            cf_proc = subprocess.Popen(
                [CLOUDFLARED, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception as ex:
            log(f"[Tunnel] Failed to start cloudflared: {ex}")
            time.sleep(8)
            continue

        detected_url = [""]

        def _reader():
            try:
                for line in cf_proc.stdout:
                    m = url_pat.search(line)
                    if m:
                        pub_url = m.group(1)
                        detected_url[0] = pub_url
                        with CURRENT_URL_LOCK:
                            CURRENT_PUBLIC_URL = pub_url
                        log(f"[Tunnel] Live URL detected: {pub_url}")
                        push_live_url_to_pages(pub_url)
            except Exception:
                pass

        t_read = threading.Thread(target=_reader, daemon=True)
        t_read.start()

        # Wait up to 35s for URL detection
        wait_start = time.time()
        while not STOP_EVENT.is_set() and not detected_url[0] and (time.time() - wait_start) < 35:
            if cf_proc.poll() is not None:
                break
            time.sleep(1)

        if not detected_url[0]:
            log("[Tunnel] No URL detected within 35s; restarting cloudflared...")
            try:
                cf_proc.terminate()
            except Exception:
                pass
            time.sleep(6)
            continue

        # Monitor tunnel health continuously (auto-recovers after PC sleep/wake or ISP drop!)
        consecutive_fails = 0
        # Give Cloudflare edge 8s to propagate DNS for the brand-new trycloudflare subdomain
        time.sleep(8)
        while not STOP_EVENT.is_set() and cf_proc.poll() is None:
            pub = detected_url[0]
            if http_health_ok(pub + "/api/health", timeout=8.0):
                consecutive_fails = 0
            else:
                consecutive_fails += 1
                log(f"[Tunnel] Health check failed ({consecutive_fails}/3) for {pub}")
                if consecutive_fails >= 3:
                    log("[Tunnel] Tunnel unresponsive after 3 checks — restarting cloudflared...")
                    try:
                        cf_proc.terminate()
                        cf_proc.wait(timeout=4)
                    except Exception:
                        try:
                            cf_proc.kill()
                        except Exception:
                            pass
                    break
            for _ in range(45):
                if STOP_EVENT.is_set() or cf_proc.poll() is not None:
                    break
                time.sleep(1)

        log("[Tunnel] cloudflared exited; restarting in 5s...")
        time.sleep(5)


def main():
    if not acquire_singleton_lock():
        return

    log("=== ThaiFleet 24/7 Host & Auto-Sync Watchdog starting ===")

    def _sig_handler(signum, frame):
        log("Shutdown signal received.")
        STOP_EVENT.set()

    try:
        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)
    except Exception:
        pass

    t_web = threading.Thread(target=web_watchdog, daemon=True)
    t_tun = threading.Thread(target=tunnel_watchdog, daemon=True)
    t_web.start()
    t_tun.start()

    try:
        while not STOP_EVENT.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        STOP_EVENT.set()
    finally:
        try:
            if os.path.exists(LOCK_FILE):
                os.remove(LOCK_FILE)
        except Exception:
            pass
        log("=== ThaiFleet 24/7 Host stopped ===")


if __name__ == "__main__":
    main()
