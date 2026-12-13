import asyncio
import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import secrets
import socket
import time
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from pydantic import BaseModel
import uvicorn

from db import (
    BASE_DIR,
    DB_PATH,
    UPLOAD_DIR,
    db_session,
    hash_password,
    init_db,
    log_audit,
    rows_to_dicts,
    verify_password,
)

PROJECT_ROOT = os.path.dirname(BASE_DIR)
STATIC_DIR = os.path.join(BASE_DIR, "static")
APK_LATEST_VERSION_CODE = 17
APK_LATEST_VERSION_NAME = "2.7.1"
APK_DOWNLOAD_NAME = f"ThaiFleet-v{APK_LATEST_VERSION_NAME}-android.apk"
APK_PATH = os.path.join(PROJECT_ROOT, "dist", APK_DOWNLOAD_NAME)
PUBLIC_URL_FILE = os.path.join(PROJECT_ROOT, "live_public_url.txt")
OWNER_KEY_FILE = os.path.join(PROJECT_ROOT, "🔑_กุญแจแอดมินส่วนตัว_ห้ามแชร์.txt")
APK_RELEASE_NOTES = "อัปเดต (v2.7.1): แก้บัคสลับเปิด GPS อัตโนมัติบน Android 10-16 (เพิ่ม fallback location_providers_allowed + รอ LocationManagerService Sync 300ms) และเพิ่มโหมดทดสอบ Force GPS ร่วมกับโปรแกรมปลดล็อก USB รุ่นใหม่"

app = FastAPI(title="ThaiFleet Logistics & OCR Command Center", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# -------------------- WebSocket Connection Hub --------------------
class LiveHub:
    def __init__(self) -> None:
        self.clients: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self.clients.discard(ws)

    async def broadcast(self, event_type: str, data: Any) -> None:
        if not self.clients:
            return
        payload = json.dumps({"event": event_type, "data": data, "ts": time.time()}, ensure_ascii=False)
        dead: List[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


hub = LiveHub()


# -------------------- Utility Functions --------------------
def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_bearing(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def parse_thai_logistics_ocr(text: str) -> Dict[str, Any]:
    """Structured logistics field extraction from Thai/English OCR text."""
    clean = (text or "").strip()
    waybill = ""
    for pat in [
        r"(?:เลขที่(?:เอกสาร|บิล|ใบส่งของ)?|Waybill|WB|DO|INV|Tracking)[:\s#-]*([A-Z0-9][A-Z0-9\-/]{3,24})",
        r"\b((?:WB|DO|INV|TH|EXP|POD)[-/]?\d{4,14})\b",
    ]:
        m = re.search(pat, clean, re.IGNORECASE)
        if m:
            waybill = m.group(1).strip()
            break

    amount = ""
    m_amt = re.search(
        r"(?:COD|ยอด(?:รวม|สุทธิ|เก็บเงิน(?:ปลายทาง)?)?|Total|Amount)[:\s]*([0-9]{1,3}(?:,[0-9]{3})*(?:\.[0-9]{2})?|[0-9]+(?:\.[0-9]{2})?)\s*(?:บาท|THB|฿)?",
        clean,
        re.IGNORECASE,
    )
    if m_amt:
        amount = m_amt.group(1)

    boxes = ""
    m_box = re.search(r"(?:จำนวน|กล่อง|ลัง|ชิ้น|พาเลท|Qty|Boxes)[:\s]*([0-9]{1,5})", clean, re.IGNORECASE)
    if m_box:
        boxes = m_box.group(1)

    recipient = ""
    m_rec = re.search(r"(?:ผู้รับ(?:สินค้า)?|ลูกค้า|Customer|To)[:\s]+([^\n]{2,60})", clean, re.IGNORECASE)
    if m_rec:
        recipient = m_rec.group(1).strip()

    date_str = ""
    m_date = re.search(r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})", clean)
    if m_date:
        date_str = m_date.group(1)

    phone = ""
    m_phone = re.search(r"(0[689]\d[- ]?\d{3}[- ]?\d{4})", clean)
    if m_phone:
        phone = m_phone.group(1)

    return {
        "waybill_no": waybill,
        "amount_thb": amount,
        "boxes": boxes,
        "recipient": recipient,
        "doc_date": date_str,
        "phone": phone,
        "char_count": len(clean),
    }


def save_base64_image(raw_b64: str, prefix: str) -> str:
    if not raw_b64 or not raw_b64.strip():
        return ""
    try:
        ext = "jpg"
        header = ""
        payload = raw_b64
        if "," in raw_b64:
            header, payload = raw_b64.split(",", 1)
        if "image/png" in header.lower():
            ext = "png"
        elif "image/webp" in header.lower():
            ext = "webp"
        img_bytes = base64.b64decode(payload)
        if len(img_bytes) < 32:
            return ""
        fname = f"{prefix}_{uuid.uuid4().hex[:8]}.{ext}"
        with open(os.path.join(UPLOAD_DIR, fname), "wb") as f:
            f.write(img_bytes)
        return f"/api/uploads/{fname}"
    except Exception:
        return ""


def require_admin_editor(admin: Dict[str, Any]) -> None:
    if admin.get("role") not in ("superadmin", "dispatcher"):
        raise HTTPException(status_code=403, detail="เมนูนี้เฉพาะผู้ดูแลระบบ (Super Admin / Dispatcher) เท่านั้น")


def get_setting(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


# -------------------- Auth Helpers --------------------
def get_current_admin(authorization: Optional[str] = Header(default=None), token_q: Optional[str] = Query(default=None, alias="token")) -> Dict[str, Any]:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif token_q:
        token = token_q.strip()

    if not token:
        raise HTTPException(status_code=401, detail="กรุณาเข้าสู่ระบบผู้ดูแล (Unauthorized)")

    with db_session() as conn:
        row = conn.execute(
            """
            SELECT a.id, a.username, a.full_name, a.role, s.expires_at
            FROM sessions s JOIN admins a ON a.id = s.admin_id
            WHERE s.token = ?
            """,
            (token,),
        ).fetchone()
        if not row or row["expires_at"] < time.time():
            raise HTTPException(status_code=401, detail="เซสชันหมดอายุ กรุณาเข้าสู่ระบบใหม่")
        return dict(row)


def get_current_driver(x_driver_token: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    if not x_driver_token:
        raise HTTPException(status_code=401, detail="Missing X-Driver-Token")
    with db_session() as conn:
        row = conn.execute("SELECT * FROM drivers WHERE api_token = ?", (x_driver_token.strip(),)).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="Invalid driver token")
        if row["is_suspended"]:
            raise HTTPException(status_code=403, detail="บัญชีพนักงานถูกระงับการใช้งานชั่วคราว กรุณาติดต่อศูนย์ควบคุม")
        return dict(row)


# -------------------- Pydantic Schemas --------------------
class AdminLoginReq(BaseModel):
    username: str
    password: str


class DriverLoginReq(BaseModel):
    driver_code: str
    pin_code: str


class DriverCreateReq(BaseModel):
    driver_code: str
    full_name: str
    nickname: str = ""
    phone: str = ""
    line_id: str = ""
    emergency_contact: str = ""
    emergency_phone: str = ""
    license_no: str = ""
    license_type: str = "ท.2 (รถบรรทุก)"
    license_expiry: str = ""
    employee_id: str = ""
    vehicle_plate: str = ""
    vehicle_brand: str = ""
    vehicle_type: str = "รถกระบะตู้ทึบ"
    address: str = ""
    pin_code: str = "1234"
    speed_limit_kmh: float = 90.0
    assigned_zone: str = "กทม. - ปริมณฑล"
    mdm_asset_tag: str = ""
    admin_notes: str = ""
    profile_photo_base64: str = ""
    license_photo_base64: str = ""
    vehicle_photo_base64: str = ""


class DriverRegisterReq(BaseModel):
    full_name: str
    nickname: str = ""
    phone: str
    line_id: str = ""
    emergency_contact: str = ""
    emergency_phone: str = ""
    license_no: str = ""
    license_type: str = "ท.2 (รถบรรทุก)"
    license_expiry: str = ""
    employee_id: str = ""
    vehicle_plate: str
    vehicle_brand: str = ""
    vehicle_type: str = "รถกระบะตู้ทึบ"
    address: str = ""
    pin_code: str = "1234"
    assigned_zone: str = "กทม. - ปริมณฑล"
    consent_accepted: bool = True
    device_model: str = ""
    device_os: str = ""
    app_version: str = "1.2.0"
    mdm_managed: int = 0
    mdm_asset_tag: str = ""
    profile_photo_base64: str = ""
    license_photo_base64: str = ""
    vehicle_photo_base64: str = ""


class DriverUpdateReq(BaseModel):
    full_name: Optional[str] = None
    nickname: Optional[str] = None
    phone: Optional[str] = None
    line_id: Optional[str] = None
    emergency_contact: Optional[str] = None
    emergency_phone: Optional[str] = None
    license_no: Optional[str] = None
    license_type: Optional[str] = None
    license_expiry: Optional[str] = None
    employee_id: Optional[str] = None
    vehicle_plate: Optional[str] = None
    vehicle_brand: Optional[str] = None
    vehicle_type: Optional[str] = None
    address: Optional[str] = None
    pin_code: Optional[str] = None
    speed_limit_kmh: Optional[float] = None
    assigned_zone: Optional[str] = None
    is_suspended: Optional[int] = None
    approval_status: Optional[str] = None
    mdm_asset_tag: Optional[str] = None
    admin_notes: Optional[str] = None
    profile_photo_base64: Optional[str] = None
    license_photo_base64: Optional[str] = None
    vehicle_photo_base64: Optional[str] = None


class TelemetryPoint(BaseModel):
    lat: float
    lng: float
    speed_kmh: float = 0.0
    bearing: float = 0.0
    accuracy_m: float = 10.0
    battery_pct: int = -1
    is_charging: int = 0
    is_mock: int = 0
    gps_enabled: int = 1
    device_model: str = ""
    device_os: str = ""
    app_version: str = ""
    network_type: str = ""
    mdm_managed: Optional[int] = None
    mdm_asset_tag: str = ""
    cell_radio: str = ""
    cell_mcc: int = 0
    cell_mnc: int = 0
    cell_lac: int = 0
    cell_cid: int = 0
    cell_dbm: int = 0
    cell_operator: str = ""
    recorded_at: Optional[float] = None


class AdminCreateReq(BaseModel):
    username: str
    full_name: str
    password: str
    role: str = "dispatcher"  # superadmin | dispatcher | accounting | viewer


class TelemetryBatchReq(BaseModel):
    points: List[TelemetryPoint]


class DriverCommandReq(BaseModel):
    command_type: str  # MESSAGE | PING_NOW | CHECKIN_REQUIRED | SOUND_ALARM | SUSPEND
    title: str = "คำสั่งจากศูนย์ควบคุม"
    message: str = ""
    urgent: bool = True


class ShiftReq(BaseModel):
    active: bool


class JobCreateReq(BaseModel):
    job_code: Optional[str] = None
    driver_id: Optional[str] = None
    customer_name: str
    pickup_address: str
    dropoff_address: str
    dropoff_lat: Optional[float] = None
    dropoff_lng: Optional[float] = None
    cargo_note: str = ""
    cod_amount: float = 0.0


class JobStatusReq(BaseModel):
    status: str


class OcrPodSubmitReq(BaseModel):
    job_id: Optional[str] = None
    doc_type: str = "ใบส่งของ / POD"
    waybill_no: str = ""
    ocr_text: str = ""
    image_base64: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None


class OcrVerifyReq(BaseModel):
    verified_status: str  # approved | rejected | pending


class WebboardPostReq(BaseModel):
    category: str = "ประกาศบริษัท"
    title: str
    content: str
    pinned: int = 0
    lat: Optional[float] = None
    lng: Optional[float] = None


class WebboardCommentReq(BaseModel):
    content: str


class GeofenceCreateReq(BaseModel):
    name: str
    zone_type: str = "hub"
    center_lat: float
    center_lng: float
    radius_m: float = 500
    color: str = "#38bdf8"


class SettingsUpdateReq(BaseModel):
    settings: Dict[str, str]


class AttendanceSubmitReq(BaseModel):
    check_type: str = "check_in"  # check_in | check_out
    note: str = ""
    photo_base64: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None


class RouteEtaReq(BaseModel):
    origin_lat: float
    origin_lng: float
    dest_lat: float
    dest_lng: float


THAI_MNC_OPERATORS = {
    0: "mybyCAT / NT",
    1: "AIS",
    3: "AIS",
    4: "TrueMove H",
    5: "dtac",
    15: "TOT / NT",
    18: "dtac",
    23: "AIS / Digital Phone",
    47: "NT Mobile",
    99: "TrueMove",
}


def resolve_thai_operator(mcc: int, mnc: int, raw_op: str = "") -> str:
    clean = (raw_op or "").strip()
    if clean and clean.upper() not in ("NULL", "N/A", "UNKNOWN"):
        return clean
    if mcc == 520:
        return THAI_MNC_OPERATORS.get(mnc, f"TH-MNC{mnc:02d}")
    return f"MCC{mcc}-MNC{mnc}" if mcc else ""


def _estimate_visual_cell_radius_m(dbm: int, raw_range_m: float = 0.0, radio: str = "4G") -> float:
    """
    Estimate a realistic coverage circle radius (meters) for map display:
    - Strong LTE/3G signal (-70 dBm) ~ 450m, medium (-90 dBm) ~ 850m, weak (-108 dBm) ~ 1500m.
    - If raw_range_m from tower DB is tight (e.g. 300-2200m), blend cleanly with it.
    """
    if dbm and -130 <= dbm <= -40:
        # Smooth path-loss estimate: -65 dBm -> 400m, -85 dBm -> 750m, -100 dBm -> 1150m, -115 dBm -> 1700m
        est = max(350.0, min(2200.0, 350.0 + max(0, (-dbm - 65)) * 27.0))
        if 250.0 <= raw_range_m <= 2500.0:
            return round((est + raw_range_m) / 2.0, 0)
        return round(est, 0)
    if 250.0 <= raw_range_m <= 3000.0:
        return round(raw_range_m, 0)
    return 950.0 if (radio or "").upper() in ("4G", "5G") else 1200.0


def record_or_resolve_cell_tower(
    conn,
    radio: str,
    mcc: int,
    mnc: int,
    lac: int,
    cid: int,
    operator_name: str = "",
    gps_lat: Optional[float] = None,
    gps_lng: Optional[float] = None,
    dbm: int = 0,
) -> Dict[str, Any]:
    """
    Physical Cell Tower Geolocation Resolver (real mast coordinates != GPS coordinates):
    1) Cached real mast entry in SQLite `cell_towers` (source = 'mylnikov' or 'opencellid')
    2) Free live lookup via Mylnikov OpenCellID/Multi-DB mirror (`api.mylnikov.org`)
    3) Optional UnwiredLabs/OpenCellID token in `settings`
    4) Fallback to fleet-learned average coordinates only when no external tower DB has that tower
    """
    op = resolve_thai_operator(mcc, mnc, operator_name)
    if mcc <= 0 or lac <= 0 or cid <= 0:
        return {"operator": op, "lat": None, "lng": None, "range_m": 0, "source": ""}

    tkey = f"{mcc}:{mnc}:{lac}:{cid}"
    now = time.time()
    has_gps = gps_lat is not None and gps_lng is not None and (abs(gps_lat) > 0.0001 or abs(gps_lng) > 0.0001)

    existing = conn.execute("SELECT * FROM cell_towers WHERE tower_key = ?", (tkey,)).fetchone()
    # 1. If we already cached a REAL physical tower mast from mylnikov/opencellid, return it immediately!
    if existing and existing["source"] in ("mylnikov", "opencellid"):
        raw_r = float(existing["range_m"] or 800.0)
        vis_r = _estimate_visual_cell_radius_m(dbm, raw_r, radio or existing["radio"])
        return {
            "operator": existing["operator_name"] or op,
            "lat": round(float(existing["lat"]), 6),
            "lng": round(float(existing["lng"]), 6),
            "range_m": vis_r,
            "raw_range_m": round(raw_r, 0),
            "source": existing["source"],
        }

    # 2. Query FREE real physical cell tower database (Mylnikov OpenCellID + Multi-DB)
    #    Skip re-querying if we tried recently (<10 min ago) and fell back to fleet_gps
    should_query_ext = (existing is None) or (existing["source"] == "fleet_gps" and (now - float(existing["updated_at"] or 0)) > 600.0)
    if should_query_ext:
        try:
            m_url = f"https://api.mylnikov.org/geolocation/cell?v=1.1&mcc={mcc}&mnc={mnc}&lac={lac}&cellid={cid}"
            req = urllib.request.Request(m_url, headers={"User-Agent": "ThaiFleetCommandCenter/2.6"})
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                mdata = json.loads(resp.read().decode("utf-8"))
            if mdata.get("result") == 200 and isinstance(mdata.get("data"), dict):
                d_obj = mdata["data"]
                c_lat = float(d_obj["lat"])
                c_lng = float(d_obj["lon"])
                raw_r = float(d_obj.get("range") or 900.0)
                if -90.0 <= c_lat <= 90.0 and -180.0 <= c_lng <= 180.0 and (abs(c_lat) > 0.1 or abs(c_lng) > 0.1):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO cell_towers
                        (tower_key, radio, mcc, mnc, lac, cid, operator_name, lat, lng, range_m, samples, source, updated_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,1,'mylnikov',?)
                        """,
                        (tkey, radio or "4G", mcc, mnc, lac, cid, op, c_lat, c_lng, raw_r, now),
                    )
                    vis_r = _estimate_visual_cell_radius_m(dbm, raw_r, radio)
                    return {
                        "operator": op,
                        "lat": round(c_lat, 6),
                        "lng": round(c_lng, 6),
                        "range_m": vis_r,
                        "raw_range_m": round(raw_r, 0),
                        "source": "mylnikov",
                    }
        except Exception:
            pass

    # 3. Optional external lookup if user saved an OpenCellID / UnwiredLabs free token in settings
    oc_token = get_setting(conn, "opencellid_token", "").strip()
    if oc_token and should_query_ext:
        try:
            r_map = {"5G": "nr", "4G": "lte", "3G": "umts", "2G": "gsm"}
            r_code = r_map.get((radio or "4G").upper(), "lte")
            body = json.dumps({
                "token": oc_token,
                "radio": r_code,
                "mcc": mcc,
                "mnc": mnc,
                "cells": [{"lac": lac, "cid": cid}],
                "address": 1,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://us1.unwiredlabs.com/v2/process.php",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                u = json.loads(resp.read().decode("utf-8"))
            if u.get("status") == "ok" and u.get("lat") is not None and u.get("lon") is not None:
                c_lat, c_lng = float(u["lat"]), float(u["lon"])
                raw_r = float(u.get("accuracy") or 800.0)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO cell_towers
                    (tower_key, radio, mcc, mnc, lac, cid, operator_name, lat, lng, range_m, samples, source, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,1,'opencellid',?)
                    """,
                    (tkey, radio or "4G", mcc, mnc, lac, cid, op, c_lat, c_lng, raw_r, now),
                )
                return {
                    "operator": op,
                    "lat": round(c_lat, 6),
                    "lng": round(c_lng, 6),
                    "range_m": _estimate_visual_cell_radius_m(dbm, raw_r, radio),
                    "raw_range_m": round(raw_r, 0),
                    "source": "opencellid",
                    "address": u.get("address", ""),
                }
        except Exception:
            pass

    # 4. Fallback: Fleet-learned approximate tower zone if not found in external DB
    if has_gps:
        if existing:
            n = min(int(existing["samples"] or 1), 200)
            new_lat = (float(existing["lat"]) * n + float(gps_lat)) / (n + 1)
            new_lng = (float(existing["lng"]) * n + float(gps_lng)) / (n + 1)
            conn.execute(
                """
                UPDATE cell_towers
                SET radio = CASE WHEN ? != '' THEN ? ELSE radio END,
                    operator_name = CASE WHEN ? != '' THEN ? ELSE operator_name END,
                    lat = ?, lng = ?, samples = ?, updated_at = ?
                WHERE tower_key = ?
                """,
                (radio, radio, op, op, new_lat, new_lng, n + 1, now, tkey),
            )
            return {"operator": op, "lat": round(new_lat, 6), "lng": round(new_lng, 6), "range_m": _estimate_visual_cell_radius_m(dbm, 900.0, radio), "source": "fleet_gps"}
        else:
            conn.execute(
                """
                INSERT INTO cell_towers (tower_key, radio, mcc, mnc, lac, cid, operator_name, lat, lng, range_m, samples, source, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,900,1,'fleet_gps',?)
                """,
                (tkey, radio or "4G", mcc, mnc, lac, cid, op, float(gps_lat), float(gps_lng), now),
            )
            return {"operator": op, "lat": round(float(gps_lat), 6), "lng": round(float(gps_lng), 6), "range_m": _estimate_visual_cell_radius_m(dbm, 900.0, radio), "source": "fleet_gps"}

    if existing:
        return {
            "operator": existing["operator_name"] or op,
            "lat": round(float(existing["lat"]), 6),
            "lng": round(float(existing["lng"]), 6),
            "range_m": _estimate_visual_cell_radius_m(dbm, float(existing["range_m"] or 900.0), radio),
            "source": existing["source"] or "fleet_gps",
        }

    return {"operator": op, "lat": None, "lng": None, "range_m": 0, "source": "not_found"}


# -------------------- Telemetry Core Processor --------------------
async def ingest_telemetry_points(driver_id: str, points: List[TelemetryPoint]) -> Dict[str, Any]:
    if not points:
        return {"accepted": 0, "commands": []}

    new_alerts: List[Dict[str, Any]] = []
    latest_driver_state: Optional[Dict[str, Any]] = None
    pending_cmds: List[Dict[str, Any]] = []

    with db_session() as conn:
        drv = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        if not drv:
            raise HTTPException(status_code=404, detail="Driver not found")

        geofences = rows_to_dicts(conn.execute("SELECT * FROM geofences WHERE active = 1").fetchall())
        now = time.time()

        # Sort points chronologically
        sorted_pts = sorted(points, key=lambda p: p.recorded_at or now)
        for pt in sorted_pts:
            ts = pt.recorded_at or now
            conn.execute(
                """
                INSERT INTO gps_logs (driver_id, lat, lng, speed_kmh, bearing, accuracy_m, battery_pct, is_charging, is_mock, recorded_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    driver_id,
                    pt.lat,
                    pt.lng,
                    pt.speed_kmh,
                    pt.bearing,
                    pt.accuracy_m,
                    pt.battery_pct,
                    pt.is_charging,
                    pt.is_mock,
                    ts,
                ),
            )

        last = sorted_pts[-1]
        # Always use server receipt time for last_seen_at so phone clock skew never causes false offline
        last_ts = now
        status = "moving" if last.speed_kmh >= 3.0 else "idle"

        # Learn/resolve physical Cell Tower coordinates + coverage radius when cellular info is reported
        cell_res = {"operator": "", "lat": None, "lng": None, "range_m": 0}
        if last.cell_mcc > 0 and last.cell_lac > 0 and last.cell_cid > 0:
            cell_res = record_or_resolve_cell_tower(
                conn,
                last.cell_radio,
                last.cell_mcc,
                last.cell_mnc,
                last.cell_lac,
                last.cell_cid,
                last.cell_operator,
                last.lat if last.gps_enabled else None,
                last.lng if last.gps_enabled else None,
                dbm=last.cell_dbm,
            )

        conn.execute(
            """
            UPDATE drivers SET
                status = ?,
                shift_active = 1,
                last_lat = ?,
                last_lng = ?,
                last_speed_kmh = ?,
                last_bearing = ?,
                last_accuracy_m = ?,
                last_battery_pct = CASE WHEN ? >= 0 AND ? <= 100 THEN ? ELSE last_battery_pct END,
                last_is_charging = CASE WHEN ? >= 0 AND ? <= 100 THEN ? ELSE last_is_charging END,
                last_mock_gps = ?,
                gps_enabled = ?,
                offline_reason = CASE WHEN ? = 0 THEN 'GPS_OFF' ELSE '' END,
                device_model = CASE WHEN ? != '' THEN ? ELSE device_model END,
                device_os = CASE WHEN ? != '' THEN ? ELSE device_os END,
                app_version = CASE WHEN ? != '' THEN ? ELSE app_version END,
                network_type = CASE WHEN ? != '' THEN ? ELSE network_type END,
                mdm_managed = CASE WHEN ? IS NOT NULL THEN ? ELSE mdm_managed END,
                mdm_asset_tag = CASE WHEN ? != '' THEN ? ELSE mdm_asset_tag END,
                cell_radio = CASE WHEN ? != '' THEN ? ELSE cell_radio END,
                cell_mcc = CASE WHEN ? > 0 THEN ? ELSE cell_mcc END,
                cell_mnc = CASE WHEN ? > 0 THEN ? ELSE cell_mnc END,
                cell_lac = CASE WHEN ? > 0 THEN ? ELSE cell_lac END,
                cell_cid = CASE WHEN ? > 0 THEN ? ELSE cell_cid END,
                cell_dbm = CASE WHEN ? != 0 THEN ? ELSE cell_dbm END,
                cell_operator = CASE WHEN ? != '' THEN ? ELSE cell_operator END,
                cell_lat = CASE WHEN ? IS NOT NULL THEN ? ELSE cell_lat END,
                cell_lng = CASE WHEN ? IS NOT NULL THEN ? ELSE cell_lng END,
                cell_range_m = CASE WHEN ? > 0 THEN ? ELSE cell_range_m END,
                cell_updated_at = CASE WHEN ? > 0 THEN ? ELSE cell_updated_at END,
                last_seen_at = ?
            WHERE id = ?
            """,
            (
                status,
                last.lat,
                last.lng,
                round(last.speed_kmh, 1),
                round(last.bearing, 1),
                round(last.accuracy_m, 1),
                last.battery_pct,
                last.battery_pct,
                last.battery_pct,
                last.battery_pct,
                last.battery_pct,
                last.is_charging,
                last.is_mock,
                last.gps_enabled,
                last.gps_enabled,
                last.device_model, last.device_model,
                last.device_os, last.device_os,
                last.app_version, last.app_version,
                last.network_type, last.network_type,
                last.mdm_managed, last.mdm_managed,
                last.mdm_asset_tag, last.mdm_asset_tag,
                last.cell_radio, last.cell_radio,
                last.cell_mcc, last.cell_mcc,
                last.cell_mcc, last.cell_mnc,
                last.cell_lac, last.cell_lac,
                last.cell_cid, last.cell_cid,
                last.cell_dbm, last.cell_dbm,
                cell_res.get("operator", ""), cell_res.get("operator", ""),
                cell_res.get("lat"), cell_res.get("lat"),
                cell_res.get("lng"), cell_res.get("lng"),
                cell_res.get("range_m", 0), cell_res.get("range_m", 0),
                last.cell_cid, last_ts,
                last_ts,
                driver_id,
            ),
        )

        # Anti-cheat / Safety Alert Checks (deduplicated per 90s per alert type)
        def maybe_alert(alert_type: str, severity: str, msg: str) -> None:
            recent = conn.execute(
                "SELECT id FROM alerts WHERE driver_id = ? AND alert_type = ? AND created_at > ?",
                (driver_id, alert_type, now - 90),
            ).fetchone()
            if not recent:
                cur = conn.execute(
                    "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,0,?)",
                    (driver_id, severity, alert_type, msg, last.lat, last.lng, now),
                )
                new_alerts.append(
                    {
                        "id": cur.lastrowid,
                        "driver_id": driver_id,
                        "severity": severity,
                        "alert_type": alert_type,
                        "message": msg,
                        "lat": last.lat,
                        "lng": last.lng,
                        "acknowledged": 0,
                        "created_at": now,
                    }
                )

        if last.is_mock:
            maybe_alert(
                "MOCK_GPS",
                "critical",
                f"🚨 ตรวจพบการใช้ Fake GPS! {drv['full_name']} ({drv['vehicle_plate']})",
            )
        if last.gps_enabled == 0:
            maybe_alert(
                "GPS_DISABLED",
                "critical",
                f"🛰️ พนักงานปิด GPS ระหว่างกะงาน! {drv['full_name']} ({drv['vehicle_plate']})",
            )
        if last.speed_kmh > (drv["speed_limit_kmh"] or 90.0):
            maybe_alert(
                "SPEEDING",
                "critical",
                f"⚡ ขับเร็วเกินกำหนด {last.speed_kmh:.0f} กม./ชม. (จำกัด {drv['speed_limit_kmh']:.0f}) - {drv['full_name']} ({drv['vehicle_plate']})",
            )
        if 0 <= last.battery_pct <= 15 and not last.is_charging:
            maybe_alert(
                "LOW_BATTERY",
                "warning",
                f"🔋 แบตเตอรี่มือถือคนขับต่ำ ({last.battery_pct}%) - {drv['full_name']}",
            )

        # Geofence check
        in_zones = []
        for gf in geofences:
            dist = haversine_m(last.lat, last.lng, gf["center_lat"], gf["center_lng"])
            if dist <= gf["radius_m"]:
                in_zones.append(gf["name"])

        latest_driver_state = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone())
        latest_driver_state["in_zones"] = in_zones

        # Fetch pending commands for this driver
        pending_cmds = rows_to_dicts(
            conn.execute(
                "SELECT * FROM driver_commands WHERE driver_id = ? AND status = 'pending' ORDER BY id ASC LIMIT 10",
                (driver_id,),
            ).fetchall()
        )
        for cmd in pending_cmds:
            conn.execute("UPDATE driver_commands SET status = 'delivered' WHERE id = ?", (cmd["id"],))

    await hub.broadcast("telemetry", latest_driver_state)
    for al in new_alerts:
        await hub.broadcast("alert", al)

    return {"accepted": len(points), "commands": pending_cmds, "server_time": time.time()}


# -------------------- Demo Live Fleet Simulator --------------------
DEMO_ROUTES = {
    "drv-001": [  # Bangna -> Motorway -> Chonburi -> Amata
        (13.6682, 100.6440),
        (13.6510, 100.6920),
        (13.6285, 100.7420),
        (13.5990, 100.7980),
        (13.5620, 100.8480),
        (13.5240, 100.8960),
        (13.4850, 100.9420),
        (13.4420, 100.9780),
        (13.4125, 101.0050),
        (13.4420, 100.9780),
        (13.5240, 100.8960),
        (13.5990, 100.7980),
    ],
    "drv-002": [  # Bangkok CBD Silom -> Sathorn -> Rama 3 -> Asoke
        (13.7367, 100.5231),
        (13.7262, 100.5234),
        (13.7195, 100.5310),
        (13.7020, 100.5370),
        (13.6940, 100.5460),
        (13.7150, 100.5610),
        (13.7375, 100.5605),
        (13.7460, 100.5390),
    ],
    "drv-003": [  # Rangsit -> Phahonyothin -> Wang Noi Ayutthaya
        (13.9888, 100.6177),
        (14.0350, 100.6185),
        (14.0820, 100.6290),
        (14.1320, 100.6540),
        (14.1810, 100.6840),
        (14.2280, 100.7160),
        (14.1810, 100.6840),
        (14.0820, 100.6290),
    ],
    "drv-004": [  # Lat Krabang -> Suvarnabhumi Cargo loop
        (13.7220, 100.7520),
        (13.7220, 100.7520),
        (13.7220, 100.7520),
        (13.7120, 100.7580),
        (13.6980, 100.7530),
        (13.7120, 100.7450),
    ],
}

sim_state: Dict[str, Dict[str, float]] = {
    did: {"seg": 0, "t": 0.0, "battery": 85 - idx * 8}
    for idx, did in enumerate(DEMO_ROUTES.keys())
}


async def demo_simulator_loop() -> None:
    await asyncio.sleep(1.5)
    tick = 0
    while True:
        try:
            with db_session() as conn:
                enabled = get_setting(conn, "demo_simulator_enabled", "1") == "1"
            if enabled:
                tick += 1
                for did, pts in DEMO_ROUTES.items():
                    with db_session() as conn:
                        if not conn.execute("SELECT 1 FROM drivers WHERE id = ?", (did,)).fetchone():
                            continue
                    st = sim_state[did]
                    seg = int(st["seg"]) % len(pts)
                    nxt = (seg + 1) % len(pts)
                    lat1, lng1 = pts[seg]
                    lat2, lng2 = pts[nxt]
                    st["t"] += 0.12 if did != "drv-004" else 0.08
                    if st["t"] >= 1.0:
                        st["t"] = 0.0
                        st["seg"] = nxt
                        seg = nxt
                        nxt = (seg + 1) % len(pts)
                        lat1, lng1 = pts[seg]
                        lat2, lng2 = pts[nxt]
                    t = st["t"]
                    lat = lat1 + (lat2 - lat1) * t
                    lng = lng1 + (lng2 - lng1) * t
                    dist = haversine_m(lat1, lng1, lat2, lng2)
                    if dist < 5:
                        speed = 0.0
                        bearing = 90.0
                    else:
                        base_spd = {"drv-001": 74.0, "drv-002": 44.0, "drv-003": 82.0, "drv-004": 36.0}[did]
                        # Occasional realistic speed spike on drv-001 for demo alert testing
                        wobble = math.sin(tick * 0.4 + seg) * 10.0
                        if did == "drv-001" and tick % 45 == 12:
                            speed = 97.5
                        else:
                            speed = max(8.0, base_spd + wobble)
                        bearing = compute_bearing(lat1, lng1, lat2, lng2)

                    pt = TelemetryPoint(
                        lat=round(lat, 6),
                        lng=round(lng, 6),
                        speed_kmh=round(speed, 1),
                        bearing=round(bearing, 1),
                        accuracy_m=5.5,
                        battery_pct=int(st["battery"]),
                        is_charging=1 if did in ("drv-001", "drv-003") else 0,
                        is_mock=0,
                        recorded_at=time.time(),
                    )
                    await ingest_telemetry_points(did, [pt])

            # Check offline status & mid-shift missing-driver watchdog for real drivers
            offline_events: List[Dict[str, Any]] = []
            missing_alerts: List[Dict[str, Any]] = []
            with db_session() as conn:
                now_ts = time.time()
                timeout_sec = float(get_setting(conn, "offline_timeout_sec", "360"))
                cutoff = now_ts - timeout_sec

                stale_rows = rows_to_dicts(
                    conn.execute(
                        """
                        SELECT * FROM drivers
                        WHERE is_demo = 0
                          AND approval_status = 'approved'
                          AND is_suspended = 0
                          AND last_seen_at > 0
                          AND last_seen_at < ?
                          AND (status != 'offline' OR shift_active = 1)
                        """,
                        (cutoff,),
                    ).fetchall()
                )

                for drv in stale_rows:
                    reason_code = drv.get("offline_reason") or ""
                    if drv.get("shift_active") == 0 and reason_code == "SHIFT_ENDED":
                        continue
                    new_reason = "GPS_OFF" if drv.get("gps_enabled") == 0 else "NO_NET_OR_SLEEP"
                    was_online = drv.get("status") != "offline"
                    if was_online or reason_code != new_reason:
                        conn.execute(
                            "UPDATE drivers SET status = 'offline', offline_reason = ? WHERE id = ?",
                            (new_reason, drv["id"]),
                        )
                        updated = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (drv["id"],)).fetchone())
                        offline_events.append(updated)

                    # If driver is STILL ON SHIFT (did not clock out) and went silent, fire critical SIGNAL_LOST alert!
                    if drv.get("shift_active") == 1:
                        recent_sig = conn.execute(
                            "SELECT id FROM alerts WHERE driver_id = ? AND alert_type = 'SIGNAL_LOST' AND created_at > ?",
                            (drv["id"], now_ts - 600.0),
                        ).fetchone()
                        if not recent_sig:
                            mins_silent = max(1, int(round((now_ts - drv["last_seen_at"]) / 60.0)))
                            reason_th = "ปิด GPS ในเครื่อง" if new_reason == "GPS_OFF" else "ขาดเน็ต / ปิดแอป / แบตหมด"
                            loc_txt = (
                                f" ณ พิกัด {drv['last_lat']:.5f}, {drv['last_lng']:.5f}"
                                if drv.get("last_lat") and drv.get("last_lng")
                                else ""
                            )
                            msg = (
                                f"🚨 ขาดการติดต่อระหว่างกะงาน (ยังไม่กดเลิกงาน!): "
                                f"{drv['full_name']} ({drv['vehicle_plate']}) — เงียบหาย {mins_silent} นาที "
                                f"({reason_th}){loc_txt}"
                            )
                            cur = conn.execute(
                                """
                                INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at)
                                VALUES (?,?,?,?,?,?,0,?)
                                """,
                                (
                                    drv["id"],
                                    "critical",
                                    "SIGNAL_LOST",
                                    msg,
                                    drv.get("last_lat"),
                                    drv.get("last_lng"),
                                    now_ts,
                                ),
                            )
                            al = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone())
                            missing_alerts.append(al)

            for ev in offline_events:
                await hub.broadcast("telemetry", ev)
            for al in missing_alerts:
                await hub.broadcast("alert", al)
        except Exception as e:
            print(f"[SIMULATOR WARN] {e}", flush=True)
        await asyncio.sleep(2.5)


LOGIN_FAILS: Dict[str, List[float]] = {}


def ensure_owner_security_key(conn) -> str:
    """Ensure a strong 256-bit Owner Magic Key exists and save private copy on host PC."""
    key = get_setting(conn, "owner_magic_key", "").strip()
    if not key or len(key) < 24:
        key = secrets.token_urlsafe(32)
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_magic_key', ?)", (key,))
    # Also ensure default weak password 'admin1234' is rotated once on lockdown
    rotated = get_setting(conn, "default_pass_rotated", "0")
    new_pass_note = ""
    if rotated != "1":
        new_pw = "TF-" + secrets.token_hex(4).upper()
        conn.execute("UPDATE admins SET password_hash = ? WHERE username = 'admin'", (hash_password(new_pw),))
        conn.execute("DELETE FROM sessions")
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('default_pass_rotated', '1')")
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_initial_password_hint', ?)", (new_pw,))
        new_pass_note = new_pw
    else:
        new_pass_note = get_setting(conn, "owner_initial_password_hint", "(ใช้รหัสผ่านที่คุณตั้งไว้)")

    pub_url = ""
    if os.path.exists(PUBLIC_URL_FILE):
        try:
            with open(PUBLIC_URL_FILE, "r", encoding="utf-8") as f:
                pub_url = f.read().strip()
        except Exception:
            pub_url = ""
    lan_url = f"http://{get_lan_ip()}:8095"
    try:
        with open(OWNER_KEY_FILE, "w", encoding="utf-8") as f:
            f.write("=== กุญแจเข้าสู่ระบบแอดมินส่วนตัวของเจ้าของกิจการ (ห้ามส่งให้พนักงาน!) ===\n\n")
            f.write("1. ลิงก์เข้าแอดมินอัตโนมัติ (แตะครั้งเดียวเข้าเลย ไม่ต้องจำรหัสผ่าน!):\n")
            if pub_url:
                f.write(f"   - ผ่าน 4G/5G นอกสถานที่: {pub_url}/owner/{key}\n")
            f.write(f"   - ผ่าน Wi-Fi ออฟฟิศ:     {lan_url}/owner/{key}\n")
            f.write(f"   - บนคอมเครื่องนี้:       http://127.0.0.1:8095/owner/{key}\n\n")
            f.write("2. รหัสผ่านแอดมิน (Username: admin):\n")
            f.write(f"   - Password ปัจจุบัน:     {new_pass_note}\n\n")
            f.write("หมายเหตุ: บนมือถือของคุณ เปิดลิงก์ด้านบนใน Chrome/Safari แล้วกด 'เพิ่มลงหน้าจอหลัก'\n")
            f.write("ครั้งต่อไปแตะไอคอนเข้าแดชบอร์ดแอดมินได้คนเดียวทันทีโดยไม่ต้องพิมพ์รหัสผ่านครับ\n")
    except Exception:
        pass
    return key


@app.on_event("startup")
async def on_startup() -> None:
    init_db()
    with db_session() as conn:
        ensure_owner_security_key(conn)
    asyncio.create_task(demo_simulator_loop())


# -------------------- Static UI & WebSocket --------------------
@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    html_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(html_path):
        return HTMLResponse("<h1>Dashboard not built yet</h1>", status_code=404)
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/manifest.json")
async def pwa_manifest():
    return JSONResponse(
        {
            "name": "ThaiFleet Admin Command",
            "short_name": "ThaiFleet Admin",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#060b16",
            "theme_color": "#060b16",
            "lang": "th",
            "description": "ศูนย์ควบคุมรถขนส่ง GPS เรียลไทม์ & Thai OCR สำหรับผู้ดูแลระบบ",
        }
    )


@app.get("/driver-manifest.json")
async def driver_pwa_manifest():
    return JSONResponse(
        {
            "name": "ThaiFleet Driver (iOS / Web)",
            "short_name": "ThaiFleet Driver",
            "start_url": "/driver",
            "display": "standalone",
            "background_color": "#040812",
            "theme_color": "#040812",
            "lang": "th",
            "description": "เว็บแอปพนักงานขับรถ ThaiFleet สำหรับ iPhone และมือถือทุกรุ่น",
        }
    )


@app.get("/driver", response_class=HTMLResponse)
async def serve_driver_web():
    html_path = os.path.join(STATIC_DIR, "driver_web.html")
    if not os.path.exists(html_path):
        return HTMLResponse("<h1>Driver web app not built yet</h1>", status_code=404)
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.get("/download", response_class=HTMLResponse)
async def serve_apk_download_page():
    """Mobile-friendly 1-tap download landing page for QR Code / LINE link sharing."""
    ready = os.path.exists(APK_PATH)
    size_mb = round(os.path.getsize(APK_PATH) / (1024 * 1024), 2) if ready else 0.0
    html = f"""<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1" />
  <title>ดาวน์โหลดแอป ThaiFleet Driver v{APK_LATEST_VERSION_NAME}</title>
  <link href="https://fonts.googleapis.com/css2?family=Prompt:wght@400;600;700&display=swap" rel="stylesheet">
  <style>
    * {{ box-sizing:border-box; }}
    body {{
      margin:0; padding:18px; min-height:100vh;
      font-family:'Prompt',sans-serif; color:#e2e8f0;
      background:radial-gradient(circle at top,#0f2342,#060b16 70%);
      display:flex; justify-content:center; align-items:flex-start;
    }}
    .wrap {{ width:100%; max-width:440px; }}
    .card {{
      background:rgba(15,23,42,0.92); border:1px solid rgba(56,189,248,0.35);
      border-radius:18px; padding:20px; box-shadow:0 16px 40px rgba(0,0,0,0.45);
      margin-bottom:14px;
    }}
    .logo {{ font-size:42px; text-align:center; margin-bottom:6px; }}
    h1 {{ margin:0; font-size:20px; text-align:center; color:#fff; }}
    .sub {{ text-align:center; font-size:12.5px; color:#94a3b8; margin-top:4px; }}
    .badge {{
      display:inline-block; padding:3px 10px; border-radius:999px;
      background:rgba(16,185,129,0.18); border:1px solid rgba(16,185,129,0.45);
      color:#6ee7b7; font-size:12px; font-weight:600;
    }}
    .btn {{
      display:flex; align-items:center; justify-content:center; gap:8px;
      width:100%; padding:14px 16px; border-radius:13px; border:none;
      font-family:inherit; font-size:15px; font-weight:700; text-decoration:none;
      cursor:pointer; text-align:center; margin-top:10px;
    }}
    .btn-android {{ background:linear-gradient(135deg,#10b981,#059669); color:#fff; box-shadow:0 6px 20px rgba(16,185,129,0.35); }}
    .btn-ios {{ background:linear-gradient(135deg,#0284c7,#2563eb); color:#fff; }}
    .btn-ghost {{ background:rgba(148,163,184,0.14); border:1px solid rgba(148,163,184,0.3); color:#e2e8f0; font-size:13.5px; padding:11px; }}
    .warn {{
      display:none; margin-top:12px; padding:11px 12px; border-radius:12px;
      background:rgba(245,158,11,0.16); border:1px solid rgba(245,158,11,0.5);
      color:#fde68a; font-size:12.5px; line-height:1.55;
    }}
    .steps {{ font-size:12.5px; color:#cbd5e1; line-height:1.75; margin-top:4px; }}
    .steps b {{ color:#38bdf8; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="logo">🚛</div>
      <h1>ThaiFleet Driver</h1>
      <div class="sub">แอปพนักงานขับรถ GPS เรียลไทม์ · Thai OCR · BLE Mesh</div>
      <div style="text-align:center;margin-top:10px;">
        <span class="badge">เวอร์ชันล่าสุด v{APK_LATEST_VERSION_NAME} · {size_mb} MB</span>
      </div>

      <div id="lineWarn" class="warn">
        ⚠️ <b>กำลังเปิดผ่านแอป LINE:</b> ถ้ากดปุ่มดาวน์โหลดแล้วไม่เริ่ม ให้แตะจุด 3 จุด (<b>⋮</b>) หรือไอคอนแชร์มุมขวาบน แล้วเลือก <b>"เปิดในเบราว์เซอร์ (Chrome)"</b> ครับ
      </div>

      <a id="dlAndroidBtn" href="/api/apk/download" class="btn btn-android">
        ⬇️ ดาวน์โหลดแอป Android (.APK)
      </a>
      <a href="/driver" class="btn btn-ios">
        🍏 สำหรับ iPhone / iPad (เปิดหน้าคนขับ)
      </a>
      <a href="/register" class="btn btn-ghost">
        📝 สมัครเป็นพนักงานขับรถใหม่
      </a>
      <a href="/api/usb-unlocker/download" class="btn btn-ghost" style="border:1px solid rgba(56,189,248,0.45);color:#7dd3fc;">
        💻 โหลดตัวปลดล็อก Force GPS ผ่าน USB (คอม Windows ทุกเครื่อง · 4 MB)
      </a>
    </div>

    <div class="card">
      <div style="font-size:14px;font-weight:700;color:#fff;margin-bottom:6px;">📋 วิธีติดตั้งบนมือถือ Android (3 ขั้นตอน)</div>
      <div class="steps">
        1. กดปุ่มสีเขียว <b>"ดาวน์โหลดแอป Android (.APK)"</b> ด้านบน (หากขึ้นเตือนให้กด <b>"ดาวน์โหลดต่อไป"</b>)<br/>
        2. โหลดเสร็จแล้วแตะเปิดไฟล์ <b>{APK_DOWNLOAD_NAME}</b> → กด <b>"อนุญาตจากแหล่งนี้"</b> → กด <b>"ติดตั้ง"</b><br/>
        3. เปิดแอปแล้วล็อกอินด้วย <b>รหัสพนักงาน + PIN</b> จากนั้นกด <b>"อนุญาต GPS ตลอดเวลา"</b> และแตะปุ่ม <b>"📡 ยืนยันสิทธิ์ Bluetooth &amp; เสาสัญญาณ"</b> ครับ
      </div>
    </div>
  </div>
  <script>
    const ua = navigator.userAgent || '';
    if (/Line\\//i.test(ua) || /FBAN|FBAV/i.test(ua)) {{
      document.getElementById('lineWarn').style.display = 'block';
    }}
  </script>
</body>
</html>"""
    return HTMLResponse(html)


@app.get("/register", response_class=HTMLResponse)
async def serve_driver_register():
    html_path = os.path.join(STATIC_DIR, "register.html")
    if not os.path.exists(html_path):
        return HTMLResponse("<h1>Register page not found</h1>", status_code=404)
    with open(html_path, "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


@app.websocket("/ws/live")
async def websocket_live(ws: WebSocket):
    await hub.connect(ws)
    try:
        while True:
            msg = await ws.receive_text()
            if msg == "ping":
                await ws.send_text(json.dumps({"event": "pong", "ts": time.time()}))
    except WebSocketDisconnect:
        hub.disconnect(ws)
    except Exception:
        hub.disconnect(ws)


@app.get("/owner/{magic_key}", response_class=HTMLResponse)
async def owner_magic_entry(magic_key: str):
    """Owner-only passwordless 1-tap login link (validates 256-bit secret key)."""
    with db_session() as conn:
        stored = get_setting(conn, "owner_magic_key", "").strip()
        if not stored or not secrets.compare_digest(magic_key.strip(), stored):
            return HTMLResponse(
                "<h2 style='font-family:sans-serif;color:#f43f5e;text-align:center;margin-top:60px;'>⛔ ลิงก์กุญแจไม่ถูกต้องหรือถูกยกเลิกแล้ว</h2>",
                status_code=403,
            )
        adm = conn.execute("SELECT id, username FROM admins WHERE role = 'superadmin' ORDER BY id ASC LIMIT 1").fetchone()
        if not adm:
            raise HTTPException(status_code=500, detail="No superadmin found")
        token = secrets.token_urlsafe(32)
        now = time.time()
        conn.execute(
            "INSERT INTO sessions (token, admin_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, adm["id"], now, now + 86400 * 30),
        )
        log_audit(conn, adm["username"], "OWNER_MAGIC_LOGIN", details="เข้าสู่ระบบผ่านกุญแจส่วนตัวเจ้าของ (ไม่ต้องพิมพ์รหัส)")
    return HTMLResponse(
        f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>กำลังเข้าสู่ศูนย์ควบคุมแอดมิน...</title></head>
        <body style="background:#060b16;color:#f8fafc;font-family:sans-serif;display:grid;place-items:center;height:100vh;">
        <div>🔐 กำลังยืนยันกุญแจเจ้าของระบบ...</div>
        <script>localStorage.setItem('tf_admin_token', {json.dumps(token)}); location.replace('/');</script>
        </body></html>"""
    )


# -------------------- Admin Auth Endpoints --------------------
@app.post("/api/auth/login")
async def admin_login(req: AdminLoginReq, request: Request):
    ip = (request.client.host if request.client else "unknown")
    now = time.time()
    recent = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 300]
    LOGIN_FAILS[ip] = recent
    if len(recent) >= 6:
        raise HTTPException(status_code=429, detail="ลองรหัสผ่านผิดเกินกำหนด กรุณารอ 5 นาที")

    with db_session() as conn:
        row = conn.execute("SELECT * FROM admins WHERE username = ?", (req.username.strip(),)).fetchone()
        if not row or not verify_password(req.password, row["password_hash"]):
            LOGIN_FAILS.setdefault(ip, []).append(now)
            raise HTTPException(status_code=401, detail="ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
        LOGIN_FAILS.pop(ip, None)
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions (token, admin_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, row["id"], now, now + 86400 * 14),
        )
        log_audit(conn, row["username"], "ADMIN_LOGIN", details="เข้าสู่ระบบศูนย์ควบคุม")
        return {
            "token": token,
            "admin": {
                "id": row["id"],
                "username": row["username"],
                "full_name": row["full_name"],
                "role": row["role"],
            },
        }


@app.get("/api/auth/owner-key")
async def get_owner_key_info(request: Request, admin=Depends(get_current_admin)):
    if admin["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="เฉพาะเจ้าของระบบ (Super Admin) เท่านั้น")
    with db_session() as conn:
        key = ensure_owner_security_key(conn)
    pub_url = ""
    if os.path.exists(PUBLIC_URL_FILE):
        try:
            with open(PUBLIC_URL_FILE, "r", encoding="utf-8") as f:
                pub_url = f.read().strip()
        except Exception:
            pub_url = ""
    lan_url = f"http://{get_lan_ip()}:{request.url.port or 8095}"
    best_base = pub_url or lan_url
    return {
        "magic_url_public": f"{pub_url}/owner/{key}" if pub_url else "",
        "magic_url_lan": f"{lan_url}/owner/{key}",
        "magic_url_best": f"{best_base}/owner/{key}",
    }


@app.post("/api/auth/rotate-owner-key")
async def rotate_owner_key(admin=Depends(get_current_admin)):
    """Emergency lock: generate brand-new Owner Magic Key and kick out ALL other devices immediately."""
    if admin["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="เฉพาะเจ้าของระบบ (Super Admin) เท่านั้น")
    new_key = secrets.token_urlsafe(32)
    new_token = secrets.token_urlsafe(32)
    now = time.time()
    with db_session() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_magic_key', ?)", (new_key,))
        conn.execute("DELETE FROM sessions")
        conn.execute(
            "INSERT INTO sessions (token, admin_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (new_token, admin["id"], now, now + 86400 * 30),
        )
        log_audit(conn, admin["username"], "ROTATE_OWNER_KEY", details="เปลี่ยนกุญแจส่วนตัวใหม่และเตะอุปกรณ์อื่นออกทั้งหมด")
        ensure_owner_security_key(conn)
    return {"ok": True, "new_token": new_token}


@app.post("/api/auth/change-password")
async def change_admin_password(payload: Dict[str, str], admin=Depends(get_current_admin)):
    new_pw = (payload.get("new_password") or "").strip()
    if len(new_pw) < 6:
        raise HTTPException(status_code=400, detail="รหัสผ่านใหม่ต้องมีอย่างน้อย 6 ตัวอักษร")
    with db_session() as conn:
        conn.execute("UPDATE admins SET password_hash = ? WHERE id = ?", (hash_password(new_pw), admin["id"]))
        conn.execute("DELETE FROM sessions WHERE admin_id = ?", (admin["id"],))
        if admin["username"] == "admin":
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_initial_password_hint', '(เปลี่ยนรหัสผ่านเองแล้ว)')")
        tok = secrets.token_urlsafe(32)
        now = time.time()
        conn.execute("INSERT INTO sessions (token, admin_id, created_at, expires_at) VALUES (?, ?, ?, ?)", (tok, admin["id"], now, now + 86400 * 14))
        log_audit(conn, admin["username"], "CHANGE_PASSWORD", details="เปลี่ยนรหัสผ่านแอดมินและเตะเซสชันเก่าออกทั้งหมด")
    return {"ok": True, "new_token": tok}


@app.get("/api/auth/me")
async def admin_me(admin=Depends(get_current_admin)):
    return {"admin": admin}


# -------------------- Dashboard Overview & Settings --------------------
@app.get("/api/dashboard/overview")
async def dashboard_overview(request: Request, admin=Depends(get_current_admin)):
    with db_session() as conn:
        drivers = rows_to_dicts(conn.execute("SELECT * FROM drivers ORDER BY is_demo ASC, driver_code ASC").fetchall())
        geofences = rows_to_dicts(conn.execute("SELECT * FROM geofences ORDER BY created_at DESC").fetchall())
        alerts = rows_to_dicts(conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT 40").fetchall())
        jobs = rows_to_dicts(conn.execute("SELECT * FROM jobs ORDER BY updated_at DESC LIMIT 50").fetchall())
        pods = rows_to_dicts(conn.execute("SELECT * FROM ocr_pods ORDER BY created_at DESC LIMIT 30").fetchall())
        posts = rows_to_dicts(
            conn.execute("SELECT * FROM webboard_posts ORDER BY pinned DESC, updated_at DESC LIMIT 40").fetchall()
        )
        comments = rows_to_dicts(conn.execute("SELECT * FROM webboard_comments ORDER BY created_at ASC").fetchall())
        attendance = rows_to_dicts(conn.execute("SELECT * FROM attendance_logs ORDER BY created_at DESC LIMIT 40").fetchall())
        cod_slips = rows_to_dicts(conn.execute("SELECT * FROM cod_slips ORDER BY created_at DESC LIMIT 40").fetchall())
        settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
        settings = {r["key"]: r["value"] for r in settings_rows}

    # Group comments by post
    comments_by_post: Dict[int, List[Dict[str, Any]]] = {}
    for c in comments:
        comments_by_post.setdefault(c["post_id"], []).append(c)
    for p in posts:
        p["comments"] = comments_by_post.get(p["id"], [])

    # Attach zone tags to drivers
    for d in drivers:
        in_zones = []
        if d.get("last_lat") and d.get("last_lng"):
            for gf in geofences:
                if gf["active"] and haversine_m(d["last_lat"], d["last_lng"], gf["center_lat"], gf["center_lng"]) <= gf["radius_m"]:
                    in_zones.append(gf["name"])
        d["in_zones"] = in_zones

    moving = sum(1 for d in drivers if d["status"] == "moving" and not d["is_suspended"])
    idle = sum(1 for d in drivers if d["status"] == "idle" and not d["is_suspended"])
    offline = sum(1 for d in drivers if d["status"] == "offline" or d["is_suspended"])
    unacked_alerts = sum(1 for a in alerts if not a["acknowledged"])

    lan_ip = get_lan_ip()
    port = request.url.port or 8095
    apk_ready = os.path.exists(APK_PATH)
    apk_size_mb = round(os.path.getsize(APK_PATH) / (1024 * 1024), 2) if apk_ready else 0.0
    public_tunnel_url = ""
    if os.path.exists(PUBLIC_URL_FILE):
        try:
            with open(PUBLIC_URL_FILE, "r", encoding="utf-8") as f:
                public_tunnel_url = f.read().strip()
        except Exception:
            public_tunnel_url = ""

    return {
        "kpis": {
            "total_drivers": len(drivers),
            "moving": moving,
            "idle": idle,
            "offline": offline,
            "unacked_alerts": unacked_alerts,
            "active_jobs": sum(1 for j in jobs if j["status"] in ("assigned", "in_transit")),
            "completed_jobs": sum(1 for j in jobs if j["status"] == "delivered"),
            "total_pods": len(pods),
            "pending_pods": sum(1 for p in pods if p["verified_status"] == "pending"),
            "webboard_posts": len(posts),
            "attendance_today": len(attendance),
        },
        "drivers": drivers,
        "geofences": geofences,
        "alerts": alerts,
        "jobs": jobs,
        "pods": pods,
        "posts": posts,
        "attendance": attendance,
        "cod_slips": cod_slips,
        "settings": settings,
        "server_info": {
            "lan_url": f"http://{lan_ip}:{port}",
            "public_tunnel_url": public_tunnel_url,
            "apk_ready": apk_ready,
            "apk_size_mb": apk_size_mb,
            "apk_version": APK_LATEST_VERSION_NAME,
            "apk_filename": APK_DOWNLOAD_NAME,
            "apk_download_url": "/api/apk/download",
        },
    }


@app.post("/api/simulator/toggle")
async def toggle_simulator(admin=Depends(get_current_admin)):
    with db_session() as conn:
        cur = get_setting(conn, "demo_simulator_enabled", "1")
        nxt = "0" if cur == "1" else "1"
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('demo_simulator_enabled', ?)", (nxt,))
        log_audit(conn, admin["username"], "TOGGLE_SIMULATOR", details=f"enabled={nxt}")
    return {"demo_simulator_enabled": nxt == "1"}


@app.post("/api/settings")
async def update_settings(req: SettingsUpdateReq, admin=Depends(get_current_admin)):
    with db_session() as conn:
        for k, v in req.settings.items():
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
        log_audit(conn, admin["username"], "UPDATE_SETTINGS", details=json.dumps(list(req.settings.keys())))
    return {"ok": True}


# -------------------- Driver Management (Admin) --------------------
@app.post("/api/drivers")
async def create_driver(req: DriverCreateReq, admin=Depends(get_current_admin)):
    require_admin_editor(admin)
    did = "drv-" + uuid.uuid4().hex[:8]
    tok = "tok_" + secrets.token_hex(16)
    now = time.time()
    p_photo = save_base64_image(req.profile_photo_base64, f"{did}_profile")
    l_photo = save_base64_image(req.license_photo_base64, f"{did}_license")
    v_photo = save_base64_image(req.vehicle_photo_base64, f"{did}_vehicle")
    with db_session() as conn:
        try:
            conn.execute(
                """
                INSERT INTO drivers (
                    id, driver_code, full_name, nickname, phone, line_id,
                    emergency_contact, emergency_phone, license_no, license_type, license_expiry,
                    employee_id, vehicle_plate, vehicle_brand, vehicle_type, address,
                    pin_code, api_token, speed_limit_kmh, assigned_zone,
                    approval_status, consent_accepted, consent_at, mdm_asset_tag,
                    admin_notes, profile_photo_path, license_photo_path, vehicle_photo_path, created_at
                )
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'approved', 1, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did,
                    req.driver_code.strip().upper(),
                    req.full_name.strip(),
                    req.nickname.strip(),
                    req.phone.strip(),
                    req.line_id.strip(),
                    req.emergency_contact.strip(),
                    req.emergency_phone.strip(),
                    req.license_no.strip(),
                    req.license_type.strip(),
                    req.license_expiry.strip(),
                    req.employee_id.strip(),
                    req.vehicle_plate.strip(),
                    req.vehicle_brand.strip(),
                    req.vehicle_type.strip(),
                    req.address.strip(),
                    req.pin_code.strip() or "1234",
                    tok,
                    req.speed_limit_kmh,
                    req.assigned_zone.strip(),
                    now,
                    req.mdm_asset_tag.strip(),
                    req.admin_notes.strip(),
                    p_photo,
                    l_photo,
                    v_photo,
                    now,
                ),
            )
            log_audit(conn, admin["username"], "CREATE_DRIVER", target=req.driver_code, details=req.full_name)
            row = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (did,)).fetchone())
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"ไม่สามารถเพิ่มคนขับได้ (รหัสอาจซ้ำ): {e}")
    await hub.broadcast("driver_updated", row)
    return {"driver": row}


@app.post("/api/drivers/{driver_id}/approve")
async def approve_driver(driver_id: str, payload: Dict[str, Any], admin=Depends(get_current_admin)):
    require_admin_editor(admin)
    status = payload.get("approval_status", "approved")
    if status not in ("approved", "rejected", "pending_approval"):
        raise HTTPException(status_code=400, detail="สถานะไม่ถูกต้อง")
    with db_session() as conn:
        conn.execute(
            "UPDATE drivers SET approval_status = ?, is_suspended = ? WHERE id = ?",
            (status, 1 if status == "rejected" else 0, driver_id),
        )
        row = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบพนักงาน")
        data = dict(row)
        log_audit(conn, admin["username"], f"DRIVER_{status.upper()}", target=data["driver_code"], details=data["full_name"])
    await hub.broadcast("driver_updated", data)
    return {"driver": data}


@app.delete("/api/drivers/{driver_id}")
async def delete_driver(driver_id: str, admin=Depends(get_current_admin)):
    require_admin_editor(admin)
    with db_session() as conn:
        row = conn.execute("SELECT driver_code, full_name FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบข้อมูลพนักงาน")
        conn.execute("DELETE FROM alerts WHERE driver_id = ?", (driver_id,))
        conn.execute("DELETE FROM drivers WHERE id = ?", (driver_id,))
        log_audit(conn, admin["username"], "DELETE_DRIVER", target=row["driver_code"], details=f"ลบข้อมูลพนักงาน {row['full_name']}")
    await hub.broadcast("driver_deleted", {"driver_id": driver_id})
    return {"ok": True, "deleted_id": driver_id}


@app.put("/api/drivers/{driver_id}")
async def update_driver(driver_id: str, req: DriverUpdateReq, admin=Depends(get_current_admin)):
    require_admin_editor(admin)
    raw = req.model_dump()
    p_b64 = raw.pop("profile_photo_base64", None)
    l_b64 = raw.pop("license_photo_base64", None)
    v_b64 = raw.pop("vehicle_photo_base64", None)
    updates = {k: v for k, v in raw.items() if v is not None}
    if p_b64:
        p = save_base64_image(p_b64, f"{driver_id}_profile")
        if p:
            updates["profile_photo_path"] = p
    if l_b64:
        p = save_base64_image(l_b64, f"{driver_id}_license")
        if p:
            updates["license_photo_path"] = p
    if v_b64:
        p = save_base64_image(v_b64, f"{driver_id}_vehicle")
        if p:
            updates["vehicle_photo_path"] = p
    if not updates:
        return {"ok": True}
    with db_session() as conn:
        cols = ", ".join(f"{k} = ?" for k in updates.keys())
        vals = list(updates.values()) + [driver_id]
        conn.execute(f"UPDATE drivers SET {cols} WHERE id = ?", vals)
        log_audit(conn, admin["username"], "UPDATE_DRIVER", target=driver_id, details=json.dumps(list(updates.keys()), ensure_ascii=False))
        row = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบคนขับ")
        data = dict(row)
    await hub.broadcast("driver_updated", data)
    return {"driver": data}


@app.post("/api/drivers/{driver_id}/command")
async def send_driver_command(driver_id: str, req: DriverCommandReq, admin=Depends(get_current_admin)):
    now = time.time()
    payload = {"title": req.title, "message": req.message, "urgent": req.urgent}
    with db_session() as conn:
        drv = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
        if not drv:
            raise HTTPException(status_code=404, detail="ไม่พบคนขับ")
        cur = conn.execute(
            "INSERT INTO driver_commands (driver_id, command_type, payload_json, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
            (driver_id, req.command_type, json.dumps(payload, ensure_ascii=False), "pending", admin["username"], now),
        )
        cmd_id = cur.lastrowid
        if req.command_type == "SUSPEND":
            conn.execute("UPDATE drivers SET is_suspended = 1, status = 'offline' WHERE id = ?", (driver_id,))
        log_audit(conn, admin["username"], f"CMD_{req.command_type}", target=drv["driver_code"], details=req.message)
    await hub.broadcast("command_sent", {"id": cmd_id, "driver_id": driver_id, "command_type": req.command_type, "payload": payload})
    return {"ok": True, "command_id": cmd_id}


@app.get("/api/drivers/{driver_id}/track")
async def get_driver_track(driver_id: str, limit: int = 200, admin=Depends(get_current_admin)):
    with db_session() as conn:
        pts = rows_to_dicts(
            conn.execute(
                "SELECT lat, lng, speed_kmh, bearing, battery_pct, recorded_at FROM gps_logs WHERE driver_id = ? ORDER BY recorded_at DESC LIMIT ?",
                (driver_id, min(limit, 1000)),
            ).fetchall()
        )
    pts.reverse()
    return {"driver_id": driver_id, "points": pts}


TH_TZ = timezone(timedelta(hours=7))

# Offline fallback covering all 26 districts (อำเภอ) of Khon Kaen + key neighboring provinces
KHON_KAEN_DISTRICTS = [
    ("อำเภอเมืองขอนแก่น", 16.4322, 102.8236),
    ("อำเภอบ้านแฮด", 16.1972, 102.7602),
    ("อำเภอบ้านไผ่", 16.0600, 102.7308),
    ("อำเภอบ้านฝาง", 16.4533, 102.6400),
    ("อำเภอพระยืน", 16.3228, 102.6461),
    ("อำเภอหนองเรือ", 16.4947, 102.4358),
    ("อำเภอชุมแพ", 16.5444, 102.0992),
    ("อำเภอสีชมพู", 16.7908, 102.1869),
    ("อำเภอน้ำพอง", 16.6975, 102.8639),
    ("อำเภออุบลรัตน์", 16.7525, 102.6331),
    ("อำเภอกระนวน", 16.7069, 103.0789),
    ("อำเภอพล", 15.8158, 102.5986),
    ("อำเภอหนองสองห้อง", 15.7364, 102.7906),
    ("อำเภอภูเวียง", 16.6589, 102.3878),
    ("อำเภอมัญจาคีรี", 16.1419, 102.5364),
    ("อำเภอชนบท", 16.0886, 102.6075),
    ("อำเภอเขาสวนกวาง", 16.8608, 102.8631),
    ("อำเภอภูผาม่าน", 16.6525, 101.9036),
    ("อำเภอซำสูง", 16.5692, 103.0819),
    ("อำเภอโคกโพธิ์ไชย", 16.0658, 102.3858),
    ("อำเภอหนองนาคำ", 16.8147, 102.3278),
    ("อำเภอแวงน้อย", 15.8053, 102.4167),
    ("อำเภอแวงใหญ่", 15.9231, 102.4547),
    ("อำเภอเปือยน้อย", 15.8756, 102.9056),
    ("อำเภอโนนศิลา", 15.9742, 102.6717),
    ("อำเภอเวียงเก่า", 16.6989, 102.2756),
]

THAI_PROVINCE_CENTERS = [
    ("จังหวัดขอนแก่น", "อำเภอเมืองขอนแก่น", 16.4322, 102.8236),
    ("จังหวัดมหาสารคาม", "อำเภอเมืองมหาสารคาม", 16.1851, 103.3026),
    ("จังหวัดกาฬสินธุ์", "อำเภอเมืองกาฬสินธุ์", 16.4314, 103.5058),
    ("จังหวัดอุดรธานี", "อำเภอเมืองอุดรธานี", 17.4138, 102.7872),
    ("จังหวัดหนองบัวลำภู", "อำเภอเมืองหนองบัวลำภู", 17.2218, 102.4260),
    ("จังหวัดชัยภูมิ", "อำเภอเมืองชัยภูมิ", 15.8068, 102.0315),
    ("จังหวัดนครราชสีมา", "อำเภอเมืองนครราชสีมา", 14.9799, 102.0978),
    ("จังหวัดร้อยเอ็ด", "อำเภอเมืองร้อยเอ็ด", 16.0538, 103.6520),
    ("จังหวัดเลย", "อำเภอเมืองเลย", 17.4860, 101.7223),
    ("จังหวัดบุรีรัมย์", "อำเภอเมืองบุรีรัมย์", 14.9930, 103.1029),
    ("จังหวัดสกลนคร", "อำเภอเมืองสกลนคร", 17.1546, 104.1348),
    ("จังหวัดหนองคาย", "อำเภอเมืองหนองคาย", 17.8783, 102.7420),
    ("กรุงเทพมหานคร", "เขตพระนคร", 13.7563, 100.5018),
    ("จังหวัดชลบุรี", "อำเภอเมืองชลบุรี", 13.3611, 100.9847),
    ("จังหวัดพระนครศรีอยุธยา", "อำเภอพระนครศรีอยุธยา", 14.3532, 100.5684),
    ("จังหวัดปทุมธานี", "อำเภอเมืองปทุมธานี", 14.0208, 100.5250),
]

THAI_LANDMARKS = [
    ("ศูนย์กระจายสินค้า บางนา กม.12", 13.6682, 100.6440),
    ("จุดพักรถมอเตอร์เวย์ บางปะกง", 13.5240, 100.8960),
    ("นิคมอมตะซิตี้ ชลบุรี", 13.4125, 101.0050),
    ("ท่าเรือแหลมฉบัง ชลบุรี", 13.0827, 100.8832),
    ("โซนส่งด่วน สีลม-สาทร", 13.7262, 100.5234),
    ("ย่านพระราม 3 / คลองเตย", 13.6940, 100.5460),
    ("แยกอโศก-เพชรบุรี", 13.7460, 100.5390),
    ("ฟิวเจอร์พาร์ค รังสิต", 13.9888, 100.6177),
    ("นิคมอุตสาหกรรมนวนคร", 14.1150, 100.6190),
    ("คลังสินค้า วังน้อย อยุธยา", 14.2280, 100.7160),
    ("ลาดกระบัง / คาร์โก้สุวรรณภูมิ", 13.7220, 100.7520),
    ("เขตพระนคร / กรุงเทพฯ ชั้นใน", 13.7563, 100.5018),
]


def _offline_thai_area(lat: float, lng: float) -> Dict[str, str]:
    # Check Khon Kaen bounding zone first (all 26 Amphoes)
    if 15.60 <= lat <= 17.05 and 101.75 <= lng <= 103.22:
        best_dist, best_name = 1e9, "อำเภอเมืองขอนแก่น"
        for d_name, d_lat, d_lng in KHON_KAEN_DISTRICTS:
            dm = haversine_m(lat, lng, d_lat, d_lng)
            if dm < best_dist:
                best_dist = dm
                best_name = d_name
        if best_dist <= 32000:
            sub = best_name.replace("อำเภอ", "ตำบล")
            return {
                "province": "จังหวัดขอนแก่น",
                "district": best_name,
                "subdistrict": sub,
                "road_or_village": "",
                "full_label": f"{sub} {best_name} จังหวัดขอนแก่น",
            }
    best_p_dist, best_p, best_d = 1e9, "ไม่ระบุจังหวัด", "ไม่ระบุอำเภอ"
    for p_name, d_name, p_lat, p_lng in THAI_PROVINCE_CENTERS:
        dm = haversine_m(lat, lng, p_lat, p_lng)
        if dm < best_p_dist:
            best_p_dist = dm
            best_p = p_name
            best_d = d_name
    if best_p_dist <= 95000:
        return {
            "province": best_p,
            "district": best_d,
            "subdistrict": "ไม่ระบุตำบล",
            "road_or_village": "",
            "full_label": f"{best_d} {best_p}",
        }
    return {
        "province": "ไม่ระบุจังหวัด",
        "district": "ไม่ระบุอำเภอ",
        "subdistrict": "ไม่ระบุตำบล",
        "road_or_village": "",
        "full_label": f"พิกัด {lat:.4f}, {lng:.4f}",
    }


def _parse_nominatim_thai_address(addr: Dict[str, Any], lat: float, lng: float) -> Dict[str, str]:
    raw_prov = (addr.get("province") or addr.get("state") or "").strip()
    if raw_prov == "กรุงเทพมหานคร" or "กรุงเทพ" in raw_prov:
        province = "กรุงเทพมหานคร"
    elif raw_prov:
        province = raw_prov if raw_prov.startswith("จังหวัด") else f"จังหวัด{raw_prov}"
    else:
        province = ""

    raw_dist = (addr.get("county") or addr.get("state_district") or addr.get("district") or "").strip()
    if not raw_dist and province == "กรุงเทพมหานคร":
        raw_dist = (addr.get("city_district") or addr.get("suburb") or "").strip()
    if raw_dist:
        if raw_dist.startswith(("อำเภอ", "เขต")):
            district = raw_dist
        elif province == "กรุงเทพมหานคร":
            district = f"เขต{raw_dist}"
        else:
            district = f"อำเภอ{raw_dist}"
    else:
        district = ""

    subdistrict = ""
    candidates = [
        addr.get("suburb"),
        addr.get("city_district"),
        addr.get("city"),
        addr.get("town"),
        addr.get("municipality"),
        addr.get("quarter"),
        addr.get("village"),
    ]
    for c in candidates:
        c = (c or "").strip()
        if c.startswith(("ตำบล", "แขวง")):
            subdistrict = c
            break
    if not subdistrict:
        for key in ("municipality", "suburb", "quarter", "town", "village"):
            c = (addr.get(key) or "").strip()
            if not c or c == raw_prov or c == raw_dist or c.startswith(("เทศบาลนคร", "เทศบาลเมือง")):
                continue
            prefix = "แขวง" if province == "กรุงเทพมหานคร" else "ตำบล"
            subdistrict = c if c.startswith(("ตำบล", "แขวง")) else f"{prefix}{c}"
            break

    road_or_village = ""
    for key in ("road", "village", "hamlet", "neighbourhood"):
        v = (addr.get(key) or "").strip()
        if v and v not in (subdistrict, district, province, subdistrict.replace("ตำบล", "")):
            road_or_village = v
            break

    if not province:
        fb = _offline_thai_area(lat, lng)
        province = fb["province"]
        district = district or fb["district"]
        subdistrict = subdistrict or fb["subdistrict"]
    else:
        district = district or "ไม่ระบุอำเภอ"
        subdistrict = subdistrict or "ไม่ระบุตำบล"

    short_sub = subdistrict.replace("ตำบล", "ต.").replace("แขวง", "แขวง")
    short_dist = district.replace("อำเภอ", "อ.")
    short_prov = province.replace("จังหวัด", "จ.")
    parts = [p for p in (short_sub, short_dist, short_prov) if p and not p.startswith("ไม่ระบุ")]
    full_label = " ".join(parts) if parts else f"พิกัด {lat:.4f}, {lng:.4f}"
    return {
        "province": province,
        "district": district,
        "subdistrict": subdistrict,
        "road_or_village": road_or_village,
        "full_label": full_label,
    }


def reverse_geocode_thai(
    conn,
    lat: float,
    lng: float,
    budget: Optional[Dict[str, int]] = None,
) -> Dict[str, str]:
    grid_key = f"{lat:.3f},{lng:.3f}"
    if conn is not None:
        row = conn.execute(
            "SELECT province, district, subdistrict, road_or_village, full_label FROM geocode_cache WHERE grid_key = ?",
            (grid_key,),
        ).fetchone()
        if row and row["province"]:
            return dict(row)

    allow_remote = budget is None or budget.get("remaining", 0) > 0
    if allow_remote:
        try:
            if budget is not None:
                budget["remaining"] -= 1
                if budget.get("calls", 0) > 0:
                    time.sleep(0.15)
                budget["calls"] = budget.get("calls", 0) + 1
            url = (
                f"https://nominatim.openstreetmap.org/reverse?format=jsonv2"
                f"&lat={lat:.6f}&lon={lng:.6f}&accept-language=th&zoom=16&addressdetails=1"
            )
            req = urllib.request.Request(url, headers={"User-Agent": "ThaiFleetCommandCenter/2.3"})
            with urllib.request.urlopen(req, timeout=3.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            parsed = _parse_nominatim_thai_address(data.get("address") or {}, lat, lng)
            if conn is not None and parsed.get("province") and parsed["province"] != "ไม่ระบุจังหวัด":
                conn.execute(
                    """
                    INSERT OR REPLACE INTO geocode_cache
                    (grid_key, province, district, subdistrict, road_or_village, full_label, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        grid_key,
                        parsed["province"],
                        parsed["district"],
                        parsed["subdistrict"],
                        parsed["road_or_village"],
                        parsed["full_label"],
                        time.time(),
                    ),
                )
            return parsed
        except Exception:
            pass

    return _offline_thai_area(lat, lng)


def resolve_place_label(
    lat: float,
    lng: float,
    geofences: List[Dict[str, Any]],
    geo: Optional[Dict[str, str]] = None,
) -> str:
    gf_name = ""
    for gf in geofences:
        if gf.get("active") and haversine_m(lat, lng, gf["center_lat"], gf["center_lng"]) <= max(gf["radius_m"], 450):
            gf_name = gf["name"]
            break
    if gf_name:
        if geo and geo.get("full_label") and not geo["full_label"].startswith("พิกัด"):
            return f"{gf_name} ({geo['full_label']})"
        return gf_name

    if geo and geo.get("full_label") and not geo["full_label"].startswith("พิกัด"):
        if geo.get("road_or_village"):
            return f"{geo['road_or_village']} · {geo['full_label']}"
        return geo["full_label"]

    best_name, best_d = "", 4500.0
    for name, l_lat, l_lng in THAI_LANDMARKS:
        d = haversine_m(lat, lng, l_lat, l_lng)
        if d < best_d:
            best_d = d
            best_name = name
    if best_name:
        return best_name
    return f"พิกัด {lat:.4f}, {lng:.4f}"


def _short_area_label(geo: Dict[str, str]) -> str:
    parts = [
        (geo.get("subdistrict") or "").replace("ตำบล", "ต."),
        (geo.get("district") or "").replace("อำเภอ", "อ."),
        (geo.get("province") or "").replace("จังหวัด", "จ."),
    ]
    clean = [p for p in parts if p and not p.startswith("ไม่ระบุ")]
    return " ".join(clean) if clean else geo.get("full_label", "")


def build_route_timeline(
    pts: List[Dict[str, Any]],
    geofences: List[Dict[str, Any]],
    driver: Dict[str, Any],
    conn=None,
) -> Dict[str, Any]:
    timeline: List[Dict[str, Any]] = []
    total_dist_km = 0.0
    total_drive_min = 0.0
    total_stop_min = 0.0
    max_speed = 0.0
    speed_samples: List[float] = []
    geo_budget = {"remaining": 14, "calls": 0}
    local_geo_memo: Dict[str, Dict[str, str]] = {}

    def get_geo(lat: float, lng: float) -> Dict[str, str]:
        gk = f"{lat:.3f},{lng:.3f}"
        if gk not in local_geo_memo:
            local_geo_memo[gk] = reverse_geocode_thai(conn, lat, lng, budget=geo_budget)
        return local_geo_memo[gk]

    if len(pts) == 1:
        p0 = pts[0]
        g0 = get_geo(p0["lat"], p0["lng"])
        timeline.append(
            {
                "kind": "stop",
                "stop_no": 1,
                "stop_type": "จุดพิกัดล่าสุด",
                "place_label": resolve_place_label(p0["lat"], p0["lng"], geofences, g0),
                "area_label": _short_area_label(g0),
                "province": g0["province"],
                "district": g0["district"],
                "subdistrict": g0["subdistrict"],
                "road_or_village": g0.get("road_or_village", ""),
                "lat": p0["lat"],
                "lng": p0["lng"],
                "start_time": p0["recorded_at"],
                "end_time": p0["recorded_at"],
                "duration_min": 0.5,
            }
        )
    elif len(pts) >= 2:
        # Classify each point as stationary (stop) or moving (trip)
        segments: List[Dict[str, Any]] = []
        for p in pts:
            is_stop = (p["speed_kmh"] or 0.0) < 4.0
            if not segments:
                segments.append({"kind": "stop" if is_stop else "trip", "pts": [p]})
            else:
                prev_seg = segments[-1]
                prev_p = prev_seg["pts"][-1]
                gap_sec = (p["recorded_at"] or 0) - (prev_p["recorded_at"] or 0)
                hop_m = haversine_m(prev_p["lat"], prev_p["lng"], p["lat"], p["lng"])
                if gap_sec > 180 and hop_m < 150:
                    if prev_seg["kind"] != "stop":
                        segments.append({"kind": "stop", "pts": [prev_p, p]})
                    else:
                        prev_seg["pts"].append(p)
                elif (prev_seg["kind"] == "stop") == is_stop:
                    prev_seg["pts"].append(p)
                else:
                    segments.append({"kind": "stop" if is_stop else "trip", "pts": [prev_p, p]})

        stop_idx = 0
        for seg in segments:
            spts = seg["pts"]
            t0 = spts[0]["recorded_at"]
            t1 = spts[-1]["recorded_at"]
            dur_min = max(0.2, round((t1 - t0) / 60.0, 1))
            dist_m = 0.0
            seg_max = 0.0
            seg_spds = []
            for i in range(1, len(spts)):
                dm = haversine_m(spts[i - 1]["lat"], spts[i - 1]["lng"], spts[i]["lat"], spts[i]["lng"])
                if 5.0 <= dm <= 5000.0:
                    dist_m += dm
                sp = spts[i]["speed_kmh"] or 0.0
                if sp > seg_max:
                    seg_max = sp
                if sp >= 4.0:
                    seg_spds.append(sp)
                    speed_samples.append(sp)
            if seg_max > max_speed:
                max_speed = seg_max
            dist_km = round(dist_m / 1000.0, 2) if seg["kind"] == "trip" else 0.0
            total_dist_km += dist_km

            if seg["kind"] == "stop":
                stop_idx += 1
                total_stop_min += dur_min
                lat_c, lng_c = spts[0]["lat"], spts[0]["lng"]
                g = get_geo(lat_c, lng_c)
                place = resolve_place_label(lat_c, lng_c, geofences, g)
                stop_type = "จอดพัก / รอรับ-ส่งนาน" if dur_min >= 10 else "จอดแวะจุดส่ง / ชะลอจอด"
                timeline.append(
                    {
                        "kind": "stop",
                        "stop_no": stop_idx,
                        "stop_type": stop_type,
                        "place_label": place,
                        "area_label": _short_area_label(g),
                        "province": g["province"],
                        "district": g["district"],
                        "subdistrict": g["subdistrict"],
                        "road_or_village": g.get("road_or_village", ""),
                        "lat": lat_c,
                        "lng": lng_c,
                        "start_time": t0,
                        "end_time": t1,
                        "duration_min": dur_min,
                    }
                )
            else:
                total_drive_min += dur_min
                g_from = get_geo(spts[0]["lat"], spts[0]["lng"])
                g_to = get_geo(spts[-1]["lat"], spts[-1]["lng"])
                from_lbl = resolve_place_label(spts[0]["lat"], spts[0]["lng"], geofences, g_from)
                to_lbl = resolve_place_label(spts[-1]["lat"], spts[-1]["lng"], geofences, g_to)
                avg_sp = round(sum(seg_spds) / len(seg_spds), 1) if seg_spds else 0.0
                timeline.append(
                    {
                        "kind": "trip",
                        "from_label": from_lbl,
                        "to_label": to_lbl,
                        "area_label": _short_area_label(g_to),
                        "province": g_to["province"],
                        "district": g_to["district"],
                        "subdistrict": g_to["subdistrict"],
                        "from_province": g_from["province"],
                        "from_district": g_from["district"],
                        "from_subdistrict": g_from["subdistrict"],
                        "from_lat": spts[0]["lat"],
                        "from_lng": spts[0]["lng"],
                        "to_lat": spts[-1]["lat"],
                        "to_lng": spts[-1]["lng"],
                        "start_time": t0,
                        "end_time": t1,
                        "duration_min": dur_min,
                        "distance_km": dist_km,
                        "avg_speed_kmh": avg_sp,
                        "max_speed_kmh": round(seg_max, 1),
                    }
                )

    # Aggregate clean area breakdown grouped by Province -> District -> Subdistrict
    area_map: Dict[tuple, Dict[str, Any]] = {}

    def touch_area(
        prov: str,
        dist: str,
        sub: str,
        lat: float,
        lng: float,
        t0: float,
        t1: float,
        stop_add: int = 0,
        trip_add: int = 0,
        stop_min: float = 0.0,
        drive_min: float = 0.0,
        dist_km: float = 0.0,
    ):
        key = (prov or "ไม่ระบุจังหวัด", dist or "ไม่ระบุอำเภอ", sub or "ไม่ระบุตำบล")
        item = area_map.get(key)
        if not item:
            item = {
                "province": key[0],
                "district": key[1],
                "subdistrict": key[2],
                "stop_count": 0,
                "trip_count": 0,
                "total_stop_min": 0.0,
                "total_drive_min": 0.0,
                "total_stay_min": 0.0,
                "distance_km": 0.0,
                "first_seen": t0,
                "last_seen": t1,
                "sample_lat": lat,
                "sample_lng": lng,
            }
            area_map[key] = item
        item["stop_count"] += stop_add
        item["trip_count"] += trip_add
        item["total_stop_min"] = round(item["total_stop_min"] + stop_min, 1)
        item["total_drive_min"] = round(item["total_drive_min"] + drive_min, 1)
        item["total_stay_min"] = round(item["total_stop_min"] + item["total_drive_min"], 1)
        item["distance_km"] = round(item["distance_km"] + dist_km, 2)
        if t0 and (not item["first_seen"] or t0 < item["first_seen"]):
            item["first_seen"] = t0
        if t1 and t1 > item["last_seen"]:
            item["last_seen"] = t1

    for ev in timeline:
        if ev["kind"] == "stop":
            touch_area(
                ev["province"],
                ev["district"],
                ev["subdistrict"],
                ev["lat"],
                ev["lng"],
                ev["start_time"],
                ev["end_time"],
                stop_add=1,
                stop_min=ev["duration_min"],
            )
        else:
            touch_area(
                ev["province"],
                ev["district"],
                ev["subdistrict"],
                ev["to_lat"],
                ev["to_lng"],
                ev["start_time"],
                ev["end_time"],
                trip_add=1,
                drive_min=ev["duration_min"],
                dist_km=ev["distance_km"],
            )

    # Also sample evenly along long routes so pass-through Tambons (without stops) show up
    if len(pts) > 20:
        step = max(1, len(pts) // 16)
        for i in range(0, len(pts), step):
            p = pts[i]
            gk = f"{p['lat']:.3f},{p['lng']:.3f}"
            if gk in local_geo_memo or geo_budget["remaining"] > 0:
                g = get_geo(p["lat"], p["lng"])
                touch_area(g["province"], g["district"], g["subdistrict"], p["lat"], p["lng"], p["recorded_at"], p["recorded_at"])

    # Sort area breakdown: Khon Kaen first, then by total_stay_min DESC
    area_breakdown = sorted(
        area_map.values(),
        key=lambda x: (0 if "ขอนแก่น" in x["province"] else 1, -x["total_stay_min"], -x["distance_km"]),
    )

    # Build hierarchical filter options (Province -> District -> Subdistrict)
    provinces = sorted(
        list({a["province"] for a in area_breakdown}),
        key=lambda p: (0 if "ขอนแก่น" in p else 1, p),
    )
    districts_by_province: Dict[str, List[str]] = {}
    subdistricts_by_district: Dict[str, List[str]] = {}
    for a in area_breakdown:
        p, d, s = a["province"], a["district"], a["subdistrict"]
        districts_by_province.setdefault(p, [])
        if d not in districts_by_province[p]:
            districts_by_province[p].append(d)
        dk = f"{p}||{d}"
        subdistricts_by_district.setdefault(dk, [])
        if s not in subdistricts_by_district[dk]:
            subdistricts_by_district[dk].append(s)

    return {
        "summary": {
            "total_distance_km": round(total_dist_km, 2),
            "total_drive_min": round(total_drive_min, 1),
            "total_stop_min": round(total_stop_min, 1),
            "stop_count": sum(1 for x in timeline if x["kind"] == "stop"),
            "trip_count": sum(1 for x in timeline if x["kind"] == "trip"),
            "area_count": len(area_breakdown),
            "max_speed_kmh": round(max_speed, 1),
            "avg_speed_kmh": round(sum(speed_samples) / len(speed_samples), 1) if speed_samples else 0.0,
        },
        "timeline": timeline[-120:],
        "area_breakdown": area_breakdown,
        "area_options": {
            "provinces": provinces,
            "districts_by_province": districts_by_province,
            "subdistricts_by_district": subdistricts_by_district,
        },
    }


def _resolve_dossier_window(
    date_str: str = "",
    start_date: str = "",
    end_date: str = "",
    hours: float = 24.0,
) -> tuple:
    now_th = datetime.now(TH_TZ)
    d_clean = (date_str or "").strip()
    sd_clean = (start_date or "").strip()
    ed_clean = (end_date or "").strip()

    if d_clean:
        try:
            dt0 = datetime.strptime(d_clean, "%Y-%m-%d").replace(tzinfo=TH_TZ)
            dt1 = dt0 + timedelta(days=1) - timedelta(milliseconds=1)
            return dt0.timestamp(), dt1.timestamp(), d_clean, d_clean, f"วันที่ {d_clean}"
        except ValueError:
            pass

    if sd_clean or ed_clean:
        try:
            s_str = sd_clean or ed_clean
            e_str = ed_clean or sd_clean
            dt0 = datetime.strptime(s_str, "%Y-%m-%d").replace(tzinfo=TH_TZ)
            dt1 = datetime.strptime(e_str, "%Y-%m-%d").replace(tzinfo=TH_TZ) + timedelta(days=1) - timedelta(milliseconds=1)
            if dt1 < dt0:
                dt0, dt1 = dt1, dt0
                s_str, e_str = e_str, s_str
            lbl = f"วันที่ {s_str}" if s_str == e_str else f"{s_str} ถึง {e_str}"
            return dt0.timestamp(), dt1.timestamp(), s_str, e_str, lbl
        except ValueError:
            pass

    hrs = min(max(float(hours or 24.0), 1.0), 720.0)
    end_ts = time.time()
    start_ts = end_ts - hrs * 3600.0
    s_str = datetime.fromtimestamp(start_ts, TH_TZ).strftime("%Y-%m-%d")
    e_str = now_th.strftime("%Y-%m-%d")
    return start_ts, end_ts, s_str, e_str, f"ย้อนหลัง {int(hrs)} ชม."


def _downsample_track(pts: List[Dict[str, Any]], max_pts: int = 600) -> List[Dict[str, Any]]:
    if len(pts) <= max_pts:
        return pts
    step = (len(pts) - 1) / float(max_pts - 1)
    out = []
    for i in range(max_pts):
        out.append(pts[int(round(i * step))])
    return out


def _fmt_th_dt(ts: float) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts, TH_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _compute_driver_dossier(
    conn,
    driver_id: str,
    date_str: str = "",
    start_date: str = "",
    end_date: str = "",
    hours: float = 24.0,
    province: str = "",
    district: str = "",
    subdistrict: str = "",
) -> Dict[str, Any]:
    drv_row = conn.execute("SELECT * FROM drivers WHERE id = ?", (driver_id,)).fetchone()
    if not drv_row:
        raise HTTPException(status_code=404, detail="ไม่พบพนักงานขับรถ")
    drv = dict(drv_row)
    start_ts, end_ts, s_str, e_str, period_label = _resolve_dossier_window(date_str, start_date, end_date, hours)

    geofences = rows_to_dicts(conn.execute("SELECT * FROM geofences WHERE active = 1").fetchall())
    available_dates = rows_to_dicts(
        conn.execute(
            """
            SELECT date(recorded_at, 'unixepoch', '+7 hours') AS day_str,
                   COUNT(*) AS point_count
            FROM gps_logs
            WHERE driver_id = ?
            GROUP BY day_str
            ORDER BY day_str DESC
            LIMIT 60
            """,
            (driver_id,),
        ).fetchall()
    )
    pts = rows_to_dicts(
        conn.execute(
            """
            SELECT lat, lng, speed_kmh, bearing, battery_pct, recorded_at
            FROM gps_logs
            WHERE driver_id = ? AND recorded_at >= ? AND recorded_at <= ?
            ORDER BY recorded_at ASC
            LIMIT 20000
            """,
            (driver_id, start_ts, end_ts),
        ).fetchall()
    )
    attendance = rows_to_dicts(
        conn.execute(
            "SELECT * FROM attendance_logs WHERE driver_id = ? AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC LIMIT 30",
            (driver_id, start_ts, end_ts),
        ).fetchall()
    )
    if not attendance:
        attendance = rows_to_dicts(
            conn.execute("SELECT * FROM attendance_logs WHERE driver_id = ? ORDER BY created_at DESC LIMIT 15", (driver_id,)).fetchall()
        )
    pods = rows_to_dicts(
        conn.execute(
            "SELECT * FROM ocr_pods WHERE driver_id = ? AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC LIMIT 30",
            (driver_id, start_ts, end_ts),
        ).fetchall()
    )
    if not pods:
        pods = rows_to_dicts(
            conn.execute("SELECT * FROM ocr_pods WHERE driver_id = ? ORDER BY created_at DESC LIMIT 15", (driver_id,)).fetchall()
        )
    jobs = rows_to_dicts(
        conn.execute("SELECT * FROM jobs WHERE driver_id = ? ORDER BY updated_at DESC LIMIT 20", (driver_id,)).fetchall()
    )
    alerts = rows_to_dicts(
        conn.execute("SELECT * FROM alerts WHERE driver_id = ? ORDER BY created_at DESC LIMIT 20", (driver_id,)).fetchall()
    )

    route_info = build_route_timeline(pts, geofences, drv, conn=conn)
    timeline = route_info["timeline"]
    area_breakdown = route_info["area_breakdown"]

    # Optional server-side Province / District / Subdistrict filter
    pf = (province or "").strip()
    df = (district or "").strip()
    sf = (subdistrict or "").strip()
    if pf or df or sf:
        def _match_area(obj: Dict[str, Any]) -> bool:
            if pf and obj.get("province") != pf:
                return False
            if df and obj.get("district") != df:
                return False
            if sf and obj.get("subdistrict") != sf:
                return False
            return True

        timeline = [ev for ev in timeline if _match_area(ev)]
        area_breakdown = [a for a in area_breakdown if _match_area(a)]

    return {
        "driver": drv,
        "hours": hours,
        "period": {
            "start_date": s_str,
            "end_date": e_str,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "label": period_label,
            "total_gps_points": len(pts),
        },
        "available_dates": available_dates,
        "summary": route_info["summary"],
        "timeline": timeline,
        "area_breakdown": area_breakdown,
        "area_options": route_info["area_options"],
        "track_points": _downsample_track(pts, 600),
        "attendance": attendance,
        "pods": pods,
        "jobs": jobs,
        "alerts": alerts,
    }


@app.get("/api/drivers/{driver_id}/dossier")
async def get_driver_dossier(
    driver_id: str,
    hours: float = 24.0,
    date: str = "",
    start_date: str = "",
    end_date: str = "",
    province: str = "",
    district: str = "",
    subdistrict: str = "",
    admin=Depends(get_current_admin),
):
    require_admin_editor(admin)
    with db_session() as conn:
        return _compute_driver_dossier(
            conn,
            driver_id,
            date_str=date,
            start_date=start_date,
            end_date=end_date,
            hours=hours,
            province=province,
            district=district,
            subdistrict=subdistrict,
        )


@app.get("/api/drivers/{driver_id}/dossier/export-csv")
async def export_driver_dossier_csv(
    driver_id: str,
    hours: float = 24.0,
    date: str = "",
    start_date: str = "",
    end_date: str = "",
    province: str = "",
    district: str = "",
    subdistrict: str = "",
    admin=Depends(get_current_admin),
):
    require_admin_editor(admin)
    with db_session() as conn:
        data = _compute_driver_dossier(
            conn,
            driver_id,
            date_str=date,
            start_date=start_date,
            end_date=end_date,
            hours=hours,
            province=province,
            district=district,
            subdistrict=subdistrict,
        )

    drv = data["driver"]
    s = data["summary"]
    per = data["period"]

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["รายงานประวัติเส้นทางการวิ่งรถ (ThaiFleet Command Center)"])
    w.writerow(["รหัสพนักงาน", drv.get("driver_code", ""), "ชื่อ-นามสกุล", drv.get("full_name", ""), "ทะเบียนรถ", drv.get("vehicle_plate", "")])
    w.writerow(["ช่วงเวลา", per["label"], "ตัวกรองพื้นที่", f"{province or 'ทุกจังหวัด'} / {district or 'ทุกอำเภอ'} / {subdistrict or 'ทุกตำบล'}", "จุด GPS ทั้งหมด", per["total_gps_points"]])
    w.writerow(["ระยะทางรวม (กม.)", s["total_distance_km"], "เวลาวิ่งรวม (นาที)", s["total_drive_min"], "เวลาจอดรวม (นาที)", s["total_stop_min"], "จุดจอด", s["stop_count"], "ความเร็วสูงสุด (กม./ชม.)", s["max_speed_kmh"]])
    w.writerow([])

    w.writerow(["=== สรุปแยกพื้นที่ (จังหวัด / อำเภอ / ตำบล) ==="])
    w.writerow(["จังหวัด", "อำเภอ", "ตำบล", "จำนวนจุดจอด", "เวลาจอด (นาที)", "เวลาวิ่ง (นาที)", "รวมเวลาในพื้นที่ (นาที)", "ระยะทาง (กม.)", "เข้าพื้นที่เวลา", "ออกพื้นที่เวลา", "พิกัดตัวอย่าง", "Google Maps"])
    for a in data["area_breakdown"]:
        lat, lng = a["sample_lat"], a["sample_lng"]
        w.writerow([
            a["province"],
            a["district"],
            a["subdistrict"],
            a["stop_count"],
            a["total_stop_min"],
            a["total_drive_min"],
            a["total_stay_min"],
            a["distance_km"],
            _fmt_th_dt(a["first_seen"]),
            _fmt_th_dt(a["last_seen"]),
            f"{lat:.5f}, {lng:.5f}",
            f"https://www.google.com/maps/search/?api=1&query={lat},{lng}",
        ])
    w.writerow([])

    w.writerow(["=== ไทม์ไลน์จุดแวะจอดและเส้นทางวิ่งละเอียด ==="])
    w.writerow(["ลำดับ", "ประเภท", "เวลาเริ่ม", "เวลาสิ้นสุด", "ระยะเวลา (นาที)", "ระยะทาง (กม.)", "ความเร็วเฉลี่ย", "ความเร็วสูงสุด", "จังหวัด", "อำเภอ", "ตำบล", "รายละเอียดสถานที่ / เส้นทาง", "พิกัด (Lat, Lng)", "ลิงก์ Google Maps"])
    for idx, ev in enumerate(data["timeline"], 1):
        if ev["kind"] == "stop":
            lat, lng = ev["lat"], ev["lng"]
            w.writerow([
                idx,
                ev.get("stop_type", "จอดพัก"),
                _fmt_th_dt(ev["start_time"]),
                _fmt_th_dt(ev["end_time"]),
                ev["duration_min"],
                0,
                0,
                0,
                ev.get("province", ""),
                ev.get("district", ""),
                ev.get("subdistrict", ""),
                ev.get("place_label", ""),
                f"{lat:.5f}, {lng:.5f}",
                f"https://www.google.com/maps/search/?api=1&query={lat},{lng}",
            ])
        else:
            lat, lng = ev["to_lat"], ev["to_lng"]
            w.writerow([
                idx,
                "วิ่งเดินทาง",
                _fmt_th_dt(ev["start_time"]),
                _fmt_th_dt(ev["end_time"]),
                ev["duration_min"],
                ev.get("distance_km", 0),
                ev.get("avg_speed_kmh", 0),
                ev.get("max_speed_kmh", 0),
                ev.get("province", ""),
                ev.get("district", ""),
                ev.get("subdistrict", ""),
                f"{ev.get('from_label', '')} -> {ev.get('to_label', '')}",
                f"{lat:.5f}, {lng:.5f}",
                f"https://www.google.com/maps/search/?api=1&query={lat},{lng}",
            ])

    csv_text = "\ufeff" + buf.getvalue()
    slug = (date or start_date or per["end_date"] or "route").replace("/", "-")
    fname = f"ThaiFleet_Route_{drv.get('driver_code', 'DRV')}_{slug}.csv"
    return PlainTextResponse(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


# -------------------- Driver Mobile APK Endpoints --------------------
@app.post("/api/driver/register")
async def driver_self_register(req: DriverRegisterReq):
    if not req.consent_accepted:
        raise HTTPException(status_code=400, detail="กรุณายืนยันความยินยอมการใช้งานระบบ GPS และข้อมูลการขนส่ง")
    if not req.full_name.strip() or not req.phone.strip() or not req.vehicle_plate.strip():
        raise HTTPException(status_code=400, detail="กรุณากรอก ชื่อ-นามสกุล เบอร์โทร และทะเบียนรถ ให้ครบถ้วน")

    did = "drv-" + uuid.uuid4().hex[:8]
    tok = "tok_" + secrets.token_hex(16)
    now = time.time()
    p_photo = save_base64_image(req.profile_photo_base64, f"{did}_profile")
    l_photo = save_base64_image(req.license_photo_base64, f"{did}_license")
    v_photo = save_base64_image(req.vehicle_photo_base64, f"{did}_vehicle")
    with db_session() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0] + 101
        code = f"DRV-{cnt}"
        while conn.execute("SELECT 1 FROM drivers WHERE driver_code = ?", (code,)).fetchone():
            cnt += 1
            code = f"DRV-{cnt}"

        conn.execute(
            """
            INSERT INTO drivers (
                id, driver_code, full_name, nickname, phone, line_id,
                emergency_contact, emergency_phone, license_no, license_type, license_expiry,
                employee_id, vehicle_plate, vehicle_brand, vehicle_type, address,
                pin_code, api_token, status, shift_active, is_suspended,
                speed_limit_kmh, assigned_zone, approval_status, consent_accepted, consent_at,
                device_model, device_os, app_version, mdm_managed, mdm_asset_tag,
                profile_photo_path, license_photo_path, vehicle_photo_path, created_at
            )
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'offline',0,0,90.0,?,'pending_approval',1,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                did, code, req.full_name.strip(), req.nickname.strip(), req.phone.strip(), req.line_id.strip(),
                req.emergency_contact.strip(), req.emergency_phone.strip(), req.license_no.strip(), req.license_type.strip(), req.license_expiry.strip(),
                req.employee_id.strip(), req.vehicle_plate.strip(), req.vehicle_brand.strip(), req.vehicle_type.strip(), req.address.strip(),
                req.pin_code.strip() or "1234", tok, req.assigned_zone.strip(), now,
                req.device_model.strip(), req.device_os.strip(), req.app_version.strip(), req.mdm_managed, req.mdm_asset_tag.strip(),
                p_photo, l_photo, v_photo, now,
            ),
        )
        cur = conn.execute(
            "INSERT INTO alerts (driver_id, severity, alert_type, message, acknowledged, created_at) VALUES (?,?,?,?,0,?)",
            (did, "info", "NEW_REGISTRATION", f"📝 พนักงานใหม่ลงทะเบียนรออนุมัติ: {req.full_name} ({code} · {req.vehicle_plate})", now),
        )
        alert_row = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone())
        drv_row = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (did,)).fetchone())
        log_audit(conn, code, "DRIVER_REGISTER", target=req.vehicle_plate, details=req.full_name)

    await hub.broadcast("driver_updated", drv_row)
    await hub.broadcast("alert", alert_row)
    return {
        "ok": True,
        "driver_code": code,
        "approval_status": "pending_approval",
        "message": f"ลงทะเบียนเรียบร้อย! รหัสพนักงานของคุณคือ {code} กรุณารอผู้ดูแลระบบอนุมัติเพื่อเริ่มใช้งาน",
    }


@app.post("/api/driver/login")
async def driver_login(req: DriverLoginReq):
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM drivers WHERE UPPER(driver_code) = UPPER(?) AND pin_code = ?",
            (req.driver_code.strip(), req.pin_code.strip()),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=401, detail="รหัสพนักงานหรือ PIN ไม่ถูกต้อง")
        if row["approval_status"] == "pending_approval":
            raise HTTPException(status_code=403, detail=f"รหัส {row['driver_code']} อยู่ระหว่างรอผู้ดูแลระบบอนุมัติการลงทะเบียน")
        if row["approval_status"] == "rejected":
            raise HTTPException(status_code=403, detail="คำขอลงทะเบียนไม่ได้รับการอนุมัติ กรุณาติดต่อฝ่ายบุคคล/ศูนย์ควบคุม")
        if row["is_suspended"]:
            raise HTTPException(status_code=403, detail="บัญชีพนักงานถูกระงับการใช้งานชั่วคราว กรุณาติดต่อหัวหน้างาน")
        drv = dict(row)
        jobs = rows_to_dicts(
            conn.execute("SELECT * FROM jobs WHERE driver_id = ? ORDER BY updated_at DESC LIMIT 20", (drv["id"],)).fetchall()
        )
        company = get_setting(conn, "company_name", "ThaiFleet Command")
        log_audit(conn, drv["driver_code"], "DRIVER_LOGIN", details="เข้าสู่ระบบผ่านแอป Android APK")
    return {"driver": drv, "api_token": drv["api_token"], "jobs": jobs, "company_name": company}


@app.post("/api/driver/heartbeat")
async def driver_heartbeat(payload: Dict[str, Any], driver=Depends(get_current_driver)):
    now = time.time()
    gps_on = 1 if int(payload.get("gps_enabled", 1)) else 0
    raw_bat = payload.get("battery_pct")
    try:
        bat = int(raw_bat) if raw_bat is not None else -1
    except Exception:
        bat = -1
    chg = 1 if int(payload.get("is_charging", 0)) else 0
    net = str(payload.get("network_type", "") or "").strip()
    model = str(payload.get("device_model", "") or "").strip()
    os_ver = str(payload.get("device_os", "") or "").strip()
    app_ver = str(payload.get("app_version", "") or "").strip()
    lat = payload.get("lat")
    lng = payload.get("lng")
    cell_radio = str(payload.get("cell_radio", "") or "").strip()
    cell_mcc = int(payload.get("cell_mcc") or 0)
    cell_mnc = int(payload.get("cell_mnc") or 0)
    cell_lac = int(payload.get("cell_lac") or 0)
    cell_cid = int(payload.get("cell_cid") or 0)
    cell_dbm = int(payload.get("cell_dbm") or 0)
    cell_op = str(payload.get("cell_operator", "") or "").strip()

    with db_session() as conn:
        cell_res = {"operator": "", "lat": None, "lng": None, "range_m": 0}
        if cell_mcc > 0 and cell_lac > 0 and cell_cid > 0:
            gps_lat_valid = float(lat) if (gps_on and lat is not None and abs(float(lat)) > 0.0001) else None
            gps_lng_valid = float(lng) if (gps_on and lng is not None and abs(float(lng)) > 0.0001) else None
            cell_res = record_or_resolve_cell_tower(
                conn, cell_radio, cell_mcc, cell_mnc, cell_lac, cell_cid, cell_op, gps_lat_valid, gps_lng_valid, dbm=cell_dbm
            )
            # If GPS is off or missing, fall back to approximate Cell Tower coordinates!
            if (lat is None or float(lat or 0) == 0) and cell_res.get("lat") is not None:
                lat = cell_res["lat"]
                lng = cell_res["lng"]

        cur_status = driver.get("status")
        new_status = "idle" if cur_status == "offline" else (cur_status or "idle")
        reason = "GPS_OFF" if gps_on == 0 else ""
        conn.execute(
            """
            UPDATE drivers SET
                status = ?,
                shift_active = 1,
                gps_enabled = ?,
                offline_reason = ?,
                last_battery_pct = CASE WHEN ? >= 0 AND ? <= 100 THEN ? ELSE last_battery_pct END,
                last_is_charging = CASE WHEN ? >= 0 AND ? <= 100 THEN ? ELSE last_is_charging END,
                network_type = CASE WHEN ? != '' THEN ? ELSE network_type END,
                device_model = CASE WHEN ? != '' THEN ? ELSE device_model END,
                device_os = CASE WHEN ? != '' THEN ? ELSE device_os END,
                app_version = CASE WHEN ? != '' THEN ? ELSE app_version END,
                last_lat = CASE WHEN ? IS NOT NULL AND ? != 0 THEN ? ELSE last_lat END,
                last_lng = CASE WHEN ? IS NOT NULL AND ? != 0 THEN ? ELSE last_lng END,
                cell_radio = CASE WHEN ? != '' THEN ? ELSE cell_radio END,
                cell_mcc = CASE WHEN ? > 0 THEN ? ELSE cell_mcc END,
                cell_mnc = CASE WHEN ? > 0 THEN ? ELSE cell_mnc END,
                cell_lac = CASE WHEN ? > 0 THEN ? ELSE cell_lac END,
                cell_cid = CASE WHEN ? > 0 THEN ? ELSE cell_cid END,
                cell_dbm = CASE WHEN ? != 0 THEN ? ELSE cell_dbm END,
                cell_operator = CASE WHEN ? != '' THEN ? ELSE cell_operator END,
                cell_lat = CASE WHEN ? IS NOT NULL THEN ? ELSE cell_lat END,
                cell_lng = CASE WHEN ? IS NOT NULL THEN ? ELSE cell_lng END,
                cell_range_m = CASE WHEN ? > 0 THEN ? ELSE cell_range_m END,
                cell_updated_at = CASE WHEN ? > 0 THEN ? ELSE cell_updated_at END,
                last_seen_at = ?
            WHERE id = ?
            """,
            (
                new_status, gps_on, reason, bat, bat, bat, bat, bat, chg,
                net, net, model, model, os_ver, os_ver, app_ver, app_ver,
                lat, lat, lat, lng, lng, lng,
                cell_radio, cell_radio,
                cell_mcc, cell_mcc,
                cell_mcc, cell_mnc,
                cell_lac, cell_lac,
                cell_cid, cell_cid,
                cell_dbm, cell_dbm,
                cell_res.get("operator", ""), cell_res.get("operator", ""),
                cell_res.get("lat"), cell_res.get("lat"),
                cell_res.get("lng"), cell_res.get("lng"),
                cell_res.get("range_m", 0), cell_res.get("range_m", 0),
                cell_cid, now,
                now, driver["id"],
            ),
        )
        pending_cmds = rows_to_dicts(
            conn.execute("SELECT * FROM driver_commands WHERE driver_id = ? AND status = 'pending' ORDER BY id ASC LIMIT 10", (driver["id"],)).fetchall()
        )
        for cmd in pending_cmds:
            conn.execute("UPDATE driver_commands SET status = 'delivered' WHERE id = ?", (cmd["id"],))
        row = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (driver["id"],)).fetchone())
    await hub.broadcast("telemetry", row)
    return {"ok": True, "commands": pending_cmds, "server_time": now}


@app.post("/api/cell-tower/lookup")
async def lookup_cell_tower(payload: Dict[str, Any], admin=Depends(get_current_admin)):
    """
    Lookup approximate coordinates of a cellular tower from our self-learning fleet atlas
    (and free Mylnikov / optional OpenCellID/UnwiredLabs token). Supports '#mcc 4g 4 41512 3831040' and eNB+Sector too!
    """
    raw_cmd = str(payload.get("query", "") or "").strip()
    radio = str(payload.get("radio", "4G") or "4G").upper()
    mcc = int(payload.get("mcc") or 520)
    mnc = int(payload.get("mnc") or 0)
    lac = int(payload.get("lac") or 0)
    cid = int(payload.get("cid") or 0)
    enb_in = int(payload.get("enb") or 0)
    sector_in = int(payload.get("sector") or 0)
    dbm = int(payload.get("dbm") or 0)
    label = str(payload.get("label", "") or "").strip()

    if cid <= 0 and enb_in > 0:
        cid = (enb_in * 256) + max(0, min(255, sector_in))

    if raw_cmd:
        # Parse format: #mcc 4g 4 41512 3831040  (or: 4G 520 04 41512 3831040 -85)
        parts = raw_cmd.replace(",", " ").replace("/", " ").split()
        if parts and parts[0].lower() == "#mcc":
            parts = parts[1:]
        if len(parts) == 4:
            radio = parts[0].upper()
            mcc = 520
            mnc, lac, cid = int(parts[1]), int(parts[2]), int(parts[3])
        elif len(parts) >= 5:
            if parts[0].isdigit() and len(parts[0]) == 3:
                if parts[1].isdigit():
                    mcc, mnc, lac, cid = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
                    if len(parts) >= 5 and parts[4].lstrip("-").isdigit():
                        dbm = int(parts[4])
                else:
                    mcc, radio, mnc, lac, cid = int(parts[0]), parts[1].upper(), int(parts[2]), int(parts[3]), int(parts[4])
                    if len(parts) >= 6 and parts[5].lstrip("-").isdigit():
                        dbm = int(parts[5])
            else:
                radio, mcc, mnc, lac, cid = parts[0].upper(), int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])
                if len(parts) >= 6 and parts[5].lstrip("-").isdigit():
                    dbm = int(parts[5])

    with db_session() as conn:
        res = record_or_resolve_cell_tower(conn, radio, mcc, mnc, lac, cid, dbm=dbm)
        area = None
        if res.get("lat") is not None and res.get("lng") is not None:
            area = reverse_geocode_thai(conn, res["lat"], res["lng"])
        total_towers = conn.execute("SELECT COUNT(*) FROM cell_towers").fetchone()[0]
    return {
        "radio": radio,
        "mcc": mcc,
        "mnc": mnc,
        "lac": lac,
        "cid": cid,
        "dbm": dbm,
        "label": label,
        "enb": (cid >> 8) if radio in ("4G", "LTE") and cid > 65535 else 0,
        "sector_cid": (cid & 0xFF) if radio in ("4G", "LTE") and cid > 65535 else 0,
        "operator": res.get("operator", ""),
        "lat": res.get("lat"),
        "lng": res.get("lng"),
        "range_m": res.get("range_m", 900),
        "raw_range_m": res.get("raw_range_m", 0),
        "source": res.get("source", ""),
        "area": area,
        "fleet_atlas_count": total_towers,
    }


@app.post("/api/cell-tower/lookup-batch")
async def lookup_cell_tower_batch(payload: Dict[str, Any], admin=Depends(get_current_admin)):
    """
    Resolve multiple SIM/Cell towers at once and compute signal/range-weighted triangulated center!
    """
    towers_in = payload.get("towers") or []
    if not isinstance(towers_in, list) or len(towers_in) == 0:
        raise HTTPException(status_code=400, detail="กรุณาระบุข้อมูลเสาสัญญาณอย่างน้อย 1 รายการ")

    results = []
    valid_points = []
    with db_session() as conn:
        for idx, item in enumerate(towers_in[:30]):
            try:
                radio = str(item.get("radio", "4G") or "4G").upper()
                mcc = int(item.get("mcc") or 520)
                mnc = int(item.get("mnc") or 0)
                lac = int(item.get("lac") or 0)
                cid = int(item.get("cid") or 0)
                enb_in = int(item.get("enb") or 0)
                sector_in = int(item.get("sector") or 0)
                dbm = int(item.get("dbm") or 0)
                label = str(item.get("label") or f"เสา #{idx + 1}").strip()
                if cid <= 0 and enb_in > 0:
                    cid = (enb_in * 256) + max(0, min(255, sector_in))
                res = record_or_resolve_cell_tower(conn, radio, mcc, mnc, lac, cid, dbm=dbm)
                area = None
                if res.get("lat") is not None and res.get("lng") is not None:
                    area = reverse_geocode_thai(conn, res["lat"], res["lng"])
                    # Compute weight: prefer stronger RSSI (dBm) and smaller coverage radius
                    if -140 <= dbm <= -40:
                        w = 10.0 ** ((dbm + 120.0) / 20.0)
                    else:
                        r_m = max(150.0, float(res.get("range_m") or 900.0))
                        w = 1000.0 / r_m
                    valid_points.append((float(res["lat"]), float(res["lng"]), max(0.01, w)))
                results.append({
                    "index": idx + 1,
                    "label": label,
                    "radio": radio,
                    "mcc": mcc,
                    "mnc": mnc,
                    "lac": lac,
                    "cid": cid,
                    "dbm": dbm,
                    "enb": (cid >> 8) if radio in ("4G", "LTE") and cid > 65535 else 0,
                    "sector_cid": (cid & 0xFF) if radio in ("4G", "LTE") and cid > 65535 else 0,
                    "operator": res.get("operator", ""),
                    "lat": res.get("lat"),
                    "lng": res.get("lng"),
                    "range_m": res.get("range_m", 900),
                    "raw_range_m": res.get("raw_range_m", 0),
                    "source": res.get("source", ""),
                    "area": area,
                })
            except Exception as ex:
                results.append({"index": idx + 1, "error": str(ex), "lat": None, "lng": None})

        triangulated = None
        if len(valid_points) >= 2:
            sum_w = sum(p[2] for p in valid_points)
            c_lat = sum(p[0] * p[2] for p in valid_points) / sum_w
            c_lng = sum(p[1] * p[2] for p in valid_points) / sum_w
            max_spread_m = max(haversine_km(c_lat, c_lng, p[0], p[1]) * 1000.0 for p in valid_points)
            tri_area = reverse_geocode_thai(conn, c_lat, c_lng)
            triangulated = {
                "lat": round(c_lat, 6),
                "lng": round(c_lng, 6),
                "radius_m": round(max(120.0, min(max_spread_m, 5000.0)), 0),
                "tower_count": len(valid_points),
                "area": tri_area,
            }
        total_towers = conn.execute("SELECT COUNT(*) FROM cell_towers").fetchone()[0]

    return {
        "results": results,
        "resolved_count": len(valid_points),
        "triangulated": triangulated,
        "fleet_atlas_count": total_towers,
    }


@app.get("/api/cell-tower/atlas")
async def get_cell_tower_atlas(limit: int = 100, admin=Depends(get_current_admin)):
    with db_session() as conn:
        rows = rows_to_dicts(
            conn.execute(
                "SELECT tower_key, radio, mcc, mnc, lac, cid, operator_name, lat, lng, range_m, samples, source, updated_at FROM cell_towers ORDER BY updated_at DESC LIMIT ?",
                (min(limit, 300),),
            ).fetchall()
        )
    return {"towers": rows, "count": len(rows)}


@app.post("/api/driver/gps-alert")
async def driver_gps_disabled_alert(payload: Dict[str, Any], driver=Depends(get_current_driver)):
    now = time.time()
    reason = str(payload.get("reason", "GPS ถูกปิดระหว่างกะงาน"))
    with db_session() as conn:
        conn.execute("UPDATE drivers SET gps_enabled = 0, offline_reason = 'GPS_OFF', last_seen_at = ? WHERE id = ?", (now, driver["id"]))
        drv_row = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (driver["id"],)).fetchone())
        recent = conn.execute(
            "SELECT id FROM alerts WHERE driver_id = ? AND alert_type = 'GPS_DISABLED' AND created_at > ?",
            (driver["id"], now - 60),
        ).fetchone()
        if not recent:
            cur = conn.execute(
                "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (driver["id"], "critical", "GPS_DISABLED", f"🛰️ {driver['full_name']} ({driver['vehicle_plate']}): {reason}", driver.get("last_lat"), driver.get("last_lng"), now),
            )
            al = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone())
            await hub.broadcast("alert", al)
    await hub.broadcast("telemetry", drv_row)
    return {"ok": True}


@app.api_route("/api/ios-gps", methods=["GET", "POST"])
async def ios_traccar_gps_ingest(request: Request):
    """
    Universal background GPS receiver for iPhone/iOS via free App Store 'Traccar Client'
    Supports:
    - Classic OsmAnd GET/POST query params (?id=...&lat=...&lon=...)
    - Form-urlencoded POST body (id=...&lat=...&lon=...)
    - Traccar Client v9/v10+ JSON Object OR JSON Array batch (flutter_background_geolocation format)
    """
    driver_code = ""
    lat = None
    lng = None
    speed_kmh = 0.0
    bearing = 0.0
    accuracy = 12.0
    battery = -1
    is_charging = 0

    def _norm_ios_batt(val: float) -> int:
        if 0.0 <= val <= 1.0:
            return int(round(val * 100.0))
        if 1.0 < val <= 100.0:
            return int(round(val))
        return -1

    qp = dict(request.query_params)
    raw_bytes = await request.body()
    raw_text = raw_bytes.decode("utf-8", errors="ignore").strip() if raw_bytes else ""

    # Merge form-urlencoded body into params if not JSON
    merged_params = dict(qp)
    if raw_text and not raw_text.startswith(("{", "[")) and "=" in raw_text:
        try:
            for k, v in urllib.parse.parse_qsl(raw_text, keep_blank_values=False):
                merged_params[k] = v
        except Exception:
            pass

    if merged_params.get("id") and (merged_params.get("lat") is not None) and (merged_params.get("lon") is not None or merged_params.get("lng") is not None):
        driver_code = str(merged_params.get("id", "")).strip()
        try:
            lat = float(merged_params.get("lat"))
            lng = float(merged_params.get("lon") if merged_params.get("lon") is not None else merged_params.get("lng"))
            if merged_params.get("speed") is not None:
                speed_kmh = max(0.0, float(merged_params.get("speed")) * 1.852)
            if merged_params.get("bearing") is not None or merged_params.get("heading") is not None:
                bearing = float(merged_params.get("bearing") or merged_params.get("heading") or 0)
            if merged_params.get("accuracy") is not None:
                accuracy = float(merged_params.get("accuracy"))
            if merged_params.get("batt") is not None:
                battery = _norm_ios_batt(float(merged_params.get("batt")))
            if merged_params.get("charge") is not None:
                is_charging = 1 if str(merged_params.get("charge")).lower() in ("true", "1", "yes") else 0
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid OsmAnd GPS coordinates")
    elif raw_text:
        # Parse Traccar Client v9/v10+ JSON (dict or list of locations)
        try:
            body = json.loads(raw_text)
        except Exception:
            body = {}

        if isinstance(body, list) and body:
            body = body[-1]

        if isinstance(body, dict):
            loc = body.get("location")
            if isinstance(loc, list) and loc:
                loc = loc[-1]
            if not isinstance(loc, dict):
                loc = body
            extras = loc.get("extras") if isinstance(loc.get("extras"), dict) else {}
            driver_code = str(
                body.get("device_id")
                or body.get("deviceId")
                or body.get("uniqueId")
                or body.get("id")
                or loc.get("device_id")
                or loc.get("deviceId")
                or extras.get("device_id")
                or extras.get("id")
                or qp.get("id")
                or qp.get("device_id")
                or ""
            ).strip()
            coords = loc.get("coords") if isinstance(loc.get("coords"), dict) else loc
            try:
                if coords.get("latitude") is not None and coords.get("longitude") is not None:
                    lat = float(coords["latitude"])
                    lng = float(coords["longitude"])
                elif coords.get("lat") is not None and (coords.get("lon") is not None or coords.get("lng") is not None):
                    lat = float(coords["lat"])
                    lng = float(coords.get("lon") if coords.get("lon") is not None else coords.get("lng"))
                if coords.get("speed") is not None:
                    sp = float(coords["speed"])
                    speed_kmh = max(0.0, sp * 3.6) if sp >= 0 else 0.0
                if coords.get("heading") is not None:
                    hd = float(coords["heading"])
                    bearing = hd if hd >= 0 else 0.0
                if coords.get("accuracy") is not None:
                    accuracy = float(coords["accuracy"])
                bat_obj = loc.get("battery")
                if isinstance(bat_obj, dict) and bat_obj.get("level") is not None:
                    battery = _norm_ios_batt(float(bat_obj["level"]))
                    is_charging = 1 if bat_obj.get("is_charging") else 0
                elif loc.get("battery_level") is not None:
                    battery = _norm_ios_batt(float(loc["battery_level"]))
            except Exception as e:
                print(f"[IOS-GPS PARSE ERR] {e} raw={raw_text[:220]}", flush=True)
                raise HTTPException(status_code=400, detail="Invalid Traccar JSON payload")

    if not driver_code or lat is None or lng is None:
        print(f"[IOS-GPS SKIP] qp={qp} raw={raw_text[:240]}", flush=True)
        return PlainTextResponse("OK (waiting for id, lat, lon)", status_code=200)

    # Flexible lookup: DRV-103, 103, or phone number
    code_candidates = [driver_code, driver_code.upper()]
    if driver_code.isdigit():
        code_candidates.append(f"DRV-{driver_code}")
    with db_session() as conn:
        drv = None
        for cand in code_candidates:
            drv = conn.execute(
                "SELECT id, driver_code, approval_status, is_suspended FROM drivers WHERE UPPER(driver_code) = UPPER(?) OR REPLACE(phone, '-', '') = REPLACE(?, '-', '')",
                (cand, cand),
            ).fetchone()
            if drv:
                break
    if not drv:
        print(f"[IOS-GPS NOT_FOUND] id={driver_code} lat={lat} lng={lng}", flush=True)
        raise HTTPException(status_code=404, detail=f"Driver {driver_code} not found")
    if drv["is_suspended"] or drv["approval_status"] != "approved":
        raise HTTPException(status_code=403, detail="Driver not approved or suspended")

    print(f"[IOS-GPS OK] {drv['driver_code']} lat={lat:.5f} lng={lng:.5f} bat={battery}% chg={is_charging}", flush=True)
    pt = TelemetryPoint(
        lat=lat,
        lng=lng,
        speed_kmh=round(speed_kmh, 1),
        bearing=round(bearing, 1),
        accuracy_m=round(accuracy, 1),
        battery_pct=battery if 0 <= battery <= 100 else -1,
        is_charging=is_charging,
        is_mock=0,
        gps_enabled=1,
        device_model="iPhone (iOS Background)",
        device_os="iOS (Traccar Client)",
        app_version="iOS-BG",
        network_type="iOS 4G/5G",
        recorded_at=time.time(),
    )
    await ingest_telemetry_points(drv["id"], [pt])
    return PlainTextResponse("OK", status_code=200)


@app.post("/api/driver/telemetry")
async def driver_telemetry(req: TelemetryPoint, driver=Depends(get_current_driver)):
    return await ingest_telemetry_points(driver["id"], [req])


@app.post("/api/driver/telemetry/batch")
async def driver_telemetry_batch(req: TelemetryBatchReq, driver=Depends(get_current_driver)):
    return await ingest_telemetry_points(driver["id"], req.points)


class BleRelayItem(BaseModel):
    target_hash: int
    lat: float = 0.0
    lng: float = 0.0
    relay_lat: float = 0.0
    relay_lng: float = 0.0
    speed_kmh: float = 0.0
    battery_pct: int = -1
    is_charging: int = 0
    gps_enabled: int = 1
    rssi: int = -70


@app.post("/api/driver/ble-relay")
async def driver_ble_relay(item: BleRelayItem, relay_driver=Depends(get_current_driver)):
    """
    Crowdsourced Fleet BLE Mesh Relay (AirTag/SmartTag principle inside company fleet):
    - Uses target's own GPS if available; if target is indoors/no-GPS (0,0), falls back to
      the passing relay driver's live GPS (true AirTag behavior!).
    - Never overwrites a target that already synced directly via 4G/5G within the last 25s.
    """
    use_lat, use_lng = item.lat, item.lng
    approx_from_relay = False
    if (abs(use_lat) < 0.0001 and abs(use_lng) < 0.0001):
        if abs(item.relay_lat) >= 0.0001 or abs(item.relay_lng) >= 0.0001:
            use_lat, use_lng = item.relay_lat, item.relay_lng
            approx_from_relay = True
        elif relay_driver.get("last_lat") and relay_driver.get("last_lng"):
            use_lat, use_lng = float(relay_driver["last_lat"]), float(relay_driver["last_lng"])
            approx_from_relay = True

    if not (-90.0 <= use_lat <= 90.0 and -180.0 <= use_lng <= 180.0) or (abs(use_lat) < 0.0001 and abs(use_lng) < 0.0001):
        raise HTTPException(status_code=400, detail="Invalid coordinates")

    target_drv = None
    now = time.time()
    with db_session() as conn:
        candidates = rows_to_dicts(
            conn.execute(
                "SELECT id, driver_code, full_name, vehicle_plate, status, last_seen_at, network_type, is_suspended, approval_status FROM drivers WHERE is_demo = 0"
            ).fetchall()
        )
        for c in candidates:
            h = zlib.crc32(c["id"].encode("utf-8")) & 0xFFFFFFFF
            if h == (item.target_hash & 0xFFFFFFFF):
                target_drv = c
                break

    if not target_drv:
        return {"ok": False, "matched": False, "reason": "unknown_target_hash"}
    if target_drv["id"] == relay_driver["id"]:
        return {"ok": True, "matched": False, "reason": "self_beacon"}
    if target_drv["is_suspended"] or target_drv["approval_status"] != "approved":
        return {"ok": False, "matched": False, "reason": "target_not_active"}

    # Do not overwrite a driver who is ALREADY online directly via 4G/5G/Wi-Fi in the last 12s
    last_seen = float(target_drv.get("last_seen_at") or 0)
    prev_net = str(target_drv.get("network_type") or "")
    if (now - last_seen) < 12.0 and target_drv.get("status") != "offline" and not prev_net.startswith("📡 BLE"):
        return {
            "ok": True,
            "matched": True,
            "skipped": "target_already_online_direct",
            "target_driver_code": target_drv["driver_code"],
        }

    was_offline = target_drv.get("status") == "offline" or (now - last_seen) >= 90.0
    net_label = (
        f"📡 BLE(ใกล้) ผ่าน {relay_driver['driver_code']}"
        if approx_from_relay
        else f"📡 BLE ผ่าน {relay_driver['driver_code']}"
    )

    pt = TelemetryPoint(
        lat=use_lat,
        lng=use_lng,
        speed_kmh=round(max(0.0, item.speed_kmh), 1),
        bearing=0.0,
        accuracy_m=35.0 if approx_from_relay else 20.0,
        battery_pct=item.battery_pct if 0 <= item.battery_pct <= 100 else -1,
        is_charging=1 if item.is_charging else 0,
        is_mock=0,
        gps_enabled=1 if item.gps_enabled else 0,
        network_type=net_label,
        recorded_at=now,
    )
    res = await ingest_telemetry_points(target_drv["id"], [pt])

    # Log rescue notice in alerts when BLE Mesh recovers an offline driver (throttled 10 min)
    if was_offline:
        with db_session() as conn:
            recent = conn.execute(
                "SELECT id FROM alerts WHERE driver_id = ? AND alert_type = 'BLE_RELAY' AND created_at > ?",
                (target_drv["id"], now - 600.0),
            ).fetchone()
            if not recent:
                mode_th = "อ้างอิงพิกัดรถเพื่อน (โหมด AirTag)" if approx_from_relay else "พิกัด GPS จากเครื่องต้นทาง"
                msg = (
                    f"📡 กู้พิกัดผ่าน BLE Mesh: รถ {relay_driver['driver_code']} ({relay_driver['full_name']}) "
                    f"ช่วยส่งพิกัดแทน {target_drv['full_name']} ({target_drv['vehicle_plate']}) [{mode_th}]"
                )
                cur = conn.execute(
                    "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,0,?)",
                    (target_drv["id"], "info", "BLE_RELAY", msg, use_lat, use_lng, now),
                )
                al = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone())
                await hub.broadcast("alert", al)

    return {
        "ok": True,
        "matched": True,
        "approx_from_relay": approx_from_relay,
        "target_driver_code": target_drv["driver_code"],
        "relayed_by": relay_driver["driver_code"],
        "accepted": res.get("accepted", 1),
    }


@app.post("/api/driver/shift")
async def driver_shift(req: ShiftReq, driver=Depends(get_current_driver)):
    now = time.time()
    with db_session() as conn:
        st = "idle" if req.active else "offline"
        reason = "" if req.active else "SHIFT_ENDED"
        conn.execute(
            "UPDATE drivers SET shift_active = ?, status = ?, offline_reason = ?, last_seen_at = ? WHERE id = ?",
            (1 if req.active else 0, st, reason, now, driver["id"]),
        )
        log_audit(conn, driver["driver_code"], "SHIFT_START" if req.active else "SHIFT_END")
        row = dict(conn.execute("SELECT * FROM drivers WHERE id = ?", (driver["id"],)).fetchone())
    await hub.broadcast("driver_updated", row)
    return {"ok": True, "driver": row}


@app.get("/api/driver/commands")
async def driver_poll_commands(driver=Depends(get_current_driver)):
    with db_session() as conn:
        cmds = rows_to_dicts(
            conn.execute(
                "SELECT * FROM driver_commands WHERE driver_id = ? AND status IN ('pending','delivered') ORDER BY id ASC LIMIT 15",
                (driver["id"],),
            ).fetchall()
        )
        for c in cmds:
            if c["status"] == "pending":
                conn.execute("UPDATE driver_commands SET status = 'delivered' WHERE id = ?", (c["id"],))
    return {"commands": cmds}


@app.post("/api/driver/commands/{cmd_id}/ack")
async def driver_ack_command(cmd_id: int, driver=Depends(get_current_driver)):
    now = time.time()
    with db_session() as conn:
        conn.execute(
            "UPDATE driver_commands SET status = 'acknowledged', acked_at = ? WHERE id = ? AND driver_id = ?",
            (now, cmd_id, driver["id"]),
        )
    await hub.broadcast("command_ack", {"id": cmd_id, "driver_id": driver["id"], "acked_at": now})
    return {"ok": True}


@app.get("/api/driver/jobs")
async def driver_get_jobs(driver=Depends(get_current_driver)):
    with db_session() as conn:
        jobs = rows_to_dicts(
            conn.execute("SELECT * FROM jobs WHERE driver_id = ? ORDER BY updated_at DESC LIMIT 30", (driver["id"],)).fetchall()
        )
    return {"jobs": jobs}


@app.post("/api/driver/jobs/{job_id}/status")
async def driver_update_job_status(job_id: str, req: JobStatusReq, driver=Depends(get_current_driver)):
    now = time.time()
    with db_session() as conn:
        conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND driver_id = ?",
            (req.status, now, job_id, driver["id"]),
        )
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            raise HTTPException(status_code=404, detail="ไม่พบใบงาน")
        job_d = dict(job)
        log_audit(conn, driver["driver_code"], "JOB_STATUS", target=job_d["job_code"], details=req.status)
    await hub.broadcast("job_updated", job_d)
    return {"job": job_d}


@app.post("/api/driver/ocr-pod")
async def driver_submit_ocr_pod(req: OcrPodSubmitReq, driver=Depends(get_current_driver)):
    pod_id = "pod-" + uuid.uuid4().hex[:10]
    now = time.time()
    image_rel = ""
    if req.image_base64:
        try:
            raw_b64 = req.image_base64.split(",", 1)[-1]
            img_bytes = base64.b64decode(raw_b64)
            fname = f"{pod_id}.jpg"
            with open(os.path.join(UPLOAD_DIR, fname), "wb") as f:
                f.write(img_bytes)
            image_rel = f"/api/uploads/{fname}"
        except Exception:
            image_rel = ""

    parsed = parse_thai_logistics_ocr(req.ocr_text)
    waybill = req.waybill_no.strip() or parsed.get("waybill_no") or f"POD-{int(now) % 100000}"
    parsed["waybill_no"] = waybill
    lat = req.lat if req.lat is not None else driver.get("last_lat")
    lng = req.lng if req.lng is not None else driver.get("last_lng")

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO ocr_pods (id, driver_id, job_id, doc_type, waybill_no, ocr_text, extracted_json, image_path, lat, lng, verified_status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                pod_id,
                driver["id"],
                req.job_id or None,
                req.doc_type,
                waybill,
                req.ocr_text,
                json.dumps(parsed, ensure_ascii=False),
                image_rel,
                lat,
                lng,
                "pending",
                now,
            ),
        )
        if req.job_id:
            conn.execute("UPDATE jobs SET status = 'delivered', updated_at = ? WHERE id = ?", (now, req.job_id))
        log_audit(conn, driver["driver_code"], "OCR_POD_SUBMIT", target=waybill, details=f"chars={len(req.ocr_text)}")
        pod_row = dict(conn.execute("SELECT * FROM ocr_pods WHERE id = ?", (pod_id,)).fetchone())

    await hub.broadcast("ocr_pod_new", pod_row)
    return {"ok": True, "pod": pod_row, "extracted": parsed}


@app.get("/api/driver/webboard")
async def driver_list_webboard(driver=Depends(get_current_driver)):
    with db_session() as conn:
        posts = rows_to_dicts(
            conn.execute("SELECT * FROM webboard_posts ORDER BY pinned DESC, updated_at DESC LIMIT 30").fetchall()
        )
        comments = rows_to_dicts(conn.execute("SELECT * FROM webboard_comments ORDER BY created_at ASC").fetchall())
    by_post: Dict[int, List[Dict[str, Any]]] = {}
    for c in comments:
        by_post.setdefault(c["post_id"], []).append(c)
    for p in posts:
        p["comments"] = by_post.get(p["id"], [])
    return {"posts": posts}


@app.post("/api/driver/webboard")
async def driver_create_webboard_post(req: WebboardPostReq, driver=Depends(get_current_driver)):
    now = time.time()
    lat = req.lat if req.lat is not None else driver.get("last_lat")
    lng = req.lng if req.lng is not None else driver.get("last_lng")
    author = f"{driver['full_name']} ({driver['driver_code']})"
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO webboard_posts (category, title, content, author_name, author_role, driver_id, pinned, status, lat, lng, created_at, updated_at)
            VALUES (?,?,?,?,?,?,0,'open',?,?,?,?)
            """,
            (req.category, req.title.strip(), req.content.strip(), author, "driver", driver["id"], lat, lng, now, now),
        )
        post = dict(conn.execute("SELECT * FROM webboard_posts WHERE id = ?", (cur.lastrowid,)).fetchone())
        post["comments"] = []
        if "รถเสีย" in req.category or "ฉุกเฉิน" in req.category:
            conn.execute(
                "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (driver["id"], "critical", "DRIVER_INCIDENT", f"🆘 {author}: {req.title}", lat, lng, now),
            )
    await hub.broadcast("webboard_new", post)
    return {"ok": True, "post": post}


# -------------------- Jobs, OCR PODs, Webboard, Geofences, Alerts (Admin) --------------------
@app.post("/api/jobs")
async def create_job(req: JobCreateReq, admin=Depends(get_current_admin)):
    jid = "job-" + uuid.uuid4().hex[:8]
    now = time.time()
    code = (req.job_code or f"WB-2026-{int(now) % 10000:04d}").strip()
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO jobs (id, job_code, driver_id, customer_name, pickup_address, dropoff_address, dropoff_lat, dropoff_lng, cargo_note, cod_amount, status, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,'assigned',?,?)
            """,
            (
                jid,
                code,
                req.driver_id or None,
                req.customer_name.strip(),
                req.pickup_address.strip(),
                req.dropoff_address.strip(),
                req.dropoff_lat,
                req.dropoff_lng,
                req.cargo_note.strip(),
                req.cod_amount,
                now,
                now,
            ),
        )
        if req.driver_id:
            conn.execute(
                "INSERT INTO driver_commands (driver_id, command_type, payload_json, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
                (
                    req.driver_id,
                    "MESSAGE",
                    json.dumps({"title": f"📦 งานใหม่ {code}", "message": f"ส่งให้ {req.customer_name} ที่ {req.dropoff_address}", "urgent": True}, ensure_ascii=False),
                    "pending",
                    admin["username"],
                    now,
                ),
            )
        log_audit(conn, admin["username"], "CREATE_JOB", target=code, details=req.customer_name)
        job = dict(conn.execute("SELECT * FROM jobs WHERE id = ?", (jid,)).fetchone())
    await hub.broadcast("job_updated", job)
    return {"job": job}


def parse_thai_bank_slip(text: str) -> Dict[str, Any]:
    clean = (text or "").strip()
    bank = "ไม่ระบุธนาคาร"
    for b in ["กสิกร", "K PLUS", "KBank", "ไทยพาณิชย์", "SCB", "กรุงไทย", "Krungthai", "NEXT", "กรุงเทพ", "Bangkok Bank", "กรุงศรี", "Krungsri", "ทีทีบี", "ttb", "ออมสิน", "GSB", "PromptPay", "พร้อมเพย์", "TrueMoney"]:
        if b.lower() in clean.lower():
            bank = b
            break
    amount = 0.0
    m_amt = re.search(r"(?:จำนวน|Amount|บาท|THB|฿)?\s*([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})", clean)
    if m_amt:
        try:
            amount = float(m_amt.group(1).replace(",", ""))
        except Exception:
            amount = 0.0
    ref = ""
    m_ref = re.search(r"(?:เลขที่รายการ|รหัสอ้างอิง|Ref(?:erence)?|Trans(?:action)?\s*ID)[:\s#-]*([A-Za-z0-9]{6,32})", clean, re.IGNORECASE)
    if m_ref:
        ref = m_ref.group(1).strip()
    recip = ""
    m_rec = re.search(r"(?:ไปยัง|ผู้รับ|To|เข้าบัญชี)[:\s]+([^\n]{2,60})", clean, re.IGNORECASE)
    if m_rec:
        recip = m_rec.group(1).strip()
    return {"bank_name": bank, "amount_thb": amount, "ref_no": ref, "recipient_name": recip}


class CodSlipSubmitReq(BaseModel):
    job_id: Optional[str] = None
    ref_no: str = ""
    ocr_text: str = ""
    image_base64: str = ""
    lat: Optional[float] = None
    lng: Optional[float] = None


@app.post("/api/driver/cod-slip")
async def driver_submit_cod_slip(req: CodSlipSubmitReq, driver=Depends(get_current_driver)):
    sid = "slip-" + uuid.uuid4().hex[:10]
    now = time.time()
    img_path = ""
    img_sha = ""
    if req.image_base64:
        try:
            raw_b64 = req.image_base64.split(",", 1)[-1]
            img_bytes = base64.b64decode(raw_b64)
            img_sha = hashlib.sha256(img_bytes).hexdigest()
            img_path = save_base64_image(req.image_base64, sid)
        except Exception:
            pass

    parsed = parse_thai_bank_slip(req.ocr_text)
    ref_no = (req.ref_no or parsed["ref_no"] or "").strip()
    bank = parsed["bank_name"]
    amount = parsed["amount_thb"]
    recip = parsed["recipient_name"]
    lat = req.lat if req.lat is not None else driver.get("last_lat")
    lng = req.lng if req.lng is not None else driver.get("last_lng")

    flags = []
    is_dup = 0
    with db_session() as conn:
        if img_sha:
            ex_img = conn.execute("SELECT id FROM cod_slips WHERE image_sha256 = ?", (img_sha,)).fetchone()
            if ex_img:
                is_dup = 1
                flags.append("รูปสลิปซ้ำกับรายการเดิม")
        if ref_no:
            ex_ref = conn.execute("SELECT id FROM cod_slips WHERE LOWER(ref_no) = LOWER(?)", (ref_no,)).fetchone()
            if ex_ref:
                is_dup = 1
                flags.append(f"เลขอ้างอิงซ้ำ ({ref_no})")
        comp_acc = get_setting(conn, "company_bank_account_name", "").strip()
        if comp_acc and recip and (comp_acc.lower() not in recip.lower()) and (recip.lower() not in comp_acc.lower()):
            flags.append(f"ชื่อผู้รับ ({recip}) ไม่ตรงชื่อบัญชีบริษัท ({comp_acc})")
        if not ref_no:
            flags.append("ไม่พบเลขอ้างอิงสลิป — กรุณาตรวจยอดเข้าบัญชีจริง")

        conn.execute(
            """
            INSERT INTO cod_slips (id, driver_id, job_id, ref_no, bank_name, amount_thb, recipient_name, ocr_text, image_path, image_sha256, is_duplicate, fraud_flags, verify_status, lat, lng, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)
            """,
            (sid, driver["id"], req.job_id or None, ref_no, bank, amount, recip, req.ocr_text, img_path, img_sha, is_dup, " | ".join(flags), lat, lng, now),
        )
        if is_dup:
            cur = conn.execute(
                "INSERT INTO alerts (driver_id, severity, alert_type, message, lat, lng, acknowledged, created_at) VALUES (?,?,?,?,?,?,0,?)",
                (driver["id"], "critical", "DUPLICATE_SLIP", f"🚨 ตรวจพบสลิปโอนเงินซ้ำ! {driver['full_name']} ({ref_no or sid})", lat, lng, now),
            )
            al = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (cur.lastrowid,)).fetchone())
            await hub.broadcast("alert", al)
        log_audit(conn, driver["driver_code"], "COD_SLIP_SUBMIT", target=ref_no or sid, details=f"amount={amount}, dup={is_dup}")
        row = dict(conn.execute("SELECT * FROM cod_slips WHERE id = ?", (sid,)).fetchone())

    await hub.broadcast("cod_slip_new", row)
    return {"ok": True, "slip": row, "is_duplicate": bool(is_dup), "fraud_flags": flags}


@app.post("/api/cod-slips/{slip_id}/verify")
async def admin_verify_cod_slip(slip_id: str, payload: Dict[str, str], admin=Depends(get_current_admin)):
    st = payload.get("verify_status", "verified")
    if st not in ("verified", "fake_rejected", "pending"):
        raise HTTPException(status_code=400, detail="Invalid status")
    with db_session() as conn:
        conn.execute("UPDATE cod_slips SET verify_status = ?, verified_by = ? WHERE id = ?", (st, admin["username"], slip_id))
        log_audit(conn, admin["username"], "VERIFY_COD_SLIP", target=slip_id, details=st)
        row = dict(conn.execute("SELECT * FROM cod_slips WHERE id = ?", (slip_id,)).fetchone())
    await hub.broadcast("cod_slip_updated", row)
    return {"slip": row}


@app.post("/api/ocr-pods/{pod_id}/verify")
async def verify_ocr_pod(pod_id: str, req: OcrVerifyReq, admin=Depends(get_current_admin)):
    with db_session() as conn:
        conn.execute(
            "UPDATE ocr_pods SET verified_status = ?, verified_by = ? WHERE id = ?",
            (req.verified_status, admin["username"], pod_id),
        )
        log_audit(conn, admin["username"], "VERIFY_POD", target=pod_id, details=req.verified_status)
        row = conn.execute("SELECT * FROM ocr_pods WHERE id = ?", (pod_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบเอกสาร POD")
        data = dict(row)
    await hub.broadcast("ocr_pod_updated", data)
    return {"pod": data}


@app.post("/api/ocr-pods/test-parse")
async def test_parse_ocr(payload: Dict[str, str], admin=Depends(get_current_admin)):
    txt = payload.get("text", "")
    return {"extracted": parse_thai_logistics_ocr(txt)}


@app.post("/api/webboard")
async def admin_create_post(req: WebboardPostReq, admin=Depends(get_current_admin)):
    now = time.time()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO webboard_posts (category, title, content, author_name, author_role, pinned, status, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?, ?,?)
            """,
            (req.category, req.title.strip(), req.content.strip(), admin["full_name"], "admin", req.pinned, "open", now, now),
        )
        post = dict(conn.execute("SELECT * FROM webboard_posts WHERE id = ?", (cur.lastrowid,)).fetchone())
        post["comments"] = []
        log_audit(conn, admin["username"], "WEBBOARD_POST", target=str(post["id"]), details=req.title)
    await hub.broadcast("webboard_new", post)
    return {"post": post}


@app.post("/api/webboard/{post_id}/comments")
async def admin_add_comment(post_id: int, req: WebboardCommentReq, admin=Depends(get_current_admin)):
    now = time.time()
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO webboard_comments (post_id, author_name, author_role, content, created_at) VALUES (?,?,?,?,?)",
            (post_id, admin["full_name"], "admin", req.content.strip(), now),
        )
        conn.execute("UPDATE webboard_posts SET updated_at = ? WHERE id = ?", (now, post_id))
        comment = dict(conn.execute("SELECT * FROM webboard_comments WHERE id = ?", (cur.lastrowid,)).fetchone())
    await hub.broadcast("webboard_comment", comment)
    return {"comment": comment}


@app.post("/api/webboard/{post_id}/pin")
async def toggle_pin_post(post_id: int, admin=Depends(get_current_admin)):
    with db_session() as conn:
        row = conn.execute("SELECT pinned FROM webboard_posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบกระทู้")
        nxt = 0 if row["pinned"] else 1
        conn.execute("UPDATE webboard_posts SET pinned = ? WHERE id = ?", (nxt, post_id))
    return {"pinned": nxt}


@app.delete("/api/webboard/{post_id}")
async def delete_post(post_id: int, admin=Depends(get_current_admin)):
    with db_session() as conn:
        conn.execute("DELETE FROM webboard_posts WHERE id = ?", (post_id,))
        log_audit(conn, admin["username"], "DELETE_POST", target=str(post_id))
    return {"ok": True}


@app.post("/api/geofences")
async def create_geofence(req: GeofenceCreateReq, admin=Depends(get_current_admin)):
    gid = "gf-" + uuid.uuid4().hex[:8]
    now = time.time()
    with db_session() as conn:
        conn.execute(
            "INSERT INTO geofences (id, name, zone_type, center_lat, center_lng, radius_m, color, active, created_at) VALUES (?,?,?,?,?,?,?,1,?)",
            (gid, req.name.strip(), req.zone_type, req.center_lat, req.center_lng, req.radius_m, req.color, now),
        )
        gf = dict(conn.execute("SELECT * FROM geofences WHERE id = ?", (gid,)).fetchone())
        log_audit(conn, admin["username"], "CREATE_GEOFENCE", target=req.name)
    await hub.broadcast("geofence_updated", gf)
    return {"geofence": gf}


@app.delete("/api/geofences/{gid}")
async def delete_geofence(gid: str, admin=Depends(get_current_admin)):
    with db_session() as conn:
        conn.execute("DELETE FROM geofences WHERE id = ?", (gid,))
    return {"ok": True}


@app.post("/api/alerts/{alert_id}/ack")
async def ack_alert(alert_id: int, admin=Depends(get_current_admin)):
    with db_session() as conn:
        conn.execute("UPDATE alerts SET acknowledged = 1 WHERE id = ?", (alert_id,))
    return {"ok": True}


@app.post("/api/alerts/ack-all")
async def ack_all_alerts(admin=Depends(get_current_admin)):
    with db_session() as conn:
        conn.execute("UPDATE alerts SET acknowledged = 1")
    return {"ok": True}


@app.get("/api/audit-logs")
async def get_audit_logs(admin=Depends(get_current_admin)):
    with db_session() as conn:
        logs = rows_to_dicts(conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT 100").fetchall())
    return {"logs": logs}


@app.get("/api/export/csv")
async def export_drivers_csv(admin=Depends(get_current_admin)):
    require_admin_editor(admin)
    with db_session() as conn:
        drivers = rows_to_dicts(conn.execute("SELECT * FROM drivers ORDER BY created_at DESC, driver_code ASC").fetchall())
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "รหัสพนักงาน (ID)", "รหัสผ่าน (PIN)", "ชื่อ-นามสกุล", "ชื่อเล่น", "สถานะอนุมัติ",
        "เบอร์โทรศัพท์", "LINE ID", "รหัส HR", "ทะเบียนรถ", "ยี่ห้อ/รุ่นรถ", "ประเภทรถ",
        "ประเภทใบขับขี่", "เลขที่ใบขับขี่", "วันหมดอายุใบขับขี่",
        "ผู้ติดต่อฉุกเฉิน", "เบอร์ฉุกเฉิน", "ที่อยู่", "โซนวิ่งงาน",
        "MDM Asset Tag", "สถานะปัจจุบัน", "รุ่นมือถือ", "ความเร็วล่าสุด", "แบต%", "พิกัด Lat", "พิกัด Lng",
    ])
    for d in drivers:
        writer.writerow([
            d["driver_code"], d["pin_code"], d["full_name"], d.get("nickname", ""), d.get("approval_status", ""),
            d["phone"], d.get("line_id", ""), d.get("employee_id", ""), d["vehicle_plate"], d.get("vehicle_brand", ""), d["vehicle_type"],
            d.get("license_type", ""), d.get("license_no", ""), d.get("license_expiry", ""),
            d.get("emergency_contact", ""), d.get("emergency_phone", ""), d.get("address", ""), d["assigned_zone"],
            d.get("mdm_asset_tag", ""), d["status"], d.get("device_model", ""), d["last_speed_kmh"], d["last_battery_pct"], d["last_lat"], d["last_lng"],
        ])
    return PlainTextResponse(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=thaifleet_drivers_credentials.csv"},
    )


@app.get("/api/uploads/{filename}")
async def serve_upload(filename: str):
    safe = os.path.basename(filename)
    path = os.path.join(UPLOAD_DIR, safe)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path)


@app.get("/api/apk/version")
async def apk_version_info():
    ready = os.path.exists(APK_PATH)
    size_mb = round(os.path.getsize(APK_PATH) / (1024 * 1024), 2) if ready else 0.0
    return {
        "version_code": APK_LATEST_VERSION_CODE,
        "version_name": APK_LATEST_VERSION_NAME,
        "filename": APK_DOWNLOAD_NAME,
        "size_mb": size_mb,
        "ready": ready,
        "download_url": "/api/apk/download",
        "release_notes": APK_RELEASE_NOTES,
    }


@app.get("/api/apk/download")
async def download_apk():
    if not os.path.exists(APK_PATH):
        raise HTTPException(status_code=404, detail="กำลังรอคอมไพล์ไฟล์ APK")
    return FileResponse(
        APK_PATH,
        media_type="application/vnd.android.package-archive",
        filename=APK_DOWNLOAD_NAME,
    )


@app.get("/api/usb-unlocker/download")
async def download_usb_unlocker_portable():
    zip_path = os.path.join(PROJECT_ROOT, "dist", "ThaiFleet_USB_Unlocker_Portable.zip")
    if not os.path.exists(zip_path):
        raise HTTPException(status_code=404, detail="ไม่พบไฟล์ ThaiFleet_USB_Unlocker_Portable.zip")
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename="ThaiFleet_USB_Unlocker_Portable.zip",
    )


@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "ThaiFleet Command Center", "ts": time.time()}


# -------------------- Attendance Check-in / Check-out (Photo + GPS) --------------------
@app.post("/api/driver/attendance")
async def driver_submit_attendance(req: AttendanceSubmitReq, driver=Depends(get_current_driver)):
    att_id = "att-" + uuid.uuid4().hex[:10]
    now = time.time()
    check_type = "check_out" if req.check_type == "check_out" else "check_in"
    photo_rel = ""
    if req.photo_base64:
        try:
            raw_b64 = req.photo_base64.split(",", 1)[-1]
            img_bytes = base64.b64decode(raw_b64)
            fname = f"{att_id}.jpg"
            with open(os.path.join(UPLOAD_DIR, fname), "wb") as f:
                f.write(img_bytes)
            photo_rel = f"/api/uploads/{fname}"
        except Exception:
            photo_rel = ""

    lat = req.lat if req.lat is not None else driver.get("last_lat")
    lng = req.lng if req.lng is not None else driver.get("last_lng")
    zone_name = "นอกจุดศูนย์กระจายสินค้า"

    with db_session() as conn:
        if lat is not None and lng is not None:
            for gf in rows_to_dicts(conn.execute("SELECT * FROM geofences WHERE active = 1").fetchall()):
                if haversine_m(lat, lng, gf["center_lat"], gf["center_lng"]) <= gf["radius_m"]:
                    zone_name = gf["name"]
                    break
        conn.execute(
            """
            INSERT INTO attendance_logs (id, driver_id, check_type, photo_path, note, lat, lng, zone_name, created_at)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (att_id, driver["id"], check_type, photo_rel, req.note.strip(), lat, lng, zone_name, now),
        )
        shift_val = 1 if check_type == "check_in" else 0
        st_val = "idle" if check_type == "check_in" else "offline"
        conn.execute("UPDATE drivers SET shift_active = ?, status = ?, last_seen_at = ? WHERE id = ?", (shift_val, st_val, now, driver["id"]))
        log_audit(conn, driver["driver_code"], "ATTENDANCE_" + check_type.upper(), target=zone_name, details=req.note.strip())
        row = dict(conn.execute("SELECT * FROM attendance_logs WHERE id = ?", (att_id,)).fetchone())

    await hub.broadcast("attendance_new", row)
    return {"ok": True, "attendance": row}


@app.get("/api/driver/attendance")
async def driver_list_attendance(driver=Depends(get_current_driver)):
    with db_session() as conn:
        rows = rows_to_dicts(
            conn.execute("SELECT * FROM attendance_logs WHERE driver_id = ? ORDER BY created_at DESC LIMIT 20", (driver["id"],)).fetchall()
        )
    return {"attendance": rows}


@app.get("/api/attendance")
async def admin_list_attendance(admin=Depends(get_current_admin)):
    with db_session() as conn:
        rows = rows_to_dicts(conn.execute("SELECT * FROM attendance_logs ORDER BY created_at DESC LIMIT 100").fetchall())
    return {"attendance": rows}


# -------------------- Distance, Fuel & Allowance Analytics --------------------
def _compute_mileage_report(conn, hours: float = 24.0) -> Dict[str, Any]:
    since = time.time() - (hours * 3600.0)
    fuel_price = float(get_setting(conn, "fuel_price_per_liter", "34.50") or 34.50)
    km_per_l = max(1.0, float(get_setting(conn, "km_per_liter_default", "10.5") or 10.5))
    daily_allowance = float(get_setting(conn, "daily_allowance_thb", "350") or 350.0)
    per_job_bonus = float(get_setting(conn, "per_job_bonus_thb", "50") or 50.0)

    drivers = rows_to_dicts(conn.execute("SELECT * FROM drivers ORDER BY is_demo ASC, driver_code ASC").fetchall())
    items = []
    tot_km = 0.0
    tot_fuel_thb = 0.0
    tot_payout_thb = 0.0

    for d in drivers:
        pts = conn.execute(
            "SELECT lat, lng, speed_kmh, recorded_at FROM gps_logs WHERE driver_id = ? AND recorded_at >= ? ORDER BY recorded_at ASC",
            (d["id"], since),
        ).fetchall()
        dist_m = 0.0
        max_spd = 0.0
        for i in range(1, len(pts)):
            p0, p1 = pts[i - 1], pts[i]
            seg_m = haversine_m(p0["lat"], p0["lng"], p1["lat"], p1["lng"])
            # Filter GPS noise (<5m jitter) and teleport jumps (>5000m per hop)
            if 5.0 <= seg_m <= 5000.0:
                dist_m += seg_m
            if p1["speed_kmh"] > max_spd:
                max_spd = p1["speed_kmh"]

        km = round(dist_m / 1000.0, 2)
        liters = round(km / km_per_l, 2)
        fuel_thb = round(liters * fuel_price, 2)
        delivered = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE driver_id = ? AND status = 'delivered' AND updated_at >= ?",
            (d["id"], since),
        ).fetchone()[0]
        checked_in = conn.execute(
            "SELECT COUNT(*) FROM attendance_logs WHERE driver_id = ? AND check_type = 'check_in' AND created_at >= ?",
            (d["id"], since),
        ).fetchone()[0]
        has_work = (km >= 0.2) or (checked_in > 0) or (delivered > 0) or bool(d["shift_active"])
        allowance_thb = round((daily_allowance if has_work else 0.0) + (delivered * per_job_bonus), 2)

        tot_km += km
        tot_fuel_thb += fuel_thb
        tot_payout_thb += allowance_thb
        items.append(
            {
                "driver_id": d["id"],
                "driver_code": d["driver_code"],
                "full_name": d["full_name"],
                "vehicle_plate": d["vehicle_plate"],
                "vehicle_type": d["vehicle_type"],
                "gps_points": len(pts),
                "distance_km": km,
                "max_speed_kmh": round(max_spd, 1),
                "fuel_liters": liters,
                "fuel_cost_thb": fuel_thb,
                "delivered_jobs": delivered,
                "checked_in_count": checked_in,
                "allowance_thb": allowance_thb,
                "total_cost_thb": round(fuel_thb + allowance_thb, 2),
            }
        )

    return {
        "hours": hours,
        "rates": {
            "fuel_price_per_liter": fuel_price,
            "km_per_liter_default": km_per_l,
            "daily_allowance_thb": daily_allowance,
            "per_job_bonus_thb": per_job_bonus,
        },
        "summary": {
            "total_distance_km": round(tot_km, 2),
            "total_fuel_cost_thb": round(tot_fuel_thb, 2),
            "total_allowance_thb": round(tot_payout_thb, 2),
            "grand_total_thb": round(tot_fuel_thb + tot_payout_thb, 2),
        },
        "drivers": items,
    }


@app.get("/api/analytics/mileage")
async def analytics_mileage(hours: float = 24.0, admin=Depends(get_current_admin)):
    with db_session() as conn:
        return _compute_mileage_report(conn, hours=min(max(hours, 1.0), 720.0))


@app.get("/api/export/mileage-csv")
async def export_mileage_csv(hours: float = 24.0, admin=Depends(get_current_admin)):
    with db_session() as conn:
        rep = _compute_mileage_report(conn, hours=hours)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["driver_code", "full_name", "vehicle_plate", "distance_km", "fuel_liters", "fuel_cost_thb", "delivered_jobs", "allowance_thb", "total_cost_thb"])
    for it in rep["drivers"]:
        w.writerow([it["driver_code"], it["full_name"], it["vehicle_plate"], it["distance_km"], it["fuel_liters"], it["fuel_cost_thb"], it["delivered_jobs"], it["allowance_thb"], it["total_cost_thb"]])
    return PlainTextResponse(
        content="\ufeff" + buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=thaifleet_fuel_allowance.csv"},
    )


# -------------------- Live Traffic ETA & Route Estimation --------------------
@app.post("/api/route/eta")
async def route_eta(req: RouteEtaReq, admin=Depends(get_current_admin)):
    with db_session() as conn:
        gkey = get_setting(conn, "google_maps_api_key", "").strip()

    # 1. Google Directions API with real-time traffic when API key is configured
    if gkey:
        try:
            q = urllib.parse.urlencode(
                {
                    "origin": f"{req.origin_lat},{req.origin_lng}",
                    "destination": f"{req.dest_lat},{req.dest_lng}",
                    "departure_time": "now",
                    "traffic_model": "best_guess",
                    "language": "th",
                    "key": gkey,
                }
            )
            url = f"https://maps.googleapis.com/maps/api/directions/json?{q}"
            with urllib.request.urlopen(url, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("status") == "OK" and data.get("routes"):
                leg = data["routes"][0]["legs"][0]
                dur_traffic = leg.get("duration_in_traffic") or leg.get("duration")
                return {
                    "provider": "google_live_traffic",
                    "distance_km": round(leg["distance"]["value"] / 1000.0, 2),
                    "distance_text": leg["distance"]["text"],
                    "duration_min": round(dur_traffic["value"] / 60.0, 1),
                    "duration_text": dur_traffic["text"],
                    "normal_duration_text": leg["duration"]["text"],
                    "start_address": leg.get("start_address", ""),
                    "end_address": leg.get("end_address", ""),
                }
        except Exception:
            pass

    # 2. Free OSRM public router fallback
    try:
        osrm_url = f"https://router.project-osrm.org/route/v1/driving/{req.origin_lng},{req.origin_lat};{req.dest_lng},{req.dest_lat}?overview=false"
        with urllib.request.urlopen(osrm_url, timeout=6) as resp:
            odata = json.loads(resp.read().decode("utf-8"))
        if odata.get("code") == "Ok" and odata.get("routes"):
            r0 = odata["routes"][0]
            km = round(r0["distance"] / 1000.0, 2)
            mins = round(r0["duration"] / 60.0, 1)
            return {
                "provider": "osrm_free",
                "distance_km": km,
                "distance_text": f"{km} กม.",
                "duration_min": mins,
                "duration_text": f"{int(round(mins))} นาที (ไม่มีข้อมูลรถติดสด — ใส่ Google Key เพื่อดู Traffic)",
                "normal_duration_text": f"{int(round(mins))} นาที",
            }
    except Exception:
        pass

    # 3. Offline Haversine estimate fallback
    km = round((haversine_m(req.origin_lat, req.origin_lng, req.dest_lat, req.dest_lng) / 1000.0) * 1.25, 2)
    mins = round((km / 45.0) * 60.0, 1)
    return {
        "provider": "haversine_estimate",
        "distance_km": km,
        "distance_text": f"~{km} กม.",
        "duration_min": mins,
        "duration_text": f"~{int(round(mins))} นาที",
        "normal_duration_text": f"~{int(round(mins))} นาที",
    }


@app.get("/api/admins")
async def list_admins(admin=Depends(get_current_admin)):
    with db_session() as conn:
        rows = rows_to_dicts(conn.execute("SELECT id, username, full_name, role, created_at FROM admins ORDER BY id ASC").fetchall())
    return {"admins": rows}


@app.post("/api/admins")
async def create_admin_user(req: AdminCreateReq, admin=Depends(get_current_admin)):
    if admin["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="เฉพาะ Super Admin เท่านั้นที่เพิ่มผู้ดูแลระบบได้")
    if req.role not in ("superadmin", "dispatcher", "accounting", "viewer"):
        raise HTTPException(status_code=400, detail="สิทธิ์การใช้งานไม่ถูกต้อง")
    with db_session() as conn:
        try:
            conn.execute(
                "INSERT INTO admins (username, full_name, role, password_hash, created_at) VALUES (?,?,?,?,?)",
                (req.username.strip(), req.full_name.strip(), req.role, hash_password(req.password), time.time()),
            )
            log_audit(conn, admin["username"], "CREATE_ADMIN", target=req.username.strip(), details=f"role={req.role}")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"ไม่สามารถเพิ่มผู้ใช้ได้ (ชื่อผู้ใช้อาจซ้ำ): {e}")
    return {"ok": True}


@app.post("/api/admins/{admin_id}/reset-password")
async def reset_other_admin_password(admin_id: int, payload: Dict[str, str], admin=Depends(get_current_admin)):
    if admin["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="เฉพาะ Super Admin เท่านั้น")
    new_pw = (payload.get("new_password") or "").strip()
    if len(new_pw) < 6:
        raise HTTPException(status_code=400, detail="รหัสผ่านใหม่ต้องมีอย่างน้อย 6 ตัวอักษร")
    with db_session() as conn:
        row = conn.execute("SELECT username FROM admins WHERE id = ?", (admin_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="ไม่พบบัญชีผู้ดูแล")
        conn.execute("UPDATE admins SET password_hash = ? WHERE id = ?", (hash_password(new_pw), admin_id))
        conn.execute("DELETE FROM sessions WHERE admin_id = ?", (admin_id,))
        log_audit(conn, admin["username"], "RESET_ADMIN_PW", target=row["username"])
    return {"ok": True}


@app.delete("/api/admins/{admin_id}")
async def delete_admin_user(admin_id: int, admin=Depends(get_current_admin)):
    if admin["role"] != "superadmin":
        raise HTTPException(status_code=403, detail="เฉพาะ Super Admin เท่านั้น")
    if admin["id"] == admin_id:
        raise HTTPException(status_code=400, detail="ไม่สามารถลบบัญชีที่กำลังใช้งานอยู่ได้")
    with db_session() as conn:
        conn.execute("DELETE FROM admins WHERE id = ?", (admin_id,))
        log_audit(conn, admin["username"], "DELETE_ADMIN", target=str(admin_id))
    return {"ok": True}


@app.get("/api/system/health")
async def system_health(admin=Depends(get_current_admin)):
    db_size_mb = round(os.path.getsize(DB_PATH) / (1024 * 1024), 2) if os.path.exists(DB_PATH) else 0.0
    with db_session() as conn:
        gps_count = conn.execute("SELECT COUNT(*) FROM gps_logs").fetchone()[0]
        drv_count = conn.execute("SELECT COUNT(*) FROM drivers").fetchone()[0]
        pending_reg = conn.execute("SELECT COUNT(*) FROM drivers WHERE approval_status = 'pending_approval'").fetchone()[0]
        mdm_count = conn.execute("SELECT COUNT(*) FROM drivers WHERE mdm_managed = 1").fetchone()[0]
    return {
        "db_engine": "SQLite WAL Mode",
        "db_size_mb": db_size_mb,
        "gps_logs_total": gps_count,
        "drivers_total": drv_count,
        "pending_registrations": pending_reg,
        "mdm_managed_devices": mdm_count,
        "active_ws_clients": len(hub.clients),
        "recommended_capacity_current": "150 - 500 คันออนไลน์พร้อมกัน (Single Node SQLite WAL)",
        "recommended_capacity_scaled": "500 - 5,000+ คันพร้อมกัน (PostgreSQL + TimescaleDB + Redis)",
    }


@app.post("/api/system/prune-gps")
async def prune_old_gps(payload: Dict[str, Any], admin=Depends(get_current_admin)):
    days = max(1, int(payload.get("keep_days", 90)))
    cutoff = time.time() - (days * 86400)
    with db_session() as conn:
        cur = conn.execute("DELETE FROM gps_logs WHERE recorded_at < ?", (cutoff,))
        deleted = cur.rowcount
        log_audit(conn, admin["username"], "PRUNE_GPS", details=f"keep_days={days}, deleted={deleted}")
    return {"ok": True, "deleted_rows": deleted}


if __name__ == "__main__":
    port = int(os.environ.get("THAIFLEET_PORT", "8095"))
    print(f"Starting ThaiFleet Command Center on http://0.0.0.0:{port} (LAN: http://{get_lan_ip()}:{port})", flush=True)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")
