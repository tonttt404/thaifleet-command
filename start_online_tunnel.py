import os
import re
import shutil
import subprocess
import sys
import threading
import time

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.join(PROJECT_ROOT, "backend")
PUBLIC_URL_FILE = os.path.join(PROJECT_ROOT, "live_public_url.txt")
PORT = int(os.environ.get("THAIFLEET_PORT", "8095"))

CLOUDFLARED_CANDIDATES = [
    shutil.which("cloudflared"),
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
]
CLOUDFLARED = next((p for p in CLOUDFLARED_CANDIDATES if p and os.path.exists(p)), None)


def main():
    if not CLOUDFLARED:
        print("ERROR: ไม่พบ cloudflared.exe ในเครื่อง กรุณาติดตั้ง cloudflared ก่อน", flush=True)
        sys.exit(1)

    print("=" * 60, flush=True)
    print(f"  ThaiFleet Online 4G/5G Host (Cloudflare Tunnel -> :{PORT})", flush=True)
    print("=" * 60, flush=True)

    # Start backend server if not already listening
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    running = s.connect_ex(("127.0.0.1", PORT)) == 0
    s.close()

    server_proc = None
    if not running:
        print(f"[1/2] กำลังเปิดหลังบ้าน ThaiFleet บนพอร์ต {PORT}...", flush=True)
        server_proc = subprocess.Popen([sys.executable, os.path.join(BACKEND_DIR, "server.py")], cwd=BACKEND_DIR)
        time.sleep(2.5)
    else:
        print(f"[1/2] หลังบ้าน ThaiFleet รันอยู่แล้วบนพอร์ต {PORT}", flush=True)

    print("[2/2] กำลังเปิด Cloudflare HTTPS Tunnel สำหรับมือถือ 4G/5G ทั่วประเทศ...", flush=True)
    cf_proc = subprocess.Popen(
        [CLOUDFLARED, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{PORT}"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="ignore",
    )

    url_pat = re.compile(r"(https://[a-z0-9\-]+\.trycloudflare\.com)")
    try:
        for line in cf_proc.stdout:
            m = url_pat.search(line)
            if m:
                pub_url = m.group(1)
                with open(PUBLIC_URL_FILE, "w", encoding="utf-8") as f:
                    f.write(pub_url)
                # Auto-sync live_public_url.txt to GitHub -> Cloudflare Pages (roman-try.pages.dev)
                try:
                    dp_file = os.path.join(PROJECT_ROOT, "dist_pages", "live_public_url.txt")
                    os.makedirs(os.path.dirname(dp_file), exist_ok=True)
                    with open(dp_file, "w", encoding="utf-8") as f:
                        f.write(pub_url)
                    subprocess.run(["git", "add", "live_public_url.txt", "dist_pages/live_public_url.txt"], cwd=PROJECT_ROOT, capture_output=True)
                    subprocess.run(["git", "commit", "-m", f"Auto-sync live tunnel URL {pub_url}"], cwd=PROJECT_ROOT, capture_output=True)
                    subprocess.run(["git", "push", "origin", "main"], cwd=PROJECT_ROOT, capture_output=True, timeout=25)
                    print("  ☁️ อัปเดตลิงก์ถาวร https://roman-try.pages.dev อัตโนมัติแล้ว!", flush=True)
                except Exception as sync_err:
                    print(f"  [WARN] Auto-sync GitHub: {sync_err}", flush=True)
                print("\n" + "*" * 60, flush=True)
                print(f"  ✅ ออนไลน์ 4G/5G พร้อมใช้งานแล้ว!", flush=True)
                print(f"  🌐 แดชบอร์ด & URL ใส่ในแอป APK: {pub_url}", flush=True)
                print(f"  📱 ลิงก์โหลด APK จากนอกสถานที่: {pub_url}/api/apk/download", flush=True)
                print("*" * 60 + "\n", flush=True)
            elif "ERR" in line or "INF Registered tunnel" in line:
                print(line.strip(), flush=True)
    except KeyboardInterrupt:
        print("กำลังปิด Tunnel...", flush=True)
    finally:
        cf_proc.terminate()
        if server_proc:
            server_proc.terminate()


if __name__ == "__main__":
    main()
