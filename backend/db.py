import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "thaifleet.db")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)


def hash_password(password: str, salt: Optional[str] = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hex_hash = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), hex_hash)
    except Exception:
        return False


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session():
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'admin',
                password_hash TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                admin_id INTEGER NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                FOREIGN KEY (admin_id) REFERENCES admins(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS drivers (
                id TEXT PRIMARY KEY,
                driver_code TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                vehicle_plate TEXT NOT NULL DEFAULT '',
                vehicle_type TEXT NOT NULL DEFAULT 'รถกระบะตู้ทึบ',
                pin_code TEXT NOT NULL DEFAULT '1234',
                api_token TEXT UNIQUE NOT NULL,
                status TEXT NOT NULL DEFAULT 'offline',
                shift_active INTEGER NOT NULL DEFAULT 0,
                is_suspended INTEGER NOT NULL DEFAULT 0,
                speed_limit_kmh REAL NOT NULL DEFAULT 90.0,
                assigned_zone TEXT NOT NULL DEFAULT 'กทม. - ปริมณฑล',
                last_lat REAL,
                last_lng REAL,
                last_speed_kmh REAL DEFAULT 0,
                last_bearing REAL DEFAULT 0,
                last_accuracy_m REAL DEFAULT 0,
                last_battery_pct INTEGER DEFAULT 100,
                last_is_charging INTEGER DEFAULT 0,
                last_mock_gps INTEGER DEFAULT 0,
                last_seen_at REAL DEFAULT 0,
                is_demo INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS gps_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id TEXT NOT NULL,
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                speed_kmh REAL NOT NULL DEFAULT 0,
                bearing REAL NOT NULL DEFAULT 0,
                accuracy_m REAL NOT NULL DEFAULT 0,
                battery_pct INTEGER NOT NULL DEFAULT 100,
                is_charging INTEGER NOT NULL DEFAULT 0,
                is_mock INTEGER NOT NULL DEFAULT 0,
                recorded_at REAL NOT NULL,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_gps_logs_driver_time ON gps_logs(driver_id, recorded_at DESC);

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                job_code TEXT UNIQUE NOT NULL,
                driver_id TEXT,
                customer_name TEXT NOT NULL,
                pickup_address TEXT NOT NULL,
                dropoff_address TEXT NOT NULL,
                dropoff_lat REAL,
                dropoff_lng REAL,
                cargo_note TEXT NOT NULL DEFAULT '',
                cod_amount REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'assigned',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS ocr_pods (
                id TEXT PRIMARY KEY,
                driver_id TEXT NOT NULL,
                job_id TEXT,
                doc_type TEXT NOT NULL DEFAULT 'ใบส่งของ / POD',
                waybill_no TEXT NOT NULL DEFAULT '',
                ocr_text TEXT NOT NULL DEFAULT '',
                extracted_json TEXT NOT NULL DEFAULT '{}',
                image_path TEXT NOT NULL DEFAULT '',
                lat REAL,
                lng REAL,
                verified_status TEXT NOT NULL DEFAULT 'pending',
                verified_by TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS geofences (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                zone_type TEXT NOT NULL DEFAULT 'hub',
                center_lat REAL NOT NULL,
                center_lng REAL NOT NULL,
                radius_m REAL NOT NULL DEFAULT 500,
                color TEXT NOT NULL DEFAULT '#38bdf8',
                active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id TEXT,
                severity TEXT NOT NULL DEFAULT 'warning',
                alert_type TEXT NOT NULL,
                message TEXT NOT NULL,
                lat REAL,
                lng REAL,
                acknowledged INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_alerts_time ON alerts(created_at DESC);

            CREATE TABLE IF NOT EXISTS driver_commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                driver_id TEXT NOT NULL,
                command_type TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                created_by TEXT NOT NULL DEFAULT 'admin',
                created_at REAL NOT NULL,
                acked_at REAL DEFAULT 0,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS webboard_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL DEFAULT 'ประกาศบริษัท',
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                author_name TEXT NOT NULL,
                author_role TEXT NOT NULL DEFAULT 'admin',
                driver_id TEXT,
                pinned INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'open',
                attachment_path TEXT NOT NULL DEFAULT '',
                lat REAL,
                lng REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS webboard_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                author_name TEXT NOT NULL,
                author_role TEXT NOT NULL DEFAULT 'driver',
                content TEXT NOT NULL,
                created_at REAL NOT NULL,
                FOREIGN KEY (post_id) REFERENCES webboard_posts(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                details TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS attendance_logs (
                id TEXT PRIMARY KEY,
                driver_id TEXT NOT NULL,
                check_type TEXT NOT NULL DEFAULT 'check_in',
                photo_path TEXT NOT NULL DEFAULT '',
                note TEXT NOT NULL DEFAULT '',
                lat REAL,
                lng REAL,
                zone_name TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_attendance_time ON attendance_logs(created_at DESC);

            CREATE TABLE IF NOT EXISTS cod_slips (
                id TEXT PRIMARY KEY,
                driver_id TEXT NOT NULL,
                job_id TEXT,
                ref_no TEXT NOT NULL DEFAULT '',
                bank_name TEXT NOT NULL DEFAULT '',
                amount_thb REAL NOT NULL DEFAULT 0,
                recipient_name TEXT NOT NULL DEFAULT '',
                ocr_text TEXT NOT NULL DEFAULT '',
                image_path TEXT NOT NULL DEFAULT '',
                image_sha256 TEXT NOT NULL DEFAULT '',
                is_duplicate INTEGER NOT NULL DEFAULT 0,
                fraud_flags TEXT NOT NULL DEFAULT '',
                verify_status TEXT NOT NULL DEFAULT 'pending',
                verified_by TEXT NOT NULL DEFAULT '',
                lat REAL,
                lng REAL,
                created_at REAL NOT NULL,
                FOREIGN KEY (driver_id) REFERENCES drivers(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_cod_slips_time ON cod_slips(created_at DESC);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS geocode_cache (
                grid_key TEXT PRIMARY KEY,
                province TEXT NOT NULL DEFAULT '',
                district TEXT NOT NULL DEFAULT '',
                subdistrict TEXT NOT NULL DEFAULT '',
                road_or_village TEXT NOT NULL DEFAULT '',
                full_label TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cell_towers (
                tower_key TEXT PRIMARY KEY,
                radio TEXT NOT NULL DEFAULT '',
                mcc INTEGER NOT NULL,
                mnc INTEGER NOT NULL,
                lac INTEGER NOT NULL,
                cid INTEGER NOT NULL,
                operator_name TEXT NOT NULL DEFAULT '',
                lat REAL NOT NULL,
                lng REAL NOT NULL,
                range_m REAL NOT NULL DEFAULT 800,
                samples INTEGER NOT NULL DEFAULT 1,
                source TEXT NOT NULL DEFAULT 'fleet_gps',
                updated_at REAL NOT NULL
            );
            """
        )

        # Safe additive schema migrations for existing databases (HR profile + Enterprise MDM device health)
        driver_extra_cols = [
            ("nickname", "TEXT NOT NULL DEFAULT ''"),
            ("line_id", "TEXT NOT NULL DEFAULT ''"),
            ("emergency_contact", "TEXT NOT NULL DEFAULT ''"),
            ("emergency_phone", "TEXT NOT NULL DEFAULT ''"),
            ("license_no", "TEXT NOT NULL DEFAULT ''"),
            ("license_type", "TEXT NOT NULL DEFAULT 'ท.2'"),
            ("license_expiry", "TEXT NOT NULL DEFAULT ''"),
            ("employee_id", "TEXT NOT NULL DEFAULT ''"),
            ("vehicle_brand", "TEXT NOT NULL DEFAULT ''"),
            ("address", "TEXT NOT NULL DEFAULT ''"),
            ("approval_status", "TEXT NOT NULL DEFAULT 'approved'"),
            ("consent_accepted", "INTEGER NOT NULL DEFAULT 1"),
            ("consent_at", "REAL DEFAULT 0"),
            ("device_model", "TEXT NOT NULL DEFAULT ''"),
            ("device_os", "TEXT NOT NULL DEFAULT ''"),
            ("app_version", "TEXT NOT NULL DEFAULT ''"),
            ("network_type", "TEXT NOT NULL DEFAULT ''"),
            ("mdm_managed", "INTEGER NOT NULL DEFAULT 0"),
            ("mdm_asset_tag", "TEXT NOT NULL DEFAULT ''"),
            ("profile_photo_path", "TEXT NOT NULL DEFAULT ''"),
            ("license_photo_path", "TEXT NOT NULL DEFAULT ''"),
            ("vehicle_photo_path", "TEXT NOT NULL DEFAULT ''"),
            ("admin_notes", "TEXT NOT NULL DEFAULT ''"),
            ("gps_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("offline_reason", "TEXT NOT NULL DEFAULT ''"),
            ("cell_radio", "TEXT NOT NULL DEFAULT ''"),
            ("cell_mcc", "INTEGER NOT NULL DEFAULT 0"),
            ("cell_mnc", "INTEGER NOT NULL DEFAULT 0"),
            ("cell_lac", "INTEGER NOT NULL DEFAULT 0"),
            ("cell_cid", "INTEGER NOT NULL DEFAULT 0"),
            ("cell_dbm", "INTEGER NOT NULL DEFAULT 0"),
            ("cell_operator", "TEXT NOT NULL DEFAULT ''"),
            ("cell_lat", "REAL"),
            ("cell_lng", "REAL"),
            ("cell_range_m", "REAL DEFAULT 0"),
            ("cell_updated_at", "REAL DEFAULT 0"),
        ]
        existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(drivers)").fetchall()}
        for col_name, col_def in driver_extra_cols:
            if col_name not in existing_cols:
                conn.execute(f"ALTER TABLE drivers ADD COLUMN {col_name} {col_def}")
        ct_cols = {r["name"] for r in conn.execute("PRAGMA table_info(cell_towers)").fetchall()}
        if "range_m" not in ct_cols:
            conn.execute("ALTER TABLE cell_towers ADD COLUMN range_m REAL NOT NULL DEFAULT 800")

        # Performance PRAGMAs for high-concurrency logistics tracking
        conn.execute("PRAGMA cache_size=-32000;")
        conn.execute("PRAGMA temp_store=MEMORY;")

        # Seed default admin
        existing_admin = conn.execute("SELECT id FROM admins WHERE username = 'admin'").fetchone()
        if not existing_admin:
            conn.execute(
                "INSERT INTO admins (username, full_name, role, password_hash, created_at) VALUES (?, ?, ?, ?, ?)",
                ("admin", "ผู้จัดการศูนย์ควบคุม (Super Admin)", "superadmin", hash_password("admin1234"), time.time()),
            )

        # Seed settings
        defaults = {
            "company_name": "ThaiFleet Logistics & OCR Command",
            "demo_simulator_enabled": "1",
            "speed_limit_default": "90",
            "offline_timeout_sec": "120",
            "google_maps_api_key": "",
            "ocr_remote_url": "http://127.0.0.1:8088",
            "fuel_price_per_liter": "34.50",
            "km_per_liter_default": "10.5",
            "daily_allowance_thb": "350",
            "per_job_bonus_thb": "50",
            "company_bank_account_name": "บจก. ไทยฟลีท โลจิสติกส์",
            "slip_verify_api_key": "",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        # Seed sample attendance logs only if demo drivers exist
        if conn.execute("SELECT COUNT(*) FROM attendance_logs").fetchone()[0] == 0:
            now = time.time()
            att_rows = [
                ("att-init-1", "drv-001", "check_in", "", "เริ่มกะเช้า ตรวจเช็กรถและลมยางเรียบร้อย", 13.6682, 100.6440, "ศูนย์กระจายสินค้า บางนา (HQ Hub)", now - 10800),
                ("att-init-2", "drv-002", "check_in", "", "รับสินค้าห้องเย็นรอบเช้า พร้อมออกส่งสีลม", 13.7262, 100.5234, "โซนส่งด่วน สีลม-สาทร", now - 9000),
            ]
            for r in att_rows:
                if conn.execute("SELECT 1 FROM drivers WHERE id = ?", (r[1],)).fetchone():
                    conn.execute(
                        "INSERT INTO attendance_logs (id, driver_id, check_type, photo_path, note, lat, lng, zone_name, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        r,
                    )

        # Seed geofences if empty
        if conn.execute("SELECT COUNT(*) FROM geofences").fetchone()[0] == 0:
            now = time.time()
            zones = [
                ("gf-hub-bkk", "ศูนย์กระจายสินค้า บางนา (HQ Hub)", "hub", 13.6682, 100.6440, 800, "#22c55e", 1, now),
                ("gf-hub-ayutthaya", "คลังสินค้า วังน้อย อยุธยา", "warehouse", 14.2280, 100.7160, 1000, "#38bdf8", 1, now),
                ("gf-port-laemchabang", "ท่าเรือแหลมฉบัง ชลบุรี", "customer", 13.0827, 100.8832, 1200, "#f59e0b", 1, now),
                ("gf-bkk-center", "โซนส่งด่วน สีลม-สาทร", "delivery", 13.7262, 100.5234, 900, "#a855f7", 1, now),
            ]
            conn.executemany(
                "INSERT INTO geofences (id, name, zone_type, center_lat, center_lng, radius_m, color, active, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                zones,
            )

        # Seed realistic Thai logistics drivers if empty
        if conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0] == 0:
            now = time.time()
            demo_drivers = [
                ("drv-001", "DRV-001", "สมชาย ใจกล้า", "081-234-5678", "72-4891 กทม.", "รถบรรทุก 6 ล้อ ตู้ทึบ", "1234", "tok_drv_001_demo", "moving", 1, 0, 90, "บางนา - ชลบุรี (EEC)", 13.6682, 100.6440, 68.5, 135, 6.2, 87, 1, 0, now, 1, now),
                ("drv-002", "DRV-002", "วีระพล สายด่วน", "089-777-2311", "3ฒฆ-9012 กทม.", "รถกระบะห้องเย็น", "1234", "tok_drv_002_demo", "moving", 1, 0, 95, "สีลม - สาทร - พระราม 3", 13.7367, 100.5231, 42.0, 210, 5.0, 74, 0, 0, now, 1, now),
                ("drv-003", "DRV-003", "กิตติศักดิ์ มั่นคง", "086-554-8899", "70-8124 นครปฐม", "รถเทรลเลอร์ 10 ล้อ", "1234", "tok_drv_003_demo", "moving", 1, 0, 85, "รังสิต - วังน้อย อยุธยา", 13.9888, 100.6177, 79.4, 15, 7.5, 92, 1, 0, now, 1, now),
                ("drv-004", "DRV-004", "อนุชา ขนส่งไว", "092-118-4500", "2ฒผ-3319 กทม.", "รถกระบะคอกสูง", "1234", "tok_drv_004_demo", "idle", 1, 0, 90, "ลาดกระบัง - สุวรรณภูมิ", 13.7220, 100.7520, 0.0, 90, 4.8, 41, 0, 0, now, 1, now),
                ("drv-real-1", "DRV-101", "คนขับทดสอบ APK (เครื่องจริง)", "080-000-0101", "กข-9999 กทม.", "รถกระบะตู้ทึบ", "1234", "tok_drv_101_real", "offline", 0, 0, 90, "ทั่วประเทศ", 13.7563, 100.5018, 0.0, 0, 10.0, 100, 0, 0, 0, 0, now),
            ]
            conn.executemany(
                """
                INSERT INTO drivers (
                    id, driver_code, full_name, phone, vehicle_plate, vehicle_type, pin_code,
                    api_token, status, shift_active, is_suspended, speed_limit_kmh, assigned_zone,
                    last_lat, last_lng, last_speed_kmh, last_bearing, last_accuracy_m,
                    last_battery_pct, last_is_charging, last_mock_gps, last_seen_at, is_demo, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                demo_drivers,
            )

        # Enrich seeded demo drivers with realistic HR & Enterprise MDM fields if still blank
        demo_enrich = [
            ("drv-001", "พี่ชาย", "somchai_logi", "นางสมหญิง ใจกล้า", "081-999-1122", "65001284", "ท.2 (รถบรรทุก)", "2028-08-15", "EMP-001", "Isuzu FRR 210", "บางนา กรุงเทพฯ", "Samsung Galaxy XCover 6 Pro", "Android 14", "1.1.0", "5G", 1, "MDM-TRK-001"),
            ("drv-002", "พล", "weerapol_exp", "นายวิชัย สายด่วน", "089-888-3344", "64009912", "บ.1 / รถห้องเย็น", "2027-05-20", "EMP-002", "Toyota Hilux Revo ตู้เย็น", "สาทร กรุงเทพฯ", "Samsung Galaxy A54", "Android 14", "1.1.0", "5G", 1, "MDM-VAN-002"),
            ("drv-003", "กิต", "kitti_10w", "นางมาลี มั่นคง", "086-444-7766", "63005521", "ท.3 (รถพ่วง/เทรลเลอร์)", "2027-11-30", "EMP-003", "Hino Victor 500", "สามพราน นครปฐม", "Xiaomi Redmi Note 13", "Android 14", "1.1.0", "4G", 1, "MDM-TRL-003"),
            ("drv-004", "นุ", "anucha_fast", "นายสมปอง ขนส่งไว", "092-333-9900", "66004120", "ท.1 / บ.1", "2029-01-10", "EMP-004", "Isuzu D-Max คอกสูง", "ลาดกระบัง กรุงเทพฯ", "OPPO A78", "Android 13", "1.1.0", "4G", 0, ""),
            ("drv-real-1", "ทดสอบ", "test_driver", "ศูนย์ควบคุมกลาง", "02-000-8899", "66009999", "ท.2 (รถบรรทุก)", "2028-12-31", "EMP-101", "Toyota Revo ตู้ทึบ", "กรุงเทพมหานคร", "รอเชื่อมต่อจาก APK", "-", "1.1.0", "-", 0, "MDM-TEST-101"),
        ]
        for row in demo_enrich:
            conn.execute(
                """
                UPDATE drivers SET
                    nickname = CASE WHEN nickname = '' THEN ? ELSE nickname END,
                    line_id = CASE WHEN line_id = '' THEN ? ELSE line_id END,
                    emergency_contact = CASE WHEN emergency_contact = '' THEN ? ELSE emergency_contact END,
                    emergency_phone = CASE WHEN emergency_phone = '' THEN ? ELSE emergency_phone END,
                    license_no = CASE WHEN license_no = '' THEN ? ELSE license_no END,
                    license_type = CASE WHEN license_type = 'ท.2' THEN ? ELSE license_type END,
                    license_expiry = CASE WHEN license_expiry = '' THEN ? ELSE license_expiry END,
                    employee_id = CASE WHEN employee_id = '' THEN ? ELSE employee_id END,
                    vehicle_brand = CASE WHEN vehicle_brand = '' THEN ? ELSE vehicle_brand END,
                    address = CASE WHEN address = '' THEN ? ELSE address END,
                    device_model = CASE WHEN device_model = '' THEN ? ELSE device_model END,
                    device_os = CASE WHEN device_os = '' THEN ? ELSE device_os END,
                    app_version = CASE WHEN app_version = '' THEN ? ELSE app_version END,
                    network_type = CASE WHEN network_type = '' THEN ? ELSE network_type END,
                    mdm_managed = CASE WHEN mdm_managed = 0 THEN ? ELSE mdm_managed END,
                    mdm_asset_tag = CASE WHEN mdm_asset_tag = '' THEN ? ELSE mdm_asset_tag END
                WHERE id = ?
                """,
                row[1:] + (row[0],),
            )

        # Seed sample jobs
        if conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0:
            now = time.time()
            jobs = [
                ("job-1001", "WB-2026-0081", "drv-001", "บจก. สยามอินดัสเทรียล ชลบุรี", "ศูนย์บางนา กม.12", "นิคมอมตะซิตี้ ชลบุรี", 13.4125, 101.0050, "พาเลทอะไหล่เครื่องจักร 12 ลัง", 0, "in_transit", now - 3600, now - 1200),
                ("job-1002", "WB-2026-0082", "drv-002", "โรงพยาบาลและคลินิก สีลม", "คลังห้องเย็น บางนา", "ถ.สีลม แขวงสุริยวงศ์ กทม.", 13.7262, 100.5234, "เวชภัณฑ์ควบคุมอุณหภูมิ 2-8°C", 18500, "in_transit", now - 2400, now - 600),
                ("job-1003", "WB-2026-0083", "drv-003", "ศูนย์กระจายสินค้า วังน้อย", "ท่าเรือคลองเตย", "คลังวังน้อย อยุธยา", 14.2280, 100.7160, "ตู้สินค้าอุปโภคบริโภค 8 ตัน", 0, "in_transit", now - 4800, now - 900),
                ("job-1004", "WB-2026-0084", "drv-real-1", "บจก. ไทยเทรดดิ้ง เซ็นเตอร์", "ศูนย์บางนา HQ", "สาขาพระราม 9 กทม.", 13.7580, 100.5655, "เอกสารและพัสดุทดสอบสแกน OCR ใบส่งของ", 4500, "assigned", now - 900, now - 900),
            ]
            conn.executemany(
                "INSERT INTO jobs (id, job_code, driver_id, customer_name, pickup_address, dropoff_address, dropoff_lat, dropoff_lng, cargo_note, cod_amount, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                jobs,
            )

        # Seed sample OCR POD only if drv-001 exists
        if conn.execute("SELECT COUNT(*) FROM ocr_pods").fetchone()[0] == 0 and conn.execute("SELECT 1 FROM drivers WHERE id = 'drv-001'").fetchone():
            now = time.time()
            sample_ocr = (
                "ใบส่งสินค้า / DELIVERY ORDER\n"
                "เลขที่เอกสาร: WB-2026-0079\n"
                "วันที่: 02/12/2569\n"
                "ผู้รับ: บจก. อีสเทิร์น โลจิสติกส์ จำกัด\n"
                "รายการ: อะไหล่ยนต์ จำนวน 24 กล่อง (ครบถ้วนสมบูรณ์)\n"
                "ยอดเก็บเงินปลายทาง (COD): 12,450.00 บาท\n"
                "ผู้รับสินค้า: คุณนภา วงศ์สุวรรณ (เซ็นรับแล้ว)"
            )
            extracted = {
                "waybill_no": "WB-2026-0079",
                "amount_thb": "12,450.00",
                "boxes": "24",
                "recipient": "บจก. อีสเทิร์น โลจิสติกส์ จำกัด",
                "engine": "ThaiOCR-OnDevice-Tesseract",
            }
            conn.execute(
                """
                INSERT INTO ocr_pods (id, driver_id, job_id, doc_type, waybill_no, ocr_text, extracted_json, image_path, lat, lng, verified_status, verified_by, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                ("pod-init-1", "drv-001", "job-1001", "ใบส่งสินค้า / POD", "WB-2026-0079", sample_ocr, json.dumps(extracted, ensure_ascii=False), "", 13.5621, 100.8124, "approved", "admin", now - 5400),
            )

        # Seed sample Webboard posts
        if conn.execute("SELECT COUNT(*) FROM webboard_posts").fetchone()[0] == 0:
            now = time.time()
            conn.execute(
                """
                INSERT INTO webboard_posts (category, title, content, author_name, author_role, pinned, status, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    "ประกาศบริษัท",
                    "📌 แนวทางการเปิดแอป GPS พื้นหลัง + สแกนใบส่งของด้วย OCR ทุกเที่ยววิ่ง",
                    "ขอให้พนักงานขับรถทุกท่านเปิดแอป ThaiFleet Driver ค้างไว้ตลอดกะการทำงาน เพื่อให้ระบบติดตามพิกัดเบื้องหลังทำงานต่อเนื่อง และหลังส่งของเสร็จทุกจุดให้กด 'สแกนใบส่งของ OCR' ถ่ายบิลส่งเข้าระบบทันทีเพื่อตัดยอดเบี้ยเลี้ยงอัตโนมัติครับ",
                    "ผู้จัดการศูนย์ควบคุม (Admin)",
                    "admin",
                    1,
                    "open",
                    now - 7200,
                    now - 7200,
                ),
            )
            post2 = conn.execute(
                """
                INSERT INTO webboard_posts (category, title, content, author_name, author_role, driver_id, pinned, status, lat, lng, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    "แจ้งสภาพจราจร/หน้างาน",
                    "แจ้งเตือน: ถนนบางนา-ตราด กม.18 ขาออก มีงานซ่อมผิวทาง รถติดสะสม",
                    "แจ้งเพื่อนร่วมงานสายชลบุรี-แหลมฉบัง ช่วง กม.18 ช่องทางด่วนปิด 1 เลน แนะนำขึ้นทางด่วนบูรพาวิถีจะประหยัดเวลาได้ประมาณ 25 นาทีครับ",
                    "สมชาย ใจกล้า (DRV-001)",
                    "driver",
                    "drv-001",
                    0,
                    "open",
                    13.6190,
                    100.7360,
                    now - 1800,
                    now - 1800,
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO webboard_comments (post_id, author_name, author_role, content, created_at) VALUES (?,?,?,?,?)",
                (post2, "ผู้จัดการศูนย์ควบคุม (Admin)", "admin", "รับทราบครับ อนุมัติเบิกค่าทางด่วนบูรพาวิถีได้ตามจริง เก็บสลิปสแกน OCR เข้าระบบได้เลย", now - 1500),
            )

        # Seed sample alert
        if conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == 0:
            now = time.time()
            conn.execute(
                "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,?,?)",
                ("drv-004", "info", "IDLE_LONG", "อนุชา ขนส่งไว (2ฒผ-3319 กทม.) จอดรถนิ่งเกิน 20 นาที บริเวณลาดกระบัง", 13.7220, 100.7520, 0, now - 600),
            )


def log_audit(conn: sqlite3.Connection, actor: str, action: str, target: str = "", details: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target, details, created_at) VALUES (?, ?, ?, ?, ?)",
        (actor, action, target, details, time.time()),
    )


def rows_to_dicts(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]
