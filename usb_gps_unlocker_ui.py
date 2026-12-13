import glob
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(PROJECT_ROOT, "dist")
PACKAGE_NAME = "com.thaifleet.driver"
TARGET_PERMISSION = "android.permission.WRITE_SECURE_SETTINGS"
MIN_VERSION_CODE = 16
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_adb() -> str:
    candidates = [
        r"C:\Users\PC\.gemini\antigravity\scratch\android_sdk\platform-tools\adb.exe",
        shutil.which("adb") or "",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", "adb.exe"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return ""


def find_latest_apk() -> str:
    apks = sorted(glob.glob(os.path.join(DIST_DIR, "ThaiFleet-v*-android.apk")))
    if not apks:
        return ""
    return apks[-1]


def run_adb(args, serial=None, timeout=15):
    adb = find_adb()
    if not adb:
        return {
            "ok": False,
            "rc": -1,
            "cmd": "adb " + " ".join(args),
            "stdout": "",
            "stderr": "adb.exe not found",
            "error_code": "ERR-USB-001",
        }
    cmd = [adb]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return {
            "ok": p.returncode == 0,
            "rc": p.returncode,
            "cmd": " ".join(cmd),
            "stdout": (p.stdout or "").strip(),
            "stderr": (p.stderr or "").strip(),
            "error_code": "",
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "rc": -2,
            "cmd": " ".join(cmd),
            "stdout": "",
            "stderr": f"Command timed out after {timeout}s",
            "error_code": "ERR-USB-010",
        }
    except Exception as ex:
        return {
            "ok": False,
            "rc": -3,
            "cmd": " ".join(cmd),
            "stdout": "",
            "stderr": str(ex),
            "error_code": "ERR-USB-010",
        }


def make_error(code: str, title: str, where: str, cause: str, steps: list, raw_cmd="", raw_out="", raw_err=""):
    return {
        "ok": False,
        "error_code": code,
        "title": title,
        "where": where,
        "cause": cause,
        "steps": steps,
        "raw": {
            "cmd": raw_cmd,
            "stdout": raw_out,
            "stderr": raw_err,
        },
    }


def brand_grant_steps(manufacturer: str) -> list:
    m = (manufacturer or "").lower()
    if any(k in m for k in ("oppo", "realme", "oneplus")):
        return [
            "บนมือถือ OPPO / Realme / OnePlus: กดปุ่ม '⚙️ เปิดหน้าตัวเลือกนักพัฒนา' ด้านล่าง (หรือไปที่ การตั้งค่า → ตั้งค่าระบบ → ตัวเลือกสำหรับนักพัฒนา)",
            "เลื่อนลงไปเกือบล่างสุด หาเมนูชื่อ 'ปิดการตรวจสอบสิทธิ์' (Disable Permission Monitoring) แล้วกดเปิดสวิตช์เป็น ON",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 ปลดล็อกบังคับเปิด GPS' อีกครั้งครับ",
        ]
    if any(k in m for k in ("xiaomi", "redmi", "poco")):
        return [
            "บนมือถือ Xiaomi / Redmi / POCO: เข้า การตั้งค่า → การตั้งค่าเพิ่มเติม → ตัวเลือกสำหรับนักพัฒนา",
            "เปิดสวิตช์ 'การแก้ไขข้อบกพร่อง USB (การตั้งค่าความปลอดภัย)' / USB Debugging (Security Settings) และ 'ติดตั้งผ่าน USB'",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 ปลดล็อกบังคับเปิด GPS' อีกครั้งครับ",
        ]
    if "vivo" in m or "iqoo" in m:
        return [
            "บนมือถือ vivo / iQOO: เข้า การตั้งค่า → ระบบ → ตัวเลือกสำหรับนักพัฒนา",
            "เปิดสวิตช์ 'การแก้ไขข้อบกพร่อง USB' และหากมีเมนู 'การแก้ไขข้อบกพร่อง USB (การตั้งค่าความปลอดภัย)' หรือ 'ปิดการตรวจสอบสิทธิ์' ให้เปิดด้วย",
            "กลับมาที่โปรแกรมนี้แล้วกดปุ่ม '🔓 ปลดล็อกบังคับเปิด GPS' อีกครั้งครับ",
        ]
    return [
        "บนมือถือ: เข้า การตั้งค่า → ตัวเลือกสำหรับนักพัฒนา (Developer Options)",
        "ตรวจสอบว่าเปิด 'การแก้ไขข้อบกพร่อง USB (USB Debugging)' และเปิด 'ปิดการตรวจสอบสิทธิ์ (Disable Permission Monitoring)' (ถ้ามีในเครื่อง)",
        "กดปุ่ม '🔓 ปลดล็อกบังคับเปิด GPS' อีกครั้งครับ",
    ]


def inspect_device(serial: str) -> dict:
    def prop(name: str) -> str:
        r = run_adb(["shell", "getprop", name], serial=serial, timeout=6)
        return r["stdout"].strip() if r["ok"] else ""

    manufacturer = prop("ro.product.manufacturer") or "Android"
    model = prop("ro.product.model") or serial
    android_ver = prop("ro.build.version.release") or "?"
    sdk_int = prop("ro.build.version.sdk") or "?"

    # Battery
    bat_pct = None
    rb = run_adb(["shell", "dumpsys", "battery"], serial=serial, timeout=6)
    if rb["ok"]:
        m = re.search(r"level:\s*(\d+)", rb["stdout"])
        if m:
            bat_pct = int(m.group(1))

    # Location mode
    rl = run_adb(["shell", "settings", "get", "secure", "location_mode"], serial=serial, timeout=6)
    loc_raw = rl["stdout"].strip() if rl["ok"] else ""
    gps_on = loc_raw in ("1", "2", "3")

    # Package inspection
    rp = run_adb(["shell", "dumpsys", "package", PACKAGE_NAME], serial=serial, timeout=8)
    installed = False
    ver_name = ""
    ver_code = 0
    perm_declared = False
    perm_granted = False
    if rp["ok"] and ("Package [" + PACKAGE_NAME + "]" in rp["stdout"]):
        installed = True
        mc = re.search(r"versionCode=(\d+)", rp["stdout"])
        if mc:
            ver_code = int(mc.group(1))
        mn = re.search(r"versionName=([^\s]+)", rp["stdout"])
        if mn:
            ver_name = mn.group(1)
        if TARGET_PERMISSION in rp["stdout"]:
            perm_declared = True
        if re.search(re.escape(TARGET_PERMISSION) + r":\s*granted=true", rp["stdout"]):
            perm_granted = True

    return {
        "serial": serial,
        "state": "device",
        "manufacturer": manufacturer,
        "model": model,
        "android_ver": android_ver,
        "sdk_int": sdk_int,
        "battery_pct": bat_pct,
        "gps_on": gps_on,
        "location_mode_raw": loc_raw,
        "app_installed": installed,
        "app_version_name": ver_name,
        "app_version_code": ver_code,
        "perm_declared": perm_declared,
        "perm_granted": perm_granted,
    }


def scan_status() -> dict:
    adb_path = find_adb()
    latest_apk = find_latest_apk()
    latest_apk_name = os.path.basename(latest_apk) if latest_apk else ""
    if not adb_path:
        return {
            "adb_ready": False,
            "adb_path": "",
            "latest_apk": latest_apk_name,
            "devices": [],
            "diagnosis": make_error(
                "ERR-USB-001",
                "ไม่พบเครื่องมือ ADB (adb.exe) ในเครื่องคอมพิวเตอร์",
                "ขั้นเตรียมระบบเชื่อมต่อ USB",
                "ไม่พบไฟล์ platform-tools\\adb.exe ในโฟลเดอร์ android_sdk",
                ["ตรวจสอบโฟลเดอร์ C:\\Users\\PC\\.gemini\\antigravity\\scratch\\android_sdk\\platform-tools\\adb.exe"],
            ),
        }

    r = run_adb(["devices", "-l"], timeout=8)
    if not r["ok"]:
        return {
            "adb_ready": False,
            "adb_path": adb_path,
            "latest_apk": latest_apk_name,
            "devices": [],
            "diagnosis": make_error(
                "ERR-USB-010",
                "ไม่สามารถรันคำสั่ง ADB ได้",
                "ขั้นตรวจจับพอร์ต USB",
                r["stderr"] or "ADB daemon error",
                ["ลองกดปุ่ม '🔄 รีเซ็ต ADB Server' ด้านบน"],
                r["cmd"],
                r["stdout"],
                r["stderr"],
            ),
        }

    devices = []
    for line in r["stdout"].splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        if state == "device":
            devices.append(inspect_device(serial))
        else:
            devices.append({
                "serial": serial,
                "state": state,
                "manufacturer": "",
                "model": serial,
                "android_ver": "",
                "sdk_int": "",
                "battery_pct": None,
                "gps_on": False,
                "location_mode_raw": "",
                "app_installed": False,
                "app_version_name": "",
                "app_version_code": 0,
                "perm_declared": False,
                "perm_granted": False,
            })

    diagnosis = None
    if not devices:
        diagnosis = make_error(
            "ERR-USB-002",
            "ยังไม่พบมือถือ Android เชื่อมต่อผ่านสาย USB",
            "ขั้นตอนที่ 1: เชื่อมต่อสาย USB",
            "ยังไม่ได้เสียบสาย USB, ใช้สายชาร์จอย่างเดียวที่ไม่มีสายรับส่งข้อมูล (Data), หรือยังไม่ได้เปิด USB Debugging บนมือถือ",
            [
                "เสียบสาย USB ชนิดรับส่งข้อมูล (Data Cable) ระหว่างมือถือ Android กับคอมพิวเตอร์",
                "บนมือถือ: เปิด 'การตั้งค่า → เกี่ยวกับโทรศัพท์ → แตะ หมายเลขบิลด์ (Build Number) 7 ครั้ง' เพื่อเปิดโหมดนักพัฒนา",
                "เข้า 'ตัวเลือกสำหรับนักพัฒนา (Developer Options)' → เปิดสวิตช์ 'การแก้ไขข้อบกพร่อง USB (USB Debugging)'",
                "หากหน้าจอมือถือมีหน้าต่างถามโหมด USB ให้เลือก 'ถ่ายโอนไฟล์ (File Transfer / MTP)'",
            ],
            r["cmd"],
            r["stdout"],
            r["stderr"],
        )
    else:
        first = devices[0]
        if first["state"] == "unauthorized":
            diagnosis = make_error(
                "ERR-USB-003",
                "มือถือเชื่อมต่อแล้ว แต่ยังไม่ได้กด 'อนุญาต (Allow)' บนหน้าจอมือถือ",
                "ขั้นตอนที่ 1: ยืนยันสิทธิ์ USB Debugging",
                "มือถืออยู่ในสถานะ unauthorized — ระบบ Android รอให้เจ้าของเครื่องกดยืนยันบนหน้าจอ",
                [
                    "ปลดล็อกหน้าจอมือถือของคุณตอนนี้",
                    "มองหาป๊อปอัป 'อนุญาตการแก้ไขข้อบกพร่อง USB? (Allow USB debugging?)'",
                    "ติ๊กถูก 'อนุญาตเสมอจากคอมพิวเตอร์เครื่องนี้' แล้วกด 'อนุญาต (Allow)'",
                    "ถ้าไม่มีป๊อปอัปเด้ง ให้ถอดสาย USB แล้วเสียบใหม่ครับ",
                ],
                r["cmd"],
                r["stdout"],
                r["stderr"],
            )
        elif first["state"] == "offline":
            diagnosis = make_error(
                "ERR-USB-004",
                "การเชื่อมต่อ USB ค้าง / หลุดชั่วคราว (offline)",
                "ขั้นตอนที่ 1: สถานะสาย USB",
                "พอร์ต USB หรือ ADB Daemon ขาดการเชื่อมต่อกับมือถือ",
                [
                    "กดปุ่ม '🔄 รีเซ็ต ADB Server' ด้านบน",
                    "หรือถอดสาย USB แล้วเสียบใหม่ (ลองเปลี่ยนช่อง USB หลังเครื่องคอม)",
                ],
                r["cmd"],
                r["stdout"],
                r["stderr"],
            )
        elif not first["app_installed"]:
            diagnosis = make_error(
                "ERR-USB-005",
                "ยังไม่พบแอป ThaiFleet Driver ในมือถือเครื่องนี้",
                "ขั้นตอนที่ 2: ตรวจสอบแอปในมือถือ",
                f"ไม่พบแพ็กเกจ {PACKAGE_NAME} บนเครื่อง {first['manufacturer']} {first['model']}",
                [
                    f"กดปุ่ม '📦 ติดตั้งแอป {latest_apk_name} ผ่านสาย USB' ด้านล่างเพื่อติดตั้งให้อัตโนมัติทันที!",
                ],
            )
        elif first["app_version_code"] < MIN_VERSION_CODE or not first["perm_declared"]:
            diagnosis = make_error(
                "ERR-USB-006",
                f"แอปในมือถือยังเป็นเวอร์ชันเก่า (v{first['app_version_name'] or '?'}) ยังไม่รองรับการปลดล็อก GPS",
                "ขั้นตอนที่ 2: เวอร์ชันแอปในมือถือ",
                f"เวอร์ชันที่ติดตั้งอยู่ (code {first['app_version_code']}) ยังไม่มีสิทธิ์ {TARGET_PERMISSION} ใน Manifest (ต้อง v2.7.0 ขึ้นไป)",
                [
                    f"กดปุ่ม '📦 อัปเดตแอปเป็น {latest_apk_name} ผ่านสาย USB' ด้านล่างเพื่ออัปเดตทับทันที (ข้อมูลล็อกอินไม่หาย)",
                ],
            )

    return {
        "adb_ready": True,
        "adb_path": adb_path,
        "latest_apk": latest_apk_name,
        "devices": devices,
        "diagnosis": diagnosis,
    }


def action_install_apk(serial: str) -> dict:
    apk = find_latest_apk()
    if not apk:
        return make_error(
            "ERR-USB-008",
            "ไม่พบไฟล์ APK ในโฟลเดอร์ dist/",
            "ขั้นตอนที่ 2: ติดตั้งแอปผ่าน USB",
            "ยังไม่ได้คอมไพล์ไฟล์ ThaiFleet-v*.apk",
            ["รัน build_apk.py เพื่อสร้างไฟล์ APK ก่อน"],
        )
    r = run_adb(["install", "-r", "-g", apk], serial=serial, timeout=60)
    combined = (r["stdout"] + "\n" + r["stderr"]).strip()
    if r["ok"] and "Success" in combined:
        return {
            "ok": True,
            "message": f"✅ ติดตั้ง / อัปเดต {os.path.basename(apk)} สำเร็จเรียบร้อยแล้ว!",
            "raw": {"cmd": r["cmd"], "stdout": r["stdout"], "stderr": r["stderr"]},
        }
    steps = ["ตรวจสอบหน้าจอมือถือว่ามีหน้าต่างขออนุญาต 'ติดตั้งผ่าน USB (Install via USB)' เด้งขึ้นมาหรือไม่ แล้วกดยอมรับ"]
    cause = combined or "ติดตั้ง APK ไม่สำเร็จ"
    if "INSTALL_FAILED_USER_RESTRICTED" in combined:
        cause = "มือถือบล็อกการติดตั้งแอปผ่าน USB (INSTALL_FAILED_USER_RESTRICTED)"
        steps = [
            "บนมือถือ: เข้า ตัวเลือกสำหรับนักพัฒนา → เปิดสวิตช์ 'ติดตั้งผ่าน USB (Install via USB)'",
            "หรือเปิด https://roman-try.pages.dev/download บนมือถือเพื่อติดตั้งด้วยตัวเอง",
        ]
    elif "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in combined:
        cause = "ลายเซ็น APK ต่างจากเวอร์ชันเดิมในเครื่อง (INSTALL_FAILED_UPDATE_INCOMPATIBLE)"
        steps = ["ถอนการติดตั้งแอป ThaiFleet ตัวเก่าบนมือถือออกก่อน แล้วกดติดตั้งใหม่ครับ"]
    elif "INSTALL_FAILED_INSUFFICIENT_STORAGE" in combined:
        cause = "พื้นที่ความจำในมือถือเต็ม (INSTALL_FAILED_INSUFFICIENT_STORAGE)"
        steps = ["ลบไฟล์/รูปที่ไม่จำเป็นในมือถือออกอย่างน้อย 100 MB แล้วลองใหม่"]
    return make_error(
        "ERR-USB-008",
        "ติดตั้งแอปผ่านสาย USB ไม่สำเร็จ",
        "ขั้นตอนที่ 2: ติดตั้ง / อัปเดต APK",
        cause,
        steps,
        r["cmd"],
        r["stdout"],
        r["stderr"],
    )


def action_grant_permission(serial: str) -> dict:
    info = inspect_device(serial)
    if not info["app_installed"]:
        return make_error(
            "ERR-USB-005",
            "ยังไม่ได้ติดตั้งแอป ThaiFleet Driver บนมือถือ",
            "ขั้นตอนที่ 3: มอบสิทธิ์ WRITE_SECURE_SETTINGS",
            f"ไม่พบแพ็กเกจ {PACKAGE_NAME}",
            ["กดปุ่ม '📦 ติดตั้ง / อัปเดตแอปผ่าน USB' ก่อน แล้วค่อยกดปลดล็อกครับ"],
        )
    if info["app_version_code"] < MIN_VERSION_CODE or not info["perm_declared"]:
        return make_error(
            "ERR-USB-006",
            f"แอปบนมือถือยังเป็นเวอร์ชันเก่า (v{info['app_version_name']})",
            "ขั้นตอนที่ 3: มอบสิทธิ์ WRITE_SECURE_SETTINGS",
            "แอปเวอร์ชันเก่ากว่า v2.7.0 ไม่ได้ขอสิทธิ์ WRITE_SECURE_SETTINGS ไว้ในระบบ",
            ["กดปุ่ม '📦 ติดตั้ง / อัปเดตแอป v2.7.1 ผ่าน USB' ก่อนครับ"],
        )

    r = run_adb(["shell", "pm", "grant", PACKAGE_NAME, TARGET_PERMISSION], serial=serial, timeout=12)
    # Verify actual granted state after pm grant
    after = inspect_device(serial)
    if r["ok"] and after["perm_granted"]:
        return {
            "ok": True,
            "message": f"🔓 ปลดล็อกสิทธิ์ WRITE_SECURE_SETTINGS บน {info['manufacturer']} {info['model']} สำเร็จ 100%!",
            "raw": {"cmd": r["cmd"], "stdout": r["stdout"] or "(OK)", "stderr": r["stderr"]},
        }

    combined = (r["stdout"] + "\n" + r["stderr"]).strip()
    if "SecurityException" in combined or "GRANT_RUNTIME_PERMISSIONS" in combined or "Operation not allowed" in combined:
        return make_error(
            "ERR-USB-007",
            f"มือถือ {info['manufacturer']} บล็อกคำสั่งปลดล็อกสิทธิ์ (ต้องเปิดสวิตช์ความปลอดภัย 1 จุด)",
            "ขั้นตอนที่ 3: คำสั่ง adb shell pm grant WRITE_SECURE_SETTINGS",
            f"ระบบปฏิบัติการของ {info['manufacturer']} ({info['model']}, Android {info['android_ver']}) ล็อกไม่ให้ ADB มอบสิทธิ์ระดับสูงจนกว่าจะเปิดสวิตช์ในตัวเลือกนักพัฒนา",
            brand_grant_steps(info["manufacturer"]),
            r["cmd"],
            r["stdout"],
            r["stderr"],
        )

    return make_error(
        "ERR-USB-010",
        "มอบสิทธิ์ WRITE_SECURE_SETTINGS ไม่สำเร็จ",
        "ขั้นตอนที่ 3: คำสั่ง pm grant",
        combined or f"Exit code {r['rc']}",
        brand_grant_steps(info["manufacturer"]),
        r["cmd"],
        r["stdout"],
        r["stderr"],
    )


def action_test_force_gps(serial: str) -> dict:
    info = inspect_device(serial)
    if not info["perm_granted"]:
        return make_error(
            "ERR-USB-007",
            "ยังไม่ได้ปลดล็อกสิทธิ์ WRITE_SECURE_SETTINGS",
            "ขั้นตอนที่ 4: ทดสอบบังคับเปิด GPS",
            "ต้องกดปุ่ม '🔓 ปลดล็อกสิทธิ์บังคับเปิด GPS' ให้ผ่านก่อนจึงจะทดสอบโหมดเปิดเองอัตโนมัติได้",
            ["กดปุ่ม '🔓 ปลดล็อกสิทธิ์บังคับเปิด GPS' ด้านบนก่อน แล้วค่อยกดทดสอบอีกครั้งครับ"],
        )

    logs = []
    # Step 1: Turn GPS OFF via ADB to simulate driver turning GPS OFF
    r_off = run_adb(["shell", "settings", "put", "secure", "location_mode", "0"], serial=serial, timeout=8)
    logs.append(f"[1] ปิด GPS จำลอง: rc={r_off['rc']} {r_off['stderr']}")
    time.sleep(1.0)
    mid = inspect_device(serial)
    logs.append(f"[2] ตรวจสถานะหลังปิด: location_mode={mid['location_mode_raw']} (gps_on={mid['gps_on']})")

    # Step 2: Trigger our app's real Force-GPS-ON handler!
    r_trig = run_adb(
        [
            "shell", "am", "start",
            "-n", f"{PACKAGE_NAME}/.MainActivity",
            "--ez", "force_gps_on", "true",
            "--ez", "test_mode", "true",
        ],
        serial=serial,
        timeout=10,
    )
    logs.append(f"[3] สั่งแอป ThaiFleet บังคับเปิด GPS: rc={r_trig['rc']} {r_trig['stdout']} {r_trig['stderr']}")
    time.sleep(2.2)

    after = inspect_device(serial)
    logs.append(f"[4] ตรวจสถานะหลังแอปสั่งเปิด: location_mode={after['location_mode_raw']} (gps_on={after['gps_on']})")

    if after["gps_on"]:
        return {
            "ok": True,
            "message": f"🎉 ทดสอบผ่าน 100%! แอป ThaiFleet บังคับเปิด GPS กลับมาเป็น ON (โหมด {after['location_mode_raw']}) บน {info['manufacturer']} {info['model']} ได้เองอัตโนมัติโดยไม่ต้องแตะจอ!",
            "raw": {"cmd": r_trig["cmd"], "stdout": "\n".join(logs), "stderr": ""},
        }

    # Restore GPS ON via ADB so we don't leave user's phone with GPS off if ROM blocked app toggle
    run_adb(["shell", "settings", "put", "secure", "location_mode", "3"], serial=serial, timeout=6)
    return make_error(
        "ERR-USB-009",
        f"สิทธิ์ปลดล็อกผ่านแล้ว แต่ ROM ของ {info['manufacturer']} (Android {info['android_ver']}) บล็อกการเปลี่ยนสวิตช์ GPS จากแอป",
        "ขั้นตอนที่ 4: ทดสอบบังคับเปิด GPS อัตโนมัติ",
        "Android 14–16 ของบางยี่ห้อจำกัดให้เฉพาะระบบ/Device Owner เท่านั้นที่สลับ location_mode ได้ (โปรแกรมได้เปิด GPS กลับคืนให้มือถือคุณแล้ว)",
        [
            "ไม่ต้องกังวล! เมื่อกดปุ่ม '🛰️ บังคับเปิด GPS' จากหน้าแอดมิน แอปจะสลับใช้โหมดสำรองให้อัตโนมัติทันที: ส่งเสียงเตือนฉุกเฉิน + สั่น + เด้งเปิดหน้าสวิตช์ GPS ให้คนขับกดเปิดใน 1 แตะ",
            "หากต้องการเปิด GPS เองเงียบๆ 100% บน Android 15–16 ทุกยี่ห้อ จะต้องตั้งค่าเครื่องบริษัทแบบ Android Enterprise Device Owner (MDM)",
        ],
        r_trig["cmd"],
        "\n".join(logs),
        r_trig["stderr"],
    )


def action_open_dev_settings(serial: str) -> dict:
    r = run_adb(["shell", "am", "start", "-a", "android.settings.APPLICATION_DEVELOPMENT_SETTINGS"], serial=serial, timeout=8)
    if r["ok"]:
        return {"ok": True, "message": "⚙️ เปิดหน้า 'ตัวเลือกสำหรับนักพัฒนา' บนหน้าจอมือถือให้แล้วครับ!"}
    return make_error("ERR-USB-010", "เปิดหน้าตัวเลือกนักพัฒนาไม่สำเร็จ", "คำสั่ง am start", r["stderr"], ["เปิดการตั้งค่าบนมือถือด้วยตัวเองครับ"], r["cmd"], r["stdout"], r["stderr"])


def action_reset_adb() -> dict:
    run_adb(["kill-server"], timeout=8)
    time.sleep(0.6)
    r = run_adb(["start-server"], timeout=10)
    return {
        "ok": r["ok"],
        "message": "🔄 รีเซ็ต ADB Server เรียบร้อยแล้ว กำลังสแกนหามือถือใหม่..." if r["ok"] else "❌ รีเซ็ต ADB ไม่สำเร็จ",
        "raw": {"cmd": r["cmd"], "stdout": r["stdout"], "stderr": r["stderr"]},
    }


HTML_PAGE = r"""<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>ThaiFleet USB Force-GPS Unlocker</title>
  <link href="https://fonts.googleapis.com/css2?family=Prompt:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #060b16; --card: #0f172a; --card2: #111c33; --border: rgba(148,163,184,0.18);
      --text: #f1f5f9; --muted: #94a3b8; --cyan: #38bdf8; --green: #10b981;
      --amber: #f59e0b; --rose: #f43f5e;
    }
    * { box-sizing: border-box; }
    body { margin:0; font-family:'Prompt',sans-serif; background:radial-gradient(circle at top right, #0f2544 0%, #060b16 55%); color:var(--text); min-height:100vh; padding:18px; }
    .wrap { max-width:920px; margin:0 auto; display:flex; flex-direction:column; gap:14px; }
    .topbar { display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; background:rgba(15,23,42,0.85); border:1px solid var(--border); border-radius:16px; padding:14px 18px; }
    .brand { display:flex; align-items:center; gap:12px; }
    .brand-icon { width:44px; height:44px; border-radius:12px; background:linear-gradient(135deg,#0284c7,#10b981); display:grid; place-items:center; font-size:22px; box-shadow:0 6px 20px rgba(2,132,199,0.35); }
    .title { font-size:17px; font-weight:700; }
    .sub { font-size:12px; color:var(--muted); }
    .stepper { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; }
    .step { background:var(--card); border:1px solid var(--border); border-radius:14px; padding:11px 12px; display:flex; align-items:center; gap:10px; transition:.2s; }
    .step.done { border-color:rgba(16,185,129,0.6); background:rgba(16,185,129,0.1); }
    .step.active { border-color:rgba(56,189,248,0.7); background:rgba(56,189,248,0.1); }
    .step.err { border-color:rgba(244,63,94,0.65); background:rgba(244,63,94,0.1); }
    .step-num { width:28px; height:28px; border-radius:50%; background:rgba(148,163,184,0.15); display:grid; place-items:center; font-size:12.5px; font-weight:700; flex-shrink:0; }
    .step.done .step-num { background:var(--green); color:#041b12; }
    .step.active .step-num { background:var(--cyan); color:#041524; }
    .step.err .step-num { background:var(--rose); color:#fff; }
    .step-txt { font-size:12px; font-weight:600; line-height:1.3; }
    .step-sub { font-size:10.5px; color:var(--muted); }
    .grid { display:grid; grid-template-columns:1.15fr 1fr; gap:14px; }
    @media (max-width:760px) { .grid { grid-template-columns:1fr; } .stepper { grid-template-columns:repeat(2,1fr); } }
    .card { background:rgba(15,23,42,0.92); border:1px solid var(--border); border-radius:16px; padding:16px; }
    .card-title { font-size:14.5px; font-weight:700; margin-bottom:10px; display:flex; align-items:center; justify-content:space-between; gap:8px; }
    .badge { display:inline-flex; align-items:center; gap:5px; padding:3px 10px; border-radius:999px; font-size:11.5px; font-weight:600; background:rgba(148,163,184,0.15); color:var(--text); }
    .badge-green { background:rgba(16,185,129,0.2); color:#34d399; border:1px solid rgba(16,185,129,0.45); }
    .badge-rose { background:rgba(244,63,94,0.2); color:#fda4af; border:1px solid rgba(244,63,94,0.45); }
    .badge-amber { background:rgba(245,158,11,0.2); color:#fcd34d; border:1px solid rgba(245,158,11,0.45); }
    .badge-cyan { background:rgba(56,189,248,0.2); color:#7dd3fc; border:1px solid rgba(56,189,248,0.45); }
    .info-grid { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:10px; }
    .kv { background:rgba(6,11,22,0.6); border:1px solid var(--border); border-radius:10px; padding:9px 11px; }
    .k { font-size:11px; color:var(--muted); }
    .v { font-size:13px; font-weight:600; margin-top:2px; }
    .mono { font-family:'JetBrains Mono',monospace; }
    .btn { display:inline-flex; align-items:center; justify-content:center; gap:7px; padding:11px 14px; border-radius:12px; border:none; font-family:inherit; font-size:13.5px; font-weight:600; cursor:pointer; transition:.15s; color:#fff; width:100%; }
    .btn:disabled { opacity:.45; cursor:not-allowed; }
    .btn-primary { background:linear-gradient(135deg,#0284c7,#2563eb); }
    .btn-green { background:linear-gradient(135deg,#059669,#10b981); }
    .btn-amber { background:linear-gradient(135deg,#d97706,#f59e0b); color:#0b1120; }
    .btn-ghost { background:rgba(148,163,184,0.14); color:var(--text); border:1px solid var(--border); }
    .btn-sm { padding:7px 11px; font-size:12px; width:auto; border-radius:10px; }
    .btn:hover:not(:disabled) { filter:brightness(1.1); transform:translateY(-1px); }
    .actions { display:flex; flex-direction:column; gap:9px; }
    .diag-box { border-radius:14px; padding:14px 16px; border:1px solid var(--border); background:rgba(6,11,22,0.7); }
    .diag-box.err { border-color:rgba(244,63,94,0.6); background:rgba(244,63,94,0.09); }
    .diag-box.ok { border-color:rgba(16,185,129,0.6); background:rgba(16,185,129,0.1); }
    .err-code { display:inline-block; padding:3px 10px; border-radius:8px; background:var(--rose); color:#fff; font-family:'JetBrains Mono',monospace; font-size:12px; font-weight:700; margin-right:8px; }
    .steps-ul { margin:8px 0 0; padding-left:20px; font-size:12.5px; line-height:1.7; color:#e2e8f0; }
    .raw-log { margin-top:10px; background:#030712; border:1px solid rgba(148,163,184,0.2); border-radius:10px; padding:10px; font-family:'JetBrains Mono',monospace; font-size:11px; color:#94a3b8; white-space:pre-wrap; word-break:break-all; max-height:150px; overflow:auto; }
    select { width:100%; padding:9px 11px; border-radius:10px; background:#060b16; color:#fff; border:1px solid var(--border); font-family:inherit; font-size:13px; }
    .pulse { animation:p 1.5s infinite; }
    @keyframes p { 0%,100%{opacity:1} 50%{opacity:.45} }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="topbar">
      <div class="brand">
        <div class="brand-icon">🛰️</div>
        <div>
          <div class="title">ThaiFleet USB Force-GPS Unlocker</div>
          <div class="sub">ปลดล็อกสิทธิ์บังคับเปิด GPS อัตโนมัติ + วินิจฉัยจุดผิดพลาดพร้อมรหัส Error แบบเรียลไทม์</div>
        </div>
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <span id="liveDot" class="badge badge-cyan pulse">🔄 กำลังสแกน USB...</span>
        <button class="btn btn-ghost btn-sm" onclick="doResetAdb()">🔄 รีเซ็ต ADB</button>
        <button class="btn btn-ghost btn-sm" onclick="refreshNow()">🔍 สแกนใหม่</button>
      </div>
    </div>

    <!-- 4-Step Visual Progress -->
    <div class="stepper">
      <div class="step" id="st1"><div class="step-num">1</div><div><div class="step-txt">เสียบสาย USB</div><div class="step-sub" id="st1s">รอเชื่อมต่อ</div></div></div>
      <div class="step" id="st2"><div class="step-num">2</div><div><div class="step-txt">แอป v2.7.1</div><div class="step-sub" id="st2s">รอตรวจสอบ</div></div></div>
      <div class="step" id="st3"><div class="step-num">3</div><div><div class="step-txt">ปลดล็อกสิทธิ์ GPS</div><div class="step-sub" id="st3s">ยังไม่ปลดล็อก</div></div></div>
      <div class="step" id="st4"><div class="step-num">4</div><div><div class="step-txt">ทดสอบเปิด GPS</div><div class="step-sub" id="st4s">ยังไม่ทดสอบ</div></div></div>
    </div>

    <div class="grid">
      <!-- Left: Connected Device Live Info -->
      <div class="card">
        <div class="card-title">
          <span>📱 ข้อมูลมือถือที่เชื่อมต่ออยู่</span>
          <span id="devStateBadge" class="badge">รออุปกรณ์</span>
        </div>
        <select id="devSelect" onchange="renderSelected()" style="display:none;margin-bottom:8px;"></select>
        <div id="devEmpty" style="padding:26px 12px;text-align:center;color:var(--muted);font-size:13px;line-height:1.7;border:1px dashed var(--border);border-radius:12px;">
          🔌 <b>ยังไม่ได้เสียบสาย USB มือถือ Android</b><br/>
          เสียบสาย Data USB แล้วเปิด <b>USB Debugging</b><br/>
          โปรแกรมจะตรวจจับให้อัตโนมัติภายใน 2 วินาทีครับ
        </div>
        <div id="devDetails" style="display:none;">
          <div class="info-grid">
            <div class="kv"><div class="k">ยี่ห้อ / รุ่น</div><div class="v" id="dModel">-</div></div>
            <div class="kv"><div class="k">ระบบปฏิบัติการ / แบต</div><div class="v" id="dOs">-</div></div>
            <div class="kv"><div class="k">แอป ThaiFleet ในเครื่อง</div><div class="v" id="dApp">-</div></div>
            <div class="kv"><div class="k">สิทธิ์บังคับเปิด GPS</div><div class="v" id="dPerm">-</div></div>
            <div class="kv"><div class="k">สถานะ GPS ปัจจุบัน</div><div class="v" id="dGps">-</div></div>
            <div class="kv"><div class="k">Serial / ไฟล์ APK ล่าสุด</div><div class="v mono" style="font-size:11.5px;" id="dSerial">-</div></div>
          </div>
        </div>
      </div>

      <!-- Right: 1-Click Actions -->
      <div class="card">
        <div class="card-title">⚡ ปุ่มดำเนินการ (กดเรียง 1 → 2 → 3)</div>
        <div class="actions">
          <button id="btnInstall" class="btn btn-primary" onclick="doInstall()" disabled>📦 1. ติดตั้ง / อัปเดตแอป ThaiFleet ล่าสุดผ่าน USB</button>
          <button id="btnGrant" class="btn btn-green" onclick="doGrant()" disabled>🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS (WRITE_SECURE_SETTINGS)</button>
          <button id="btnTest" class="btn btn-amber" onclick="doTestForceGps()" disabled>🧪 3. ทดสอบจริง! (ปิด GPS → ให้แอปบังคับเปิดเอง)</button>
          <div style="display:flex;gap:8px;margin-top:2px;">
            <button id="btnDevSet" class="btn btn-ghost btn-sm" style="flex:1;" onclick="doOpenDevSettings()" disabled>⚙️ เปิดหน้าตัวเลือกนักพัฒนาบนมือถือ</button>
            <button class="btn btn-ghost btn-sm" onclick="copyReport()">📋 คัดลอก Error</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Diagnostics & Error Code Card -->
    <div class="card">
      <div class="card-title">
        <span>🩺 แผงวินิจฉัยสถานะ &amp; รหัส Error (Debug Console)</span>
        <span id="diagTime" style="font-size:11px;color:var(--muted);"></span>
      </div>
      <div id="diagBox" class="diag-box">
        <div style="font-size:13px;color:var(--muted);">กำลังตรวจสอบการเชื่อมต่อ USB...</div>
      </div>
    </div>
  </div>

<script>
  let LAST_STATE = null;
  let LAST_ACTION_RESULT = null;
  let TEST_PASSED = false;
  let BUSY = false;

  function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
  function getSelectedDevice() {
    if (!LAST_STATE || !LAST_STATE.devices || !LAST_STATE.devices.length) return null;
    const sel = document.getElementById('devSelect');
    const ser = sel.value || LAST_STATE.devices[0].serial;
    return LAST_STATE.devices.find(d => d.serial === ser) || LAST_STATE.devices[0];
  }

  function setStep(id, state, sub) {
    const el = document.getElementById(id);
    el.className = 'step ' + (state || '');
    document.getElementById(id + 's').textContent = sub;
  }

  function renderSelected() {
    const d = getSelectedDevice();
    const empty = document.getElementById('devEmpty');
    const det = document.getElementById('devDetails');
    const stBadge = document.getElementById('devStateBadge');
    const apkName = (LAST_STATE && LAST_STATE.latest_apk) || 'ThaiFleet-v2.7.1-android.apk';

    if (!d) {
      empty.style.display = 'block';
      det.style.display = 'none';
      stBadge.className = 'badge badge-rose';
      stBadge.textContent = 'ยังไม่พบเครื่อง';
      setStep('st1', 'err', 'ยังไม่เสียบสาย');
      setStep('st2', '', 'รอขั้นตอน 1');
      setStep('st3', '', 'รอขั้นตอน 2');
      setStep('st4', '', 'รอขั้นตอน 3');
      ['btnInstall','btnGrant','btnTest','btnDevSet'].forEach(id => document.getElementById(id).disabled = true);
      return;
    }

    if (d.state !== 'device') {
      empty.style.display = 'block';
      empty.innerHTML = d.state === 'unauthorized'
        ? '🔐 <b>พบมือถือแล้ว! กรุณากดปุ่ม "อนุญาต (Allow)" บนหน้าจอมือถือตอนนี้</b>'
        : `⚠️ <b>พบอุปกรณ์สถานะ: ${esc(d.state)}</b> — ลองกด "รีเซ็ต ADB" หรือถอดเสียบสายใหม่`;
      det.style.display = 'none';
      stBadge.className = 'badge badge-amber';
      stBadge.textContent = d.state;
      setStep('st1', 'err', d.state);
      setStep('st2', '', 'รอการอนุญาต');
      setStep('st3', '', 'รอขั้นตอน 2');
      setStep('st4', '', 'รอขั้นตอน 3');
      ['btnInstall','btnGrant','btnTest','btnDevSet'].forEach(id => document.getElementById(id).disabled = true);
      return;
    }

    empty.style.display = 'none';
    det.style.display = 'block';
    stBadge.className = 'badge badge-green';
    stBadge.textContent = '🟢 เชื่อมต่อพร้อมใช้งาน';

    document.getElementById('dModel').textContent = `${d.manufacturer} ${d.model}`;
    document.getElementById('dOs').textContent = `Android ${d.android_ver} (API ${d.sdk_int})` + (d.battery_pct !== null ? ` · แบต ${d.battery_pct}%` : '');
    document.getElementById('dApp').innerHTML = d.app_installed
      ? (d.app_version_code >= 16
          ? `<span style="color:#34d399;">✅ v${esc(d.app_version_name)} (code ${d.app_version_code})</span>`
          : `<span style="color:#fbbf24;">⚠️ เวอร์ชันเก่า v${esc(d.app_version_name)} (ต้องอัปเดต)</span>`)
      : `<span style="color:#fb7185;">❌ ยังไม่ได้ติดตั้ง</span>`;
    document.getElementById('dPerm').innerHTML = d.perm_granted
      ? `<span style="color:#34d399;">🔓 ปลดล็อกแล้ว (พร้อมบังคับเปิด GPS)</span>`
      : `<span style="color:#fbbf24;">🔒 ยังไม่ได้ปลดล็อก</span>`;
    document.getElementById('dGps').innerHTML = d.gps_on
      ? `<span style="color:#34d399;">🟢 เปิดอยู่ (mode ${esc(d.location_mode_raw)})</span>`
      : `<span style="color:#fb7185;">🔴 ปิดอยู่ (mode ${esc(d.location_mode_raw || '0')})</span>`;
    document.getElementById('dSerial').textContent = `${d.serial} · ${apkName}`;

    setStep('st1', 'done', `${d.manufacturer} ${d.model}`);
    const appOk = d.app_installed && d.app_version_code >= 16 && d.perm_declared;
    setStep('st2', appOk ? 'done' : 'active', appOk ? `v${d.app_version_name}` : 'ต้องติดตั้ง/อัปเดต');
    setStep('st3', d.perm_granted ? 'done' : (appOk ? 'active' : ''), d.perm_granted ? 'ปลดล็อกแล้ว' : 'รอกดปลดล็อก');
    setStep('st4', TEST_PASSED ? 'done' : (d.perm_granted ? 'active' : ''), TEST_PASSED ? 'ผ่าน 100%!' : 'พร้อมทดสอบ');

    document.getElementById('btnInstall').disabled = BUSY;
    document.getElementById('btnDevSet').disabled = BUSY;
    document.getElementById('btnGrant').disabled = BUSY || !appOk;
    document.getElementById('btnTest').disabled = BUSY || !d.perm_granted;
  }

  function renderDiag(obj) {
    const box = document.getElementById('diagBox');
    document.getElementById('diagTime').textContent = 'อัปเดต: ' + new Date().toLocaleTimeString('th-TH');
    if (!obj) {
      const d = getSelectedDevice();
      if (d && d.state === 'device' && d.perm_granted) {
        box.className = 'diag-box ok';
        box.innerHTML = `
          <div style="font-weight:700;color:#34d399;font-size:14px;">✅ เครื่องพร้อมใช้งานระบบบังคับเปิด GPS อัตโนมัติแล้ว!</div>
          <div style="font-size:12.5px;color:#cbd5e1;margin-top:4px;">กดปุ่ม <b>"🧪 3. ทดสอบจริง!"</b> เพื่อดูแอปปิดและบังคับเปิด GPS เอง หรือถอดสาย USB แล้วทดสอบกดปุ่ม <b>🛰️ บังคับเปิด GPS</b> จากหน้าแอดมิน https://roman-try.pages.dev/ ได้เลยครับ</div>`;
      } else if (d && d.state === 'device') {
        box.className = 'diag-box';
        box.innerHTML = `<div style="font-size:13px;color:#7dd3fc;">👍 เชื่อมต่อ <b>${esc(d.manufacturer)} ${esc(d.model)}</b> สำเร็จแล้ว! กดปุ่มสีเขียว <b>"🔓 2. ปลดล็อกสิทธิ์บังคับเปิด GPS"</b> ด้านบนได้เลยครับ</div>`;
      }
      return;
    }

    if (obj.ok) {
      box.className = 'diag-box ok';
      box.innerHTML = `
        <div style="font-weight:700;color:#34d399;font-size:14px;">${esc(obj.message)}</div>
        ${obj.raw && (obj.raw.stdout || obj.raw.cmd) ? `<div class="raw-log">$ ${esc(obj.raw.cmd || '')}\n${esc(obj.raw.stdout || '')}</div>` : ''}`;
      return;
    }

    box.className = 'diag-box err';
    const stepsHtml = (obj.steps || []).map(s => `<li>${esc(s)}</li>`).join('');
    const rawTxt = obj.raw ? (`$ ${obj.raw.cmd || ''}\nSTDOUT: ${obj.raw.stdout || '(empty)'}\nSTDERR: ${obj.raw.stderr || '(empty)'}`).trim() : '';
    box.innerHTML = `
      <div style="display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px;">
        <span class="err-code">${esc(obj.error_code || 'ERR-USB-010')}</span>
        <strong style="font-size:14px;color:#fda4af;">${esc(obj.title)}</strong>
      </div>
      <div style="font-size:12.5px;color:#e2e8f0;"><b>📍 จุดที่เกิดปัญหา:</b> ${esc(obj.where || '-')}</div>
      <div style="font-size:12.5px;color:#cbd5e1;margin-top:2px;"><b>🔍 สาเหตุ:</b> ${esc(obj.cause || '-')}</div>
      ${stepsHtml ? `<div style="font-size:12.5px;font-weight:600;color:#fcd34d;margin-top:8px;">🛠️ วิธีแก้ไข:</div><ol class="steps-ul">${stepsHtml}</ol>` : ''}
      ${rawTxt ? `<details style="margin-top:8px;"><summary style="font-size:11.5px;color:#94a3b8;cursor:pointer;">ดูข้อความดิบจาก ADB (Raw Log สำหรับส่งแก้บัค)</summary><div class="raw-log">${esc(rawTxt)}</div></details>` : ''}
    `;
  }

  async function refreshNow() {
    if (BUSY) return;
    try {
      const res = await fetch('/api/status?t=' + Date.now());
      const data = await res.json();
      LAST_STATE = data;
      const dot = document.getElementById('liveDot');
      if (data.devices && data.devices.length && data.devices[0].state === 'device') {
        dot.className = 'badge badge-green';
        dot.textContent = `🟢 พบมือถือ ${data.devices.length} เครื่อง`;
      } else {
        dot.className = 'badge badge-amber pulse';
        dot.textContent = '🔄 กำลังรอสาย USB...';
      }
      const sel = document.getElementById('devSelect');
      const prev = sel.value;
      if (data.devices && data.devices.length > 1) {
        sel.style.display = 'block';
        sel.innerHTML = data.devices.map(d => `<option value="${esc(d.serial)}">${esc(d.manufacturer || d.state)} ${esc(d.model)} (${esc(d.serial)})</option>`).join('');
        if (prev && data.devices.some(d => d.serial === prev)) sel.value = prev;
      } else {
        sel.style.display = 'none';
      }
      renderSelected();
      if (!LAST_ACTION_RESULT || data.diagnosis) {
        renderDiag(data.diagnosis || LAST_ACTION_RESULT);
      }
    } catch {}
  }

  async function runAction(url, label) {
    const d = getSelectedDevice();
    if (!d && url !== '/api/reset-adb') return;
    BUSY = true;
    renderSelected();
    const box = document.getElementById('diagBox');
    box.className = 'diag-box';
    box.innerHTML = `<div style="font-size:13.5px;color:#38bdf8;">⏳ ${esc(label)} กรุณารอสักครู่...</div>`;
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ serial: d ? d.serial : '' }),
      });
      const data = await res.json();
      LAST_ACTION_RESULT = data;
      if (url === '/api/test-force-gps' && data.ok) TEST_PASSED = true;
      renderDiag(data);
    } catch (e) {
      LAST_ACTION_RESULT = { ok: false, error_code: 'ERR-USB-010', title: 'เชื่อมต่อโปรแกรมไม่ได้', where: url, cause: e.message, steps: ['ลองเปิดโปรแกรมใหม่อีกครั้ง'] };
      renderDiag(LAST_ACTION_RESULT);
    } finally {
      BUSY = false;
      await refreshNow();
      if (LAST_ACTION_RESULT) renderDiag(LAST_ACTION_RESULT);
    }
  }

  function doInstall() { runAction('/api/install', 'กำลังติดตั้ง/อัปเดตแอป ThaiFleet ผ่านสาย USB (อาจใช้เวลา 10–20 วินาที)...'); }
  function doGrant() { runAction('/api/grant', 'กำลังปลดล็อกสิทธิ์ WRITE_SECURE_SETTINGS...'); }
  function doTestForceGps() { runAction('/api/test-force-gps', 'กำลังจำลองปิด GPS แล้วสั่งให้แอป ThaiFleet บังคับเปิดเอง...'); }
  function doOpenDevSettings() { runAction('/api/open-dev', 'กำลังเปิดหน้าตัวเลือกนักพัฒนาบนมือถือ...'); }
  function doResetAdb() { runAction('/api/reset-adb', 'กำลังรีเซ็ต ADB Server...'); }

  function copyReport() {
    const report = JSON.stringify({ state: LAST_STATE, last_action: LAST_ACTION_RESULT }, null, 2);
    navigator.clipboard?.writeText(report);
    alert('📋 คัดลอกรายงาน Error & สถานะเครื่องเรียบร้อยแล้ว นำไปวางส่งในแชทได้เลยครับ!');
  }

  refreshNow();
  setInterval(refreshNow, 2500);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/" or parsed.path == "/index.html":
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        elif parsed.path == "/api/status":
            self._send_json(scan_status())
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else "{}"
        try:
            payload = json.loads(body) if body else {}
        except Exception:
            payload = {}
        serial = str(payload.get("serial") or "").strip()

        if parsed.path == "/api/install":
            self._send_json(action_install_apk(serial))
        elif parsed.path == "/api/grant":
            self._send_json(action_grant_permission(serial))
        elif parsed.path == "/api/test-force-gps":
            self._send_json(action_test_force_gps(serial))
        elif parsed.path == "/api/open-dev":
            self._send_json(action_open_dev_settings(serial))
        elif parsed.path == "/api/reset-adb":
            self._send_json(action_reset_adb())
        else:
            self.send_error(404)


def open_app_window(url: str):
    browsers = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for b in browsers:
        if os.path.exists(b):
            try:
                subprocess.Popen(
                    [b, f"--app={url}", "--window-size=980,820"],
                    creationflags=CREATE_NO_WINDOW,
                )
                return
            except Exception:
                pass
    webbrowser.open(url)


def main():
    test_mode = "--check" in sys.argv
    if test_mode:
        print(json.dumps(scan_status(), ensure_ascii=False, indent=2))
        return

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as httpd:
        port = httpd.server_address[1]
        url = f"http://127.0.0.1:{port}/"
        print(f"ThaiFleet USB Force-GPS Unlocker running at {url}", flush=True)
        threading.Timer(0.35, lambda: open_app_window(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
