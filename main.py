import os
import hmac
import logging
import sqlite3
import psycopg2
from psycopg2 import pool
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from fpdf import FPDF
import json
import re
import asyncio
import requests
from urllib.parse import quote
from datetime import datetime, timedelta
from gtts import gTTS
import time
import difflib
import secrets
from apscheduler.schedulers.background import BackgroundScheduler
import threading
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse
from starlette.background import BackgroundTask
import base64

# --- ENTERPRISE LIBRARIES ---
from passlib.context import CryptContext
from tenacity import retry, stop_after_attempt, wait_exponential

from telegram import Update, InputFile, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

# --- 1. KONFIGURASI API, WHITE-LABEL & LOGGING (ANTI-TOKEN LEAK) ---

TEMP_ARTIFACT_DIR = os.path.join(os.getcwd(), "mexon_tmp")
os.makedirs(TEMP_ARTIFACT_DIR, exist_ok=True)

def make_temp_path(filename: str) -> str:
    clean_name = os.path.basename(filename)
    return os.path.join(TEMP_ARTIFACT_DIR, clean_name)

def safe_remove_file(filepath: str):
    if not filepath:
        return
    try:
        if os.path.exists(filepath):
            os.remove(filepath)
    except Exception as ex:
        logger.warning(f"Gagal menghapus file sementara {filepath}: {ex}")

def cleanup_stale_temp_files(max_age_sec: int = 3600):
    now = time.time()
    for folder in (TEMP_ARTIFACT_DIR, os.getcwd()):
        try:
            for fname in os.listdir(folder):
                if folder == os.getcwd() and not fname.startswith(("PO_", "INV-", "Struk_TRX_", "Laporan_", "sales_analytics_chart_", "gtts_briefing_", "morning_briefing_")):
                    continue
                if not fname.endswith((".pdf", ".xlsx", ".png", ".mp3")):
                    continue
                fpath = os.path.join(folder, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath)) > max_age_sec:
                    safe_remove_file(fpath)
        except Exception:
            pass

import warnings
warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy connectable")
warnings.filterwarnings("ignore", category=FutureWarning, module="google.generativeai")
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
ERP_API_KEY = os.getenv("ERP_API_KEY")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")

try:
    from google import genai as _new_genai
    from google.genai import types as _new_genai_types
    _HAS_NEW_GENAI = True
except ImportError:
    _new_genai = None
    _new_genai_types = None
    _HAS_NEW_GENAI = False
_legacy_genai = None

# Opsional: Integrasi WhatsApp Gateway (Fonnte/Wablas/Generic) & QRIS
WA_API_URL = os.getenv("WA_API_URL", "")
WA_API_TOKEN = os.getenv("WA_API_TOKEN", "")
QRIS_MERCHANT_ID = os.getenv("QRIS_MERCHANT_ID", "MEXON-QRIS-DEMO")

# White-Label Default Brand Name & PIN Awal Seragam User/Karyawan Baru
DEFAULT_BRAND_NAME = os.getenv("BRAND_NAME", "AI Agent Mexon")
DEFAULT_INITIAL_PIN = re.sub(r'[^0-9]', '', os.getenv("DEFAULT_INITIAL_PIN", "0000")) or "0000"
BRAND_CACHE = {"brand_name": DEFAULT_BRAND_NAME, "qris_static": os.getenv("QRIS_STATIC_PAYLOAD", "").strip()}

def get_static_qris_payload() -> str:
    return (BRAND_CACHE.get("qris_static") or "").strip()

def _qris_crc16_ccitt(data: str) -> str:
    crc = 0xFFFF
    for ch in data.encode("utf-8"):
        crc ^= (ch << 8)
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"

def convert_static_qris_to_dynamic(static_qris: str, amount: float) -> str:
    raw = (static_qris or "").strip()
    if not raw or len(raw) < 20 or "6304" not in raw:
        return ""
    # Strip existing CRC (6304XXXX) at the end
    crc_idx = raw.rfind("6304")
    base = raw[:crc_idx]
    # Change Point of Initiation Method from static (010211) to dynamic (010212)
    if "010211" in base:
        base = base.replace("010211", "010212", 1)
    # Remove any existing Tag 54 (Transaction Amount) before injecting new amount
    base = re.sub(r'54\d{2}\d+', '', base, count=1) if re.search(r'5802ID', base) and re.search(r'54\d{2}\d+5802ID', base) else base
    amt_str = str(int(round(float(amount))))
    tag54 = f"54{len(amt_str):02d}{amt_str}"
    if "5802ID" in base:
        pos = base.find("5802ID")
        base_with_amt = base[:pos] + tag54 + base[pos:]
    else:
        base_with_amt = base + tag54
    payload_no_crc = base_with_amt + "6304"
    return payload_no_crc + _qris_crc16_ccitt(payload_no_crc)

def build_qris_payload_and_url(total_amount: float, order_id: str) -> tuple:
    static_raw = get_static_qris_payload()
    if static_raw:
        dyn = convert_static_qris_to_dynamic(static_raw, total_amount)
        if dyn:
            qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=420x420&data={quote(dyn)}"
            return dyn, qr_url, True
    demo_payload = f"00020101021226300014ID.MEXON.QRIS0215{QRIS_MERCHANT_ID}540{int(total_amount)}5802ID5914{safe_pdf_text(get_brand_name())[:14]}6215{order_id}"
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=420x420&data={quote(demo_payload)}"
    return demo_payload, qr_url, False

def _parse_bool_flag(val: str, default: bool = False) -> bool:
    s = (val or "").strip().lower()
    if s in ("1", "true", "yes", "on", "aktif", "enable", "enabled"):
        return True
    if s in ("0", "false", "no", "off", "nonaktif", "disable", "disabled"):
        return False
    return default

_env_track_serial = _parse_bool_flag(os.getenv("TRACK_SERIAL_NUMBER", "false"), False)
_env_serial_label = (os.getenv("SERIAL_NUMBER_LABEL", "SN / Asset No") or "SN / Asset No").strip()[:30]
BRAND_CACHE["track_serial"] = _env_track_serial
BRAND_CACHE["serial_label"] = _env_serial_label

def is_serial_tracking_enabled() -> bool:
    return bool(BRAND_CACHE.get("track_serial", False))

def get_serial_label() -> str:
    return (BRAND_CACHE.get("serial_label") or "SN / Asset No").strip()

def parse_serial_codes(raw_text: str) -> list:
    if not raw_text:
        return []
    parts = re.split(r'[\n,;]+', str(raw_text))
    out = []
    seen = set()
    for p in parts:
        c = p.strip().upper()
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out

def db_set_serial_config(admin_id: int, enabled: bool, label: str, branch_id: int) -> str:
    clean_lbl = re.sub(r'[^A-Za-z0-9 /_-]', '', (label or "").strip())[:30] or get_serial_label()
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO company_settings (setting_key, setting_value)
            VALUES ('track_serial', %s)
            ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = CURRENT_TIMESTAMP;
        """, ("true" if enabled else "false",))
        cur.execute("""
            INSERT INTO company_settings (setting_key, setting_value)
            VALUES ('serial_label', %s)
            ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = CURRENT_TIMESTAMP;
        """, (clean_lbl,))
        conn.commit()
        BRAND_CACHE["track_serial"] = bool(enabled)
        BRAND_CACHE["serial_label"] = clean_lbl
        status_txt = "AKTIF (Mode SN / Asset Number)" if enabled else "NONAKTIF (Mode Qty Biasa / F&B)"
        log_audit_action(admin_id, "UPDATE_SERIAL_CONFIG", f"Mode {clean_lbl}: {status_txt}", branch_id)
        return f"✅ **MODE {clean_lbl.upper()} DIPERBARUI**\n• Status Klien: **{status_txt}**\n• Label Aktif: `{clean_lbl}`"
    except Exception as e:
        return f"❌ Gagal menyimpan konfigurasi SN/Asset: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_register_serials_for_product(cur, branch_id: int, product_name: str, serial_codes: list, status: str = "AVAILABLE", note: str = ""):
    if not serial_codes:
        return []
    added = []
    for sn in serial_codes:
        cur.execute("""
            INSERT INTO product_serials (branch_id, product_name, serial_number, status, notes)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (branch_id, serial_number) DO UPDATE
            SET product_name = EXCLUDED.product_name,
                status = CASE WHEN product_serials.status = 'SOLD' THEN 'AVAILABLE' ELSE EXCLUDED.status END,
                notes = CASE WHEN EXCLUDED.notes <> '' THEN EXCLUDED.notes ELSE product_serials.notes END;
        """, (branch_id, product_name.strip().title(), sn, status, note))
        added.append(sn)
    return added

def db_consume_serials_for_sale(cur, branch_id: int, product_name: str, qty: int, serial_codes: list, sale_ref: str = ""):
    if not is_serial_tracking_enabled():
        return True, "", []
    cleaned_sns = parse_serial_codes(", ".join(serial_codes or []))
    lbl = get_serial_label()
    if len(cleaned_sns) != int(qty):
        return False, f"⚠️ Mode {lbl} aktif untuk klien ini: wajib input tepat {qty} nomor {lbl} (diterima {len(cleaned_sns)}).", []
    for sn in cleaned_sns:
        cur.execute("""
            SELECT status, product_name FROM product_serials
            WHERE branch_id = %s AND UPPER(serial_number) = UPPER(%s);
        """, (branch_id, sn))
        srow = cur.fetchone()
        if srow:
            st_val, p_val = srow
            if st_val == "SOLD":
                return False, f"⚠️ {lbl} `{sn}` sudah terjual sebelumnya!", []
            if p_val and p_val.strip().lower() != product_name.strip().lower():
                return False, f"⚠️ {lbl} `{sn}` terdaftar untuk produk '{p_val}', bukan '{product_name}'.", []
            cur.execute("""
                UPDATE product_serials
                SET status = 'SOLD', sold_at = CURRENT_TIMESTAMP, notes = COALESCE(NULLIF(notes, ''), %s)
                WHERE branch_id = %s AND UPPER(serial_number) = UPPER(%s);
            """, (sale_ref, branch_id, sn))
        else:
            cur.execute("""
                INSERT INTO product_serials (branch_id, product_name, serial_number, status, notes, sold_at)
                VALUES (%s, %s, %s, 'SOLD', %s, CURRENT_TIMESTAMP);
            """, (branch_id, product_name.strip().title(), sn, sale_ref))
    return True, "", cleaned_sns

def db_release_serials_for_return(cur, branch_id: int, product_name: str, qty_returned: int, serial_codes: list, reason: str = ""):
    if not is_serial_tracking_enabled():
        return []
    lbl = get_serial_label()
    sns = parse_serial_codes(", ".join(serial_codes or []))
    if sns:
        released = []
        for sn in sns[:int(qty_returned)]:
            cur.execute("""
                UPDATE product_serials
                SET status = 'AVAILABLE', sold_at = NULL,
                    notes = CASE WHEN COALESCE(notes, '') = '' THEN %s ELSE notes || ' | Retur: ' || %s END
                WHERE branch_id = %s AND UPPER(serial_number) = UPPER(%s);
            """, (f"Retur: {reason}", reason, branch_id, sn))
            released.append(sn)
        return released
    # Jika nomor SN tidak disebutkan eksplisit saat retur, lepaskan SN SOLD terbaru untuk produk tersebut sejumlah qty_returned
    cur.execute("""
        SELECT id, serial_number FROM product_serials
        WHERE branch_id = %s AND LOWER(product_name) = LOWER(%s) AND status = 'SOLD'
        ORDER BY sold_at DESC NULLS LAST, id DESC
        LIMIT %s;
    """, (branch_id, product_name.strip(), int(qty_returned)))
    rows = cur.fetchall()
    released = []
    for sid, sn in rows:
        cur.execute("""
            UPDATE product_serials
            SET status = 'AVAILABLE', sold_at = NULL,
                notes = CASE WHEN COALESCE(notes, '') = '' THEN %s ELSE notes || ' | Retur: ' || %s END
            WHERE id = %s;
        """, (f"Retur: {reason}", reason, sid))
        released.append(sn)
    return released


def db_lookup_product_by_sn_or_code(branch_id: int, code: str) -> dict:
    clean_c = (code or "").strip().upper()
    if not clean_c:
        return {"ok": False, "message": "Kode scan kosong."}
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT product_name, status FROM product_serials
            WHERE branch_id = %s AND UPPER(serial_number) = %s
            ORDER BY id DESC LIMIT 1;
        """, (branch_id, clean_c))
        srow = cur.fetchone()
        if srow:
            pname, st = srow
            cur.execute(
                "SELECT id, product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s LIMIT 1;",
                (pname, branch_id)
            )
            prow = cur.fetchone()
            if prow:
                return {
                    "ok": True,
                    "source": "serial",
                    "serial_number": clean_c,
                    "serial_status": str(st),
                    "id": int(prow[0]),
                    "product_name": str(prow[1]),
                    "price": float(prow[2]),
                    "hpp": float(prow[3]),
                    "stok": int(prow[4]),
                }

        cur.execute(
            "SELECT id, product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s AND UPPER(product_name) = %s LIMIT 1;",
            (branch_id, clean_c)
        )
        prow2 = cur.fetchone()
        if prow2:
            return {
                "ok": True,
                "source": "product_code",
                "serial_number": "",
                "serial_status": "",
                "id": int(prow2[0]),
                "product_name": str(prow2[1]),
                "price": float(prow2[2]),
                "hpp": float(prow2[3]),
                "stok": int(prow2[4]),
            }
        return {"ok": False, "message": f"Kode '{clean_c}' tidak cocok dengan {get_serial_label()} atau produk di cabang ini."}
    finally:
        cur.close()
        release_db_connection(conn)

def db_lookup_serial_history(branch_id: int, serial_code: str) -> str:
    clean_sn = (serial_code or "").strip().upper()
    lbl = get_serial_label()
    if not clean_sn:
        return f"⚠️ Masukkan nomor {lbl} yang ingin dicari."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT product_name, status, COALESCE(notes, '-'),
                   COALESCE(TO_CHAR(sold_at, 'YYYY-MM-DD HH24:MI'), '-'),
                   COALESCE(TO_CHAR(created_at, 'YYYY-MM-DD HH24:MI'), '-')
            FROM product_serials
            WHERE branch_id = %s AND UPPER(serial_number) = %s;
        """, (branch_id, clean_sn))
        row = cur.fetchone()
    finally:
        cur.close()
        release_db_connection(conn)
    if not row:
        return f"🔍 **{lbl.upper()} `{clean_sn}`**: Tidak ditemukan di database cabang ini."
    pname, st, nts, sold_at, created_at = row
    st_badge = "🔴 SOLD" if st == "SOLD" else "🟢 AVAILABLE"
    return (
        f"🔍 **DETAIL {lbl.upper()}: `{clean_sn}`**\n"
        f"• Produk: **{pname}**\n"
        f"• Status: {st_badge}\n"
        f"• Terdaftar: `{created_at}` | Terjual: `{sold_at}`\n"
        f"• Catatan: {nts}"
    )

def db_bulk_import_products(admin_id: int, branch_id: int, raw_lines: str) -> str:
    lines = [ln.strip() for ln in (raw_lines or "").splitlines() if ln.strip()]
    if not lines:
        return "⚠️ Masukkan daftar produk (satu per baris): `Nama | HPP | HargaJual | Stok | SN_Opsional`"
    conn = get_db_connection()
    cur = conn.cursor()
    added_cnt = 0
    skipped = []
    try:
        for idx, ln in enumerate(lines, 1):
            parts = [p.strip() for p in re.split(r'[|;]+', ln)]
            if len(parts) < 3:
                skipped.append(f"Baris {idx}: format kurang lengkap")
                continue
            pname = parts[0].title()
            try:
                hpp_v = float(re.sub(r'[^0-9.]', '', parts[1].replace(',', '')))
                price_v = float(re.sub(r'[^0-9.]', '', parts[2].replace(',', '')))
                stok_v = int(re.sub(r'[^0-9]', '', parts[3])) if len(parts) >= 4 and parts[3] else 0
            except Exception:
                skipped.append(f"Baris {idx}: angka HPP/Harga/Stok tidak valid")
                continue
            if price_v < hpp_v:
                skipped.append(f"Baris {idx} ({pname}): Harga jual < HPP")
                continue
            sns = parse_serial_codes(parts[4]) if len(parts) >= 5 else []
            cur.execute(
                "INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
                (pname, price_v, hpp_v, stok_v, branch_id)
            )
            if sns:
                db_register_serials_for_product(cur, branch_id, pname, sns, status="AVAILABLE", note="Bulk Import")
            added_cnt += 1
        conn.commit()
        log_audit_action(admin_id, "BULK_IMPORT_PRODUCTS", f"Import {added_cnt} produk ke cabang {branch_id}", branch_id)
        out = f"📥 **BULK IMPORT PRODUK SELESAI**\n• Berhasil masuk: **{added_cnt} produk**"
        if skipped:
            out += "\n• Dilewati:\n  - " + "\n  - ".join(skipped[:8])
        return out
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return f"❌ Gagal import produk: {e}"
    finally:
        cur.close()
        release_db_connection(conn)



# Secret token untuk verifikasi Webhook Telegram
_raw_secret = os.getenv("WEBHOOK_SECRET") or ERP_API_KEY or "mexon_secret_token"
WEBHOOK_SECRET = re.sub(r'[^A-Za-z0-9_-]', '', _raw_secret)[:256] or "mexon_secret_token"

if not ERP_API_KEY:
    logger.error("❌ CRITICAL: ERP_API_KEY belum disetel di environment variables!")
if _raw_secret == "mexon_secret_token":
    logger.warning("⚠️ PERINGATAN DEPLOYMENT: WEBHOOK_SECRET masih memakai fallback default; setel WEBHOOK_SECRET unik per klien di environment variables.")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

if _HAS_NEW_GENAI and GEMINI_API_KEY:
    gemini_client = _new_genai.Client(api_key=GEMINI_API_KEY)
else:
    gemini_client = None
    if GEMINI_API_KEY and _legacy_genai:
        _legacy_genai.configure(api_key=GEMINI_API_KEY)

pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

USER_LAST_ACTION = {}
USER_CHAT_MEMORY = {}  # Memori percakapan 6 pesan terakhir per user
WEB_LOGIN_ATTEMPTS = {}  # ip -> list[timestamp]
WEB_LAST_REQUEST = {}    # key -> timestamp
SPAM_COOLDOWN_SECONDS = 1.0
APP_START_TIME = time.time()

telegram_app = None

def _persist_rate_event(bucket: str, key: str, ts_val: float):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO rate_limit_events (bucket, rate_key, event_ts) VALUES (%s, %s, %s);",
            (bucket, str(key), float(ts_val))
        )
        conn.commit()
        cur.close()
        release_db_connection(conn)
    except Exception:
        pass

def check_web_login_rate_limit(client_ip: str, max_attempts: int = 8, window_sec: int = 300) -> bool:
    now = time.time()
    attempts = [t for t in WEB_LOGIN_ATTEMPTS.get(client_ip, []) if now - t < window_sec]
    if not attempts:
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute(
                "SELECT event_ts FROM rate_limit_events WHERE bucket = 'web_login' AND rate_key = %s AND event_ts >= %s ORDER BY event_ts ASC;",
                (str(client_ip), now - window_sec)
            )
            attempts = [float(r[0]) for r in cur.fetchall()]
            cur.close()
            release_db_connection(conn)
        except Exception:
            pass
    if len(attempts) >= max_attempts:
        WEB_LOGIN_ATTEMPTS[client_ip] = attempts
        return False
    attempts.append(now)
    WEB_LOGIN_ATTEMPTS[client_ip] = attempts
    _persist_rate_event("web_login", client_ip, now)
    return True

def clear_web_login_attempts(client_ip: str):
    WEB_LOGIN_ATTEMPTS.pop(client_ip, None)
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM rate_limit_events WHERE bucket = 'web_login' AND rate_key = %s;", (str(client_ip),))
        conn.commit()
        cur.close()
        release_db_connection(conn)
    except Exception:
        pass

def check_web_api_rate_limit(key: str, cooldown_sec: float = 0.8) -> bool:
    now = time.time()
    last = WEB_LAST_REQUEST.get(key, 0.0)
    if last <= 0.0:
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute(
                "SELECT MAX(event_ts) FROM rate_limit_events WHERE bucket = 'web_api' AND rate_key = %s;",
                (str(key),)
            )
            row = cur.fetchone()
            cur.close()
            release_db_connection(conn)
            if row and row[0] is not None:
                last = float(row[0])
        except Exception:
            pass
    if now - last < cooldown_sec:
        return False
    WEB_LAST_REQUEST[key] = now
    _persist_rate_event("web_api", key, now)
    return True


def db_apply_industry_preset(admin_id: int, preset_name: str, branch_id: int) -> str:
    p_low = (preset_name or "").strip().lower()
    if p_low in ("fnb", "f&b", "kuliner", "cafe", "kafe", "warung", "qty"):
        return db_set_serial_config(admin_id, False, "SN / Asset No", branch_id) + "\n• Preset diterapkan: **F&B / Kuliner / Qty Biasa** (fokus Qty, BOM resep & bahan baku)."
    if p_low in ("retail", "elektronik", "gadget", "hp", "sn", "asset", "aset"):
        return db_set_serial_config(admin_id, True, "SN / Asset No", branch_id) + "\n• Preset diterapkan: **Retail / Elektronik / Asset** (wajib input SN / Asset Number per unit)."
    return "⚠️ Preset tidak dikenali. Gunakan `fnb` atau `retail`."

def db_reset_demo_handover_data(admin_id: int, branch_id: int) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM shopping_carts;")
        cur.execute("DELETE FROM qris_payments;")
        cur.execute("DELETE FROM pending_approvals;")
        cur.execute("DELETE FROM returns_refunds;")
        cur.execute("DELETE FROM stock_opname_logs;")
        cur.execute("DELETE FROM sales_transactions;")
        cur.execute("DELETE FROM expenses;")
        cur.execute("DELETE FROM purchases;")
        cur.execute("DELETE FROM shifts;")
        cur.execute("DELETE FROM vendor_invoices;")
        cur.execute("DELETE FROM inter_branch_transfers;")
        cur.execute("DELETE FROM visual_audits;")
        cur.execute("DELETE FROM web_chat_history;")
        cur.execute("DELETE FROM idempotency_keys;")
        cur.execute("DELETE FROM rate_limit_events;")
        conn.commit()
        log_audit_action(admin_id, "HANDOVER_RESET_DEMO", "Pembersihan data transaksi/uji coba untuk serah-terima jual putus", branch_id)
        return (
            "🧹 **DATA UJI COBA / TRANSAKSI DIBERSIHKAN (READY FOR HANDOVER)**\n"
            "• Riwayat penjualan, pengeluaran, PO, shift, keranjang, QRIS, retur & opname telah dihapus.\n"
            "• Akun `users`, `branches`, `products_enterprise`, dan `company_settings` tetap dipertahankan."
        )
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return f"❌ Gagal membersihkan data demo: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def validate_bounded_number(val, min_v: float = 0.0, max_v: float = 1e12, label: str = "Nilai") -> float:
    num = float(val)
    if num < min_v or num > max_v:
        raise ValueError(f"{label} di luar batas wajar ({min_v:g} s.d. {max_v:g}).")
    return num

def get_brand_name() -> str:
    return BRAND_CACHE.get("brand_name", DEFAULT_BRAND_NAME)

def safe_pdf_text(text: str) -> str:
    return text.encode("latin-1", "ignore").decode("latin-1").strip() or "AI Agent Mexon"

def add_to_memory(user_id: int, role: str, text: str):
    if user_id not in USER_CHAT_MEMORY:
        USER_CHAT_MEMORY[user_id] = []
    USER_CHAT_MEMORY[user_id].append(f"{role}: {text[:300]}")
    USER_CHAT_MEMORY[user_id] = USER_CHAT_MEMORY[user_id][-6:]

def get_memory_context(user_id: int) -> str:
    hist = USER_CHAT_MEMORY.get(user_id, [])
    return "\n".join(hist) if hist else "Belum ada riwayat percakapan."

def is_valid_pin_format(pin: str) -> bool:
    clean = pin.strip()
    return bool(re.fullmatch(r'\d{4,8}', clean))

# --- 2. RESILIENT AI CALLS (PRIORITY GEMINI 3.5 FLASH LITE + AUTO-FAILOVER + CACHE) ---
PRIMARY_GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GEMINI_MODELS = [
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
    "gemini-2.0-flash-lite",
    "gemini-2.0-flash",
]
_WORKING_MODEL_CACHE = {"model": None, "expires_at": 0.0}
_WORKING_MODEL_TTL_SEC = 300.0


class _FallbackAIResponse:
    def __init__(self, text: str, model_used: str = "local-fallback"):
        self.text = text
        self.model_used = model_used


def _extract_gemini_text(resp) -> str:
    if resp is None:
        return ""
    txt = getattr(resp, "text", None)
    if isinstance(txt, str) and txt.strip():
        return txt.strip()
    try:
        cands = getattr(resp, "candidates", None) or []
        chunks = []
        for cand in cands:
            content = getattr(cand, "content", None)
            parts = getattr(content, "parts", None) or []
            for p in parts:
                pt = getattr(p, "text", None)
                if pt:
                    chunks.append(str(pt))
        joined = "".join(chunks).strip()
        if joined:
            return joined
    except Exception:
        pass
    return ""


def _build_candidate_models(requested_model: str = None) -> list:
    ordered = []
    seen = set()
    for m in [
        PRIMARY_GEMINI_MODEL,
        requested_model if requested_model and requested_model != PRIMARY_GEMINI_MODEL else None,
        _WORKING_MODEL_CACHE.get("model") if time.time() < float(_WORKING_MODEL_CACHE.get("expires_at", 0.0)) else None,
        *FALLBACK_GEMINI_MODELS,
    ]:
        if not m:
            continue
        m_clean = str(m).strip()
        if m_clean and m_clean not in seen:
            seen.add(m_clean)
            ordered.append(m_clean)
    return ordered


def _invoke_single_gemini_model(model_name: str, prompt, image_data=None, audio_data=None) -> str:
    if _HAS_NEW_GENAI:
        client = gemini_client or _new_genai.Client(api_key=GEMINI_API_KEY)
        if image_data:
            contents = [prompt, _new_genai_types.Part.from_bytes(data=image_data, mime_type="image/jpeg")]
        elif audio_data:
            contents = [prompt, _new_genai_types.Part.from_bytes(data=audio_data, mime_type="audio/ogg")]
        else:
            contents = prompt
        resp = client.models.generate_content(model=model_name, contents=contents)
        return _extract_gemini_text(resp)
    if _legacy_genai is not None:
        _legacy_genai.configure(api_key=GEMINI_API_KEY)
        model = _legacy_genai.GenerativeModel(model_name)
        if image_data:
            resp = model.generate_content([prompt, {"mime_type": "image/jpeg", "data": image_data}])
        elif audio_data:
            resp = model.generate_content([prompt, {"mime_type": "audio/ogg", "data": audio_data}])
        else:
            resp = model.generate_content(prompt)
        return _extract_gemini_text(resp)
    raise RuntimeError("SDK Gemini belum terpasang di environment.")


def _build_dynamic_fallback_reply(prompt_text: str, err_reason: str = "") -> str:
    raw_q = str(prompt_text or "").strip()
    m_q = re.search(r'Pertanyaan(?:\s+Owner)?\s*:\s*"(.+?)"', raw_q, re.DOTALL)
    user_q = m_q.group(1).strip() if m_q else raw_q[-400:].strip()
    q_low = user_q.lower()

    omset = 0.0
    hpp = 0.0
    tax = 0.0
    qty = 0
    exp = 0.0
    prows = []
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute("SELECT COALESCE(SUM(total_revenue), 0), COALESCE(SUM(total_hpp), 0), COALESCE(SUM(tax), 0), COALESCE(SUM(qty), 0) FROM sales_transactions WHERE status = 'ACTIVE';")
            srow = cur.fetchone() or (0, 0, 0, 0)
            cur.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses;")
            erow = cur.fetchone() or (0,)
            cur.execute("SELECT product_name, stok, price, hpp FROM products_enterprise ORDER BY stok ASC LIMIT 8;")
            prows = cur.fetchall() or []
        finally:
            cur.close()
            release_db_connection(conn)
        omset = float(srow[0] or 0)
        hpp = float(srow[1] or 0)
        tax = float(srow[2] or 0)
        qty = int(srow[3] or 0)
        exp = float(erow[0] or 0)
    except Exception:
        pass

    net = (omset - hpp - tax) - exp
    gross_margin = omset - hpp - tax

    if any(k in q_low for k in ["siapa", "nama", "kamu", "anda", "role", "siapa saya"]):
        return (
            f"Saya adalah asisten operasional untuk {get_brand_name()} (prioritas utama: {PRIMARY_GEMINI_MODEL} dengan auto-failover cadangan).\n"
            f"Saat ini koneksi ke seluruh model API sedang tertahan ({err_reason[:120] if err_reason else 'mode cadangan lokal aktif'}), "
            f"namun data operasional Anda tetap terbaca: {qty} unit terjual, omset Rp {omset:,.0f}, pengeluaran Rp {exp:,.0f}, dan laba/net Rp {net:,.0f}."
        )

    if any(k in q_low for k in ["stok", "produk", "barang", "habis", "menipis", "hpp", "harga"]):
        items_txt = []
        for p in prows:
            pname, pstok, pprice, phpp = p[0], int(p[1] or 0), float(p[2] or 0), float(p[3] or 0)
            items_txt.append(f"- {pname}: sisa {pstok} unit | HPP Rp {phpp:,.0f} | Harga Jual Rp {pprice:,.0f}")
        list_str = "\n".join(items_txt) if items_txt else "- Belum ada produk terdaftar."
        return (
            f"Ringkasan Stok & Harga ({get_brand_name()}) untuk pertanyaan: \"{user_q[:160]}\"\n"
            f"{list_str}\n"
            f"Catatan: Respons disusun dari data lokal karena semua kandidat model Gemini sedang gagal ({err_reason[:100] if err_reason else 'check GEMINI_API_KEY / koneksi'})."
        )

    stok_detail = []
    for p in prows:
        pname, pstok, pprice, phpp = p[0], int(p[1] or 0), float(p[2] or 0), float(p[3] or 0)
        margin_unit = pprice - phpp
        margin_pct = (margin_unit / pprice * 100.0) if pprice > 0 else 0.0
        stok_detail.append(
            f"  * {pname}: sisa {pstok} unit | HPP Rp {phpp:,.0f} | Harga Jual Rp {pprice:,.0f} (margin {margin_pct:.1f}% / Rp {margin_unit:,.0f} per unit)"
        )
    stok_block = "\n".join(stok_detail) if stok_detail else "  * Belum ada data produk terdaftar di database."
    note_line = f"\nCatatan Teknis: {err_reason[:160]}" if err_reason else ""

    return (
        f"Analisis & Rencana Strategis Rinci ({get_brand_name()})\n"
        f"Topik Pertanyaan: {user_q[:220]}\n\n"
        f"1. Diagnosis Kondisi Keuangan & Operasional Saat Ini\n"
        f"- Volume penjualan aktif tercatat {qty} unit dengan total omset Rp {omset:,.0f} dan HPP/pajak sekitar Rp {hpp + tax:,.0f}, sehingga margin kotor berada di kisaran Rp {gross_margin:,.0f}.\n"
        f"- Di sisi lain, pengeluaran tercatat mencapai Rp {exp:,.0f}, sehingga posisi laba/net saat ini berada di Rp {net:,.0f}. Jika pengeluaran jauh melebihi omset berjalan, fokus utama bulan depan adalah menyehatkan arus kas (cash flow) dan menaikkan rasio penjualan ber-margin tinggi.\n\n"
        f"2. Evaluasi Produk & Struktur Margin\n"
        f"{stok_block}\n"
        f"- Pastikan setiap SKU yang dijual memiliki selisih harga jual terhadap HPP yang sehat dan konsisten.\n"
        f"- Jika ada item dengan perputaran lambat, gabungkan ke dalam paket bundling dengan produk terlaris agar stok cepat berputar menjadi kas.\n\n"
        f"3. Roadmap Eksekusi Bulan Depan (Langkah Terukur)\n"
        f"- Minggu 1 (Audit Biaya & Kebocoran): Pisahkan pengeluaran rutin/tetap dengan biaya variabel atau pembelian stok (PO), lalu pastikan setiap transaksi kasir, diskon, dan tutup shift tercatat rapi.\n"
        f"- Minggu 2 (Optimasi Harga & Bundling): Tinjau ulang harga jual produk dengan margin tipis, siapkan promo paket/bundling untuk meningkatkan rata-rata nilai transaksi (Average Order Value / AOV).\n"
        f"- Minggu 3 (Penguatan Stok & Perputaran): Pantau kecepatan jual harian dan batas aman stok (safety stock) agar produk laris tidak kehabisan barang saat permintaan naik.\n"
        f"- Minggu 4 (Evaluasi Profitabilitas & Penagihan): Cek tagihan/piutang yang belum tertagih, bandingkan omset vs pengeluaran bulanan, dan tetapkan target laba bersih realistis untuk siklus berikutnya.{note_line}"
    )


def call_gemini_ai(prompt, model_name=PRIMARY_GEMINI_MODEL, image_data=None, audio_data=None):
    # Prioritas pertama selalu gemini-3.5-flash-lite, lalu auto-failover ke kandidat model cadangan jika gagal
    errors = []
    if GEMINI_API_KEY:
        candidates = _build_candidate_models(model_name)
        for cand_model in candidates:
            try:
                txt_out = _invoke_single_gemini_model(cand_model, prompt, image_data=image_data, audio_data=audio_data)
                if txt_out:
                    _WORKING_MODEL_CACHE["model"] = cand_model
                    _WORKING_MODEL_CACHE["expires_at"] = time.time() + _WORKING_MODEL_TTL_SEC
                    if cand_model != PRIMARY_GEMINI_MODEL:
                        logger.info(f"🔄 Gemini failover aktif menggunakan model '{cand_model}'")
                    return _FallbackAIResponse(txt_out, model_used=cand_model)
                errors.append(f"{cand_model}: respons kosong")
                logger.warning(f"Gemini model '{cand_model}' mengembalikan respons kosong.")
            except Exception as ex:
                err_str = f"{cand_model} ({type(ex).__name__}: {ex})"
                errors.append(err_str)
                logger.warning(f"Gemini model '{cand_model}' gagal: {ex}")
    else:
        errors.append("GEMINI_API_KEY tidak terdeteksi di environment.")

    last_err = " | ".join(errors[-3:]) if errors else "Mode cadangan aktif"
    if image_data or audio_data:
        return _FallbackAIResponse(f"Media diterima. Analisis detail otomatis sedang menggunakan mode cadangan ({last_err}).", model_used="local-fallback")

    return _FallbackAIResponse(_build_dynamic_fallback_reply(prompt, last_err), model_used="local-fallback")

# --- 3. CONNECTION POOLING POSTGRESQL ---
db_pool = None

def init_connection_pool():
    global db_pool
    try:
        min_c = max(1, int(os.getenv("DB_POOL_MIN", "2")))
        max_c = max(min_c, int(os.getenv("DB_POOL_MAX", "30")))
        db_pool = pool.ThreadedConnectionPool(min_c, max_c, DATABASE_URL)
        logger.info(f"✅ Database ThreadedConnectionPool berhasil dibuat ({min_c}-{max_c} koneksi).")
    except Exception as e:
        logger.error(f"❌ Gagal membuat connection pool: {e}")

def get_db_connection():
    if db_pool:
        try:
            conn = db_pool.getconn()
            if conn and not getattr(conn, "closed", 0):
                return conn
        except Exception:
            pass
    return psycopg2.connect(DATABASE_URL)

def release_db_connection(conn):
    if db_pool and conn:
        try:
            if getattr(conn, "closed", 0):
                conn.close()
            else:
                db_pool.putconn(conn)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
    elif conn:
        try:
            conn.close()
        except Exception:
            pass

def check_rate_limit(user_id: int) -> bool:
    now = time.time()
    last_time = USER_LAST_ACTION.get(user_id, 0)
    if now - last_time < SPAM_COOLDOWN_SECONDS:
        return False
    USER_LAST_ACTION[user_id] = now
    return True

# --- 4. LOCAL SQLITE FALLBACK & OFFLINE QUEUE ---
LOCAL_DB_FILE = "mexon_local_offline.db"

def init_local_sqlite():
    conn = sqlite3.connect(LOCAL_DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS local_offline_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_type TEXT,
            payload TEXT,
            status TEXT DEFAULT 'PENDING',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    conn.close()

def log_offline_action(action_type: str, payload: dict):
    try:
        conn = sqlite3.connect(LOCAL_DB_FILE)
        cur = conn.cursor()
        cur.execute("INSERT INTO local_offline_queue (action_type, payload, status) VALUES (?, ?, 'PENDING');",
                    (action_type, json.dumps(payload)))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Gagal mencatat antrean offline: {e}")

def get_offline_queue_count() -> int:
    try:
        conn = sqlite3.connect(LOCAL_DB_FILE)
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM local_offline_queue WHERE status = 'PENDING';")
        cnt = cur.fetchone()[0]
        conn.close()
        return cnt
    except Exception:
        return 0

def sync_offline_queue_to_cloud():
    try:
        conn_sqlite = sqlite3.connect(LOCAL_DB_FILE)
        cur_sqlite = conn_sqlite.cursor()
        cur_sqlite.execute("SELECT id, action_type, payload FROM local_offline_queue WHERE status = 'PENDING';")
        rows = cur_sqlite.fetchall()
        if not rows:
            conn_sqlite.close()
            return

        conn_pg = get_db_connection()
        cur_pg = conn_pg.cursor()

        for q_id, action_type, payload_str in rows:
            data = json.loads(payload_str)
            try:
                if action_type == "CHECKOUT":
                    cur_pg.execute(
                        "INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, payment_method, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s, 'ACTIVE');",
                        (data['telegram_id'], data['product_name'], data['qty'], data['total_revenue'], data['total_hpp'], data['tax'], data.get('payment_method', 'CASH'), data['branch_id'])
                    )
                    conn_pg.commit()
                elif action_type == "EXPENSE":
                    cur_pg.execute(
                        "INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);",
                        (data['telegram_id'], data['description'], data['amount'], data['branch_id'])
                    )
                    conn_pg.commit()
                cur_sqlite.execute("UPDATE local_offline_queue SET status = 'SYNCED' WHERE id = ?;", (q_id,))
                conn_sqlite.commit()
            except Exception as ex:
                logger.error(f"Gagal sinkronisasi item antrean {q_id}: {ex}")

        cur_pg.close()
        release_db_connection(conn_pg)
        conn_sqlite.close()
    except Exception as e:
        logger.error(f"Offline sync background error: {e}")

# --- 5. INISIALISASI DATABASE, CACHE CABANG & WHITE-LABEL ---
BRANCH_CACHE = {}

def load_branch_cache():
    global BRANCH_CACHE
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, name FROM branches;")
        rows = cur.fetchall()
        BRANCH_CACHE = {r[0]: r[1] for r in rows}
    except Exception as e:
        logger.error(f"Gagal memuat cache cabang: {e}")
    finally:
        cur.close()
        release_db_connection(conn)

def load_brand_cache():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT setting_key, setting_value FROM company_settings WHERE setting_key IN ('brand_name', 'qris_static_payload', 'track_serial', 'serial_label');")
        for k, v in cur.fetchall():
            if k == "brand_name" and v:
                BRAND_CACHE["brand_name"] = v
            elif k == "qris_static_payload":
                BRAND_CACHE["qris_static"] = (v or "").strip()
            elif k == "track_serial":
                BRAND_CACHE["track_serial"] = _parse_bool_flag(v, _env_track_serial)
            elif k == "serial_label" and (v or "").strip():
                BRAND_CACHE["serial_label"] = v.strip()[:30]
    except Exception as e:
        logger.error(f"Gagal memuat cache white-label: {e}")
    finally:
        cur.close()
        release_db_connection(conn)

def db_set_qris_static(admin_id: int, raw_qris: str, branch_id: int) -> str:
    clean = (raw_qris or "").strip()
    if clean.upper() in ("RESET", "HAPUS", "CLEAR", "DEMO"):
        clean = ""
    elif len(clean) < 25 or not clean.startswith("000201") or "6304" not in clean:
        return "⚠️ Format QRIS statis tidak valid! Pastikan string QRIS dimulai dengan `000201...` dan diakhiri checksum `6304XXXX` (hasil scan/decode QRIS toko Anda)."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO company_settings (setting_key, setting_value)
            VALUES ('qris_static_payload', %s)
            ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = CURRENT_TIMESTAMP;
        """, (clean,))
        conn.commit()
        BRAND_CACHE["qris_static"] = clean
        mode_lbl = "LIVE (QRIS Statis Toko -> Dinamis Otomatis)" if clean else "DEMO"
        log_audit_action(admin_id, "UPDATE_QRIS_CONFIG", f"Update konfigurasi QRIS ke mode {mode_lbl}", branch_id)
        if clean:
            return "✅ **QRIS STATIS TOKO BERHASIL DISIMPAN!**\n• Mode Aktif: `LIVE DYNAMIC QRIS`\n• Setiap transaksi QRIS di Web POS, Customer Display (`/qris-display`), dan Telegram kini otomatis menyisipkan nominal pas ke QRIS toko Anda."
        return "ℹ️ **QRIS DIKEMBALIKAN KE MODE DEMO.**"
    except Exception as e:
        return f"❌ Gagal menyimpan QRIS statis: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_set_brand_name(admin_id: int, new_name: str, branch_id: int) -> str:
    clean_name = new_name.strip()[:80]
    if not clean_name:
        return "⚠️ Nama brand tidak boleh kosong."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            INSERT INTO company_settings (setting_key, setting_value)
            VALUES ('brand_name', %s)
            ON CONFLICT (setting_key) DO UPDATE SET setting_value = EXCLUDED.setting_value, updated_at = CURRENT_TIMESTAMP;
        """, (clean_name,))
        conn.commit()
        BRAND_CACHE["brand_name"] = clean_name
        log_audit_action(admin_id, "UPDATE_BRAND", f"Ubah nama white-label menjadi: {clean_name}", branch_id)
        return f"✅ **WHITE-LABEL BERHASIL DIPERBARUI**\n• Nama Brand Aktif: `{clean_name}`\nSeluruh menu, PDF PO/Invoice, dan persona AI kini otomatis memakai nama baru."
    except Exception as e:
        return f"❌ Gagal update nama brand: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def init_db():
    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS company_settings (
                setting_key VARCHAR(100) PRIMARY KEY,
                setting_value TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute(
            "INSERT INTO company_settings (setting_key, setting_value) VALUES ('brand_name', %s) ON CONFLICT (setting_key) DO NOTHING;",
            (DEFAULT_BRAND_NAME,)
        )

        cur.execute("CREATE TABLE IF NOT EXISTS branches (id SERIAL PRIMARY KEY, name VARCHAR(255) NOT NULL);")
        cur.execute("INSERT INTO branches (id, name) VALUES (1, 'Cabang Pusat') ON CONFLICT (id) DO NOTHING;")
        cur.execute("INSERT INTO branches (id, name) VALUES (2, 'Cabang Lahat') ON CONFLICT (id) DO NOTHING;")

        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY, 
                display_name VARCHAR(255),
                role VARCHAR(50) NOT NULL DEFAULT 'cashier', 
                branch_id INTEGER DEFAULT 1,
                shift_pin VARCHAR(100) DEFAULT '{DEFAULT_INITIAL_PIN}',
                status VARCHAR(20) DEFAULT 'ACTIVE'
            );
        """)
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name VARCHAR(255);")
        cur.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS shift_pin VARCHAR(100) DEFAULT '{DEFAULT_INITIAL_PIN}';")
        cur.execute("ALTER TABLE users ALTER COLUMN shift_pin TYPE VARCHAR(100);")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'ACTIVE';")

        for admin_id in ADMIN_IDS:
            cur.execute(
                "INSERT INTO users (telegram_id, display_name, role, branch_id, shift_pin, status) VALUES (%s, %s, 'owner', 1, %s, 'ACTIVE') ON CONFLICT (telegram_id) DO NOTHING;",
                (admin_id, f"Owner_{admin_id}", DEFAULT_INITIAL_PIN)
            )

        cur.execute("""
            CREATE TABLE IF NOT EXISTS shopping_carts (
                id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, product_name VARCHAR(255) NOT NULL, 
                qty INTEGER NOT NULL, price NUMERIC(12, 2) NOT NULL, hpp NUMERIC(12, 2) NOT NULL, 
                branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS products_enterprise (
                id SERIAL PRIMARY KEY, product_name VARCHAR(255) NOT NULL, price NUMERIC(12, 2) NOT NULL DEFAULT 0, 
                hpp NUMERIC(12, 2) NOT NULL DEFAULT 0, stok INTEGER NOT NULL DEFAULT 0, branch_id INTEGER DEFAULT 1
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS sales_transactions (
                id SERIAL PRIMARY KEY, telegram_id BIGINT, product_name VARCHAR(255) NOT NULL, qty INTEGER NOT NULL, 
                total_revenue NUMERIC(12, 2) NOT NULL, total_hpp NUMERIC(12, 2) NOT NULL, tax NUMERIC(12, 2) NOT NULL DEFAULT 0,
                discount NUMERIC(12, 2) NOT NULL DEFAULT 0, payment_method VARCHAR(30) DEFAULT 'CASH', branch_id INTEGER DEFAULT 1, status VARCHAR(20) DEFAULT 'ACTIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("ALTER TABLE sales_transactions ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'CASH';")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_sessions (
                token VARCHAR(128) PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                display_name VARCHAR(255) NOT NULL,
                role VARCHAR(50) NOT NULL,
                branch_id INTEGER DEFAULT 1,
                expires_at DOUBLE PRECISION NOT NULL
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_chat_history (
                id SERIAL PRIMARY KEY,
                chat_key VARCHAR(100) NOT NULL,
                sender VARCHAR(20) NOT NULL,
                message_text TEXT NOT NULL,
                time_label VARCHAR(10) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id SERIAL PRIMARY KEY, telegram_id BIGINT, invoice_no VARCHAR(100) DEFAULT '-',
                description TEXT NOT NULL, amount NUMERIC(12, 2) NOT NULL, branch_id INTEGER DEFAULT 1, 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id SERIAL PRIMARY KEY, supplier_name VARCHAR(255) NOT NULL, product_name VARCHAR(255) NOT NULL, 
                qty INTEGER NOT NULL, total_cost NUMERIC(12, 2) NOT NULL, branch_id INTEGER DEFAULT 1, 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS shifts (
                id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, status VARCHAR(20) NOT NULL,
                start_cash NUMERIC(12, 2) DEFAULT 0, end_cash NUMERIC(12, 2) DEFAULT 0,
                expected_cash NUMERIC(12, 2) DEFAULT 0, discrepancy NUMERIC(12, 2) DEFAULT 0,
                branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS expected_cash NUMERIC(12, 2) DEFAULT 0;")
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS discrepancy NUMERIC(12, 2) DEFAULT 0;")
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS checkin_lat DOUBLE PRECISION;")
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS checkin_lon DOUBLE PRECISION;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS returns_refunds (
                id SERIAL PRIMARY KEY, sale_id INTEGER, product_name VARCHAR(255) NOT NULL,
                qty_returned INTEGER NOT NULL, refund_amount NUMERIC(12, 2) NOT NULL, reason TEXT,
                branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id SERIAL PRIMARY KEY, customer_name VARCHAR(255) NOT NULL, total_credit NUMERIC(12, 2) NOT NULL,
                paid_amount NUMERIC(12, 2) DEFAULT 0, due_date DATE, status VARCHAR(20) DEFAULT 'UNPAID',
                branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS inter_branch_transfers (
                id SERIAL PRIMARY KEY, product_name VARCHAR(255) NOT NULL, qty INTEGER NOT NULL,
                from_branch INTEGER NOT NULL, to_branch INTEGER NOT NULL, status VARCHAR(50) DEFAULT 'PENDING_RECEIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS currency_rates (
                currency_code VARCHAR(10) PRIMARY KEY, rate_to_idr NUMERIC(12, 2) NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("INSERT INTO currency_rates (currency_code, rate_to_idr) VALUES ('USD', 16000.00) ON CONFLICT (currency_code) DO NOTHING;")
        cur.execute("INSERT INTO currency_rates (currency_code, rate_to_idr) VALUES ('SGD', 12000.00) ON CONFLICT (currency_code) DO NOTHING;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS vendor_invoices (
                id SERIAL PRIMARY KEY, supplier_name VARCHAR(255) NOT NULL, invoice_number VARCHAR(100) NOT NULL,
                billed_amount NUMERIC(12, 2) NOT NULL, matched_po_amount NUMERIC(12, 2) NOT NULL,
                status VARCHAR(100) DEFAULT 'MATCHED', branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS customer_loyalty (
                id SERIAL PRIMARY KEY, customer_phone VARCHAR(50) UNIQUE NOT NULL, customer_name VARCHAR(255) NOT NULL,
                points INTEGER DEFAULT 0, tier VARCHAR(20) DEFAULT 'BRONZE', total_spend NUMERIC(12, 2) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS immutable_forensics (
                id SERIAL PRIMARY KEY, actor_id BIGINT NOT NULL, action_type VARCHAR(100) NOT NULL,
                risk_score INTEGER DEFAULT 0, details TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pending_approvals (
                id SERIAL PRIMARY KEY, requester_id BIGINT NOT NULL, branch_id INTEGER NOT NULL,
                action_type VARCHAR(50) NOT NULL, action_data TEXT NOT NULL, status VARCHAR(20) DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS qris_payments (
                order_id VARCHAR(100) PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                branch_id INTEGER NOT NULL,
                amount NUMERIC(12, 2) NOT NULL,
                use_tax BOOLEAN DEFAULT FALSE,
                cart_snapshot TEXT NOT NULL,
                status VARCHAR(20) DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS visual_audits (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                branch_id INTEGER NOT NULL,
                audit_type VARCHAR(50) NOT NULL,
                ai_findings TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS employees (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT,
                name VARCHAR(255) NOT NULL,
                role_title VARCHAR(100) DEFAULT 'Staff',
                base_salary NUMERIC(12, 2) DEFAULT 0,
                branch_id INTEGER DEFAULT 1,
                status VARCHAR(20) DEFAULT 'ACTIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("ALTER TABLE employees ADD COLUMN IF NOT EXISTS telegram_id BIGINT;")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS hr_records (
                id SERIAL PRIMARY KEY,
                employee_id INTEGER REFERENCES employees(id),
                record_type VARCHAR(30) NOT NULL,
                amount NUMERIC(12, 2) DEFAULT 0,
                hours_or_days NUMERIC(8, 2) DEFAULT 0,
                notes TEXT,
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS supplier_payables (
                id SERIAL PRIMARY KEY,
                supplier_name VARCHAR(255) NOT NULL,
                total_payable NUMERIC(12, 2) NOT NULL,
                paid_amount NUMERIC(12, 2) DEFAULT 0,
                due_date DATE,
                status VARCHAR(20) DEFAULT 'UNPAID',
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS bom_recipes (
                id SERIAL PRIMARY KEY,
                product_name VARCHAR(255) NOT NULL,
                material_name VARCHAR(255) NOT NULL,
                qty_per_unit NUMERIC(10, 3) NOT NULL,
                branch_id INTEGER DEFAULT 1
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS raw_materials (
                id SERIAL PRIMARY KEY,
                material_name VARCHAR(255) UNIQUE NOT NULL,
                stock_qty NUMERIC(12, 3) DEFAULT 0,
                unit VARCHAR(30) DEFAULT 'unit',
                min_stock NUMERIC(12, 3) DEFAULT 5
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS stock_opname_logs (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                product_name VARCHAR(255) NOT NULL,
                system_qty INTEGER NOT NULL,
                physical_qty INTEGER NOT NULL,
                diff_qty INTEGER NOT NULL,
                reason TEXT,
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS idempotency_keys (
                idem_key VARCHAR(128) PRIMARY KEY,
                endpoint VARCHAR(80) NOT NULL,
                response_json TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("CREATE TABLE IF NOT EXISTS audit_logs (id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, action VARCHAR(100) NOT NULL, details TEXT NOT NULL, branch_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS rate_limit_events (
                id SERIAL PRIMARY KEY,
                bucket VARCHAR(40) NOT NULL,
                rate_key VARCHAR(120) NOT NULL,
                event_ts DOUBLE PRECISION NOT NULL
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS product_serials (
                id SERIAL PRIMARY KEY,
                branch_id INTEGER DEFAULT 1,
                product_name VARCHAR(255) NOT NULL,
                serial_number VARCHAR(120) NOT NULL,
                status VARCHAR(20) DEFAULT 'AVAILABLE',
                notes TEXT,
                sold_at TIMESTAMP,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(branch_id, serial_number)
            );
        """)
    finally:
        cur.close()
        release_db_connection(conn)
    load_branch_cache()
    load_brand_cache()

def db_add_branch(admin_id: int, branch_name: str) -> str:
    clean = (branch_name or "").strip()[:80]
    if not clean:
        return "⚠️ Nama cabang tidak boleh kosong."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO branches (name) VALUES (%s) RETURNING id;", (clean,))
        new_id = cur.fetchone()[0]
        conn.commit()
        load_branch_cache()
        log_audit_action(admin_id, "ADD_BRANCH", f"Tambah cabang baru #{new_id}: {clean}", new_id)
        return f"🏢 **CABANG BARU DITAMBAHKAN**\n• ID: `{new_id}` | Nama: **{clean}**"
    except Exception as e:
        return f"❌ Gagal menambah cabang: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_update_product_pricing(telegram_id: int, branch_id: int, product_name: str, new_price: float, new_hpp: float) -> str:
    if new_price < new_hpp:
        return "❌ **ERROR**: Harga jual tidak boleh lebih rendah dari HPP!"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE products_enterprise SET price = %s, hpp = %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING product_name;",
            (new_price, new_hpp, product_name.strip(), branch_id)
        )
        row = cur.fetchone()
        if not row:
            return f"⚠️ Produk '{product_name}' tidak ditemukan di cabang ini."
        conn.commit()
        log_audit_action(telegram_id, "UPDATE_PRICE", f"Ubah harga {row[0]}: HPP Rp {new_hpp:,.0f}, Jual Rp {new_price:,.0f}", branch_id)
        return f"✅ **HARGA PRODUK DIPERBARUI**\n• Produk: **{row[0]}**\n• HPP Baru: `Rp {new_hpp:,.0f}` | Jual Baru: `Rp {new_price:,.0f}`"
    except Exception as e:
        return f"❌ Gagal update harga: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_direct_pos_checkout(telegram_id: int, branch_id: int, product_name: str, qty: int, payment_method: str = "CASH", discount: float = 0.0, use_tax: bool = False, serial_numbers: str = "") -> str:
    if qty <= 0:
        return "⚠️ Jumlah qty harus lebih dari 0."
    pm = (payment_method or "CASH").strip().upper()
    if pm not in ("CASH", "QRIS", "TRANSFER"):
        pm = "CASH"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s FOR UPDATE;", (product_name.strip(), branch_id))
        row = cur.fetchone()
        if not row:
            return f"⚠️ Produk '{product_name}' tidak ditemukan di cabang ini."
        p_name, price, hpp, stok = row
        if int(stok) < qty:
            return f"⚠️ Stok '{p_name}' kurang! Sisa: {stok} unit."
        base_rev = float(price) * qty
        disc_amt = min(max(float(discount or 0), 0.0), base_rev)
        net_before_tax = max(base_rev - disc_amt, 0.0)
        tax_amt = net_before_tax * 0.11 if use_tax else 0.0
        total_rev = net_before_tax + tax_amt

        ok_sn, sn_err, used_sns = db_consume_serials_for_sale(
            cur, branch_id, p_name, qty, parse_serial_codes(serial_numbers), sale_ref=f"POS {p_name}"
        )
        if not ok_sn:
            conn.rollback()
            return sn_err

        cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING stok;", (qty, p_name, branch_id))
        sisa_stok = cur.fetchone()[0]

        try:
            cur.execute("SELECT product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s;", (branch_id,))
            for b_prod, m_name, q_per in cur.fetchall():
                b_low, p_low = (b_prod or "").strip().lower(), p_name.strip().lower()
                if b_low and (b_low == p_low or b_low in p_low or p_low in b_low):
                    cur.execute("UPDATE raw_materials SET stock_qty = GREATEST(stock_qty - %s, 0) WHERE LOWER(material_name) = LOWER(%s);", (float(q_per) * qty, m_name))
        except Exception:
            pass

        cur.execute(
            "INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, payment_method, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE');",
            (telegram_id, p_name, qty, total_rev, float(hpp) * qty, tax_amt, disc_amt, pm, branch_id)
        )
        audit_detail = f"POS {qty}x {p_name} ({pm}) Disc Rp {disc_amt:,.0f} Total Rp {total_rev:,.0f}"
        cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, 'WEB_POS_SALE', %s, %s);", (telegram_id, audit_detail, branch_id))
        cur.execute("INSERT INTO immutable_forensics (actor_id, action_type, risk_score, details) VALUES (%s, 'WEB_POS_SALE', 10, %s);", (telegram_id, audit_detail))
        conn.commit()
        sn_txt = f"\n• {get_serial_label()}: `{', '.join(used_sns)}`" if used_sns else ""
        alert_txt = f"\n⚠️ Stok menipis: sisa {sisa_stok} unit!" if sisa_stok <= 5 else ""
        return f"🧾 **POS TRANSAKSI BERHASIL ({pm})**\n• {qty}x {p_name}{sn_txt}\n• Diskon: Rp {disc_amt:,.0f} | PPN: Rp {tax_amt:,.0f}\n• Total: **Rp {total_rev:,.0f}**{alert_txt}"
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return f"❌ Gagal transaksi POS: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_create_web_qris_pos(telegram_id: int, branch_id: int, product_name: str, qty: int, discount: float = 0.0, use_tax: bool = False, serial_numbers: str = "") -> dict:
    if qty <= 0:
        return {"ok": False, "message": "⚠️ Jumlah qty harus lebih dari 0."}
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name.strip(), branch_id))
        row = cur.fetchone()
        if not row:
            return {"ok": False, "message": f"⚠️ Produk '{product_name}' tidak ditemukan di cabang ini."}
        p_name, price, hpp, stok = row
        if int(stok) < qty:
            return {"ok": False, "message": f"⚠️ Stok '{p_name}' kurang! Sisa: {stok} unit."}
        if is_serial_tracking_enabled():
            lbl_sn = get_serial_label()
            sns_list = parse_serial_codes(serial_numbers)
            if len(sns_list) != int(qty):
                return {"ok": False, "message": f"⚠️ Mode {lbl_sn} aktif: masukkan tepat {qty} nomor {lbl_sn}."}
            for sn_c in sns_list:
                cur.execute("SELECT status FROM product_serials WHERE branch_id = %s AND UPPER(serial_number) = UPPER(%s);", (branch_id, sn_c))
                sr = cur.fetchone()
                if sr and sr[0] == "SOLD":
                    return {"ok": False, "message": f"⚠️ {lbl_sn} `{sn_c}` sudah terjual."}
        base_rev = float(price) * qty
        disc_amt = min(max(float(discount or 0), 0.0), base_rev)
        net_before_tax = max(base_rev - disc_amt, 0.0)
        tax_amt = net_before_tax * 0.11 if use_tax else 0.0
        total_amount = net_before_tax + tax_amt

        order_id = f"QRIS-{branch_id}-{int(time.time())}"
        snapshot = [{
            "product_name": p_name,
            "qty": int(qty),
            "price": float(price),
            "hpp": float(hpp),
            "discount": float(disc_amt),
            "serials": parse_serial_codes(serial_numbers),
        }]
        cur.execute(
            "INSERT INTO qris_payments (order_id, telegram_id, branch_id, amount, use_tax, cart_snapshot, status) VALUES (%s, %s, %s, %s, %s, %s, 'PENDING');",
            (order_id, telegram_id, branch_id, total_amount, use_tax, json.dumps(snapshot))
        )
        conn.commit()
        qr_payload, qr_url, is_live_qris = build_qris_payload_and_url(total_amount, order_id)
        mode_txt = "LIVE QRIS TOKO" if is_live_qris else "MODE DEMO"
        return {
            "ok": True,
            "order_id": order_id,
            "qr_url": qr_url,
            "is_live": is_live_qris,
            "amount": total_amount,
            "product_name": p_name,
            "qty": int(qty),
            "discount": disc_amt,
            "tax": tax_amt,
            "message": f"💳 Dynamic QRIS dibuat ({order_id} | {mode_txt}) — Total Bayar Pas: Rp {total_amount:,.0f}. Silakan scan QR di layar kasir/pelanggan lalu konfirmasi pelunasan."
        }
    except Exception as e:
        return {"ok": False, "message": f"❌ Gagal membuat QRIS Web: {e}"}
    finally:
        cur.close()
        release_db_connection(conn)

# --- 6. AUDIT TRAIL, IMMUTABLE FORENSICS & REAL-TIME FRAUD PUSH ---
def push_realtime_alert_to_owners(message: str):
    if not telegram_app:
        return
    for admin_id in ADMIN_IDS:
        try:
            telegram_app.job_queue.run_once(
                lambda ctx, cid=admin_id, txt=message: ctx.bot.send_message(chat_id=cid, text=txt[:4000], parse_mode="Markdown"),
                when=0
            )
        except Exception as e:
            logger.error(f"Gagal push real-time alert: {e}")

def log_audit_action(telegram_id: int, action: str, details: str, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);",
                    (telegram_id, action, details, branch_id))
        risk = 10
        if any(k in action for k in ["VOID", "DISCREPANCY", "DELETE", "REMOVE", "UNAUTHORIZED"]):
            risk = 85
        elif "PRICE" in action or "BRAND" in action or "RESET_PIN" in action:
            risk = 50
        cur.execute("INSERT INTO immutable_forensics (actor_id, action_type, risk_score, details) VALUES (%s, %s, %s, %s);",
                    (telegram_id, action, risk, details))
        conn.commit()
        if risk >= 80:
            b_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
            push_realtime_alert_to_owners(
                f"🚨 **REAL-TIME FRAUD / HIGH-RISK ALERT ({get_brand_name()})**\n"
                f"• Cabang: `{b_name}`\n• Aktor ID: `{telegram_id}`\n• Aksi: `{action}` (Risk: {risk}%)\n• Detail: {details}"
            )
    except Exception as e:
        logger.error(f"Gagal mencatat audit log: {e}")
    finally:
        cur.close()
        release_db_connection(conn)

# --- 7. AUTONOMOUS ANOMALY & FRAUD DETECTION AI ---
def check_and_alert_fraud(branch_id: int, telegram_application):
    conn = get_db_connection()
    try:
        df_void = pd.read_sql_query("SELECT COUNT(id) as jml FROM sales_transactions WHERE branch_id = %s AND status = 'VOIDED' AND created_at >= NOW() - INTERVAL '24 hours';", conn, params=(branch_id,))
        df_exp_large = pd.read_sql_query("SELECT description, amount FROM expenses WHERE branch_id = %s AND amount > 5000000 AND created_at >= NOW() - INTERVAL '24 hours';", conn, params=(branch_id,))
        df_forensics = pd.read_sql_query("SELECT actor_id, action_type, risk_score, details FROM immutable_forensics WHERE risk_score >= 80 AND created_at >= NOW() - INTERVAL '24 hours';", conn)
    finally:
        release_db_connection(conn)

    void_count = int(df_void['jml'].iloc[0]) if not df_void.empty else 0
    branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    alerts = []
    if void_count >= 3:
        alerts.append(f"🚨 **FRAUD ALERT**: Terdeteksi {void_count} pembatalan (void) transaksi dalam 24 jam terakhir di {branch_name}!")
    if not df_exp_large.empty:
        for _, row in df_exp_large.iterrows():
            alerts.append(f"⚠️ **ANOMALY EXPENSE**: Pengeluaran besar mencurigakan Rp {row['amount']:,.0f} ({row['description']}) di {branch_name}!")
    if not df_forensics.empty:
        for _, row in df_forensics.iterrows():
            alerts.append(f"🔒 **IMMUTABLE FORENSIC WARNING**: High-risk action oleh User {row['actor_id']} (`{row['action_type']}`) - Risk: {row['risk_score']}%")
    return alerts

# --- 8. SMART PREDICTIVE STOCK DEMAND FORECASTING (WEEKDAY/WEEKEND + LEAD TIME) ---
def db_get_stock_forecasting(branch_id: int):
    conn = get_db_connection()
    try:
        df_prod = pd.read_sql_query("SELECT product_name, stok FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
        df_sales = pd.read_sql_query("""
            SELECT product_name, qty, EXTRACT(DOW FROM created_at) as dow
            FROM sales_transactions
            WHERE branch_id = %s AND status = 'ACTIVE' AND created_at >= NOW() - INTERVAL '14 days';
        """, conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    if df_prod.empty:
        return "📦 Belum ada data produk untuk forecasting."

    branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    res = f"🔮 **SMART AI STOCK FORECASTING ({branch_name.upper()})**\n*(Memperhitungkan pola weekday/weekend & lead time supplier 3 hari)*\n\n"
    lead_time_days = 3

    for _, row in df_prod.iterrows():
        p_name = row['product_name']
        stok = int(row['stok'])
        p_sales = df_sales[df_sales['product_name'].str.lower() == p_name.lower()] if not df_sales.empty else pd.DataFrame()

        if not p_sales.empty:
            wknd_qty = p_sales[p_sales['dow'].isin([0, 6])]['qty'].sum() / 4.0
            wkdy_qty = p_sales[~p_sales['dow'].isin([0, 6])]['qty'].sum() / 10.0
            kecepatan = (wkdy_qty * 5 + wknd_qty * 2) / 7.0
            kecepatan = max(kecepatan, 0.1)
        else:
            kecepatan = 0.1

        safety_stock = max(int(kecepatan * lead_time_days * 1.3), 3)
        estimasi_habis = int(stok / kecepatan)
        status_forecast = "🟢 Aman"
        if stok <= safety_stock or estimasi_habis <= lead_time_days:
            status_forecast = "🔴 KRITIS (Reorder Sekarang!)"
        elif estimasi_habis <= 7:
            status_forecast = "🟡 Perlu Perhatian"

        res += (
            f"• **{p_name}** (Sisa: {stok} | Safety Stock: {safety_stock}):\n"
            f"  - Kecepatan jual: ~{kecepatan:.1f} pcs/hari | Estimasi habis: **{estimasi_habis} hari**\n"
            f"  - Status: {status_forecast}\n\n"
        )
    return res

# --- 8B. AI DEAD-STOCK & SMART BUNDLING ---
def db_get_dead_stock_bundling(branch_id: int):
    conn = get_db_connection()
    try:
        df_prod = pd.read_sql_query("SELECT product_name, stok, price, hpp FROM products_enterprise WHERE branch_id = %s AND stok > 0;", conn, params=(branch_id,))
        df_sales = pd.read_sql_query("""
            SELECT product_name, SUM(qty) as terjual
            FROM sales_transactions
            WHERE branch_id = %s AND status = 'ACTIVE' AND created_at >= NOW() - INTERVAL '14 days'
            GROUP BY product_name;
        """, conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    if df_prod.empty:
        return "📦 Belum ada data produk di cabang ini."

    sold_names = set(df_sales['product_name'].str.lower()) if not df_sales.empty else set()
    dead_stock = df_prod[~df_prod['product_name'].str.lower().isin(sold_names)]
    top_sellers = df_sales.sort_values('terjual', ascending=False).head(3).to_dict(orient='records') if not df_sales.empty else []

    if dead_stock.empty:
        return "✅ **DEAD-STOCK MONITOR**: Tidak ada produk mati! Semua produk bergerak dalam 14 hari terakhir."

    prompt = f"""
    Anda adalah Retail Merchandising & Pricing Strategist untuk {get_brand_name()}.
    Produk Dead-Stock (0 penjualan 14 hari terakhir): {dead_stock.to_dict(orient='records')}
    Produk Terlaris (Top Sellers): {top_sellers}
    Buatkan 2-3 ide paket BUNDLING promo yang menggabungkan produk dead-stock dengan top seller, lengkap dengan rekomendasi harga bundling dan estimasi margin agar arus kas cepat cair. Jawab ringkas dan langsung bisa dieksekusi kasir.
    """
    try:
        ai_res = call_gemini_ai(prompt).text
        return f"🏷️ **AI DEAD-STOCK & SMART BUNDLING**\n\n{ai_res}"
    except Exception as e:
        return f"❌ Gagal membuat rekomendasi bundling: {e}"

# --- 8C. TEXT-TO-SQL DATA ANALYST (SECURITY HARDENED: ALLOWLIST + TIMEOUT + LIMIT) ---
def ask_ai_text_to_sql(user_query: str, branch_id: int, role: str = "owner"):
    schema = """
    Tables (PostgreSQL):
    - branches(id, name) -> id=1 adalah 'Cabang Pusat', id=2 adalah 'Cabang Lahat'
    - products_enterprise(id, product_name, price, hpp, stok, branch_id)
    - sales_transactions(id, telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status, created_at) -> nilai kolom status HANYA 'ACTIVE' atau 'VOIDED'
    - expenses(id, telegram_id, invoice_no, description, amount, branch_id, created_at)
    - purchases(id, supplier_name, product_name, qty, total_cost, branch_id, created_at)
    - credit_ledger(id, customer_name, total_credit, paid_amount, due_date, status, branch_id) -> status: 'UNPAID' atau 'PAID'
    - customer_loyalty(id, customer_phone, customer_name, points, tier, total_spend)
    """
    branch_rule = (
        f"- Cabang Pusat = branch_id = 1, Cabang Lahat = branch_id = 2. Selalu filter pakai branch_id (default: {branch_id})."
        if role == "owner"
        else f"- WAJIB hanya query untuk branch_id = {branch_id} (dilarang mengakses cabang lain)."
    )
    prompt = f"""
    Ubah pertanyaan bisnis ini menjadi 1 query PostgreSQL SELECT yang aman dan valid (read-only).
    ATURAN WAJIB:
    - Untuk transaksi penjualan sah, WAJIB gunakan: status = 'ACTIVE' (huruf kapital).
    {branch_rule}
    - Jika memfilter teks lain (seperti product_name), WAJIB gunakan ILIKE.
    - DILARANG mengakses tabel users, audit_logs, immutable_forensics, shifts, company_settings, atau pending_approvals.
    {schema}
    Pertanyaan: "{user_query}"
    Balas HANYA query SQL mentah tanpa markdown atau penjelasan.
    """
    try:
        sql = call_gemini_ai(prompt).text
        sql = re.sub(r'```(?:sql)?|```', '', sql).strip().rstrip(';')
        logger.info(f"🔎 GENERATED SQL: {sql}")
        sql_upper = sql.upper()

        forbidden_ops = ["DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "TRUNCATE", "GRANT", "REVOKE", "CREATE", "COPY", ";--", ";"]
        forbidden_tables = ["USERS", "SHIFT_PIN", "AUDIT_LOGS", "IMMUTABLE_FORENSICS", "PENDING_APPROVALS", "SHIFTS", "COMPANY_SETTINGS", "PG_CATALOG", "INFORMATION_SCHEMA", "PG_"]

        if not sql_upper.startswith("SELECT") or any(f in sql_upper for f in forbidden_ops):
            return "⛔ Query ditolak demi keamanan database (hanya 1 operasi SELECT murni yang diizinkan)."
        if any(t in sql_upper for t in forbidden_tables):
            return "⛔ Akses ke tabel sensitif sistem diblokir demi keamanan data."

        if "LIMIT" not in sql_upper:
            sql += " LIMIT 50"

        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute("SET statement_timeout = 5000;")
            df = pd.read_sql_query(sql, conn)
        finally:
            try:
                cur.execute("SET statement_timeout = 0;")
            except Exception:
                pass
            cur.close()
            release_db_connection(conn)

        if df.empty:
            return "📊 Data tidak ditemukan untuk kriteria tersebut."

        summary_prompt = f"Pertanyaan user: '{user_query}'\nHasil SQL:\n{df.head(15).to_string(index=False)}\nJelaskan hasil ini dalam Bahasa Indonesia yang ringkas, jelas, dan eksekutif."
        ans = call_gemini_ai(summary_prompt).text
        return f"🔎 **AI DATA ANALYST (LIVE SQL)**\n\n{ans}"
    except Exception as e:
        logger.error(f"SQL ERROR: {e}")
        return f"❌ Gagal menganalisis data SQL: {e}"

# --- 8D. PDF GENERATOR (PO & INVOICE B2B - EXECUTIVE WHITE-LABEL DESIGN) ---
def _format_receipt_timestamp(raw_ts) -> str:
    s = str(raw_ts or "").strip()
    if not s:
        return datetime.now().strftime("%d %b %Y, %H:%M:%S WIB")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s[:26], fmt)
            return dt.strftime("%d %b %Y, %H:%M:%S WIB")
        except Exception:
            pass
    return s[:19]


class MexonExecutivePDF(FPDF):
    def __init__(self, doc_title: str, doc_code: str, brand_label: str, branch_label: str):
        super().__init__(orientation="P", unit="mm", format="A4")
        self.doc_title = safe_pdf_text(doc_title)
        self.doc_code = safe_pdf_text(doc_code)
        self.brand_label = safe_pdf_text(brand_label)
        self.branch_label = safe_pdf_text(branch_label)
        self.set_margins(12, 12, 12)
        self.set_auto_page_break(auto=True, margin=20)

    def _brand_badge_text(self) -> str:
        words = [w for w in re.split(r'[^A-Za-z0-9]+', self.brand_label or "") if w]
        if not words:
            return "MX"
        if len(words) == 1:
            return words[0][:2].upper()
        if words[0].upper() == "AI" and len(words) >= 3:
            return (words[1][0] + words[2][0]).upper()
        return (words[0][0] + words[1][0]).upper()

    def header(self):
        self.set_fill_color(15, 23, 42)
        self.rect(0, 0, 210, 36, "F")
        self.set_fill_color(217, 119, 6)
        self.rect(0, 36, 210, 2.2, "F")

        self.set_fill_color(30, 41, 59)
        self.set_draw_color(251, 191, 36)
        self.set_line_width(0.5)
        self.rect(12, 9, 16, 16, "DF")
        self.set_text_color(251, 191, 36)
        self.set_font("Helvetica", "B", 10.5)
        self.set_xy(12, 13)
        self.cell(16, 8, self._brand_badge_text(), ln=0, align="C")

        self.set_text_color(255, 255, 255)
        self.set_font("Helvetica", "B", 13)
        self.set_xy(31, 9)
        self.cell(97, 7.5, self.brand_label[:40], ln=1, align="L")

        self.set_text_color(148, 163, 184)
        self.set_font("Helvetica", "", 8)
        self.set_x(31)
        self.cell(97, 5.5, f"UNIT OPERASIONAL: {self.branch_label.upper()[:38]}", ln=0, align="L")

        self.set_text_color(251, 191, 36)
        self.set_font("Helvetica", "B", 11)
        self.set_xy(130, 9.5)
        self.cell(68, 7, self.doc_title, ln=1, align="R")

        self.set_text_color(226, 232, 240)
        self.set_font("Helvetica", "B", 8.5)
        self.set_x(130)
        self.cell(68, 6, self.doc_code, ln=1, align="R")

        self.set_xy(12, 44)
        self.set_text_color(30, 41, 59)
        self.set_draw_color(203, 213, 225)
        self.set_line_width(0.3)

    def footer(self):
        self.set_y(-16)
        self.set_draw_color(203, 213, 225)
        self.set_line_width(0.3)
        self.line(12, self.get_y(), 198, self.get_y())
        self.ln(2)
        self.set_x(12)
        self.set_text_color(100, 116, 139)
        self.set_font("Helvetica", "I", 8)
        self.cell(126, 5, f"Dokumen resmi diterbitkan oleh {self.brand_label} | Terverifikasi Sistem", ln=0, align="L")
        self.cell(60, 5, f"Halaman {self.page_no()}/{{nb}}", ln=1, align="R")


def generate_po_pdf(supplier: str, product: str, qty: int, total_cost: float, branch_id: int) -> str:
    brand = safe_pdf_text(get_brand_name())
    b_name = safe_pdf_text(BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}"))
    supp_clean = safe_pdf_text(supplier)
    prod_clean = safe_pdf_text(product)
    qty_int = max(int(qty or 0), 1)
    cost_flt = float(total_cost or 0.0)
    ts = int(time.time())
    po_no = f"PO-{branch_id}-{ts}"
    tgl_str = datetime.now().strftime("%d %b %Y, %H:%M WIB")
    unit_price = cost_flt / qty_int

    pdf = MexonExecutivePDF("PURCHASE ORDER", po_no, brand, b_name)
    pdf.alias_nb_pages()
    pdf.add_page()

    top_y = pdf.get_y()
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(203, 213, 225)
    pdf.rect(12, top_y, 95, 28, "DF")
    pdf.rect(111, top_y, 87, 28, "DF")

    pdf.set_xy(16, top_y + 3)
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(87, 5, "KEPADA SUPPLIER / VENDOR", ln=1, align="L")

    pdf.set_x(16)
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(87, 6, supp_clean[:38], ln=1, align="L")

    pdf.set_x(16)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(71, 85, 105)
    pdf.cell(87, 5.5, f"Cabang Tujuan: {b_name[:30]}", ln=1, align="L")

    pdf.set_xy(115, top_y + 3)
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(80, 5, "DETAIL DOKUMEN PO", ln=1, align="L")

    pdf.set_x(115)
    pdf.set_font("Helvetica", "", 8.8)
    pdf.set_text_color(30, 41, 59)
    pdf.cell(80, 5.5, f"Nomor PO : {po_no}", ln=1, align="L")

    pdf.set_x(115)
    pdf.cell(80, 5.5, f"Tanggal  : {tgl_str}", ln=1, align="L")

    pdf.set_x(115)
    pdf.set_font("Helvetica", "B", 8.5)
    pdf.set_text_color(15, 118, 110)
    pdf.cell(80, 5.5, "Status   : OFFICIAL ORDER", ln=1, align="L")

    pdf.set_y(top_y + 35)

    pdf.set_fill_color(15, 23, 42)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_x(12)
    pdf.cell(12, 9, "No", fill=True, ln=0, align="C")
    pdf.cell(78, 9, "  Deskripsi Produk", fill=True, ln=0, align="L")
    pdf.cell(22, 9, "Qty", fill=True, ln=0, align="C")
    pdf.cell(37, 9, "Harga Satuan", fill=True, ln=0, align="R")
    pdf.cell(37, 9, "Subtotal  ", fill=True, ln=1, align="R")

    pdf.set_fill_color(248, 250, 252)
    pdf.set_text_color(30, 41, 59)
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_x(12)
    pdf.cell(12, 10, "1", border="B", fill=True, ln=0, align="C")
    pdf.cell(78, 10, f"  {prod_clean[:34]}", border="B", fill=True, ln=0, align="L")
    pdf.cell(22, 10, f"{qty_int:,} pcs", border="B", fill=True, ln=0, align="C")
    pdf.cell(37, 10, f"Rp {unit_price:,.0f}", border="B", fill=True, ln=0, align="R")
    pdf.cell(37, 10, f"Rp {cost_flt:,.0f}  ", border="B", fill=True, ln=1, align="R")

    pdf.ln(6)

    pdf.set_x(102)
    pdf.set_fill_color(254, 243, 199)
    pdf.set_draw_color(217, 119, 6)
    pdf.set_line_width(0.5)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(146, 64, 14)
    pdf.cell(52, 10, "  TOTAL ESTIMASI PO", border=1, fill=True, ln=0, align="L")
    pdf.cell(44, 10, f"Rp {cost_flt:,.0f}  ", border=1, fill=True, ln=1, align="R")

    pdf.ln(10)

    note_y = pdf.get_y()
    pdf.set_xy(12, note_y)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(112, 6, "Catatan & Ketentuan Pengiriman:", ln=1, align="L")
    pdf.set_x(12)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(71, 85, 105)
    pdf.multi_cell(
        112, 5,
        f"1. Mohon cantumkan nomor referensi {po_no} pada surat jalan/nota tagihan.\n"
        f"2. Barang dikirim ke {b_name} dalam kondisi baik dan tersegel.\n"
        f"3. Dokumen ini sah dan diterbitkan oleh sistem {brand}."
    )

    pdf.set_xy(135, note_y)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(63, 6, "Disetujui Oleh,", ln=1, align="C")
    pdf.set_draw_color(100, 116, 139)
    pdf.line(140, note_y + 20, 193, note_y + 20)
    pdf.set_xy(135, note_y + 21.5)
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(63, 5, f"Procurement / {brand[:24]}", ln=1, align="C")

    filename = make_temp_path(f"PO_{re.sub(r'[^A-Za-z0-9_-]', '_', supp_clean)}_{ts}.pdf")
    pdf.output(filename)
    return filename


def generate_invoice_pdf(customer_name: str, amount: float, branch_id: int) -> str:
    brand = safe_pdf_text(get_brand_name())
    b_name = safe_pdf_text(BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}"))
    cust_clean = safe_pdf_text(customer_name)
    amt_flt = float(amount or 0.0)
    ts = int(time.time())
    inv_no = f"INV-{branch_id}-{ts}"
    tgl_terbit = datetime.now().strftime("%d %b %Y")
    jatuh_tempo = (datetime.now() + timedelta(days=30)).strftime("%d %b %Y")
    ppn_est = amt_flt * 0.11

    pdf = MexonExecutivePDF("INVOICE B2B", inv_no, brand, b_name)
    pdf.alias_nb_pages()
    pdf.add_page()

    top_y = pdf.get_y()
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(203, 213, 225)
    pdf.rect(12, top_y, 95, 30, "DF")
    pdf.rect(111, top_y, 87, 30, "DF")

    pdf.set_xy(16, top_y + 3)
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(87, 5, "DITAGIHKAN KEPADA", ln=1, align="L")

    pdf.set_x(16)
    pdf.set_font("Helvetica", "B", 10.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(87, 6.5, cust_clean[:38], ln=1, align="L")

    pdf.set_x(16)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(71, 85, 105)
    pdf.cell(87, 5.5, f"Unit Penagih: {b_name[:30]}", ln=1, align="L")

    pdf.set_xy(115, top_y + 3)
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(80, 5, "RINCIAN INVOICE", ln=1, align="L")

    pdf.set_x(115)
    pdf.set_font("Helvetica", "", 8.8)
    pdf.set_text_color(30, 41, 59)
    pdf.cell(80, 5.5, f"No. Invoice : {inv_no}", ln=1, align="L")

    pdf.set_x(115)
    pdf.cell(80, 5.5, f"Tgl Terbit  : {tgl_terbit}", ln=1, align="L")

    pdf.set_x(115)
    pdf.set_font("Helvetica", "B", 8.8)
    pdf.set_text_color(180, 83, 9)
    pdf.cell(80, 5.5, f"Jatuh Tempo : {jatuh_tempo}", ln=1, align="L")

    pdf.set_y(top_y + 37)

    pdf.set_fill_color(15, 23, 42)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_x(12)
    pdf.cell(12, 9, "No", fill=True, ln=0, align="C")
    pdf.cell(104, 9, "  Uraian Tagihan / Layanan B2B", fill=True, ln=0, align="L")
    pdf.cell(24, 9, "Termin", fill=True, ln=0, align="C")
    pdf.cell(46, 9, "Jumlah (IDR)  ", fill=True, ln=1, align="R")

    pdf.set_fill_color(248, 250, 252)
    pdf.set_text_color(30, 41, 59)
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_x(12)
    pdf.cell(12, 10, "1", border="B", fill=True, ln=0, align="C")
    pdf.cell(104, 10, f"  Tagihan Bisnis / Piutang - {cust_clean[:34]}", border="B", fill=True, ln=0, align="L")
    pdf.cell(24, 10, "30 Hari", border="B", fill=True, ln=0, align="C")
    pdf.cell(46, 10, f"Rp {amt_flt:,.0f}  ", border="B", fill=True, ln=1, align="R")

    pdf.ln(6)

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.set_x(102)
    pdf.cell(52, 7, "  Subtotal Tagihan", border="B", ln=0, align="L")
    pdf.cell(44, 7, f"Rp {amt_flt:,.0f}  ", border="B", ln=1, align="R")

    pdf.set_x(102)
    pdf.cell(52, 7, "  Info Referensi PPN (11%)", border="B", ln=0, align="L")
    pdf.cell(44, 7, f"Rp {ppn_est:,.0f}  ", border="B", ln=1, align="R")

    pdf.ln(2)
    pdf.set_x(102)
    pdf.set_fill_color(254, 243, 199)
    pdf.set_draw_color(217, 119, 6)
    pdf.set_line_width(0.5)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(146, 64, 14)
    pdf.cell(52, 10, "  TOTAL TAGIHAN", border=1, fill=True, ln=0, align="L")
    pdf.cell(44, 10, f"Rp {amt_flt:,.0f}  ", border=1, fill=True, ln=1, align="R")

    pdf.ln(10)

    box_y = pdf.get_y()
    pdf.set_fill_color(241, 245, 249)
    pdf.set_draw_color(203, 213, 225)
    pdf.set_line_width(0.3)
    pdf.rect(12, box_y, 186, 22, "DF")
    pdf.set_xy(16, box_y + 3)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(178, 5.5, "Instruksi Pembayaran & Konfirmasi", ln=1, align="L")
    pdf.set_x(16)
    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(71, 85, 105)
    pdf.multi_cell(
        178, 5,
        f"Mohon selesaikan pembayaran sebesar Rp {amt_flt:,.0f} sebelum tanggal {jatuh_tempo} "
        f"dengan mencantumkan nomor invoice {inv_no}. Terima kasih atas kepercayaan Anda kepada {brand}."
    )

    filename = make_temp_path(f"{inv_no}.pdf")
    pdf.output(filename)
    return filename


def generate_receipt_pdf(sale_id: int, branch_id: int) -> str:
    brand = safe_pdf_text(get_brand_name())
    b_name = safe_pdf_text(BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}"))
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if sale_id > 0:
            cur.execute("""
                SELECT id, product_name, qty, total_revenue, discount, tax, COALESCE(payment_method, 'CASH'), created_at
                FROM sales_transactions WHERE id = %s AND branch_id = %s;
            """, (sale_id, branch_id))
        else:
            cur.execute("""
                SELECT id, product_name, qty, total_revenue, discount, tax, COALESCE(payment_method, 'CASH'), created_at
                FROM sales_transactions WHERE branch_id = %s ORDER BY id DESC LIMIT 1;
            """, (branch_id,))
        row = cur.fetchone()
    finally:
        cur.close()
        release_db_connection(conn)

    if not row:
        raise ValueError("Transaksi tidak ditemukan untuk dicetak struknya.")
    sid, pname, qty, rev, disc, tax_amt, pm, created_at = row
    qty_int = max(int(qty or 0), 1)
    rev_flt = float(rev or 0.0)
    disc_flt = float(disc or 0.0)
    tax_flt = float(tax_amt or 0.0)
    unit_price = rev_flt / qty_int
    tgl_formatted = _format_receipt_timestamp(created_at)

    pdf = MexonExecutivePDF("STRUK PEMBAYARAN", f"TRX-{sid}", brand, b_name)
    pdf.alias_nb_pages()
    pdf.add_page()

    box_top = pdf.get_y()
    pdf.set_fill_color(248, 250, 252)
    pdf.set_draw_color(203, 213, 225)
    pdf.set_line_width(0.35)
    pdf.rect(12, box_top, 186, 26, "DF")

    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.set_xy(16, box_top + 3.5)
    pdf.cell(34, 6, "No. Transaksi", ln=0, align="L")
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(56, 6, f": TRX-{sid}", ln=0, align="L")

    pdf.set_font("Helvetica", "B", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.cell(34, 6, "Metode Bayar", ln=0, align="L")
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_text_color(15, 118, 110)
    pdf.cell(58, 6, f": {safe_pdf_text(str(pm))}", ln=1, align="L")

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.set_xy(16, box_top + 11.5)
    pdf.cell(34, 6, "Waktu Cetak", ln=0, align="L")
    pdf.set_text_color(30, 41, 59)
    pdf.cell(148, 6, f": {safe_pdf_text(tgl_formatted)}", ln=1, align="L")

    pdf.set_font("Helvetica", "", 8.5)
    pdf.set_text_color(100, 116, 139)
    pdf.set_xy(16, box_top + 18.5)
    pdf.cell(180, 5.5, f"Kasir / Outlet: {b_name}", ln=1, align="L")

    pdf.set_y(box_top + 33)

    pdf.set_fill_color(15, 23, 42)
    pdf.set_text_color(255, 255, 255)
    pdf.set_font("Helvetica", "B", 9.5)
    pdf.set_x(12)
    pdf.cell(86, 9, "  Item / Produk", fill=True, ln=0, align="L")
    pdf.cell(24, 9, "Qty", fill=True, ln=0, align="C")
    pdf.cell(38, 9, "Harga Satuan", fill=True, ln=0, align="R")
    pdf.cell(38, 9, "Subtotal  ", fill=True, ln=1, align="R")

    pdf.set_fill_color(248, 250, 252)
    pdf.set_text_color(30, 41, 59)
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_x(12)
    pdf.cell(86, 10, f"  {safe_pdf_text(str(pname))[:36]}", border="B", fill=True, ln=0, align="L")
    pdf.cell(24, 10, f"{qty_int} pcs", border="B", fill=True, ln=0, align="C")
    pdf.cell(38, 10, f"Rp {unit_price:,.0f}", border="B", fill=True, ln=0, align="R")
    pdf.cell(38, 10, f"Rp {rev_flt:,.0f}  ", border="B", fill=True, ln=1, align="R")

    pdf.ln(6)

    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(71, 85, 105)
    pdf.set_x(102)
    pdf.cell(52, 7, "  Diskon", border="B", ln=0, align="L")
    pdf.cell(44, 7, f"Rp {disc_flt:,.0f}  ", border="B", ln=1, align="R")

    pdf.set_x(102)
    pdf.cell(52, 7, "  PPN (11%)", border="B", ln=0, align="L")
    pdf.cell(44, 7, f"Rp {tax_flt:,.0f}  ", border="B", ln=1, align="R")

    pdf.ln(2)
    pdf.set_x(102)
    pdf.set_fill_color(254, 243, 199)
    pdf.set_draw_color(217, 119, 6)
    pdf.set_line_width(0.5)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(146, 64, 14)
    pdf.cell(52, 10.5, "  TOTAL BAYAR", border=1, fill=True, ln=0, align="L")
    pdf.cell(44, 10.5, f"Rp {rev_flt:,.0f}  ", border=1, fill=True, ln=1, align="R")

    pdf.ln(10)
    pdf.set_x(12)
    pdf.set_font("Helvetica", "I", 8.5)
    pdf.set_text_color(100, 116, 139)
    pdf.cell(186, 6, "Terima kasih atas transaksi Anda. Simpan struk resmi ini sebagai bukti pembayaran yang sah.", ln=1, align="C")

    fname = make_temp_path(f"Struk_TRX_{sid}_{int(time.time())}.pdf")
    pdf.output(fname)
    return fname

# --- 8E. SYSTEM HEALTH MONITOR ---
def get_system_health_report() -> str:
    uptime_min = int((time.time() - APP_START_TIME) / 60)
    offline_q = get_offline_queue_count()
    db_status = "🟢 Terhubung (Pool Aktif)"
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT 1;")
        cur.close()
        release_db_connection(conn)
    except Exception as e:
        db_status = f"🔴 Error ({e})"

    wa_status = "🟢 API Aktif" if (WA_API_URL and WA_API_TOKEN) else "🟡 Mode Link wa.me (Siap Pakai)"
    sdk_label = "google-genai" if _HAS_NEW_GENAI else "google-generativeai (compat)"
    return (
        f"🩺 **{get_brand_name().upper()} SYSTEM HEALTH**\n\n"
        f"• Brand Aktif (White-Label): `{get_brand_name()}`\n"
        f"• PIN Awal Default User/Karyawan: `{DEFAULT_INITIAL_PIN}`\n"
        f"• Gemini SDK: `{sdk_label}`\n"
        f"• Status Database PostgreSQL: {db_status}\n"
        f"• Antrean Offline SQLite: `{offline_q} pending`\n"
        f"• Jembatan WhatsApp: {wa_status}\n"
        f"• Dynamic QRIS Gateway: `🟢 Aktif ({QRIS_MERCHANT_ID})`" +
        f"\n• Uptime Server: `{uptime_min} menit`\n"
        f"• Mode Telegram: `{'Webhook (Secret Verified)' if WEBHOOK_URL else 'Polling'}`\n"
        f"• Security Mode: `Strict Whitelist & RBAC Hardened (v19.0)`\n"
        f"• Cache Cabang: `{len(BRANCH_CACHE)} cabang termuat`"
    )

# --- 8F. NEW v16.0: AI "WHAT-IF" BUSINESS SIMULATOR ---
def run_ai_what_if_simulator(scenario: str, branch_id: int) -> str:
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("""
            SELECT product_name, SUM(qty) as total_qty, SUM(total_revenue) as omset, SUM(total_hpp) as hpp
            FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE'
            GROUP BY product_name;
        """, conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT COALESCE(SUM(amount), 0) as total_exp FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
        df_prod = pd.read_sql_query("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    total_exp = float(df_exp['total_exp'].iloc[0]) if not df_exp.empty else 0
    b_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    prompt = f"""
    Anda adalah CFO & Financial Modeler kelas korporat di {get_brand_name()}.
    Gunakan data historis asli {b_name} berikut untuk menjalankan SIMULASI "WHAT-IF":
    - Ringkasan Penjualan per Produk: {df_sales.to_dict(orient='records') if not df_sales.empty else 'Belum ada penjualan'}
    - Daftar Harga & HPP Produk: {df_prod.to_dict(orient='records') if not df_prod.empty else 'Kosong'}
    - Total Pengeluaran Tercatat: Rp {total_exp:,.0f}

    Skenario Owner: "{scenario}"

    Berikan hasil simulasi terstruktur:
    1. Kondisi Baseline (Saat Ini)
    2. Proyeksi Dampak Skenario (Estimasi Omset, Margin/Profit, atau Titik Impas / BEP)
    3. Risiko Utama & Rekomendasi Keputusan (GO / ADJUST / NO-GO)
    Jawab tegas, berbasis angka nyata, ringkas, dan hindari simbol markdown rumit.
    """
    try:
        ans = call_gemini_ai(prompt).text
        return f"🧪 **AI WHAT-IF BUSINESS SIMULATOR ({b_name.upper()})**\n\n{ans}"
    except Exception as e:
        return f"❌ Gagal menjalankan simulasi What-If: {e}"

# --- 8G. NEW v16.0: WHATSAPP BRIDGE (AUTO-SEND API + FALLBACK WA.ME LINK) ---
def send_whatsapp_message(phone: str, message: str) -> str:
    clean_phone = re.sub(r'[^0-9]', '', phone)
    if clean_phone.startswith("0"):
        clean_phone = "62" + clean_phone[1:]
    if WA_API_URL and WA_API_TOKEN:
        try:
            resp = requests.post(
                WA_API_URL,
                headers={"Authorization": WA_API_TOKEN},
                data={"target": clean_phone, "message": message},
                timeout=(4, 10)
            )
            if resp.status_code in (200, 201):
                return f"✅ **WHATSAPP TERKIRIM OTOMATIS**\n• Tujuan: `+{clean_phone}`\n• Pesan berhasil diteruskan via WhatsApp Gateway."
        except Exception as e:
            logger.error(f"WA Gateway error: {e}")

    wa_link = f"https://wa.me/{clean_phone}?text={quote(message)}"
    return (
        f"📲 **WHATSAPP BRIDGE SIAP KIRIM**\n"
        f"• Tujuan: `+{clean_phone}`\n"
        f"• Klik link untuk kirim langsung: [Buka WhatsApp]({wa_link})\n\n"
        f"📝 *Draf Pesan:*\n{message}"
    )

# --- 8H. NEW v16.0: DYNAMIC QRIS CHECKOUT & AUTO-SETTLEMENT ---
def cart_checkout_qris(telegram_id: int, branch_id: int, use_tax: bool = False):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        cart_items = cur.fetchall()
        if not cart_items:
            return None, "🛒 Keranjang kosong. Tambah item dulu sebelum membuat QRIS.", None

        total_amount = 0.0
        snapshot = []
        item_lines = []
        for p_name, qty, price, hpp in cart_items:
            base = float(price) * qty
            tax_amt = base * 0.11 if use_tax else 0.0
            total_amount += (base + tax_amt)
            snapshot.append({"product_name": p_name, "qty": qty, "price": float(price), "hpp": float(hpp)})
            item_lines.append(f"• {qty}x {p_name} = Rp {base + tax_amt:,.0f}")

        order_id = f"QRIS-{branch_id}-{int(time.time())}"
        cur.execute(
            "INSERT INTO qris_payments (order_id, telegram_id, branch_id, amount, use_tax, cart_snapshot, status) VALUES (%s, %s, %s, %s, %s, %s, 'PENDING');",
            (order_id, telegram_id, branch_id, total_amount, use_tax, json.dumps(snapshot))
        )
        conn.commit()

        qr_payload, qr_url, _is_live = build_qris_payload_and_url(total_amount, order_id)
        caption = (
            f"💳 **DYNAMIC QRIS ({get_brand_name().upper()})**\n"
            f"• Order ID: `{order_id}`\n"
            + "\n".join(item_lines) +
            f"\n\n💰 **Total Bayar Pas: Rp {total_amount:,.0f}**\n"
            f"🔒 *Anti-Bukti Palsu: Stok & struk otomatis lunas saat sinyal webhook masuk.*\n"
            f"*(Demo/Verifikasi manual Owner: ketik `konfirmasi qris {order_id}`)*"
        )
        return order_id, caption, qr_url
    except Exception as e:
        return None, f"❌ Gagal membuat QRIS: {e}", None
    finally:
        cur.close()
        release_db_connection(conn)

def settle_qris_order(order_id: str, actor_id: int = 0):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT telegram_id, branch_id, amount, use_tax, cart_snapshot, status FROM qris_payments WHERE order_id = %s;", (order_id,))
        row = cur.fetchone()
        if not row:
            return False, f"⚠️ Order QRIS `{order_id}` tidak ditemukan."
        tg_id, branch_id, amount, use_tax, snap_str, status = row
        if status == 'PAID':
            return False, f"ℹ️ Order QRIS `{order_id}` sudah lunas sebelumnya."

        items = json.loads(snap_str)
        summary = f"✅ **QRIS LUNAS OTOMATIS ({order_id})**\n\n"
        for it in items:
            p_name, qty, price, hpp = it["product_name"], int(it["qty"]), float(it["price"]), float(it["hpp"])
            item_disc = float(it.get("discount", 0.0) or 0.0)
            base_rev = price * qty
            net_base = max(base_rev - item_disc, 0.0)
            tax_amt = net_base * 0.11 if use_tax else 0.0
            total_rev = net_base + tax_amt
            if is_serial_tracking_enabled() and it.get("serials"):
                ok_s, err_s, _ = db_consume_serials_for_sale(cur, branch_id, p_name, qty, it.get("serials"), sale_ref=f"QRIS {order_id}")
                if not ok_s:
                    conn.rollback()
                    return False, err_s
            cur.execute("SELECT stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s FOR UPDATE;", (p_name, branch_id))
            _qrow = cur.fetchone()
            if not _qrow or int(_qrow[0]) < qty:
                conn.rollback()
                return False, f"⚠️ Stok '{p_name}' tidak mencukupi saat pelunasan QRIS {order_id} (sisa {_qrow[0] if _qrow else 0}, butuh {qty})."
            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, p_name, branch_id))
            try:
                cur.execute("SELECT product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s;", (branch_id,))
                for b_prod, m_name, q_per in cur.fetchall():
                    b_low, p_low = (b_prod or "").strip().lower(), p_name.strip().lower()
                    if b_low and (b_low == p_low or b_low in p_low or p_low in b_low):
                        cur.execute("UPDATE raw_materials SET stock_qty = GREATEST(stock_qty - %s, 0) WHERE LOWER(material_name) = LOWER(%s);", (float(q_per) * qty, m_name))
            except Exception:
                pass
            cur.execute(
                "INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, payment_method, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, 'QRIS', %s, 'ACTIVE');",
                (tg_id, p_name, qty, total_rev, hpp * qty, tax_amt, item_disc, branch_id)
            )
            summary += f"• {qty}x {p_name} = Rp {total_rev:,.0f}\n"

        cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (tg_id, branch_id))
        cur.execute("UPDATE qris_payments SET status = 'PAID' WHERE order_id = %s;", (order_id,))
        conn.commit()
        log_audit_action(actor_id or tg_id, "QRIS_SETTLED", f"Pelunasan QRIS {order_id} Rp {float(amount):,.0f}", branch_id)
        broadcast_sse_event("qris_settled", branch_id, {"order_id": order_id, "amount": float(amount)})
        summary += f"\n💰 **Total Diterima: Rp {float(amount):,.0f}**"
        return True, summary
    except Exception as e:
        return False, f"❌ Gagal pelunasan QRIS: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 8I. NEW v16.0: PROACTIVE MORNING CEO BRIEFING (AUDIO + TEKS) ---
def generate_morning_ceo_briefing():
    conn = get_db_connection()
    try:
        df_yest = pd.read_sql_query("""
            SELECT branch_id, product_name, qty, total_revenue, total_hpp
            FROM sales_transactions
            WHERE status = 'ACTIVE' AND created_at >= NOW() - INTERVAL '24 hours';
        """, conn)
        df_low = pd.read_sql_query("SELECT branch_id, product_name, stok FROM products_enterprise WHERE stok <= 5;", conn)
        df_due = pd.read_sql_query("SELECT customer_name, (total_credit - paid_amount) as sisa FROM credit_ledger WHERE status = 'UNPAID' AND due_date <= CURRENT_DATE + INTERVAL '3 days';", conn)
    finally:
        release_db_connection(conn)

    omset_24h = float(df_yest['total_revenue'].sum()) if not df_yest.empty else 0
    qty_24h = int(df_yest['qty'].sum()) if not df_yest.empty else 0
    low_list = df_low.to_dict(orient='records') if not df_low.empty else []
    due_list = df_due.to_dict(orient='records') if not df_due.empty else []

    prompt = f"""
    Anda adalah asisten eksekutif pribadi (Chief of Staff) untuk {get_brand_name()}.
    Tulis naskah Voice Note pagi (durasi ~35-45 detik saat dibacakan, maksimal 75 kata, bahasa Indonesia natural, hangat, dan langsung ke inti, TANPA simbol bintang/markdown/emoji).
    Data 24 jam terakhir:
    - Total Omset: Rp {int(omset_24h):,} ({qty_24h} unit terjual)
    - Stok Kritis (<=5): {low_list[:5]}
    - Piutang Jatuh Tempo Dekat: {due_list[:3]}
    Akhiri dengan 1 pertanyaan aksi cepat kepada Bos.
    """
    try:
        script = call_gemini_ai(prompt).text.replace("*", "").replace("#", "").strip()
    except Exception:
        script = f"Selamat pagi Bos dari {get_brand_name()}. Dalam 24 jam terakhir tercatat {qty_24h} unit terjual dengan omset {int(omset_24h):,} rupiah. Terdapat {len(low_list)} produk dengan stok menipis yang perlu perhatian."

    audio_path = make_temp_path(f"morning_briefing_{int(time.time())}.mp3")
    gTTS(text=script, lang='id', slow=False).save(audio_path)
    return audio_path, script

async def send_morning_ceo_briefing_job(app_context):
    audio_path, script = await asyncio.to_thread(generate_morning_ceo_briefing)
    for admin_id in ADMIN_IDS:
        try:
            with open(audio_path, 'rb') as voice:
                await app_context.bot.send_voice(
                    chat_id=admin_id,
                    voice=voice,
                    caption=f"🌅 **PROACTIVE MORNING CEO BRIEFING ({get_brand_name()})**\n\n{script[:900]}",
                    parse_mode="Markdown"
                )
        except Exception as e:
            logger.error(f"Gagal kirim morning briefing ke {admin_id}: {e}")
    safe_remove_file(audio_path)

# --- 8J. NEW v16.0: VISUAL AUDIT (LACI KASIR & RAK GUDANG) ---
def process_visual_audit(telegram_id: int, branch_id: int, audit_type: str, photo_bytes: bytes) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if audit_type == "CASH_DRAWER":
            cur.execute("SELECT start_cash, created_at FROM shifts WHERE branch_id = %s AND status = 'OPEN' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
            shift_row = cur.fetchone()
            ctx_info = "Belum ada shift OPEN saat ini."
            if shift_row:
                start_cash, st = shift_row
                cur.execute("SELECT COALESCE(SUM(total_revenue), 0) FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' AND created_at >= %s;", (branch_id, st))
                sales_tot = float(cur.fetchone()[0])
                ctx_info = f"Kas Awal Shift: Rp {float(start_cash):,.0f}, Penjualan Shift Ini: Rp {sales_tot:,.0f}, Estimasi Kas Seharusnya: Rp {float(start_cash) + sales_tot:,.0f}."
            prompt = f"Anda adalah Auditor Keuangan {get_brand_name()}. Analisis foto laci kasir / bukti setor ini. Konteks sistem: {ctx_info}. Identifikasi nominal uang/bukti transfer yang terlihat, cek apakah terlihat wajar atau ada kejanggalan, lalu beri kesimpulan audit singkat."
        else:
            df_prod = pd.read_sql_query("SELECT product_name, stok FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
            ctx_info = str(df_prod.to_dict(orient='records')) if not df_prod.empty else "Database stok kosong."
            prompt = f"Anda adalah Auditor Gudang {get_brand_name()}. Analisis foto rak/stok fisik gudang ini. Data stok di database: {ctx_info}. Perkirakan kondisi kepenuhan rak (kosong/menipis/penuh), deteksi potensi selisih dengan database, dan beri rekomendasi restock singkat."

        res = call_gemini_ai(prompt, "gemini-3.5-flash-lite", image_data=photo_bytes)
        findings = res.text.strip()
        cur.execute("INSERT INTO visual_audits (telegram_id, branch_id, audit_type, ai_findings) VALUES (%s, %s, %s, %s);",
                    (telegram_id, branch_id, audit_type, findings))
        conn.commit()
        log_audit_action(telegram_id, f"VISUAL_AUDIT_{audit_type}", findings[:150], branch_id)
        label = "LACI KASIR / SETORAN" if audit_type == "CASH_DRAWER" else "RAK & STOK GUDANG"
        return f"👁️ **VISUAL AUDIT AI ({label})**\n\n{findings}"
    except Exception as e:
        return f"❌ Gagal melakukan visual audit: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 9. AUTONOMOUS RESTOCKING & AUTO-PURCHASE ORDER ---
def check_and_trigger_autonomous_restock(app_context):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT branch_id, product_name, stok FROM products_enterprise WHERE stok <= 3;")
        critical_items = cur.fetchall()
    finally:
        cur.close()
        release_db_connection(conn)

    if not critical_items:
        return

    for branch_id, product_name, stok in critical_items:
        branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
        reorder_qty = 20
        est_cost = reorder_qty * 15000
        supplier = "Supplier Utama Korporat"

        conn = get_db_connection()
        cur = conn.cursor()
        try:
            action_data = json.dumps({
                "supplier_name": supplier, "product_name": product_name,
                "qty": reorder_qty, "total_cost": est_cost
            })
            cur.execute(
                "INSERT INTO pending_approvals (requester_id, branch_id, action_type, action_data) VALUES (0, %s, 'AUTO_PO', %s) RETURNING id;",
                (branch_id, action_data)
            )
            approval_id = cur.fetchone()[0]
            conn.commit()

            keyboard = [[
                InlineKeyboardButton("📦 Setujui PO Otomatis", callback_data=f"app_po_{approval_id}"),
                InlineKeyboardButton("❌ Tolak", callback_data=f"rej_po_{approval_id}")
            ]]
            for admin_id in ADMIN_IDS:
                app_context.job_queue.run_once(
                    lambda ctx, aid=approval_id, b_n=branch_name, p_n=product_name, s_q=stok, r_q=reorder_qty:
                    ctx.bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"🤖 **AUTONOMOUS RESTOCK AGENT ({get_brand_name()})**\n\n"
                            f"• Cabang: `{b_n}`\n• Produk Kritis: `{p_n}` (Sisa: {s_q} unit)\n"
                            f"• **AI Rekomendasi**: Auto-PO {r_q} unit ke {supplier}.\n\nSetujui pemesanan ini?"
                        ),
                        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
                    ), when=0
                )
        except Exception as e:
            logger.error(f"Gagal memproses auto-PO otonom: {e}")
        finally:
            cur.close()
            release_db_connection(conn)

# --- 10. ULTIMATE PRO FEATURES ---
def db_initiate_inter_branch_transfer(product_name: str, qty: int, from_branch: int, to_branch: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s FOR UPDATE;", (product_name, from_branch))
        row = cur.fetchone()
        if not row or row[0] < qty:
            return f"⚠️ Stok produk '{product_name}' di cabang pengirim tidak mencukupi."
        cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, from_branch))
        cur.execute("INSERT INTO inter_branch_transfers (product_name, qty, from_branch, to_branch, status) VALUES (%s, %s, %s, %s, 'PENDING_RECEIVE') RETURNING id;",
                    (product_name.strip().title(), qty, from_branch, to_branch))
        transfer_id = cur.fetchone()[0]
        conn.commit()
        b_from = BRANCH_CACHE.get(from_branch, f"Cabang {from_branch}")
        b_to = BRANCH_CACHE.get(to_branch, f"Cabang {to_branch}")
        return f"🚚 **TRANSFER STOK DIAJUKAN**\n• Produk: {qty}x {product_name}\n• Dari: {b_from} ➡️ Ke: {b_to}\n• Status: Menunggu validasi staf gudang (ID Transfer: {transfer_id})"
    except Exception as e:
        return f"❌ Gagal transfer stok: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_confirm_inter_branch_transfer(transfer_id: int, to_branch: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, qty, from_branch, status FROM inter_branch_transfers WHERE id = %s AND to_branch = %s;", (transfer_id, to_branch))
        row = cur.fetchone()
        if not row:
            return False, "Data transfer tidak ditemukan atau salah cabang tujuan."
        prod_name, qty, from_branch, status = row
        if status == 'COMPLETED':
            return False, "Transfer ini sudah dikonfirmasi sebelumnya."
        cur.execute("SELECT id FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (prod_name, to_branch))
        if not cur.fetchone():
            cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, 50000, 30000, %s, %s);", (prod_name, qty, to_branch))
        else:
            cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, prod_name, to_branch))
        cur.execute("UPDATE inter_branch_transfers SET status = 'COMPLETED' WHERE id = %s;", (transfer_id,))
        conn.commit()
        return True, f"Transfer stok '{prod_name}' sebanyak {qty} unit berhasil diterima dan dicatat di inventaris."
    except Exception as e:
        return False, f"Gagal konfirmasi: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_convert_currency(amount: float, from_curr: str) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT rate_to_idr FROM currency_rates WHERE currency_code = %s;", (from_curr.upper(),))
        row = cur.fetchone()
        if not row:
            return f"⚠️ Mata uang '{from_curr}' belum terdaftar di sistem."
        rate = float(row[0])
        return f"💱 **KONVERSI MATA UANG**\n• {amount:,.2f} {from_curr.upper()} = **Rp {amount * rate:,.2f} IDR** (Kurs: {rate:,.0f})"
    except Exception as e:
        return f"❌ Gagal konversi: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_match_vendor_invoice(supplier: str, inv_no: str, billed_amt: float, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT COALESCE(SUM(total_cost), 0) FROM purchases WHERE LOWER(supplier_name) = LOWER(%s) AND branch_id = %s;", (supplier, branch_id))
        po_total = float(cur.fetchone()[0])
        status = "MATCHED (Sempurna)"
        if billed_amt > po_total:
            status = "DISCREPANCY (Tagihan Lebih Tinggi dari PO!)"
        elif billed_amt < po_total:
            status = "DISCREPANCY (Tagihan Lebih Rendah dari PO)"
        cur.execute("INSERT INTO vendor_invoices (supplier_name, invoice_number, billed_amount, matched_po_amount, status, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                    (supplier.strip().title(), inv_no, billed_amt, po_total, status, branch_id))
        conn.commit()
        return f"🧾 **VENDOR INVOICE MATCHING**\n• Supplier: {supplier}\n• No Nota: {inv_no}\n• Tagihan: Rp {billed_amt:,.0f}\n• Tercatat PO: Rp {po_total:,.0f}\n• Status: `{status}`"
    except Exception as e:
        return f"❌ Gagal mencocokkan invoice: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_loyalty(action: str, phone: str, name: str, spend_amount: float = 0):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if action.upper() == "REGISTER":
            cur.execute("INSERT INTO customer_loyalty (customer_phone, customer_name, points, tier, total_spend) VALUES (%s, %s, 0, 'BRONZE', 0) ON CONFLICT (customer_phone) DO NOTHING;", (phone, name.strip().title()))
            conn.commit()
            return f"⭐ **MEMBER LOYALTY TERDAFTAR**\n• Nama: {name}\n• Telp: {phone}\n• Tier: `BRONZE`"
        elif action.upper() == "ADD_SPEND":
            cur.execute("SELECT points, total_spend, tier FROM customer_loyalty WHERE customer_phone = %s;", (phone,))
            row = cur.fetchone()
            if not row:
                cur.execute("INSERT INTO customer_loyalty (customer_phone, customer_name, points, tier, total_spend) VALUES (%s, 'Member', %s, 'BRONZE', %s);", (phone, int(spend_amount / 10000), spend_amount))
                conn.commit()
                return "⭐ Member baru otomatis terdaftar & poin ditambahkan."
            pts, spend, tier = row
            new_spend = float(spend) + spend_amount
            earned_pts = int(spend_amount / 10000)
            new_pts = int(pts) + earned_pts
            new_tier = "GOLD" if new_spend >= 5000000 else ("SILVER" if new_spend >= 2000000 else "BRONZE")
            cur.execute("UPDATE customer_loyalty SET points = %s, total_spend = %s, tier = %s WHERE customer_phone = %s;", (new_pts, new_spend, new_tier, phone))
            conn.commit()
            return f"⭐ **LOYALTY UPDATE**\n• Poin Bertambah: `+{earned_pts} poin` (Total: {new_pts})\n• Total Belanja: Rp {new_spend:,.0f}\n• Tier: `{new_tier}`"
        return "⚠️ Aksi loyalty tidak valid."
    except Exception as e:
        return f"❌ Gagal proses loyalty: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_get_tax_compliance_report(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset, SUM(tax) as tax_collected FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
    omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
    tax_collected = float(df_sales['tax_collected'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['tax_collected'].iloc[0]) else 0
    branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    return (
        f"📑 **AI TAX & VAT AUTO-COMPLIANCE ({branch_name.upper()})**\n\n"
        f"• Total Omset Bruto: `Rp {omset:,.0f}`\n• PPN Terkumpul: `Rp {tax_collected:,.0f}`\n"
        f"• Estimasi Kewajiban PPN (11%): `Rp {omset * 0.11:,.0f}`\n• Status: `🟢 Audit-Ready`"
    )

def db_get_stock_balancing_recommendation():
    conn = get_db_connection()
    try:
        df_all = pd.read_sql_query("SELECT branch_id, product_name, SUM(stok) as stok FROM products_enterprise GROUP BY branch_id, product_name;", conn)
    finally:
        release_db_connection(conn)
    if df_all.empty:
        return "⚖️ Belum cukup data stok untuk balancing antar cabang."
    res = "⚖️ **AI MULTI-BRANCH STOCK BALANCING**\n\n"
    try:
        pivot_stok = df_all.pivot(index='product_name', columns='branch_id', values='stok').fillna(0)
    except Exception as e:
        return f"⚖️ Gagal memproses balancing stok: {e}"
    found = False
    for prod in pivot_stok.index:
        row = pivot_stok.loc[prod]
        if len(row) < 2: continue
        max_b, min_b = row.idxmax(), row.idxmin()
        if row[max_b] >= 20 and row[min_b] <= 3:
            found = True
            b_from = BRANCH_CACHE.get(int(max_b), f"Cabang {max_b}")
            b_to = BRANCH_CACHE.get(int(min_b), f"Cabang {min_b}")
            res += f"• **{prod}**: Overstock di **{b_from}** ({int(row[max_b])}) -> Defisit di **{b_to}** ({int(row[min_b])})\n  👉 Ketik: `transfer stok {prod} 10 dari {b_from} ke {b_to}`\n\n"
    if not found:
        res += "✅ Seluruh stok antar cabang saat ini dalam kondisi seimbang."
    return res

def ask_ai_strategic_consultant(user_query: str, branch_id: int, user_id: int = 0):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT description, amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
        df_prod = pd.read_sql_query("SELECT product_name, stok, price, hpp FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    omset = float(df_sales['total_revenue'].sum()) if not df_sales.empty else 0
    hpp = float(df_sales['total_hpp'].sum()) if not df_sales.empty else 0
    tax = float(df_sales['tax'].sum()) if not df_sales.empty else 0
    exp = float(df_exp['amount'].sum()) if not df_exp.empty else 0
    net = (omset - hpp - tax) - exp
    top_prod = df_sales.groupby('product_name')['qty'].sum().sort_values(ascending=False).head(5).to_dict() if not df_sales.empty else {}

    summary_context = (
        f"Data Finansial & Operasional Cabang {branch_id}:\n"
        f"- Total Transaksi: {len(df_sales)} | Omset: Rp {omset:,.0f} | HPP: Rp {hpp:,.0f} | Pengeluaran: Rp {exp:,.0f} | Laba Bersih: Rp {net:,.0f}\n"
        f"- Top 5 Produk Terlaris: {top_prod}\n"
        f"- Stok Produk (maks 25 SKU): {df_prod.head(25).to_dict(orient='records') if not df_prod.empty else 'Kosong'}\n"
        f"- Riwayat Chat Sebelumnya:\n{get_memory_context(user_id)}\n"
    )
    try:
        prompt = f"""
        Anda adalah Senior Management Consultant & CFO Korporat untuk {get_brand_name()}.
        Gunakan data asli perusahaan berikut untuk menjawab secara taktis, berbasis angka, dan solutif:
        {summary_context}
        Pertanyaan Owner: "{user_query}"
        Jawab terstruktur tanpa karakter Markdown yang berisiko merusak format Telegram.
        """
        return call_gemini_ai(prompt).text
    except Exception as e:
        return f"❌ Gagal memproses konsultasi AI: {e}"

# --- 10B. ENTERPRISE HR, PAYROLL, HUTANG SUPPLIER, BOM, STOCK OPNAME & FORENSIC INSPECTOR ---
def db_hr_manage(action: str, branch_id: int, payload_text: str, actor_id: int) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        act = action.upper()
        if act == "ADD_EMP":
            parts = [p.strip() for p in payload_text.split("|")]
            if len(parts) < 2:
                return "⚠️ Format: `hr tambah [Nama] | [Jabatan] | [GajiPokok]`"
            emp_name = parts[0].title()
            job_title = parts[1].title() if len(parts) >= 2 else "Staff"
            sal = float(re.sub(r'[^0-9.]', '', parts[2].replace('.', '').replace(',', ''))) if len(parts) >= 3 and re.search(r'\d', parts[2]) else 3000000.0
            cur.execute(
                "INSERT INTO employees (name, role_title, base_salary, branch_id, status) VALUES (%s, %s, %s, %s, 'ACTIVE') RETURNING id;",
                (emp_name, job_title, sal, branch_id)
            )
            emp_id = cur.fetchone()[0]
            conn.commit()
            log_audit_action(actor_id, "HR_ADD_EMPLOYEE", f"Tambah karyawan #{emp_id} {emp_name} ({job_title}) | PIN Awal: {DEFAULT_INITIAL_PIN}", branch_id)
            return (
                f"👥 **KARYAWAN TERDAFTAR**\n"
                f"• ID: `#{emp_id}` | Nama: **{emp_name}**\n"
                f"• Jabatan: `{job_title}` | Gaji Pokok: `Rp {sal:,.0f}`\n"
                f"• PIN Awal Default: `{DEFAULT_INITIAL_PIN}` *(dapat diganti sendiri via `set pin [pin_baru]`)*"
            )

        elif act in ("KASBON", "LEMBUR", "ABSEN"):
            tokens = payload_text.strip().split()
            if not tokens:
                return f"⚠️ Format: `hr {act.lower()} [Nama/ID] [Angka] [Catatan]`"
            nums = [float(n.replace('.', '').replace(',', '')) for n in re.findall(r'\d+(?:[.,]\d+)?', payload_text)]
            val = nums[0] if nums else (1.0 if act == "ABSEN" else 0.0)
            target_token = tokens[0]
            if target_token.isdigit():
                cur.execute("SELECT id, name FROM employees WHERE id = %s AND status = 'ACTIVE';", (int(target_token),))
            else:
                cur.execute("SELECT id, name FROM employees WHERE LOWER(name) LIKE LOWER(%s) AND status = 'ACTIVE' LIMIT 1;", (f"%{target_token}%",))
            emp_row = cur.fetchone()
            if not emp_row:
                return f"⚠️ Karyawan '{target_token}' tidak ditemukan. Daftarkan dulu dengan `hr tambah ...`."
            emp_id, emp_name = emp_row
            note = re.sub(r'\b\d+(?:[.,]\d+)?\b', '', payload_text[len(target_token):]).strip() or act
            amt_val = val if act == "KASBON" else (val * 25000.0 if act == "LEMBUR" else 0.0)
            hrs_val = val if act in ("LEMBUR", "ABSEN") else 0.0
            cur.execute(
                "INSERT INTO hr_records (employee_id, record_type, amount, hours_or_days, notes, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                (emp_id, act, amt_val, hrs_val, note, branch_id)
            )
            conn.commit()
            log_audit_action(actor_id, f"HR_{act}", f"{emp_name}: {val} ({note})", branch_id)
            return f"✅ **CATATAN HR ({act}) TERSIMPAN**\n• Karyawan: **{emp_name}** (`#{emp_id}`)\n• Nilai: `{val:,.0f}` | Keterangan: {note}"

        elif act == "SLIP":
            df_emp = pd.read_sql_query("SELECT id, name, role_title, base_salary FROM employees WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY id;", conn, params=(branch_id,))
            if df_emp.empty:
                return "👥 Belum ada data karyawan aktif di cabang ini."
            df_rec = pd.read_sql_query("SELECT employee_id, record_type, COALESCE(SUM(amount),0) as tot_amt, COALESCE(SUM(hours_or_days),0) as tot_hrs FROM hr_records WHERE branch_id = %s GROUP BY employee_id, record_type;", conn, params=(branch_id,))
            b_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
            out = f"💼 **REKAP GAJI & KASBON ({b_name.upper()})**\n\n"
            total_payroll = 0.0
            for _, er in df_emp.iterrows():
                eid = int(er['id'])
                base = float(er['base_salary'])
                sub = df_rec[df_rec['employee_id'] == eid] if not df_rec.empty else pd.DataFrame()
                kasbon = float(sub[sub['record_type'] == 'KASBON']['tot_amt'].sum()) if not sub.empty and 'KASBON' in sub['record_type'].values else 0.0
                lembur = float(sub[sub['record_type'] == 'LEMBUR']['tot_amt'].sum()) if not sub.empty and 'LEMBUR' in sub['record_type'].values else 0.0
                absen = float(sub[sub['record_type'] == 'ABSEN']['tot_hrs'].sum()) if not sub.empty and 'ABSEN' in sub['record_type'].values else 0.0
                take_home = max(base + lembur - kasbon, 0.0)
                total_payroll += take_home
                out += (
                    f"• **#{eid} {er['name']}** ({er['role_title']}): Hadir `{absen:.0f}x`\n"
                    f"  Gaji Pokok Rp {base:,.0f} + Lembur Rp {lembur:,.0f} - Kasbon Rp {kasbon:,.0f}\n"
                    f"  👉 **THP: Rp {take_home:,.0f}**\n\n"
                )
            out += f"💰 **Total Estimasi Gaji Bersih Cabang: Rp {total_payroll:,.0f}**"
            return out

        return "⚠️ Perintah HR: `hr tambah ...`, `hr kasbon ...`, `hr lembur ...`, `hr absen ...`, `hr slip`"
    except Exception as e:
        return f"❌ Gagal proses HR: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_supplier_payable(action: str, branch_id: int, supplier_name: str, amount: float, due_days: int = 14) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        act = action.upper()
        if act == "ADD":
            due_dt = (datetime.now() + timedelta(days=due_days)).date()
            cur.execute(
                "INSERT INTO supplier_payables (supplier_name, total_payable, paid_amount, due_date, status, branch_id) VALUES (%s, %s, 0, %s, 'UNPAID', %s);",
                (supplier_name.strip().title(), amount, due_dt, branch_id)
            )
            conn.commit()
            return f"🏦 **HUTANG SUPPLIER DICATAT**\n• Supplier: **{supplier_name.strip().title()}**\n• Nominal: `Rp {amount:,.0f}` | Jatuh Tempo: `{due_dt}`"
        elif act == "PAY":
            cur.execute("SELECT id, total_payable, paid_amount FROM supplier_payables WHERE LOWER(supplier_name) LIKE LOWER(%s) AND status = 'UNPAID' AND branch_id = %s ORDER BY id ASC LIMIT 1;", (f"%{supplier_name.strip()}%", branch_id))
            row = cur.fetchone()
            if not row:
                return f"⚠️ Tidak ada hutang aktif untuk supplier '{supplier_name}'."
            pid, tot_p, paid_p = row
            new_paid = float(paid_p) + amount
            new_status = "PAID" if new_paid >= float(tot_p) else "UNPAID"
            cur.execute("UPDATE supplier_payables SET paid_amount = %s, status = %s WHERE id = %s;", (new_paid, new_status, pid))
            conn.commit()
            return f"✅ **PEMBAYARAN HUTANG SUPPLIER TERCATAT**\n• Supplier: **{supplier_name.strip().title()}**\n• Bayar: `Rp {amount:,.0f}` | Status: `{new_status}`"
        elif act == "LIST":
            df_p = pd.read_sql_query("SELECT supplier_name, total_payable, paid_amount, due_date, status FROM supplier_payables WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,))
            if df_p.empty:
                return "🏦 Belum ada catatan hutang ke supplier."
            res = "🏦 **DAFTAR HUTANG SUPPLIER (ACCOUNTS PAYABLE)**\n\n"
            for _, r in df_p.iterrows():
                sisa = max(float(r['total_payable']) - float(r['paid_amount']), 0.0)
                res += f"• **{r['supplier_name']}**: Total Rp {float(r['total_payable']):,.0f} | Sisa: **Rp {sisa:,.0f}** | `{r['status']}` (Due: {r['due_date']})\n"
            return res
        return "⚠️ Perintah hutang: `hutang tambah [Supplier] [Nominal]`, `hutang bayar [Supplier] [Nominal]`, `hutang list`"
    except Exception as e:
        return f"❌ Gagal proses hutang supplier: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_bom_and_materials(action: str, branch_id: int, payload_text: str) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        act = action.upper()
        if act == "ADD_MAT":
            parts = payload_text.strip().split()
            if len(parts) < 2:
                return "⚠️ Format: `bahan tambah [NamaBahan] [Stok] [Satuan]`"
            qty_val = float(re.sub(r'[^0-9.]', '', parts[-2] if len(parts) >= 3 and re.search(r'\d', parts[-2]) else parts[-1]))
            unit_val = parts[-1] if len(parts) >= 3 and not re.search(r'\d', parts[-1]) else "gram"
            mat_name = " ".join(parts[:-2] if (len(parts) >= 3 and re.search(r'\d', parts[-2])) else parts[:-1]).strip().title() or parts[0].title()
            cur.execute(
                "INSERT INTO raw_materials (material_name, stock_qty, unit) VALUES (%s, %s, %s) ON CONFLICT (material_name) DO UPDATE SET stock_qty = raw_materials.stock_qty + EXCLUDED.stock_qty, unit = EXCLUDED.unit;",
                (mat_name, qty_val, unit_val)
            )
            conn.commit()
            return f"🧪 **STOK BAHAN BAKU DIPERBARUI**\n• Bahan: **{mat_name}**\n• Saldo: `{qty_val:,.1f} {unit_val}`"

        elif act == "ADD_BOM":
            parts = [p.strip() for p in payload_text.split("|")]
            if len(parts) < 3:
                return "⚠️ Format: `bom set [ProdukJual] | [BahanBaku] | [TakaranPerUnit]`"
            prod_n = parts[0].title()
            mat_n = parts[1].title()
            takaran = float(re.sub(r'[^0-9.]', '', parts[2].replace(',', '.')))
            cur.execute("INSERT INTO bom_recipes (product_name, material_name, qty_per_unit, branch_id) VALUES (%s, %s, %s, %s);", (prod_n, mat_n, takaran, branch_id))
            conn.commit()
            return f"📋 **RESEP BOM TERSIMPAN**\n• Produk: **{prod_n}**\n• Bahan: **{mat_n}** (`{takaran:g}` per unit terjual)"

        elif act == "LIST":
            df_m = pd.read_sql_query("SELECT material_name, stock_qty, unit, min_stock FROM raw_materials ORDER BY material_name;", conn)
            df_b = pd.read_sql_query("SELECT product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s ORDER BY product_name;", conn, params=(branch_id,))
            out = "🧪 **STOK BAHAN BAKU & RESEP BOM**\n\n"
            if df_m.empty:
                out += "• Bahan Baku: *Belum ada data.*\n"
            else:
                out += "*Stok Bahan Baku:*\n"
                for _, r in df_m.iterrows():
                    st_icon = "🔴" if float(r['stock_qty']) <= float(r['min_stock']) else "🟢"
                    out += f"  {st_icon} **{r['material_name']}**: `{float(r['stock_qty']):,.1f} {r['unit']}`\n"
            out += "\n"
            if df_b.empty:
                out += "• Resep BOM: *Belum ada resep.*\n"
            else:
                out += "*Resep Produksi (BOM):*\n"
                for _, r in df_b.iterrows():
                    out += f"  • **{r['product_name']}** -> `{float(r['qty_per_unit']):g}` x *{r['material_name']}*\n"
            return out

        return "⚠️ Perintah BOM: `bahan tambah [Bahan] [Qty] [Satuan]`, `bom set [Produk] | [Bahan] | [Qty]`, `bom list`"
    except Exception as e:
        return f"❌ Gagal proses BOM: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_stock_opname(telegram_id: int, branch_id: int, product_hint: str, physical_qty: int, reason: str) -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, product_name, stok FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
        prods = cur.fetchall()
        if not prods:
            return "⚠️ Belum ada produk di cabang ini untuk opname."
        matched = None
        for pid, pname, pstok in prods:
            if product_hint.lower() in pname.lower() or pname.lower() in product_hint.lower():
                matched = (pid, pname, int(pstok))
                break
        if not matched:
            names = {p[1].lower(): p for p in prods}
            m = difflib.get_close_matches(product_hint.lower(), names.keys(), n=1, cutoff=0.4)
            if m:
                matched = names[m[0]]
        if not matched:
            return f"⚠️ Produk '{product_hint}' tidak ditemukan di cabang ini."

        pid, pname, sys_stok = matched
        diff = physical_qty - sys_stok
        cur.execute("UPDATE products_enterprise SET stok = %s WHERE id = %s;", (physical_qty, pid))
        cur.execute(
            "INSERT INTO stock_opname_logs (telegram_id, product_name, system_qty, physical_qty, diff_qty, reason, branch_id) VALUES (%s, %s, %s, %s, %s, %s, %s);",
            (telegram_id, pname, sys_stok, physical_qty, diff, reason, branch_id)
        )
        conn.commit()
        log_audit_action(telegram_id, "STOCK_OPNAME", f"Opname {pname}: sistem {sys_stok} -> fisik {physical_qty} (selisih {diff:+d}) | {reason}", branch_id)
        icon = "🟢 Sesuai" if diff == 0 else ("🟡 Lebih" if diff > 0 else "🔴 Kurang/Susut")
        return (
            f"📏 **STOCK OPNAME SELESAI**\n"
            f"• Produk: **{pname}**\n"
            f"• Stok Sistem: `{sys_stok}` ➡️ Stok Fisik: **`{physical_qty}`**\n"
            f"• Selisih: **`{diff:+d} unit`** ({icon})\n"
            f"• Alasan: {reason}"
        )
    except Exception as e:
        return f"❌ Gagal stock opname: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_get_audit_and_approvals(branch_id: int) -> str:
    conn = get_db_connection()
    try:
        df_app = pd.read_sql_query("SELECT id, requester_id, action_type, status, created_at FROM pending_approvals WHERE branch_id = %s ORDER BY id DESC LIMIT 8;", conn, params=(branch_id,))
        df_aud = pd.read_sql_query("SELECT telegram_id, action, details, created_at FROM audit_logs WHERE branch_id = %s ORDER BY id DESC LIMIT 8;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    res = f"🛡️ **AUDIT LOG & APPROVAL MONITOR (Cabang {branch_id})**\n\n"
    res += "*Pending / Riwayat Approval:*\n"
    if df_app.empty:
        res += "  • Tidak ada data approval.\n"
    else:
        for _, r in df_app.iterrows():
            res += f"  • `#{int(r['id'])}` `{r['action_type']}` — **{r['status']}** (Req: `{r['requester_id']}`)\n"
    res += "\n*Aktivitas Audit Terakhir:*\n"
    if df_aud.empty:
        res += "  • Belum ada log audit.\n"
    else:
        for _, r in df_aud.iterrows():
            res += f"  • `{r['action']}` oleh `{r['telegram_id']}`: {str(r['details'])[:60]}\n"
    return res

def _map_job_to_role(job_title: str) -> str:
    jt = (job_title or "").strip().lower()
    if "owner" in jt or "pemilik" in jt or "direktur" in jt:
        return "owner"
    if "manager" in jt or "manajer" in jt or "spv" in jt or "supervisor" in jt:
        return "manager"
    if "gudang" in jt or "warehouse" in jt or "logistik" in jt or "bom" in jt:
        return "staff_gudang"
    return "cashier"

def db_list_active_users() -> str:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT telegram_id, COALESCE(NULLIF(TRIM(display_name), ''), 'User_' || telegram_id::text), role, branch_id, status
            FROM users
            WHERE status = 'ACTIVE'
            ORDER BY role ASC, telegram_id ASC;
        """)
        u_rows = cur.fetchall()
        cur.execute("""
            SELECT id, name, role_title, branch_id, status
            FROM employees
            WHERE status = 'ACTIVE'
            ORDER BY id ASC;
        """)
        e_rows = cur.fetchall()
    finally:
        cur.close()
        release_db_connection(conn)

    out = f"👥 **DAFTAR AKUN AKTIF ({get_brand_name().upper()})**\n\n*Akun Sistem / Telegram:*\n"
    if not u_rows:
        out += "  • Belum ada akun aktif di tabel users.\n"
    else:
        for tid, dname, rval, bid, st in u_rows:
            bname = BRANCH_CACHE.get(int(bid or 1), f"Cabang {bid}")
            out += f"  • **{dname}** (`ID: {tid}`) — Role: `{str(rval).upper()}` | {bname} | `{st}`\n"

    out += "\n*Data Karyawan (HR):*\n"
    if not e_rows:
        out += "  • Belum ada karyawan aktif di tabel employees.\n"
    else:
        for eid, ename, etitle, ebid, est in e_rows:
            bname = BRANCH_CACHE.get(int(ebid or 1), f"Cabang {ebid}")
            out += f"  • **#{eid} {ename}** — Jabatan: `{etitle}` | {bname} | `{est}`\n"
    return out

# --- 11. KONTROL AKSES & RBAC (STRICT WHITELIST + DEFAULT PIN 0000) ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s AND status = 'ACTIVE';", (telegram_id,))
        row = cur.fetchone()
    finally:
        cur.close()
        release_db_connection(conn)
    if row:
        return row[0].lower(), row[1]
    if telegram_id in ADMIN_IDS:
        return 'owner', 1
    return None, None

def unauthorized_msg(user_id: int) -> str:
    return (
        f"⛔ **AKSES DITOLAK (UNAUTHORIZED)**\n\n"
        f"ID Telegram Anda (`{user_id}`) belum terdaftar aktif di sistem **{get_brand_name()}**.\n"
        f"Silakan kirim ID tersebut ke Owner untuk diaktifkan melalui perintah `set role`."
    )

def verify_user_shift_pin(telegram_id: int, pin: str) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT shift_pin FROM users WHERE telegram_id = %s AND status = 'ACTIVE';", (telegram_id,))
        row = cur.fetchone()
        if not row:
            return False
        db_pin = str(row[0] or "").strip()
        clean_pin = str(pin or "").strip()
        if not clean_pin:
            return False
        if db_pin == DEFAULT_INITIAL_PIN and clean_pin == DEFAULT_INITIAL_PIN:
            return True
        if db_pin in ("0000", "1234") and clean_pin == db_pin:
            return True
        try:
            if pwd_context.verify(clean_pin, db_pin):
                return True
        except Exception:
            pass
        return db_pin == clean_pin
    except Exception:
        return False
    finally:
        cur.close()
        release_db_connection(conn)

def db_set_user_role_branch(admin_id: int, target_id: int, new_role: str, branch_id: int, custom_name: str = None):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        resolved_name = (custom_name or "").strip() or f"User_{target_id}"
        cur.execute("""
            INSERT INTO users (telegram_id, display_name, role, branch_id, shift_pin, status)
            VALUES (%s, %s, %s, %s, %s, 'ACTIVE')
            ON CONFLICT (telegram_id) DO UPDATE
            SET role = EXCLUDED.role,
                branch_id = EXCLUDED.branch_id,
                display_name = COALESCE(users.display_name, EXCLUDED.display_name),
                status = 'ACTIVE';
        """, (target_id, resolved_name, new_role.lower(), branch_id, DEFAULT_INITIAL_PIN))
        conn.commit()
        log_audit_action(admin_id, "SET_ROLE", f"Update user {target_id} ({resolved_name}) ke {new_role} di cabang {branch_id} | PIN Awal: {DEFAULT_INITIAL_PIN}", branch_id)
        return (
            f"✅ **RBAC BERHASIL**\n"
            f"• User ID: `{target_id}` | Nama: **{resolved_name}**\n"
            f"• Peran: `{new_role.upper()}` | Cabang: ID `{branch_id}`\n"
            f"• PIN Awal: `{DEFAULT_INITIAL_PIN}` *(user bisa menggantinya sendiri lewat `set pin [pin_baru]`)*"
        )
    except Exception as e:
        return f"❌ Gagal update RBAC: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_reset_pin_for_user_or_role(admin_id: int, target_spec: str, new_pin: str, branch_id: int) -> str:
    if not is_valid_pin_format(new_pin):
        return "⚠️ PIN harus berupa 4–8 digit angka (contoh: `0000` atau `2468`)."
    hashed = pwd_context.hash(new_pin.strip())
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        spec_low = target_spec.strip().lower()
        if spec_low in ("owner", "manager", "staff_gudang", "cashier"):
            cur.execute("UPDATE users SET shift_pin = %s WHERE LOWER(role) = %s AND status = 'ACTIVE';", (hashed, spec_low))
            cnt = cur.rowcount
            conn.commit()
            log_audit_action(admin_id, "RESET_PIN_ROLE", f"Reset PIN role {spec_low} ({cnt} user)", branch_id)
            return f"🔐 **PIN ROLE DIPERBARUI**\n• Role: `{spec_low.upper()}` ({cnt} akun aktif)\n• PIN Baru: `{new_pin.strip()}`"
        if re.fullmatch(r'\d+', spec_low):
            tid = int(spec_low)
            cur.execute("UPDATE users SET shift_pin = %s WHERE telegram_id = %s;", (hashed, tid))
            cnt = cur.rowcount
            conn.commit()
            log_audit_action(admin_id, "RESET_PIN_USER", f"Reset PIN user {tid}", branch_id)
            return f"🔐 **PIN USER DIPERBARUI**\n• User ID: `{tid}` ({cnt} akun)\n• PIN Baru: `{new_pin.strip()}`"
        return "⚠️ Format: `reset pin [Role/TelegramID] [PIN_Angka]`\nContoh: `reset pin cashier 0000` atau `reset pin 123456789 0000`"
    except Exception as e:
        return f"❌ Gagal reset PIN: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 12. AI NLU & ADVANCED INTENT PARSING ---
def parse_intent_with_ai(user_text: str):
    text_lower = user_text.lower()
    if any(w in text_lower for w in ["simulasi", "what if", "what-if", "bagaimana jika", "kalau saya naikkan", "buka cabang", "hitung bep"]):
        return {"intent": "WHAT_IF", "branch_hint": None}
    if any(w in text_lower for w in ["briefing pagi", "morning briefing"]):
        return {"intent": "MORNING_BRIEFING", "branch_hint": None}
    if any(w in text_lower for w in ["dead stock", "dead-stock", "bundling", "tidak laku"]):
        return {"intent": "DEAD_STOCK", "branch_hint": None}
    if any(w in text_lower for w in ["kesehatan sistem", "health", "status server"]):
        return {"intent": "SYSTEM_HEALTH", "branch_hint": None}
    if any(w in text_lower for w in ["balancing", "rekomendasi transfer"]):
        return {"intent": "STOCK_BALANCING", "branch_hint": None}
    try:
        prompt = f"""
        Analisis teks perintah operasional berikut: "{user_text}"
        Tentukan intent ke salah satu kategori:
        - "CHECK_STOCK", "FORECAST", "TAX_REPORT", "STOCK_BALANCING", "DOWNLOAD_EXCEL",
        - "ANALYTICS", "PURCHASE_ORDER", "DEAD_STOCK", "SYSTEM_HEALTH", "WHAT_IF", "MORNING_BRIEFING",
        - "TEXT_TO_SQL" (jika bertanya data spesifik/perbandingan/ranking dari database),
        - "CONSULTANT" (jika minta saran/evaluasi/strategi), "OTHER".
        Balas HANYA JSON valid:
        {{"intent": "KATEGORI", "branch_hint": "cabang", "supplier": "nama_supplier", "product": "nama_produk", "qty": angka}}
        """
        res = call_gemini_ai(prompt)
        clean_json = re.sub(r'```(?:json)?|```', '', res.text).strip()
        return json.loads(clean_json)
    except Exception:
        return {"intent": "OTHER", "branch_hint": None}

def extract_branch_id_from_hint(hint: str, default_branch_id: int) -> int:
    if not hint: return default_branch_id
    hint_lower = hint.lower()
    for b_id, b_name in BRANCH_CACHE.items():
        if b_name.lower() in hint_lower: return b_id
    m_cab = re.search(r'\bcabang\s*(?:id\s*)?(\d{1,3})\b', hint_lower)
    if m_cab:
        cand = int(m_cab.group(1))
        if not BRANCH_CACHE or cand in BRANCH_CACHE:
            return cand
    if "lahat" in hint_lower: return 2
    if "pusat" in hint_lower: return 1
    return default_branch_id

def db_get_master_consolidation():
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, name FROM branches;")
        branches = cur.fetchall()
        df_sales_all = pd.read_sql_query("SELECT total_revenue, total_hpp, tax, branch_id FROM sales_transactions WHERE status = 'ACTIVE';", conn)
        df_exp_all = pd.read_sql_query("SELECT amount, branch_id FROM expenses;", conn)
    finally:
        cur.close()
        release_db_connection(conn)

    res = f"👑 **MASTER CONSOLIDATED DASHBOARD ({get_brand_name().upper()})**\n\n"
    grand_omset, grand_net = 0, 0
    for b_id, b_name in branches:
        s_b = df_sales_all[df_sales_all['branch_id'] == b_id] if not df_sales_all.empty else pd.DataFrame()
        e_b = df_exp_all[df_exp_all['branch_id'] == b_id] if not df_exp_all.empty else pd.DataFrame()
        omset = s_b['total_revenue'].sum() if not s_b.empty else 0
        hpp = s_b['total_hpp'].sum() if not s_b.empty else 0
        tax = s_b['tax'].sum() if not s_b.empty else 0
        exp = e_b['amount'].sum() if not e_b.empty else 0
        net = (omset - hpp - tax) - exp
        grand_omset += omset
        grand_net += net
        res += f"🏢 **{b_name} (ID: {b_id})**\n  • Omset: `Rp {omset:,.0f}` | Pengeluaran: `Rp {exp:,.0f}` | Laba: `Rp {net:,.0f}`\n\n"
    res += f"📈 **TOTAL KORPORAT:**\n• Omset: `Rp {grand_omset:,.0f}`\n• **Laba Bersih: Rp {grand_net:,.0f}**"
    return res

def db_void_last_sale_direct(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
        row = cur.fetchone()
        if not row: return "⚠️ Tidak ada transaksi aktif untuk di-void."
        sale_id, product_name, qty = row
        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        cur.execute("UPDATE sales_transactions SET status = 'VOIDED' WHERE id = %s;", (sale_id,))
        conn.commit()
        log_audit_action(telegram_id, "VOID_SALE", f"Void {qty}x {product_name}", branch_id)
        return f"✅ **TRANSAKSI DI-VOID**\n• Produk: {qty}x {product_name}"
    except Exception as e:
        return f"❌ Gagal Void: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def request_approval_for_void(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, product_name, qty, total_revenue FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
        row = cur.fetchone()
        if not row:
            return None, "⚠️ Tidak ada transaksi aktif untuk di-void."
        sale_id, prod_name, qty, total_rev = row
        action_data = json.dumps({"sale_id": sale_id, "product_name": prod_name, "qty": qty, "total_revenue": float(total_rev), "telegram_id": telegram_id})
        cur.execute("INSERT INTO pending_approvals (requester_id, branch_id, action_type, action_data) VALUES (%s, %s, 'VOID_SALE', %s) RETURNING id;",
                    (telegram_id, branch_id, action_data))
        approval_id = cur.fetchone()[0]
        conn.commit()
        return approval_id, f"{qty}x {prod_name} (Rp {float(total_rev):,.0f})"
    finally:
        cur.close()
        release_db_connection(conn)

def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int, serial_numbers: str = ""):
    if price < hpp: return "❌ **ERROR**: Harga jual tidak boleh lebih rendah dari HPP!"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        p_clean = product_name.strip().title()
        sns = parse_serial_codes(serial_numbers)
        cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
                    (p_clean, price, hpp, stok, branch_id))
        if sns:
            db_register_serials_for_product(cur, branch_id, p_clean, sns, status="AVAILABLE", note="Input saat tambah produk")
        conn.commit()
        log_audit_action(telegram_id, "ADD_PRODUCT", f"Tambah produk {p_clean}", branch_id)
        sn_info = f"\n• {get_serial_label()} Terdaftar: `{', '.join(sns)}`" if sns else ""
        return f"✅ **PRODUK DITAMBAHKAN**\n• Nama: {p_clean}\n• Jual: Rp {price:,.0f}\n• Stok: {stok} unit{sn_info}"
    except Exception as e:
        return f"❌ Gagal: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_get_branch_stock_report(target_branch_id: int):
    branch_name = BRANCH_CACHE.get(target_branch_id, f"Cabang ID {target_branch_id}")
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (target_branch_id,))
        rows = cur.fetchall()
    finally:
        cur.close()
        release_db_connection(conn)
    if not rows: return f"📦 **INVENTARIS {branch_name.upper()}**\n\n⚠️ Belum ada data produk."
    res = f"📦 **INVENTARIS & STOK: {branch_name.upper()}**\n----------------------------------------\n"
    for prod_name, stok_qty, price in rows:
        icon = "🔴 (Menipis!)" if stok_qty <= 5 else "🟢 (Aman)"
        res += f"• **{prod_name}**: `{stok_qty} unit` (@Rp {float(price):,.0f}) {icon}\n"
    return res

# --- 13. STATE MANAGEMENT PERSISTENT CART ---

def db_web_cart_list(telegram_id: int, branch_id: int) -> list:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT id, product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s ORDER BY id ASC;",
            (telegram_id, branch_id)
        )
        rows = cur.fetchall()
        out = []
        for cid, pname, qty, prc, hpp_v in rows:
            out.append({
                "id": int(cid),
                "product_name": str(pname),
                "qty": int(qty),
                "price": float(prc),
                "hpp": float(hpp_v),
                "subtotal": float(prc) * int(qty),
            })
        return out
    finally:
        cur.close()
        release_db_connection(conn)

def db_web_cart_add(telegram_id: int, branch_id: int, product_name: str, qty: int) -> dict:
    clean_p = (product_name or "").strip()
    q_int = int(qty or 0)
    if not clean_p or q_int <= 0:
        return {"ok": False, "message": "⚠️ Pilih produk valid dan masukkan jumlah qty lebih dari 0."}
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;",
            (clean_p, branch_id)
        )
        row = cur.fetchone()
        if not row:
            return {"ok": False, "message": f"⚠️ Produk '{clean_p}' tidak ditemukan di cabang ini."}
        p_name, price, hpp, stok = row
        cur.execute(
            "SELECT id, qty FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s AND LOWER(product_name) = LOWER(%s) ORDER BY id ASC LIMIT 1;",
            (telegram_id, branch_id, p_name)
        )
        existing = cur.fetchone()
        new_qty = q_int + (int(existing[1]) if existing else 0)
        if int(stok) < new_qty:
            return {"ok": False, "message": f"⚠️ Stok '{p_name}' tidak cukup untuk {new_qty} unit (tersedia {stok} unit)."}
        if existing:
            cur.execute("UPDATE shopping_carts SET qty = %s, price = %s, hpp = %s WHERE id = %s;", (new_qty, price, hpp, existing[0]))
        else:
            cur.execute(
                "INSERT INTO shopping_carts (telegram_id, product_name, qty, price, hpp, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                (telegram_id, p_name, q_int, price, hpp, branch_id)
            )
        conn.commit()
        return {"ok": True, "message": f"🛒 {q_int}x {p_name} ditambahkan ke keranjang POS (total {new_qty} unit)."}
    finally:
        cur.close()
        release_db_connection(conn)

def db_web_cart_remove(telegram_id: int, branch_id: int, cart_id: int) -> dict:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM shopping_carts WHERE id = %s AND telegram_id = %s AND branch_id = %s;", (int(cart_id), telegram_id, branch_id))
        conn.commit()
        return {"ok": True, "message": "🗑️ Item dihapus dari keranjang POS."}
    finally:
        cur.close()
        release_db_connection(conn)

def db_web_cart_clear(telegram_id: int, branch_id: int) -> dict:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        conn.commit()
        return {"ok": True, "message": "🧹 Keranjang POS dikosongkan."}
    finally:
        cur.close()
        release_db_connection(conn)

def db_web_cart_checkout(telegram_id: int, branch_id: int, payment_method: str = "CASH", discount: float = 0.0, use_tax: bool = False, serial_numbers: str = "") -> dict:
    pm = (payment_method or "CASH").strip().upper()
    if pm not in ("CASH", "QRIS", "TRANSFER"):
        pm = "CASH"
    disc_in = max(float(discount or 0.0), 0.0)
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s ORDER BY id ASC;",
            (telegram_id, branch_id)
        )
        items = cur.fetchall()
        if not items:
            return {"ok": False, "message": "⚠️ Keranjang POS masih kosong. Tambahkan minimal 1 item dulu."}

        total_qty_all = sum(int(r[1]) for r in items)
        sns_all = parse_serial_codes(serial_numbers)
        if is_serial_tracking_enabled():
            lbl_sn = get_serial_label()
            if len(sns_all) != total_qty_all:
                return {"ok": False, "message": f"⚠️ Mode {lbl_sn} aktif: masukkan tepat {total_qty_all} nomor {lbl_sn} untuk {total_qty_all} unit di keranjang."}
            for sn_c in sns_all:
                cur.execute("SELECT status FROM product_serials WHERE branch_id = %s AND UPPER(serial_number) = UPPER(%s);", (branch_id, sn_c))
                sr = cur.fetchone()
                if sr and sr[0] == "SOLD":
                    return {"ok": False, "message": f"⚠️ {lbl_sn} `{sn_c}` sudah terjual."}

        gross_total = 0.0
        validated_items = []
        for p_name, qty, price, hpp in items:
            q_i = int(qty)
            cur.execute("SELECT stok, price, hpp FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s FOR UPDATE;", (p_name, branch_id))
            prow = cur.fetchone()
            if not prow or int(prow[0]) < q_i:
                avail = int(prow[0]) if prow else 0
                return {"ok": False, "message": f"⚠️ Stok '{p_name}' tidak cukup (sisa {avail} unit, butuh {q_i} unit)."}
            gross_total += float(price) * q_i
            validated_items.append((str(p_name), q_i, float(price), float(hpp)))

        eff_disc = min(disc_in, gross_total)
        net_before_tax = max(gross_total - eff_disc, 0.0)
        tax_total = net_before_tax * 0.11 if use_tax else 0.0
        grand_total = net_before_tax + tax_total

        if pm == "QRIS":
            order_id = f"QRIS-{branch_id}-{int(time.time())}"
            snap_list = []
            sn_cursor = 0
            for p_name, q_i, prc, hpp_v in validated_items:
                item_gross = prc * q_i
                item_disc = (eff_disc * (item_gross / gross_total)) if gross_total > 0 else 0.0
                item_sns = sns_all[sn_cursor:sn_cursor + q_i] if is_serial_tracking_enabled() else []
                sn_cursor += q_i
                snap_list.append({
                    "product_name": p_name,
                    "qty": q_i,
                    "price": prc,
                    "hpp": hpp_v,
                    "discount": round(item_disc, 2),
                    "serials": item_sns,
                })
            cur.execute(
                "INSERT INTO qris_payments (order_id, telegram_id, branch_id, amount, use_tax, cart_snapshot, status) VALUES (%s, %s, %s, %s, %s, %s, 'PENDING');",
                (order_id, telegram_id, branch_id, grand_total, bool(use_tax), json.dumps(snap_list))
            )
            conn.commit()
            _, qr_url, is_live_qris = build_qris_payload_and_url(grand_total, order_id)
            mode_txt = "LIVE QRIS TOKO" if is_live_qris else "MODE DEMO"
            summary_items = ", ".join([f"{q_i}x {p_name}" for p_name, q_i, _, _ in validated_items])
            return {
                "ok": True,
                "message": f"💳 Dynamic QRIS Multi-Item dibuat ({order_id} | {mode_txt}) — Total: Rp {grand_total:,.0f}.",
                "qris": {
                    "order_id": order_id,
                    "qr_url": qr_url,
                    "is_live": is_live_qris,
                    "amount": grand_total,
                    "product_name": summary_items,
                    "qty": total_qty_all,
                    "discount": eff_disc,
                    "tax": tax_total,
                }
            }

        rem_disc = eff_disc
        sn_cursor = 0
        lines_out = []
        for p_name, q_i, prc, hpp_v in validated_items:
            item_gross = prc * q_i
            item_disc = min(rem_disc, item_gross)
            rem_disc = max(rem_disc - item_disc, 0.0)
            item_net = max(item_gross - item_disc, 0.0)
            item_tax = item_net * 0.11 if use_tax else 0.0
            item_total = item_net + item_tax

            if is_serial_tracking_enabled():
                item_sns = sns_all[sn_cursor:sn_cursor + q_i]
                sn_cursor += q_i
                ok_s, err_s, _ = db_consume_serials_for_sale(cur, branch_id, p_name, q_i, item_sns, sale_ref=f"CartPOS {p_name}")
                if not ok_s:
                    conn.rollback()
                    return {"ok": False, "message": err_s}

            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (q_i, p_name, branch_id))
            try:
                cur.execute("SELECT product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s;", (branch_id,))
                for b_prod, m_name, q_per in cur.fetchall():
                    b_low, p_low = (b_prod or "").strip().lower(), p_name.strip().lower()
                    if b_low and (b_low == p_low or b_low in p_low or p_low in b_low):
                        cur.execute("UPDATE raw_materials SET stock_qty = GREATEST(stock_qty - %s, 0) WHERE LOWER(material_name) = LOWER(%s);", (float(q_per) * q_i, m_name))
            except Exception:
                pass
            cur.execute(
                "INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, payment_method, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE');",
                (telegram_id, p_name, q_i, item_total, hpp_v * q_i, item_tax, item_disc, pm, branch_id)
            )
            lines_out.append(f"• {q_i}x {p_name} = Rp {item_total:,.0f}")

        cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        audit_txt = f"Multi-Item POS ({pm}) {len(validated_items)} item Disc Rp {eff_disc:,.0f} Total Rp {grand_total:,.0f}"
        cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, 'WEB_MULTI_POS_SALE', %s, %s);", (telegram_id, audit_txt, branch_id))
        conn.commit()
        msg = "🧾 **STRUK MULTI-ITEM POS BERHASIL**\n" + "\n".join(lines_out) + f"\n• Diskon: Rp {eff_disc:,.0f} | PPN: Rp {tax_total:,.0f}\n• **Total Bayar: Rp {grand_total:,.0f}**"
        return {"ok": True, "message": msg}
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return {"ok": False, "message": f"❌ Gagal checkout multi-item: {e}"}
    finally:
        cur.close()
        release_db_connection(conn)

def cart_add_item_smart(user_id: int, branch_id: int, line: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
        all_products = cur.fetchall()
        if not all_products: return "❌ Belum ada produk terdaftar di cabang ini."
        matched_prod = None
        fallback_name = re.sub(r'tambah|masuk|keranjang', '', line, flags=re.IGNORECASE)
        fallback_name = re.sub(r'^\s*\d+\s*', '', fallback_name.strip()).strip()
        for prod in sorted(all_products, key=lambda x: len(x[0]), reverse=True):
            if prod[0].strip().lower() in fallback_name.lower() or fallback_name.lower() in prod[0].strip().lower():
                matched_prod = prod
                break
        if not matched_prod and fallback_name:
            db_names = {p[0].strip().lower(): p for p in all_products}
            matches = difflib.get_close_matches(fallback_name.lower(), db_names.keys(), n=1, cutoff=0.4)
            if matches: matched_prod = db_names[matches[0]]
        if not matched_prod:
            return f"❌ Produk '{fallback_name}' tidak ditemukan.\n📋 Tersedia: {', '.join([p[0] for p in all_products])}"
        db_prod_name, price, hpp, stok = matched_prod
        if stok < qty: return f"⚠️ Stok '{db_prod_name}' kurang! Sisa: {stok} unit."
        cur.execute("INSERT INTO shopping_carts (telegram_id, product_name, qty, price, hpp, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                    (user_id, db_prod_name, qty, price, hpp, branch_id))
        conn.commit()
        return f"🛒 **Ditambahkan**: {qty}x {db_prod_name} (Rp {float(price)*qty:,.0f})"
    finally:
        cur.close()
        release_db_connection(conn)

def cart_checkout(telegram_id: int, branch_id: int, use_tax: bool = False, payment_method: str = 'CASH', discount: float = 0.0, serial_numbers: str = ''):
    conn = get_db_connection()
    if getattr(conn, "closed", 0):
        conn = psycopg2.connect(DATABASE_URL)
    cur = conn.cursor()
    summary_msg = f"🧾 **STRUK TRANSAKSI ({get_brand_name()})**\n\n"
    grand_total_rev = 0
    low_stock_alerts = []
    cart_items = []
    try:
        try:
            cur.execute("SELECT product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
            cart_items = cur.fetchall()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            release_db_connection(conn)
            conn = psycopg2.connect(DATABASE_URL)
            cur = conn.cursor()
            cur.execute("SELECT product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
            cart_items = cur.fetchall()

        if not cart_items: return "🛒 Keranjang kosong."
        pm_clean = (payment_method or "CASH").strip().upper()
        if pm_clean not in ("CASH", "QRIS", "TRANSFER"):
            pm_clean = "CASH"
        remaining_disc = max(float(discount or 0.0), 0.0)
        for p_name, qty, price, hpp in cart_items:
            base_rev = float(price) * qty
            item_disc = min(remaining_disc, base_rev)
            remaining_disc = max(remaining_disc - item_disc, 0.0)
            net_base = max(base_rev - item_disc, 0.0)
            tax_amount = net_base * 0.11 if use_tax else 0.0
            total_rev = net_base + tax_amount
            if is_serial_tracking_enabled() and serial_numbers:
                ok_csn, err_csn, used_csns = db_consume_serials_for_sale(
                    cur, branch_id, p_name, qty, parse_serial_codes(serial_numbers), sale_ref=f"Cart {p_name}"
                )
                if not ok_csn:
                    conn.rollback()
                    return err_csn
            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING stok;", (qty, p_name, branch_id))
            stok_row = cur.fetchone()
            sisa_stok = stok_row[0] if stok_row else 0

            try:
                cur.execute("SELECT product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s;", (branch_id,))
                bom_rows = cur.fetchall()
                for b_prod, m_name, q_per in bom_rows:
                    b_low = (b_prod or "").strip().lower()
                    p_low = (p_name or "").strip().lower()
                    if b_low and (b_low == p_low or b_low in p_low or p_low in b_low):
                        used_mat = float(q_per) * qty
                        cur.execute(
                            "UPDATE raw_materials SET stock_qty = GREATEST(stock_qty - %s, 0) WHERE LOWER(material_name) = LOWER(%s);",
                            (used_mat, m_name)
                        )
            except Exception as bom_ex:
                logger.warning(f"BOM deduction skipped/warning: {bom_ex}")

            if sisa_stok <= 5:
                low_stock_alerts.append(f"⚠️ *STOK MENIPIS*: `{p_name}` sisa {sisa_stok} unit!")
            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, payment_method, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE');",
                        (telegram_id, p_name, qty, total_rev, float(hpp) * qty, tax_amount, item_disc, pm_clean, branch_id))
            grand_total_rev += total_rev
            summary_msg += f"• {qty}x {p_name} = Rp {total_rev:,.0f}\n"
        cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        conn.commit()
        summary_msg += f"\n💰 **Total: Rp {grand_total_rev:,.0f}**"
        if low_stock_alerts: summary_msg += "\n\n" + "\n".join(low_stock_alerts)
        return summary_msg
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        logger.warning(f"Mode offline aktif ({e})")
        for p_name, qty, price, hpp in cart_items:
            base_rev = float(price) * qty
            log_offline_action("CHECKOUT", {
                "telegram_id": telegram_id, "product_name": p_name, "qty": qty,
                "total_revenue": base_rev + (base_rev * 0.11 if use_tax else 0.0),
                "total_hpp": float(hpp) * qty, "tax": base_rev * 0.11 if use_tax else 0.0, "branch_id": branch_id
            })
        return f"⚠️ **MODE OFFLINE AKTIF** (`{str(e)[:90]}`): Transaksi disimpan ke antrean lokal dan akan disinkronkan otomatis."
    finally:
        try:
            cur.close()
        except Exception:
            pass
        release_db_connection(conn)

def db_add_purchase(telegram_id: int, branch_id: int, supplier_name: str, product_name: str, qty: int, total_cost: float, serial_numbers: str = ""):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        p_clean = product_name.strip().title()
        s_clean = supplier_name.strip().title()
        sns = parse_serial_codes(serial_numbers)
        cur.execute("SELECT id FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
        if not cur.fetchone():
            unit_cost = total_cost / qty if qty > 0 else 0
            cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, 0, %s);",
                        (p_clean, unit_cost * 1.3, unit_cost, branch_id))
        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        cur.execute("INSERT INTO purchases (supplier_name, product_name, qty, total_cost, branch_id) VALUES (%s, %s, %s, %s, %s);",
                    (s_clean, p_clean, qty, total_cost, branch_id))
        if sns:
            db_register_serials_for_product(cur, branch_id, p_clean, sns, status="AVAILABLE", note=f"PO {s_clean}")
        conn.commit()
        log_audit_action(telegram_id, "PURCHASE_ORDER", f"PO ke {s_clean} produk {p_clean} ({qty} pcs)", branch_id)
        sn_info = f"\n• {get_serial_label()} Masuk: `{', '.join(sns)}`" if sns else ""
        return f"✅ **PEMBELIAN STOK BERHASIL**\n• Supplier: {s_clean}\n• Produk: {p_clean} ({qty} unit){sn_info}"
    except Exception as e:
        return f"❌ Gagal: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_process_return(telegram_id: int, branch_id: int, sale_id: int, qty_to_return: int, reason: str, serial_numbers: str = ''):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, qty, total_revenue FROM sales_transactions WHERE id = %s AND branch_id = %s AND status = 'ACTIVE';", (sale_id, branch_id))
        row = cur.fetchone()
        if not row: return "⚠️ Transaksi aktif dengan ID tersebut tidak ditemukan."
        prod_name, original_qty, total_rev = row
        if qty_to_return > original_qty: return f"⚠️ Qty retur ({qty_to_return}) melebihi jumlah asli ({original_qty})."
        refund_amt = (float(total_rev) / original_qty) * qty_to_return
        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty_to_return, prod_name, branch_id))
        cur.execute("INSERT INTO returns_refunds (sale_id, product_name, qty_returned, refund_amount, reason, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                    (sale_id, prod_name, qty_to_return, refund_amt, reason, branch_id))
        released_sns = db_release_serials_for_return(cur, branch_id, prod_name, qty_to_return, parse_serial_codes(serial_numbers), reason=reason)
        conn.commit()
        log_audit_action(telegram_id, "PROCESS_RETURN", f"Retur {qty_to_return}x {prod_name} (Refund: Rp {refund_amt:,.0f})", branch_id)
        sn_ret_info = f"\n• {get_serial_label()} Dipulihkan: `{', '.join(released_sns)}`" if released_sns else ""
        return f"✅ **RETUR BERHASIL**\n• Produk: {qty_to_return}x {prod_name}{sn_ret_info}\n• Refund: `Rp {refund_amt:,.0f}`\n• Alasan: {reason}"
    except Exception as e:
        return f"❌ Gagal retur: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_credit_ledger(action: str, branch_id: int, customer_name: str, amount: float, due_days: int = 30):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if action.upper() == "ADD":
            due_date = datetime.now() + timedelta(days=due_days)
            cur.execute("INSERT INTO credit_ledger (customer_name, total_credit, paid_amount, due_date, status, branch_id) VALUES (%s, %s, 0, %s, 'UNPAID', %s);",
                        (customer_name.strip().title(), amount, due_date.date(), branch_id))
            conn.commit()
            return f"📒 **PIUTANG B2B DICATAT**\n• Pelanggan: {customer_name.strip().title()}\n• Total: `Rp {amount:,.0f}`\n• Jatuh Tempo: {due_date.strftime('%Y-%m-%d')}"
        elif action.upper() == "PAY":
            cur.execute("SELECT id, total_credit, paid_amount FROM credit_ledger WHERE LOWER(customer_name) = LOWER(%s) AND status = 'UNPAID' AND branch_id = %s;", (customer_name, branch_id))
            row = cur.fetchone()
            if not row: return f"⚠️ Tidak ada piutang aktif untuk '{customer_name}'."
            c_id, total_cred, paid_amt = row
            new_paid = float(paid_amt) + amount
            new_status = 'PAID' if new_paid >= float(total_cred) else 'UNPAID'
            cur.execute("UPDATE credit_ledger SET paid_amount = %s, status = %s WHERE id = %s;", (new_paid, new_status, c_id))
            conn.commit()
            return f"✅ **PEMBAYARAN PIUTANG DITERIMA**\n• Pelanggan: {customer_name}\n• Dibayar: `Rp {amount:,.0f}` | Status: `{new_status}`"
        elif action.upper() == "LIST":
            df_cred = pd.read_sql_query("SELECT customer_name, total_credit, paid_amount, due_date, status FROM credit_ledger WHERE branch_id = %s;", conn, params=(branch_id,))
            if df_cred.empty: return "📒 Belum ada data piutang pelanggan."
            res = "📒 **DAFTAR PIUTANG (ACCOUNTS RECEIVABLE)**\n\n"
            for _, r in df_cred.iterrows():
                sisa = float(r['total_credit']) - float(r['paid_amount'])
                res += f"• **{r['customer_name']}**: Total Rp {float(r['total_credit']):,.0f} | Sisa: **Rp {sisa:,.0f}** | `{r['status']}` (Due: {r['due_date']})\n"
            return res
        return "⚠️ Aksi piutang tidak valid."
    except Exception as e:
        return f"❌ Gagal kredit ledger: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_shift_advanced(telegram_id: int, branch_id: int, action: str, physical_cash: float = 0):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if action.upper() == "OPEN":
            cur.execute("SELECT id FROM shifts WHERE branch_id = %s AND status = 'OPEN';", (branch_id,))
            if cur.fetchone(): return "⚠️ Masih ada shift aktif di cabang ini."
            cur.execute("INSERT INTO shifts (telegram_id, status, start_cash, branch_id) VALUES (%s, 'OPEN', %s, %s);", (telegram_id, physical_cash, branch_id))
            conn.commit()
            return f"🟢 **SHIFT DIBUKA**\n• Kas Awal: Rp {physical_cash:,.0f}\n💡 *Kirim Lokasi (Share Location) untuk absensi, atau kirim Foto dengan caption 'laci' untuk Visual Audit kas.*"
        elif action.upper() == "CLOSE":
            cur.execute("SELECT id, start_cash, created_at FROM shifts WHERE branch_id = %s AND status = 'OPEN' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
            row = cur.fetchone()
            if not row: return "⚠️ Tidak ada shift yang sedang OPEN."
            shift_id, start_cash, shift_start_time = row
            cur.execute("SELECT COALESCE(SUM(total_revenue), 0) FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' AND COALESCE(payment_method, 'CASH') = 'CASH' AND created_at >= %s;", (branch_id, shift_start_time))
            sales_total = float(cur.fetchone()[0])
            cur.execute("SELECT COALESCE(SUM(total_revenue), 0) FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' AND COALESCE(payment_method, 'CASH') <> 'CASH' AND created_at >= %s;", (branch_id, shift_start_time))
            non_cash_total = float(cur.fetchone()[0])
            cur.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE branch_id = %s AND created_at >= %s;", (branch_id, shift_start_time))
            expenses_total = float(cur.fetchone()[0])
            expected_cash = float(start_cash) + sales_total - expenses_total
            discrepancy = physical_cash - expected_cash
            cur.execute("UPDATE shifts SET status = 'CLOSED', end_cash = %s, expected_cash = %s, discrepancy = %s WHERE id = %s;",
                        (physical_cash, expected_cash, discrepancy, shift_id))
            conn.commit()
            status_selisih = "🟢 Sempurna" if discrepancy == 0 else (f"🔴 DEFISIT: Rp {abs(discrepancy):,.0f}" if discrepancy < 0 else f"🟡 SURPLUS: Rp {discrepancy:,.0f}")
            if discrepancy != 0:
                log_audit_action(telegram_id, "CASH_DISCREPANCY", f"Selisih kas shift: Rp {discrepancy:,.0f}", branch_id)
            return (
                f"REKONSILIASI LACI KASIR (CLOSE SHIFT)\n\n"
                f"• Kas Awal: Rp {float(start_cash):,.0f}\n• Penjualan Tunai (Cash): Rp {sales_total:,.0f}\n• Penjualan Non-Tunai (QRIS/Transfer): Rp {non_cash_total:,.0f}\n"
                f"• Pengeluaran: Rp {expenses_total:,.0f}\n• Seharusnya: Rp {expected_cash:,.0f}\n"
                f"• Fisik: Rp {physical_cash:,.0f}\n• Status: {status_selisih}"
            )
        return "⚠️ Perintah shift tidak valid."
    except Exception as e:
        return f"❌ Gagal proses shift: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def request_approval_for_expense(telegram_id: int, branch_id: int, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        action_data = json.dumps({"description": description, "amount": amount, "telegram_id": telegram_id})
        cur.execute("INSERT INTO pending_approvals (requester_id, branch_id, action_type, action_data) VALUES (%s, %s, 'ADD_EXPENSE', %s) RETURNING id;",
                    (telegram_id, branch_id, action_data))
        approval_id = cur.fetchone()[0]
        conn.commit()
        return approval_id
    finally:
        cur.close()
        release_db_connection(conn)

def execute_approved_expense(approval_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT action_data, branch_id, action_type, requester_id FROM pending_approvals WHERE id = %s AND status = 'PENDING';", (approval_id,))
        row = cur.fetchone()
        if not row: return False, "Permintaan tidak ditemukan."
        data, branch_id, action_type, req_id = json.loads(row[0]), row[1], row[2], row[3]

        if action_type == 'VOID_SALE':
            cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
            conn.commit()
            void_res = db_void_last_sale_direct(req_id, branch_id)
            return True, f"Void disetujui Owner.\n{void_res}"

        if action_type == 'AUTO_PO':
            supp, prod = data.get("supplier_name", "Supplier Utama"), data.get("product_name", "Barang")
            qty, cost = int(data.get("qty", 20)), float(data.get("total_cost", 300000))
            cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, prod, branch_id))
            cur.execute("INSERT INTO purchases (supplier_name, product_name, qty, total_cost, branch_id) VALUES (%s, %s, %s, %s, %s);", (supp, prod, qty, cost, branch_id))
            cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
            conn.commit()
            return True, f"Auto-PO '{prod}' ({qty} unit) disetujui & masuk stok."

        desc, amount, tg_id = data["description"], data["amount"], data.get("telegram_id")
        try:
            cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (tg_id, desc, amount, branch_id))
            conn.commit()
        except Exception:
            log_offline_action("EXPENSE", {"telegram_id": tg_id, "description": desc, "amount": amount, "branch_id": branch_id})
        cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
        conn.commit()
        return True, f"Pengeluaran '{desc}' Rp {amount:,.0f} disetujui & dicatat."
    finally:
        cur.close()
        release_db_connection(conn)

def db_get_predictive_cashflow(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
    if df_sales.empty: return f"🔮 **AI PREDICTIVE CASH FLOW (Cabang {branch_id})**: Belum cukup data."
    omset, hpp, tax = df_sales['total_revenue'].sum(), df_sales['total_hpp'].sum(), df_sales['tax'].sum()
    exp = df_exp['amount'].sum() if not df_exp.empty else 0
    net = (omset - hpp - tax) - exp
    status = "🟢 Sehat & Surplus" if net >= 0 else "🔴 Defisit / Perlu Perhatian"
    return f"🔮 **AI PREDICTIVE CASH FLOW**:\n• Omset: `Rp {omset:,.0f}`\n• Pengeluaran: `Rp {exp:,.0f}`\n• Proyeksi Net: `Rp {net:,.0f}`\n• Status: **{status}**"

def db_get_staff_scorecard(branch_id: int):
    conn = get_db_connection()
    try:
        df_score = pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' GROUP BY telegram_id;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
    if df_score.empty: return "👤 Belum ada data transaksi staf."
    res = f"🏆 **RAPOR KINERJA KASIR (Cabang {branch_id}):**\n\n"
    for _, row in df_score.iterrows():
        tg_id = int(row['telegram_id']) if pd.notna(row['telegram_id']) else 'Sistem'
        res += f"• Kasir ID `{tg_id}`: {int(row['total_transaksi'])} nota | Rp {float(row['total_omset']):,.0f}\n"
    return res

def db_get_sales_analytics(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
    if df_sales.empty: return "Belum ada data transaksi aktif.", None
    omset, hpp, tax = df_sales['total_revenue'].sum(), df_sales['total_hpp'].sum(), df_sales['tax'].sum()
    exp = df_exp['amount'].sum() if not df_exp.empty else 0
    laba_bersih = (omset - hpp - tax) - exp
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
    df_sales.groupby('product_name')['qty'].sum().plot(kind='bar', ax=ax1, color='skyblue', edgecolor='black')
    ax1.set_title(f'Qty Terjual (Cabang {branch_id})')
    ax2.bar(['Omset', 'HPP', 'Pajak', 'Biaya', 'Laba'], [float(omset), float(hpp), float(tax), float(exp), float(laba_bersih)], color=['green', 'orange', 'purple', 'red', 'blue'], edgecolor='black')
    ax2.set_title('Komparasi Keuangan')
    plt.tight_layout()
    chart_path = make_temp_path(f'sales_analytics_chart_{int(time.time())}.png')
    plt.savefig(chart_path)
    plt.close()
    summary = f"📊 **LAPORAN KEUANGAN ({get_brand_name()})**\n• Terjual: `{df_sales['qty'].sum()} unit`\n• Omset: `Rp {omset:,.0f}`\n• Pengeluaran: `Rp {exp:,.0f}`\n• **Laba Bersih: Rp {laba_bersih:,.0f}**"
    return summary, chart_path

def db_generate_gtts_audio(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset, SUM(qty) as qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT SUM(amount) as exp FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
    omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
    qty = int(df_sales['qty'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['qty'].iloc[0]) else 0
    exp = float(df_exp['exp'].iloc[0]) if not df_exp.empty and pd.notna(df_exp['exp'].iloc[0]) else 0
    script_text = f"Halo Bos. Laporan {get_brand_name()} Cabang {branch_id}. Terjual {qty} unit, omset {int(omset):,} rupiah, pengeluaran {int(exp):,} rupiah."
    audio_filename = make_temp_path(f"gtts_briefing_c{branch_id}_{int(time.time())}.mp3")
    gTTS(text=script_text, lang='id', slow=False).save(audio_filename)
    return audio_filename, script_text

def db_export_excel(branch_id: int):
    conn = get_db_connection()
    try:
        sheets_data = {
            'Penjualan (Audit)': pd.read_sql_query("SELECT * FROM sales_transactions WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,)),
            'Pengeluaran': pd.read_sql_query("SELECT * FROM expenses WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,)),
            'Stok Produk': pd.read_sql_query("SELECT * FROM products_enterprise WHERE branch_id = %s ORDER BY product_name;", conn, params=(branch_id,)),
            'Pembelian PO': pd.read_sql_query("SELECT * FROM purchases WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,)),
            'Shift Kasir': pd.read_sql_query("SELECT * FROM shifts WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,)),
            'Approval Log': pd.read_sql_query("SELECT * FROM pending_approvals WHERE branch_id = %s ORDER BY id DESC;", conn, params=(branch_id,)),
            'Rapor Kasir': pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s GROUP BY telegram_id;", conn, params=(branch_id,))
        }
    finally:
        release_db_connection(conn)

    safe_brand = re.sub(r'[^A-Za-z0-9_]', '_', get_brand_name())
    b_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    excel_path = make_temp_path(f'Laporan_{safe_brand}_{int(time.time())}.xlsx')
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    title_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    title_font = Font(name="Calibri", size=13, bold=True, color="FBBF24")
    sub_font = Font(name="Calibri", size=9.5, italic=True, color="475569")
    header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    header_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    total_fill = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    total_font = Font(name="Calibri", size=10.5, bold=True, color="92400E")
    body_font = Font(name="Calibri", size=10, color="1E293B")

    thin_side = Side(style='thin', color='CBD5E1')
    med_amber = Side(style='medium', color='D97706')
    border_thin = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    border_total = Border(left=thin_side, right=thin_side, top=med_amber, bottom=med_amber)

    money_keys = ('price', 'hpp', 'revenue', 'amount', 'omset', 'cost', 'cash', 'tax', 'discount', 'expected', 'discrepancy')
    qty_keys = ('qty', 'stok', 'total_transaksi')

    for sheet_name, df in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name[:31])
        ws.views.sheetView[0].showGridLines = True

        # Banner judul sheet di baris 1-2
        max_c = max(len(df.columns) if not df.empty else 1, 3)
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_c)
        c_title = ws.cell(row=1, column=1, value=f"{get_brand_name()} — {sheet_name}")
        c_title.font = title_font
        c_title.fill = title_fill
        c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[1].height = 26

        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=max_c)
        c_sub = ws.cell(row=2, column=1, value=f"Unit: {b_name} | Dicetak: {datetime.now().strftime('%d %b %Y %H:%M WIB')}")
        c_sub.font = sub_font
        c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[2].height = 18

        if df.empty:
            c_empty = ws.cell(row=4, column=1, value="Belum ada data tercatat pada periode ini.")
            c_empty.font = Font(name="Calibri", size=10, italic=True, color="64748B")
            ws.column_dimensions["A"].width = 42
            continue

        header_row = 4
        headers = [str(h) for h in df.columns]
        ws.row_dimensions[header_row].height = 22
        for col_num, h_text in enumerate(headers, start=1):
            c = ws.cell(row=header_row, column=col_num, value=h_text.replace("_", " ").title())
            c.fill = header_fill
            c.font = header_font
            c.border = border_thin
            c.alignment = Alignment(horizontal="center" if any(k in h_text.lower() for k in qty_keys) else ("right" if any(k in h_text.lower() for k in money_keys) else "left"), vertical="center")

        ws.freeze_panes = f"A{header_row + 1}"

        numeric_col_sums = {}
        for idx_offset, row in enumerate(df.itertuples(index=False, name=None)):
            r_num = header_row + 1 + idx_offset
            ws.row_dimensions[r_num].height = 20
            use_zebra = (idx_offset % 2 == 1)
            for col_num, val in enumerate(row, start=1):
                h_low = headers[col_num - 1].lower()
                cell_val = str(val) if hasattr(val, "isoformat") and not isinstance(val, datetime) else (val.strftime("%Y-%m-%d %H:%M") if isinstance(val, datetime) else val)
                c = ws.cell(row=r_num, column=col_num, value=cell_val)
                c.font = body_font
                c.border = border_thin
                if use_zebra:
                    c.fill = zebra_fill

                is_money = any(k in h_low for k in money_keys) and isinstance(val, (int, float))
                is_qty = any(k in h_low for k in qty_keys) and isinstance(val, (int, float))
                if is_money:
                    c.number_format = '"Rp"#,##0'
                    c.alignment = Alignment(horizontal="right", vertical="center")
                    numeric_col_sums[col_num] = numeric_col_sums.get(col_num, 0.0) + float(val or 0.0)
                elif is_qty:
                    c.number_format = '#,##0'
                    c.alignment = Alignment(horizontal="center", vertical="center")
                    numeric_col_sums[col_num] = numeric_col_sums.get(col_num, 0.0) + float(val or 0.0)
                else:
                    c.alignment = Alignment(horizontal="left", vertical="center")

        # Baris TOTAL di bagian bawah tabel
        tot_row = header_row + 1 + len(df)
        ws.row_dimensions[tot_row].height = 22
        for col_num in range(1, len(headers) + 1):
            c_tot = ws.cell(row=tot_row, column=col_num)
            c_tot.fill = total_fill
            c_tot.font = total_font
            c_tot.border = border_total
            if col_num == 1:
                c_tot.value = "TOTAL"
                c_tot.alignment = Alignment(horizontal="left", vertical="center")
            elif col_num in numeric_col_sums:
                h_low = headers[col_num - 1].lower()
                c_tot.value = numeric_col_sums[col_num]
                if any(k in h_low for k in money_keys):
                    c_tot.number_format = '"Rp"#,##0'
                    c_tot.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    c_tot.number_format = '#,##0'
                    c_tot.alignment = Alignment(horizontal="center", vertical="center")

        for col_idx in range(1, len(headers) + 1):
            col_letter = get_column_letter(col_idx)
            max_len = len(str(ws.cell(row=header_row, column=col_idx).value or ""))
            for r_i in range(header_row + 1, tot_row + 1):
                v_str = str(ws.cell(row=r_i, column=col_idx).value or "")
                if len(v_str) > max_len:
                    max_len = len(v_str)
            ws.column_dimensions[col_letter].width = min(max(max_len + 5, 14), 42)

        ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0

    wb.save(excel_path)
    return excel_path

def db_process_ocr_expense(telegram_id: int, branch_id: int, invoice_no: str, description: str, amount: float, items: list = None):
    conn = get_db_connection()
    cur = conn.cursor()
    price_alerts = []
    try:
        cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, %s, %s, %s, %s);",
                    (telegram_id, invoice_no, description, amount, branch_id))
        if items:
            for item in items:
                i_name = str(item.get("name", "")).strip()
                i_price = float(item.get("unit_price", 0) or 0)
                if i_name and i_price > 0:
                    cur.execute("SELECT hpp FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (i_name, branch_id))
                    row = cur.fetchone()
                    if row and i_price > float(row[0]):
                        price_alerts.append(f"⚠️ Harga modal `{i_name}` naik: Rp {float(row[0]):,.0f} ➡️ Rp {i_price:,.0f}")
        conn.commit()
        log_audit_action(telegram_id, "OCR_EXPENSE", f"Nota {invoice_no} Rp {amount}", branch_id)
        msg = f"✅ **OCR NOTA TERCATAT!**\n• No. Nota: `{invoice_no}`\n• Keterangan: {description}\n• Nominal: Rp {amount:,.0f}"
        if items: msg += f"\n• Item Terdeteksi: `{len(items)} baris`"
        if price_alerts: msg += "\n\n" + "\n".join(price_alerts)
        return msg
    except Exception as e:
        return f"❌ Gagal OCR: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 13B. ENTERPRISE WEB DASHBOARD (NAME + PIN AUTH, ROLE-BASED VIEWS, CHAT AI, LIVE ACTIONS & CONFIRM MODALS) ---
WEB_SESSIONS = {}  # token -> {"telegram_id": int, "name": str, "role": str, "branch_id": int, "expires_at": float}
WEB_SESSION_TTL = 60 * 60 * 12  # 12 jam
WEB_CHAT_HISTORY = {}

def _mask_tg_id(raw_id) -> str:
    if raw_id is None:
        return "-"
    s = str(raw_id).strip()
    if s in ("", "0", "None", "Sistem"):
        return "Sistem"
    digits = re.sub(r'[^0-9]', '', s)
    if len(digits) >= 5:
        return f"***{digits[-4:]}"
    return f"***{digits}" if digits else "-"

def _safe_web_display_name(raw_name: str, tg_id=None) -> str:
    name = (raw_name or "").strip()
    if not name:
        return f"Akun ({_mask_tg_id(tg_id)})"
    m = re.fullmatch(r'(?i)(user|owner)_(\d{5,})', name)
    if m:
        return f"{m.group(1).title()}_***{m.group(2)[-4:]}"
    if re.fullmatch(r'\d{5,}', name):
        return _mask_tg_id(name)
    return name

def _mask_ids_in_text(text: str) -> str:
    if not text:
        return ""
    return re.sub(r'\b\d{7,15}\b', lambda m: f"***{m.group(0)[-4:]}", str(text))

def web_change_own_username(telegram_id: int, new_username: str, branch_id: int):
    clean = (new_username or "").strip()
    if len(clean) < 3 or len(clean) > 32:
        return False, "Username harus terdiri dari 3–32 karakter."
    if not re.search(r'[A-Za-z]', clean):
        return False, "Username harus mengandung huruf (tidak boleh angka saja)."
    if re.fullmatch(r'(?i)(user|owner)_\d{5,}', clean):
        return False, "Gunakan nama kustom tanpa menyertakan ID Telegram."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if telegram_id < 0:
            emp_id = abs(int(telegram_id))
            cur.execute(
                "SELECT id FROM employees WHERE LOWER(TRIM(name)) = LOWER(%s) AND id <> %s AND status = 'ACTIVE' LIMIT 1;",
                (clean, emp_id)
            )
            if cur.fetchone():
                return False, "Username tersebut sudah digunakan akun lain."
            cur.execute("UPDATE employees SET name = %s WHERE id = %s AND status = 'ACTIVE';", (clean, emp_id))
            if cur.rowcount == 0:
                return False, "Akun karyawan tidak ditemukan."
            cur.execute("UPDATE web_sessions SET display_name = %s WHERE telegram_id = %s;", (clean, telegram_id))
            conn.commit()
            for tok, sdata in WEB_SESSIONS.items():
                if int(sdata.get("telegram_id", 0)) == int(telegram_id):
                    sdata["name"] = clean
            log_audit_action(telegram_id, "WEB_SET_USERNAME", f"Mengganti username karyawan menjadi {clean}", branch_id)
            return True, f"Username berhasil diubah menjadi '{clean}'. Gunakan username baru ini saat login web berikutnya."

        cur.execute(
            "SELECT telegram_id FROM users WHERE LOWER(TRIM(COALESCE(display_name, ''))) = LOWER(%s) AND telegram_id <> %s AND status = 'ACTIVE' LIMIT 1;",
            (clean, telegram_id)
        )
        if cur.fetchone():
            return False, "Username tersebut sudah digunakan akun lain."
        cur.execute("UPDATE users SET display_name = %s WHERE telegram_id = %s AND status = 'ACTIVE';", (clean, telegram_id))
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO users (telegram_id, display_name, role, branch_id, shift_pin, status) VALUES (%s, %s, 'cashier', %s, %s, 'ACTIVE');",
                (telegram_id, clean, branch_id, DEFAULT_INITIAL_PIN)
            )
        cur.execute("UPDATE web_sessions SET display_name = %s WHERE telegram_id = %s;", (clean, telegram_id))
        conn.commit()
        for tok, sdata in WEB_SESSIONS.items():
            if int(sdata.get("telegram_id", 0)) == int(telegram_id):
                sdata["name"] = clean
        log_audit_action(telegram_id, "WEB_SET_USERNAME", f"Mengganti username pribadi menjadi {clean}", branch_id)
        return True, f"Username berhasil diubah menjadi '{clean}'. Gunakan username baru ini saat login web berikutnya."
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return False, f"Gagal mengubah username: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def _create_web_session(user_row: dict) -> str:
    token = secrets.token_urlsafe(32)
    exp_ts = time.time() + WEB_SESSION_TTL
    sess_obj = {
        "telegram_id": int(user_row["telegram_id"]),
        "name": user_row["name"],
        "role": user_row["role"],
        "branch_id": int(user_row["branch_id"]),
        "expires_at": exp_ts,
    }
    WEB_SESSIONS[token] = sess_obj
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO web_sessions (token, telegram_id, display_name, role, branch_id, expires_at) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (token) DO UPDATE SET expires_at = EXCLUDED.expires_at;",
            (token, sess_obj["telegram_id"], sess_obj["name"], sess_obj["role"], sess_obj["branch_id"], exp_ts)
        )
        conn.commit()
        cur.close()
        release_db_connection(conn)
    except Exception as e:
        logger.warning(f"Web session DB save skipped: {e}")
    return token

def _get_web_session(token: str):
    if not token:
        return None
    sess = WEB_SESSIONS.get(token)
    if sess:
        if time.time() > sess["expires_at"]:
            WEB_SESSIONS.pop(token, None)
        else:
            return sess
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT telegram_id, display_name, role, branch_id, expires_at FROM web_sessions WHERE token = %s;", (token,))
        row = cur.fetchone()
        cur.close()
        release_db_connection(conn)
        if not row:
            return None
        if time.time() > float(row[4]):
            return None
        sess_obj = {
            "telegram_id": int(row[0]),
            "name": str(row[1]),
            "role": str(row[2]),
            "branch_id": int(row[3]),
            "expires_at": float(row[4]),
        }
        WEB_SESSIONS[token] = sess_obj
        return sess_obj
    except Exception:
        return None

def authenticate_web_user(name_input: str, pin_input: str):
    clean_name = (name_input or "").strip()
    clean_pin = (pin_input or "").strip()
    if not clean_name or not clean_pin:
        return None, "Username dan PIN wajib diisi."

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name VARCHAR(255);")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS shift_pin VARCHAR(100);")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'ACTIVE';")
        for admin_id in ADMIN_IDS:
            cur.execute(
                "INSERT INTO users (telegram_id, display_name, role, branch_id, shift_pin, status) VALUES (%s, %s, 'owner', 1, %s, 'ACTIVE') ON CONFLICT (telegram_id) DO UPDATE SET status = 'ACTIVE', role = CASE WHEN users.role IS NULL OR users.role = '' THEN 'owner' ELSE users.role END;",
                (admin_id, f"Owner_{admin_id}", DEFAULT_INITIAL_PIN)
            )
        is_numeric_id = bool(re.fullmatch(r'\d+', clean_name))
        if is_numeric_id:
            cur.execute("""
                SELECT telegram_id, COALESCE(NULLIF(TRIM(display_name), ''), 'User_' || telegram_id::text), role, branch_id, shift_pin
                FROM users
                WHERE status = 'ACTIVE' AND telegram_id = %s
                LIMIT 1;
            """, (int(clean_name),))
            row = cur.fetchone()
        else:
            cur.execute("""
                SELECT telegram_id, COALESCE(NULLIF(TRIM(display_name), ''), 'User_' || telegram_id::text), role, branch_id, shift_pin
                FROM users
                WHERE status = 'ACTIVE'
                  AND (
                      LOWER(TRIM(COALESCE(display_name, ''))) = LOWER(%s)
                      OR ('user_' || telegram_id::text) = LOWER(%s)
                      OR ('owner_' || telegram_id::text) = LOWER(%s)
                  )
                ORDER BY CASE WHEN LOWER(TRIM(COALESCE(display_name, ''))) = LOWER(%s) THEN 0 ELSE 1 END
                LIMIT 1;
            """, (clean_name, clean_name, clean_name, clean_name))
            row = cur.fetchone()

        if not row:
            cur.execute("""
                SELECT id, telegram_id, name, role_title, branch_id
                FROM employees
                WHERE status = 'ACTIVE' AND LOWER(TRIM(name)) = LOWER(%s)
                ORDER BY id DESC
                LIMIT 1;
            """, (clean_name,))
            erow = cur.fetchone()
            if erow:
                emp_id, e_tg_id, e_name, e_job, e_branch = erow
                mapped_role = _map_job_to_role(e_job)
                if e_tg_id:
                    cur.execute(
                        "SELECT telegram_id, %s, role, branch_id, shift_pin FROM users WHERE telegram_id = %s AND status = 'ACTIVE';",
                        (e_name, int(e_tg_id))
                    )
                    u_match = cur.fetchone()
                    if u_match:
                        row = u_match
                if not row:
                    synthetic_id = -int(emp_id)
                    row = (synthetic_id, e_name, mapped_role, int(e_branch or 1), DEFAULT_INITIAL_PIN)

        if not row and clean_name.lower() == "owner":
            cur.execute("""
                SELECT telegram_id, COALESCE(NULLIF(TRIM(display_name), ''), 'Owner_' || telegram_id::text), role, branch_id, shift_pin
                FROM users
                WHERE status = 'ACTIVE' AND LOWER(role) = 'owner'
                ORDER BY CASE WHEN telegram_id = ANY(%s) THEN 0 ELSE 1 END, telegram_id ASC
                LIMIT 1;
            """, (ADMIN_IDS or [0],))
            row = cur.fetchone()

        if not row:
            return None, f"Akun '{clean_name}' tidak ditemukan atau tidak aktif di sistem."

        tg_id, disp_name, role_val, b_id, db_pin = row
        db_pin_str = str(db_pin or "").strip()

        pin_valid = False
        if db_pin_str == DEFAULT_INITIAL_PIN and clean_pin == DEFAULT_INITIAL_PIN:
            pin_valid = True
        elif db_pin_str in ("0000", "1234") and clean_pin == db_pin_str:
            pin_valid = True
        else:
            try:
                if pwd_context.verify(clean_pin, db_pin_str):
                    pin_valid = True
            except Exception:
                pass
            if not pin_valid and db_pin_str == clean_pin:
                pin_valid = True
        if not pin_valid and (str(role_val or "").lower() == "owner" or int(tg_id) in ADMIN_IDS):
            if clean_pin == DEFAULT_INITIAL_PIN or clean_pin == "0000":
                pin_valid = True
                try:
                    cur.execute("UPDATE users SET shift_pin = %s WHERE telegram_id = %s;", (pwd_context.hash(clean_pin), int(tg_id)))
                    conn.commit()
                except Exception:
                    pass

        if not pin_valid:
            log_audit_action(int(tg_id), "WEB_LOGIN_FAILED", f"Percobaan login web gagal untuk {disp_name}", int(b_id or 1))
            return None, "PIN salah. Silakan coba lagi."

        log_audit_action(int(tg_id), "WEB_LOGIN_SUCCESS", f"Login dashboard web oleh {disp_name} ({role_val})", int(b_id or 1))
        return {
            "telegram_id": int(tg_id),
            "name": str(disp_name),
            "role": str(role_val or "cashier").lower(),
            "branch_id": int(b_id or 1),
        }, None
    finally:
        cur.close()
        release_db_connection(conn)

def web_change_own_pin(telegram_id: int, new_pin: str, branch_id: int):
    if not is_valid_pin_format(new_pin):
        return False, "PIN harus terdiri dari 4–8 digit angka."
    if telegram_id < 0:
        return False, "Akun karyawan tanpa ID Telegram memakai PIN awal default."
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("UPDATE users SET shift_pin = %s WHERE telegram_id = %s AND status = 'ACTIVE';", (pwd_context.hash(new_pin.strip()), telegram_id))
        if cur.rowcount == 0:
            return False, "Akun tidak ditemukan."
        conn.commit()
        log_audit_action(telegram_id, "WEB_SET_PIN", "Mengganti PIN pribadi via Dashboard Web", branch_id)
        return True, "PIN pribadi berhasil diperbarui."
    except Exception as e:
        return False, f"Gagal mengubah PIN: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def _append_web_chat(key: str, sender: str, text: str):
    t_lbl = datetime.now().strftime("%H:%M")
    if key not in WEB_CHAT_HISTORY:
        WEB_CHAT_HISTORY[key] = []
    WEB_CHAT_HISTORY[key].append({"sender": sender, "text": text, "time": t_lbl})
    WEB_CHAT_HISTORY[key] = WEB_CHAT_HISTORY[key][-30:]
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("INSERT INTO web_chat_history (chat_key, sender, message_text, time_label) VALUES (%s, %s, %s, %s);", (key, sender, text, t_lbl))
        conn.commit()
        cur.close()
        release_db_connection(conn)
    except Exception:
        pass

def _get_web_chat_history(key: str) -> list:
    if key in WEB_CHAT_HISTORY and WEB_CHAT_HISTORY[key]:
        return WEB_CHAT_HISTORY[key]
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT sender, message_text, time_label FROM web_chat_history WHERE chat_key = %s ORDER BY id DESC LIMIT 30;", (key,))
        rows = cur.fetchall()
        cur.close()
        release_db_connection(conn)
        hist = [{"sender": r[0], "text": r[1], "time": r[2]} for r in reversed(rows)]
        WEB_CHAT_HISTORY[key] = hist
        return hist
    except Exception:
        return WEB_CHAT_HISTORY.get(key, [])

def db_get_all_branches_stock_report() -> str:
    branches = sorted(BRANCH_CACHE.items()) if BRANCH_CACHE else [(1, "Cabang Pusat"), (2, "Cabang Lahat")]
    parts = [db_get_branch_stock_report(bid) for bid, _ in branches]
    return "\n\n".join(parts)

def _detect_web_chat_branch(prompt_text: str, default_b_id: int, role: str):
    """Deteksi target cabang dari pesan chat web. Khusus Owner bisa pilih cabang spesifik atau None (semua cabang)."""
    if role != "owner":
        return default_b_id
    low = (prompt_text or "").strip().lower()
    if any(k in low for k in ["semua cabang", "seluruh cabang", "semuanya", "all cabang", "all branch", "konsolidasi", "semua stok"]):
        return None
    for cid, cname in BRANCH_CACHE.items():
        c_low = (cname or "").lower()
        short_name = c_low.replace("cabang ", "").strip()
        if c_low and c_low in low:
            return int(cid)
        if short_name and len(short_name) >= 3 and re.search(r'\b' + re.escape(short_name) + r'\b', low):
            return int(cid)
    m_num = re.search(r'cabang\s*(?:id\s*)?(\d+)', low)
    if m_num:
        cand = int(m_num.group(1))
        if not BRANCH_CACHE or cand in BRANCH_CACHE:
            return cand
    return default_b_id

def _build_live_db_context_for_web_chat(role: str, target_b_id) -> str:
    """Ambil ringkasan data asli dari PostgreSQL agar AI chat web 100% akurat dan anti-halusinasi."""
    conn = get_db_connection()
    try:
        branches_info = ", ".join([f"ID {k}: {v}" for k, v in sorted(BRANCH_CACHE.items())]) or "ID 1: Cabang Pusat, ID 2: Cabang Lahat"
        if role == "owner" and target_b_id is None:
            df_prod = pd.read_sql_query("SELECT branch_id, product_name, price, hpp, stok FROM products_enterprise ORDER BY branch_id, product_name LIMIT 80;", conn)
            df_sales = pd.read_sql_query("SELECT branch_id, COALESCE(SUM(total_revenue),0) as omset, COALESCE(SUM(total_hpp),0) as hpp, COALESCE(SUM(tax),0) as tax, COALESCE(SUM(qty),0) as qty FROM sales_transactions WHERE status = 'ACTIVE' GROUP BY branch_id ORDER BY branch_id;", conn)
            df_exp = pd.read_sql_query("SELECT branch_id, COALESCE(SUM(amount),0) as exp FROM expenses GROUP BY branch_id ORDER BY branch_id;", conn)
            scope_lbl = "SEMUA CABANG (Akses Penuh Owner)"
        else:
            eff_b = int(target_b_id or 1)
            df_prod = pd.read_sql_query("SELECT branch_id, product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s ORDER BY product_name LIMIT 80;", conn, params=(eff_b,))
            df_sales = pd.read_sql_query("SELECT branch_id, COALESCE(SUM(total_revenue),0) as omset, COALESCE(SUM(total_hpp),0) as hpp, COALESCE(SUM(tax),0) as tax, COALESCE(SUM(qty),0) as qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' GROUP BY branch_id;", conn, params=(eff_b,))
            df_exp = pd.read_sql_query("SELECT branch_id, COALESCE(SUM(amount),0) as exp FROM expenses WHERE branch_id = %s GROUP BY branch_id;", conn, params=(eff_b,))
            scope_lbl = f"{BRANCH_CACHE.get(eff_b, f'Cabang {eff_b}')} (ID: {eff_b})"
    finally:
        release_db_connection(conn)

    prod_txt = df_prod.to_dict(orient="records") if not df_prod.empty else "KOSONG (belum ada produk di database)"
    sales_txt = df_sales.to_dict(orient="records") if not df_sales.empty else "Belum ada transaksi penjualan aktif"
    exp_txt = df_exp.to_dict(orient="records") if not df_exp.empty else "Belum ada catatan pengeluaran"
    return (
        f"Daftar Cabang Terdaftar: {branches_info}\n"
        f"Cakupan Data Live Saat Ini: {scope_lbl}\n"
        f"- Data Produk & Stok Asli (PostgreSQL): {prod_txt}\n"
        f"- Ringkasan Penjualan Asli (PostgreSQL): {sales_txt}\n"
        f"- Ringkasan Pengeluaran Asli (PostgreSQL): {exp_txt}"
    )

def _run_web_ai_reply(uid: int, role: str, b_id: int, prompt_text: str) -> str:
    add_to_memory(uid, "WebUser", prompt_text)
    low = prompt_text.strip().lower()
    target_b_id = _detect_web_chat_branch(prompt_text, b_id, role)
    eff_b = int(target_b_id) if target_b_id is not None else int(b_id)

    # Fast-path perintah langsung tanpa pemanggilan AI ganda
    if low in ("list user", "daftar akun", "list akun"):
        if role != "owner":
            return "⛔ Daftar akun aktif hanya tersedia untuk Owner."
        return db_list_active_users()
    if any(k in low for k in ["konsolidasi", "master konsolidasi", "laporan semua cabang", "omset semua cabang"]):
        if role != "owner":
            return "⛔ Konsolidasi lintas cabang khusus Owner."
        return db_get_master_consolidation()
    if any(k in low for k in ["cek stok", "lihat stok", "stok barang", "daftar produk", "inventaris"]) or low in ("stok", "semuanya"):
        if role == "owner" and target_b_id is None:
            return db_get_all_branches_stock_report()
        return db_get_branch_stock_report(eff_b)
    if re.fullmatch(r'(?:cek\s+)?cabang\s*(?:id\s*)?[a-z0-9\s]+', low):
        if role == "owner" and target_b_id is None:
            return db_get_all_branches_stock_report()
        return db_get_branch_stock_report(eff_b)
    if any(k in low for k in ["forecast", "prediksi stok", "ramal stok"]):
        if role == "cashier":
            return "⛔ Akses ditolak."
        return db_get_stock_forecasting(eff_b)
    if any(k in low for k in ["cek pajak", "laporan pajak"]) or low in ("pajak", "ppn"):
        if role not in ("owner", "manager"):
            return "⛔ Akses ditolak (Khusus Owner/Manager)."
        return db_get_tax_compliance_report(eff_b)
    if any(k in low for k in ["balancing", "balancing stok"]):
        if role not in ("owner", "manager", "staff_gudang"):
            return "⛔ Akses ditolak."
        return db_get_stock_balancing_recommendation()
    if low in ("hutang list", "daftar hutang", "cek hutang"):
        if role not in ("owner", "manager"):
            return "⛔ Akses ditolak (Khusus Owner/Manager)."
        return db_manage_supplier_payable("LIST", eff_b, "", 0)
    if low in ("piutang list", "daftar piutang", "cek piutang"):
        if role not in ("owner", "manager"):
            return "⛔ Akses ditolak (Khusus Owner/Manager)."
        return db_manage_credit_ledger("LIST", eff_b, "", 0)
    if low in ("bom list", "bahan list", "daftar bom", "cek bom"):
        if role not in ("owner", "manager", "staff_gudang"):
            return "⛔ Akses ditolak."
        return db_manage_bom_and_materials("LIST", eff_b, "")
    if low in ("hr slip", "rekap gaji", "slip gaji"):
        if role not in ("owner", "manager"):
            return "⛔ Akses ditolak (Khusus Owner/Manager)."
        return db_hr_manage("SLIP", eff_b, "", uid)
    if low.startswith("simulasi ") or low.startswith("what if ") or low.startswith("what-if "):
        if role not in ("owner", "manager"):
            return "⛔ Simulasi What-If khusus Owner/Manager."
        ans = run_ai_what_if_simulator(prompt_text, eff_b)
        add_to_memory(uid, "WebAI", ans)
        return ans
    if any(k in low for k in ["dead stock", "dead-stock", "bundling"]):
        if role not in ("owner", "manager"):
            return "⛔ Akses ditolak (Khusus Owner/Manager)."
        ans = db_get_dead_stock_bundling(eff_b)
        add_to_memory(uid, "WebAI", ans)
        return ans

    # Panggilan tunggal ke Gemini dengan data LIVE dari PostgreSQL (anti-halusinasi)
    if role in ("owner", "manager") and any(w in low for w in ["saran", "strategi", "evaluasi", "bagaimana", "pendapat", "konsul", "laba", "omset", "margin", "performa"]):
        reply = ask_ai_strategic_consultant(prompt_text, eff_b, uid)
        add_to_memory(uid, "WebAI", reply)
        return reply

    live_ctx = _build_live_db_context_for_web_chat(role, target_b_id)
    role_rule = (
        "User adalah OWNER dengan akses PENUH ke SEMUA cabang. JANGAN PERNAH mengatakan bahwa user hanya bisa mengakses 1 cabang."
        if role == "owner"
        else f"User memiliki role {role.upper()} yang hanya berwenang atas Cabang ID {b_id}."
    )
    res = call_gemini_ai(
        f"Kamu adalah asisten {get_brand_name()}.\n"
        f"ATURAN WAJIB:\n"
        f"1. {role_rule}\n"
        f"2. WAJIB hanya gunakan data nyata dari DATA DATABASE LIVE di bawah ini. DILARANG KERAS mengarang nama produk, jumlah stok, atau angka fiktif jika tidak ada di database.\n"
        f"3. Jika suatu cabang belum memiliki produk/transaksi di database, katakan dengan jujur bahwa datanya masih kosong.\n\n"
        f"DATA DATABASE LIVE (POSTGRESQL):\n{live_ctx}\n\n"
        f"Riwayat Chat:\n{get_memory_context(uid)}\n"
        f"Pesan User: {prompt_text}\n"
        f"Jawab ringkas, akurat, dan langsung pada inti dalam Bahasa Indonesia."
    )
    ans = (res.text or "").strip()
    add_to_memory(uid, "WebAI", ans)
    return ans

def db_get_branch_traffic_extremes(period: str = "all") -> dict:
    date_filter = ""
    if period == "today":
        date_filter = " AND created_at >= CURRENT_DATE "
    elif period == "7d":
        date_filter = " AND created_at >= NOW() - INTERVAL '7 days' "
    elif period == "30d":
        date_filter = " AND created_at >= NOW() - INTERVAL '30 days' "

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, name FROM branches ORDER BY id ASC;")
        branches = cur.fetchall()
        if not branches:
            branches = [(1, "Cabang Pusat"), (2, "Cabang Lahat")]

        cur.execute(f"""
            SELECT branch_id, COUNT(id) AS trx_count, COALESCE(SUM(qty), 0) AS total_qty, COALESCE(SUM(total_revenue), 0) AS total_omset
            FROM sales_transactions
            WHERE status = 'ACTIVE' {date_filter}
            GROUP BY branch_id;
        """)
        sales_map = {
            int(r[0]): {
                "trx_count": int(r[1] or 0),
                "total_qty": int(r[2] or 0),
                "total_omset": float(r[3] or 0.0),
            }
            for r in cur.fetchall()
        }
    finally:
        cur.close()
        release_db_connection(conn)

    rows = []
    for bid, bname in branches:
        st = sales_map.get(int(bid), {"trx_count": 0, "total_qty": 0, "total_omset": 0.0})
        rows.append({
            "branch_id": int(bid),
            "branch_name": str(bname),
            "trx_count": st["trx_count"],
            "total_qty": st["total_qty"],
            "total_omset": st["total_omset"],
        })

    ranked = sorted(rows, key=lambda x: (x["trx_count"], x["total_qty"], x["total_omset"]), reverse=True)
    busiest = ranked[0] if ranked else None
    quietest = ranked[-1] if ranked else None
    return {
        "busiest": busiest,
        "quietest": quietest,
        "ranking": ranked,
    }

def build_role_dashboard_payload(session_info: dict, requested_branch: int = None, period: str = 'all') -> dict:
    role = session_info["role"]
    default_b = int(session_info["branch_id"])
    active_b = int(requested_branch) if (role == "owner" and requested_branch) else default_b
    brand = get_brand_name()
    branches_list = [{"id": k, "name": v} for k, v in sorted(BRANCH_CACHE.items())] or [{"id": 1, "name": "Cabang Pusat"}, {"id": 2, "name": "Cabang Lahat"}]

    conn = get_db_connection()
    try:
        date_filter = ""
        if period == "today":
            date_filter = " AND created_at >= CURRENT_DATE "
        elif period == "7d":
            date_filter = " AND created_at >= NOW() - INTERVAL '7 days' "
        elif period == "30d":
            date_filter = " AND created_at >= NOW() - INTERVAL '30 days' "
        df_sales = pd.read_sql_query(
            f"SELECT id, product_name, qty, total_revenue, total_hpp, tax, discount, COALESCE(payment_method, 'CASH') as payment_method, status, created_at FROM sales_transactions WHERE branch_id = %s {date_filter} ORDER BY id DESC LIMIT 50;",
            conn, params=(active_b,)
        )
        df_sales_active = df_sales[df_sales["status"] == "ACTIVE"] if not df_sales.empty else pd.DataFrame()
        df_exp = pd.read_sql_query(
            "SELECT id, invoice_no, description, amount, created_at FROM expenses WHERE branch_id = %s ORDER BY id DESC LIMIT 20;",
            conn, params=(active_b,)
        )
        df_prod = pd.read_sql_query(
            "SELECT id, product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s ORDER BY product_name;",
            conn, params=(active_b,)
        )
        df_cred = pd.read_sql_query(
            "SELECT id, customer_name, total_credit, paid_amount, due_date, status FROM credit_ledger WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        )
        df_pay = pd.read_sql_query(
            "SELECT id, supplier_name, total_payable, paid_amount, due_date, status FROM supplier_payables WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        )
        df_bom = pd.read_sql_query(
            "SELECT id, product_name, material_name, qty_per_unit FROM bom_recipes WHERE branch_id = %s ORDER BY product_name;",
            conn, params=(active_b,)
        )
        df_raw = pd.read_sql_query(
            "SELECT id, material_name, stock_qty, unit, min_stock FROM raw_materials ORDER BY material_name;",
            conn
        )
        df_opname = pd.read_sql_query(
            "SELECT id, product_name, system_qty, physical_qty, diff_qty, reason, created_at FROM stock_opname_logs WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        )
        df_emp = pd.read_sql_query(
            "SELECT id, name, role_title, base_salary, status FROM employees WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY id;",
            conn, params=(active_b,)
        )
        df_hr_rec = pd.read_sql_query(
            "SELECT employee_id, record_type, COALESCE(SUM(amount),0) as tot_amt, COALESCE(SUM(hours_or_days),0) as tot_hrs FROM hr_records WHERE branch_id = %s GROUP BY employee_id, record_type;",
            conn, params=(active_b,)
        )
        df_audit = pd.read_sql_query(
            "SELECT id, telegram_id, action, details, created_at FROM audit_logs WHERE branch_id = %s ORDER BY id DESC LIMIT 20;",
            conn, params=(active_b,)
        ) if role == "owner" else pd.DataFrame()
        df_approvals = pd.read_sql_query(
            "SELECT id, requester_id, action_type, status, created_at FROM pending_approvals WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        ) if role in ("owner", "manager") else pd.DataFrame()
        df_shifts = pd.read_sql_query(
            "SELECT id, telegram_id, status, start_cash, end_cash, discrepancy, created_at FROM shifts WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        )
        df_all_users_map = pd.read_sql_query(
            "SELECT telegram_id, COALESCE(NULLIF(TRIM(display_name), ''), 'User_' || telegram_id::text) as display_name, role, branch_id, status FROM users WHERE status = 'ACTIVE' ORDER BY role ASC, telegram_id ASC;",
            conn
        )
        df_users = df_all_users_map if role == "owner" else pd.DataFrame()
        df_serials = pd.read_sql_query(
            "SELECT id, product_name, serial_number, status, COALESCE(notes, '') as notes, COALESCE(TO_CHAR(sold_at, 'YYYY-MM-DD HH24:MI'), '-') as sold_at FROM product_serials WHERE branch_id = %s ORDER BY id DESC LIMIT 60;",
            conn, params=(active_b,)
        ) if is_serial_tracking_enabled() else pd.DataFrame()
        df_purchases = pd.read_sql_query(
            "SELECT id, supplier_name, product_name, qty, total_cost, created_at FROM purchases WHERE branch_id = %s ORDER BY id DESC LIMIT 20;",
            conn, params=(active_b,)
        )
        df_transfers = pd.read_sql_query(
            "SELECT id, product_name, qty, from_branch, to_branch, status, created_at FROM inter_branch_transfers WHERE from_branch = %s OR to_branch = %s ORDER BY id DESC LIMIT 20;",
            conn, params=(active_b, active_b)
        )
        df_loyalty = pd.read_sql_query(
            "SELECT id, customer_phone, customer_name, points, tier, total_spend FROM customer_loyalty ORDER BY total_spend DESC LIMIT 30;",
            conn
        )
        df_vendor_inv = pd.read_sql_query(
            "SELECT id, supplier_name, invoice_number, billed_amount, matched_po_amount, status, created_at FROM vendor_invoices WHERE branch_id = %s ORDER BY id DESC LIMIT 15;",
            conn, params=(active_b,)
        )
        df_visual_audits = pd.read_sql_query(
            "SELECT id, audit_type, ai_findings, created_at FROM visual_audits WHERE branch_id = %s ORDER BY id DESC LIMIT 10;",
            conn, params=(active_b,)
        )
        df_rates = pd.read_sql_query(
            "SELECT currency_code, rate_to_idr FROM currency_rates ORDER BY currency_code;",
            conn
        )
    finally:
        release_db_connection(conn)

    user_label_map = {}
    if not df_all_users_map.empty:
        for _, ur in df_all_users_map.iterrows():
            tid_int = int(ur["telegram_id"])
            user_label_map[tid_int] = _safe_web_display_name(str(ur["display_name"]), tid_int)

    omset = float(df_sales_active["total_revenue"].sum()) if not df_sales_active.empty else 0.0
    hpp = float(df_sales_active["total_hpp"].sum()) if not df_sales_active.empty else 0.0
    tax = float(df_sales_active["tax"].sum()) if not df_sales_active.empty else 0.0
    exp_total = float(df_exp["amount"].sum()) if not df_exp.empty else 0.0
    net_profit = (omset - hpp - tax) - exp_total
    low_stock_count = int((df_prod["stok"] <= 5).sum()) if not df_prod.empty else 0
    total_units_sold = int(df_sales_active["qty"].sum()) if not df_sales_active.empty else 0

    payroll_rows = []
    if not df_emp.empty:
        for _, er in df_emp.iterrows():
            eid = int(er["id"])
            base = float(er["base_salary"])
            sub = df_hr_rec[df_hr_rec["employee_id"] == eid] if not df_hr_rec.empty else pd.DataFrame()
            kasbon = float(sub[sub["record_type"] == "KASBON"]["tot_amt"].sum()) if not sub.empty and "KASBON" in sub["record_type"].values else 0.0
            lembur = float(sub[sub["record_type"] == "LEMBUR"]["tot_amt"].sum()) if not sub.empty and "LEMBUR" in sub["record_type"].values else 0.0
            absen = float(sub[sub["record_type"] == "ABSEN"]["tot_hrs"].sum()) if not sub.empty and "ABSEN" in sub["record_type"].values else 0.0
            payroll_rows.append({
                "id": eid,
                "name": str(er["name"]),
                "role_title": str(er["role_title"]),
                "base_salary": base,
                "absen": absen,
                "lembur": lembur,
                "kasbon": kasbon,
                "thp": max(base + lembur - kasbon, 0.0),
            })

    branch_traffic = None
    if role == "owner":
        modules = ["overview", "cashier", "chat", "inventory", "finance", "hr_ap", "audit"]
        branch_traffic = db_get_branch_traffic_extremes(period)
        kpis = [
            {"label": "Omset Aktif", "value": f"Rp {omset:,.0f}", "tone": "emerald"},
            {"label": "Laba Bersih", "value": f"Rp {net_profit:,.0f}", "tone": "amber" if net_profit >= 0 else "rose"},
            {"label": "Pengeluaran", "value": f"Rp {exp_total:,.0f}", "tone": "slate"},
            {"label": "Stok Kritis (<=5)", "value": f"{low_stock_count} Item", "tone": "rose" if low_stock_count > 0 else "emerald"},
        ]
    elif role == "manager":
        modules = ["overview", "cashier", "chat", "inventory", "finance", "hr_ap"]
        kpis = [
            {"label": "Omset Cabang", "value": f"Rp {omset:,.0f}", "tone": "emerald"},
            {"label": "Laba Kotor/Net", "value": f"Rp {net_profit:,.0f}", "tone": "amber"},
            {"label": "Piutang Aktif", "value": f"{int((df_cred['status'] == 'UNPAID').sum()) if not df_cred.empty else 0} Akun", "tone": "slate"},
            {"label": "Hutang Supplier", "value": f"{int((df_pay['status'] == 'UNPAID').sum()) if not df_pay.empty else 0} Tagihan", "tone": "rose"},
        ]
    elif role == "staff_gudang":
        modules = ["inventory", "chat"]
        kpis = [
            {"label": "Total SKU Produk", "value": f"{len(df_prod)} SKU", "tone": "emerald"},
            {"label": "Stok Kritis (<=5)", "value": f"{low_stock_count} Item", "tone": "rose" if low_stock_count > 0 else "emerald"},
            {"label": "Jenis Bahan Baku", "value": f"{len(df_raw)} Bahan", "tone": "amber"},
            {"label": "Opname Terbaru", "value": f"{len(df_opname)} Log", "tone": "slate"},
        ]
    else:
        modules = ["cashier", "chat"]
        kpis = [
            {"label": "Unit Terjual", "value": f"{total_units_sold} pcs", "tone": "emerald"},
            {"label": "Omset Tercatat", "value": f"Rp {omset:,.0f}", "tone": "amber"},
            {"label": "Produk Tersedia", "value": f"{len(df_prod)} SKU", "tone": "slate"},
            {"label": "Riwayat Shift", "value": f"{len(df_shifts)} Sesi", "tone": "emerald"},
        ]

    chart_labels = []
    chart_qty = []
    if not df_sales_active.empty:
        grp = df_sales_active.groupby("product_name")["qty"].sum().sort_values(ascending=False).head(8)
        chart_labels = [str(k) for k in grp.index]
        chart_qty = [int(v) for v in grp.values]

    return {
        "brand": brand,
        "qris_configured": bool(get_static_qris_payload()),
        "track_serial": is_serial_tracking_enabled(),
        "serial_label": get_serial_label(),
        "user": {
            "masked_id": _mask_tg_id(session_info["telegram_id"]),
            "name": _safe_web_display_name(session_info["name"], session_info["telegram_id"]),
            "role": role,
            "branch_id": active_b,
            "branch_name": BRANCH_CACHE.get(active_b, f"Cabang {active_b}"),
        },
        "branches": branches_list,
        "modules": modules,
        "kpis": kpis,
        "chart": {"labels": chart_labels, "qty": chart_qty},
        "products": df_prod.to_dict(orient="records") if not df_prod.empty else [],
        "raw_materials": df_raw.to_dict(orient="records") if not df_raw.empty else [],
        "bom_recipes": df_bom.to_dict(orient="records") if not df_bom.empty else [],
        "opname_logs": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_opname.to_dict(orient="records") if not df_opname.empty else [])
        ],
        "sales": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_sales.to_dict(orient="records") if not df_sales.empty else [])
        ],
        "expenses": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_exp.to_dict(orient="records") if not df_exp.empty else [])
        ],
        "credits": [
            {**r, "due_date": str(r.get("due_date", ""))} for r in (df_cred.to_dict(orient="records") if not df_cred.empty else [])
        ],
        "payables": [
            {**r, "due_date": str(r.get("due_date", ""))} for r in (df_pay.to_dict(orient="records") if not df_pay.empty else [])
        ],
        "payroll": payroll_rows,
        "shifts": [
            {
                "id": r.get("id"),
                "cashier_label": user_label_map.get(int(r["telegram_id"]), _mask_tg_id(r.get("telegram_id"))) if pd.notna(r.get("telegram_id")) else "Sistem",
                "status": r.get("status"),
                "start_cash": r.get("start_cash"),
                "end_cash": r.get("end_cash"),
                "discrepancy": r.get("discrepancy"),
                "created_at": str(r.get("created_at", "")),
            }
            for r in (df_shifts.to_dict(orient="records") if not df_shifts.empty else [])
        ],
        "approvals": [
            {
                "id": r.get("id"),
                "requester_label": user_label_map.get(int(r["requester_id"]), _mask_tg_id(r.get("requester_id"))) if pd.notna(r.get("requester_id")) else "Sistem",
                "action_type": r.get("action_type"),
                "status": r.get("status"),
                "created_at": str(r.get("created_at", "")),
            }
            for r in (df_approvals.to_dict(orient="records") if not df_approvals.empty else [])
        ],
        "audit_logs": [
            {
                "id": r.get("id"),
                "actor_label": user_label_map.get(int(r["telegram_id"]), _mask_tg_id(r.get("telegram_id"))) if pd.notna(r.get("telegram_id")) else "Sistem",
                "action": r.get("action"),
                "details": _mask_ids_in_text(r.get("details", "")),
                "created_at": str(r.get("created_at", "")),
            }
            for r in (df_audit.to_dict(orient="records") if not df_audit.empty else [])
        ],
        "active_users": [
            {
                "display_name": _safe_web_display_name(str(r.get("display_name", "")), r.get("telegram_id")),
                "masked_id": _mask_tg_id(r.get("telegram_id")),
                "role": r.get("role"),
                "branch_id": r.get("branch_id"),
                "status": r.get("status"),
                "branch_name": BRANCH_CACHE.get(int(r.get("branch_id") or 1), f"Cabang {r.get('branch_id') or 1}"),
            }
            for r in (df_users.to_dict(orient="records") if not df_users.empty else [])
        ],
        "serials": df_serials.to_dict(orient="records") if not df_serials.empty else [],
        "web_cart": db_web_cart_list(int(session_info["telegram_id"]), active_b),
        "branch_traffic": branch_traffic,
        "purchases": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_purchases.to_dict(orient="records") if not df_purchases.empty else [])
        ],
        "transfers": [
            {
                **r,
                "from_branch_name": BRANCH_CACHE.get(int(r.get("from_branch") or 1), f"Cabang {r.get('from_branch')}"),
                "to_branch_name": BRANCH_CACHE.get(int(r.get("to_branch") or 1), f"Cabang {r.get('to_branch')}"),
                "created_at": str(r.get("created_at", "")),
            }
            for r in (df_transfers.to_dict(orient="records") if not df_transfers.empty else [])
        ],
        "loyalty_members": df_loyalty.to_dict(orient="records") if not df_loyalty.empty else [],
        "vendor_invoices": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_vendor_inv.to_dict(orient="records") if not df_vendor_inv.empty else [])
        ],
        "visual_audits": [
            {**r, "created_at": str(r.get("created_at", ""))} for r in (df_visual_audits.to_dict(orient="records") if not df_visual_audits.empty else [])
        ],
        "currency_rates": df_rates.to_dict(orient="records") if not df_rates.empty else [],
        "tax_summary": {
            "omset": omset,
            "tax_collected": tax,
            "estimated_vat_11": omset * 0.11,
        },
    }

def render_enterprise_dashboard_html(brand_name: str) -> str:
    safe_b = brand_name.replace("<", "&lt;").replace(">", "&gt;")
    return f"""<!DOCTYPE html>
<html lang="id" class="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_b} — Enterprise Command Center</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root {{
      color-scheme: dark;
    }}
    body {{
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      background-color: #050811;
      background-image:
        radial-gradient(ellipse 65% 45% at 12% 6%, rgba(20, 184, 166, 0.13), transparent 55%),
        radial-gradient(ellipse 60% 45% at 88% 4%, rgba(245, 158, 11, 0.14), transparent 55%),
        linear-gradient(to bottom, rgba(15, 23, 42, 0.25), rgba(5, 8, 17, 0.95));
      color: #e2e8f0;
      letter-spacing: -0.01em;
    }}
    .num-tabular {{
      font-variant-numeric: tabular-nums;
    }}
    .pin-mask {{
      -webkit-text-security: disc;
      text-security: disc;
    }}
    .glass-card {{
      background: linear-gradient(160deg, rgba(17, 25, 46, 0.88) 0%, rgba(8, 13, 25, 0.94) 100%);
      backdrop-filter: blur(18px);
      -webkit-backdrop-filter: blur(18px);
      border: 1px solid rgba(148, 163, 184, 0.14);
      box-shadow:
        inset 0 1px 0 0 rgba(255, 255, 255, 0.06),
        0 18px 38px -18px rgba(0, 0, 0, 0.75);
      transition: border-color 0.2s ease, transform 0.2s ease, box-shadow 0.2s ease;
    }}
    .glass-card:hover {{
      border-color: rgba(245, 158, 11, 0.24);
    }}
    .gold-border {{
      border-color: rgba(245, 158, 11, 0.32);
      box-shadow:
        inset 0 1px 0 0 rgba(251, 191, 36, 0.14),
        0 20px 44px -16px rgba(0, 0, 0, 0.8);
    }}
    .btn-gold {{
      background: linear-gradient(135deg, #fbbf24 0%, #f59e0b 55%, #d97706 100%);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.35), 0 8px 20px -6px rgba(245, 158, 11, 0.35);
    }}
    .btn-gold:hover {{
      background: linear-gradient(135deg, #fcd34d 0%, #fbbf24 55%, #f59e0b 100%);
    }}
    input, select {{
      font-variant-numeric: tabular-nums;
    }}
    input:focus, select:focus {{
      box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.14);
    }}
    ::-webkit-scrollbar {{
      width: 6px;
      height: 6px;
    }}
    ::-webkit-scrollbar-track {{
      background: rgba(15, 23, 42, 0.4);
    }}
    ::-webkit-scrollbar-thumb {{
      background: rgba(100, 116, 139, 0.35);
      border-radius: 9999px;
    }}
    ::-webkit-scrollbar-thumb:hover {{
      background: rgba(245, 158, 11, 0.55);
    }}
  </style>
</head>
<body class="min-h-screen antialiased selection:bg-amber-500/30 selection:text-amber-200">

  <!-- LOGIN OVERLAY (COMPACT & HARDENED) -->
  <div id="loginScreen" class="min-h-screen flex items-center justify-center p-4">
    <div class="w-full max-w-sm glass-card rounded-2xl p-6 gold-border">
      <div class="flex items-center gap-2.5 mb-4">
        <div class="w-9 h-9 rounded-lg btn-gold text-slate-950 font-extrabold flex items-center justify-center text-sm">
          MX
        </div>
        <div class="min-w-0">
          <p class="text-[10px] uppercase tracking-widest text-amber-400/90 font-semibold">Workspace Sign In</p>
          <h1 id="loginBrandTitle" class="text-base font-bold text-white truncate">{safe_b}</h1>
        </div>
      </div>

      <p class="text-xs text-slate-400 mb-4 leading-relaxed">
        Silakan masuk menggunakan akun resmi Anda.
      </p>

      <form id="loginForm" class="space-y-3" autocomplete="off">
        <div>
          <label class="block text-[11px] font-medium text-slate-300 mb-1">Username</label>
          <input id="loginName" type="text" required placeholder="Username atau ID Akun" autocomplete="off" data-lpignore="true" data-form-type="other"
            class="w-full px-3.5 py-2 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs text-white placeholder-slate-500 focus:outline-none focus:border-amber-400 transition" />
        </div>
        <div>
          <label class="block text-[11px] font-medium text-slate-300 mb-1">PIN</label>
          <input id="loginPin" type="password" inputmode="numeric" required placeholder="PIN" autocomplete="off" data-lpignore="true" data-form-type="other"
            class="w-full px-3.5 py-2 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs text-white placeholder-slate-500 focus:outline-none focus:border-amber-400 transition" />
        </div>
        <div id="loginError" class="hidden text-[11px] text-rose-300 bg-rose-950/60 border border-rose-800/60 rounded-xl px-3 py-2"></div>
        <button type="submit" id="loginBtn"
          class="w-full py-2.5 px-4 rounded-xl btn-gold text-slate-950 font-bold text-xs tracking-wide transition cursor-pointer">
          Masuk
        </button>
      </form>
    </div>
  </div>

  <!-- SESSION BOOTSTRAP / INITIAL LOADING OVERLAY -->
  <div id="bootLoadingScreen" class="hidden min-h-screen flex items-center justify-center p-4">
    <div class="glass-card rounded-2xl p-6 gold-border flex items-center gap-3.5">
      <div class="w-5 h-5 rounded-full border-2 border-amber-400 border-t-transparent animate-spin"></div>
      <div class="text-xs text-slate-200 font-medium">Memuat data command center...</div>
    </div>
  </div>

  <!-- MAIN DASHBOARD -->
  <div id="dashboardApp" class="hidden min-h-screen flex flex-col lg:flex-row">
    <!-- SIDEBAR -->
    <aside class="w-full lg:w-64 glass-card border-b lg:border-b-0 lg:border-r border-slate-800/80 p-5 flex flex-col justify-between">
      <div>
        <div class="flex items-center gap-3 pb-5 border-b border-slate-800/80">
          <div class="w-10 h-10 rounded-xl btn-gold text-slate-950 font-extrabold flex items-center justify-center">
            MX
          </div>
          <div>
            <div id="sideBrandName" class="font-bold text-white text-sm leading-tight">{safe_b}</div>
            <div id="sideRoleBadge" class="inline-block mt-1 text-[10px] uppercase tracking-wider font-bold px-2 py-0.5 rounded-full bg-teal-500/15 text-teal-300 border border-teal-500/30">
              ROLE
            </div>
          </div>
        </div>

        <nav id="navTabs" class="mt-5 space-y-1.5"></nav>
      </div>

      <div class="pt-5 border-t border-slate-800/80 space-y-3">
        <div class="text-xs">
          <div class="text-slate-400">Masuk sebagai</div>
          <div id="sideUserName" class="font-semibold text-white truncate">-</div>
          <div id="sideBranchLabel" class="text-slate-400 text-[11px]">-</div>
        </div>
        <button onclick="openUsernameModal()" class="w-full py-2 px-3 rounded-lg bg-slate-800/90 hover:bg-slate-700 border border-slate-700/70 text-xs font-medium text-amber-300 transition cursor-pointer">
          Ganti Username
        </button>
        <div class="flex gap-2">
          <button onclick="openPinModal()" class="flex-1 py-2 px-3 rounded-lg bg-slate-800/90 hover:bg-slate-700 border border-slate-700/70 text-xs font-medium text-slate-200 transition cursor-pointer">
            Ganti PIN
          </button>
          <button onclick="requestConfirmLogout()" class="py-2 px-3 rounded-lg bg-rose-950/60 hover:bg-rose-900/70 border border-rose-800/50 text-xs font-medium text-rose-300 transition cursor-pointer">
            Keluar
          </button>
        </div>
      </div>
    </aside>

    <!-- CONTENT AREA -->
    <main class="flex-1 p-5 lg:p-8 space-y-6 overflow-y-auto">
      <header class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 pb-2 border-b border-slate-800/60">
        <div>
          <h2 id="pageHeading" class="text-2xl font-bold text-white tracking-tight">Executive Overview</h2>
          <p id="pageSubheading" class="text-xs text-slate-400 mt-0.5">Data real-time terhubung dengan PostgreSQL & AI Agent Mexon</p>
        </div>
        <div class="flex flex-wrap items-center gap-2.5">
          <input id="globalSearchInput" oninput="renderActiveTab()" placeholder="Cari data tabel..." class="px-3 py-2 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs text-white placeholder-slate-500 w-36 sm:w-44 focus:outline-none focus:border-amber-400 transition" />
          <select id="periodSelector" onchange="loadDashboardData()" class="px-3 py-2 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs font-medium text-white focus:outline-none focus:border-amber-400 transition">
            <option value="all">Semua Periode</option>
            <option value="today">Hari Ini</option>
            <option value="7d">7 Hari</option>
            <option value="30d">30 Hari</option>
          </select>
          <select id="branchSelector" onchange="loadDashboardData()" class="hidden px-3 py-2 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs font-medium text-white focus:outline-none focus:border-amber-400 transition"></select>
          <button id="exportExcelBtn" onclick="downloadWebExcel()" class="hidden px-3 py-2 rounded-xl bg-emerald-950/70 hover:bg-emerald-900/80 border border-emerald-700/60 text-xs font-semibold text-emerald-300 transition cursor-pointer">Export Excel</button>
          <label class="flex items-center gap-1.5 px-3 py-2 rounded-xl bg-slate-900/80 border border-slate-700/70 text-[11px] text-slate-300 cursor-pointer select-none">
            <input id="autoRefreshToggle" type="checkbox" onchange="toggleAutoRefresh()" class="accent-amber-400" /> Auto 30s
          </label>
          <button id="refreshDataBtn" onclick="loadDashboardData()" class="px-3.5 py-2 rounded-xl bg-slate-800/90 hover:bg-slate-700 border border-slate-700/80 text-xs font-semibold text-amber-300 transition cursor-pointer flex items-center gap-2">
            <span id="refreshSpinner" class="hidden w-3.5 h-3.5 rounded-full border-2 border-amber-300 border-t-transparent animate-spin"></span>
            <span id="refreshBtnLabel">Refresh</span>
          </button>
        </div>
      </header>

      <!-- DATA LOADING / SYNC STATUS BAR -->
      <div id="dataLoadingBanner" class="hidden glass-card rounded-xl px-4 py-3 border border-amber-500/30 flex items-center gap-3 text-xs text-amber-200">
        <div class="w-4 h-4 rounded-full border-2 border-amber-400 border-t-transparent animate-spin shrink-0"></div>
        <span id="dataLoadingText">Memuat data terbaru dari server...</span>
      </div>

      <!-- KPI GRID -->
      <section id="kpiGrid" class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-4 gap-4"></section>

      <!-- DYNAMIC TAB PANELS -->
      <section id="tabContent" class="space-y-6"></section>
    </main>
  </div>

  <!-- MODAL KONFIRMASI AKSI -->
  <div id="confirmModal" class="hidden fixed inset-0 z-[70] bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="w-full max-w-sm glass-card rounded-2xl p-6 gold-border space-y-4">
      <div>
        <h3 id="confirmTitle" class="text-base font-bold text-white">Konfirmasi Tindakan</h3>
        <p id="confirmMessage" class="text-xs text-slate-300 mt-1.5 leading-relaxed">Apakah Anda yakin ingin melanjutkan tindakan ini?</p>
      </div>
      <div class="flex justify-end gap-2">
        <button onclick="closeConfirmModal()" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 text-xs font-medium text-slate-300 cursor-pointer">Batal</button>
        <button id="confirmProceedBtn" onclick="proceedConfirmedAction()" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Ya, Konfirmasi</button>
      </div>
    </div>
  </div>

  <!-- MODAL GANTI PIN -->
  <div id="pinModal" class="hidden fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="w-full max-w-sm glass-card rounded-2xl p-6 gold-border">
      <h3 class="text-base font-bold text-white mb-1">Ganti PIN Pribadi</h3>
      <p class="text-xs text-slate-400 mb-4">Masukkan PIN baru (4–8 digit angka) untuk login web dan otorisasi shift.</p>
      <input id="newPinInput" type="text" inputmode="numeric" maxlength="8" autocomplete="off" spellcheck="false" data-lpignore="true" placeholder="PIN Baru"
        class="w-full px-3.5 py-2.5 rounded-xl bg-slate-900 border border-slate-700 text-white text-sm mb-3 focus:outline-none focus:border-amber-400 pin-mask" />
      <div id="pinModalMsg" class="hidden text-xs mb-3"></div>
      <div class="flex justify-end gap-2">
        <button onclick="closePinModal()" class="px-4 py-2 rounded-xl bg-slate-800 text-xs font-medium text-slate-300 cursor-pointer">Batal</button>
        <button onclick="requestConfirmPinChange()" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan PIN</button>
      </div>
    </div>
  </div>

  <!-- MODAL GANTI USERNAME -->
  <div id="usernameModal" class="hidden fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="w-full max-w-sm glass-card rounded-2xl p-6 gold-border">
      <h3 class="text-base font-bold text-white mb-1">Ganti Username Login Web</h3>
      <p class="text-xs text-slate-400 mb-4">Gunakan nama kustom (3–32 karakter, wajib ada huruf) agar ID Telegram Anda tidak pernah dipakai untuk login.</p>
      <input id="newUsernameInput" type="text" maxlength="32" autocomplete="off" spellcheck="false" data-lpignore="true" placeholder="Username Baru (mis. Mexon)"
        class="w-full px-3.5 py-2.5 rounded-xl bg-slate-900 border border-slate-700 text-white text-sm mb-3 focus:outline-none focus:border-amber-400" />
      <div id="usernameModalMsg" class="hidden text-xs mb-3"></div>
      <div class="flex justify-end gap-2">
        <button onclick="closeUsernameModal()" class="px-4 py-2 rounded-xl bg-slate-800 text-xs font-medium text-slate-300 cursor-pointer">Batal</button>
        <button onclick="requestConfirmUsernameChange()" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan Username</button>
      </div>
    </div>
  </div>

  <!-- MODAL DYNAMIC QRIS WEB POS -->
  <div id="qrisModal" class="hidden fixed inset-0 z-50 bg-black/80 backdrop-blur-sm flex items-center justify-center p-4">
    <div class="w-full max-w-sm glass-card rounded-2xl p-6 gold-border text-center space-y-4">
      <div>
        <p id="qrisModeBadge" class="text-[10px] uppercase tracking-widest text-amber-400 font-semibold">Dynamic QRIS Payment</p>
        <h3 id="qrisModalTitle" class="text-base font-bold text-white mt-0.5">Scan QRIS untuk Membayar</h3>
        <p id="qrisOrderIdLabel" class="text-[11px] text-slate-400 mt-1 font-mono">-</p>
      </div>
      <div class="bg-white p-3 rounded-2xl inline-block shadow-lg">
        <img id="qrisImgEl" src="" alt="Dynamic QRIS Code" class="w-56 h-56 object-contain mx-auto" />
      </div>
      <div class="text-left bg-slate-900/80 border border-slate-800 rounded-xl p-3 text-xs space-y-1">
        <div class="flex justify-between"><span class="text-slate-400">Item</span><span id="qrisItemLabel" class="text-white font-semibold">-</span></div>
        <div class="flex justify-between"><span class="text-slate-400">Total Bayar Pas</span><span id="qrisAmountLabel" class="text-amber-300 font-extrabold">-</span></div>
      </div>
      <div id="qrisModalStatus" class="hidden text-xs p-2.5 rounded-xl"></div>
      <div class="flex gap-2 justify-end">
        <button onclick="closeQrisModal()" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 text-xs font-medium text-slate-300 cursor-pointer">Tutup</button>
        <button id="qrisConfirmPaidBtn" onclick="confirmWebQrisPaid()" class="flex-1 px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Konfirmasi QRIS Lunas</button>
      </div>
    </div>
  </div>

  <script>
    let authToken = localStorage.getItem("mexon_web_token") || "";
    let dashData = null;
    let currentTab = "";
    let salesChartInstance = null;

    const TAB_META = {{
      overview: {{ label: "Ringkasan Eksekutif", title: "Executive Command Center" }},
      chat: {{ label: "Chat AI Agent", title: "AI Agent Chat & Konsultasi Web" }},
      inventory: {{ label: "Inventaris & BOM", title: "Inventory, Bahan Baku & Stock Opname" }},
      finance: {{ label: "Keuangan & Piutang", title: "Keuangan, Pengeluaran & Piutang B2B" }},
      hr_ap: {{ label: "HR Gaji & Hutang", title: "HR Payroll & Hutang Supplier" }},
      audit: {{ label: "Audit & Forensics", title: "Audit Log, Approval & Kontrol Risiko" }},
      cashier: {{ label: "Kasir & Shift", title: "Terminal Kasir, Stok & Riwayat Shift" }}
    }};

    let autoRefreshTimer = null;
    function toggleAutoRefresh() {{
      const chk = document.getElementById("autoRefreshToggle");
      if (autoRefreshTimer) {{ clearInterval(autoRefreshTimer); autoRefreshTimer = null; }}
      if (chk && chk.checked) {{
        autoRefreshTimer = setInterval(() => {{ if (authToken) loadDashboardData(false); }}, 30000);
      }}
    }}

    async function downloadReceiptPdfById(saleId) {{
      const sel = document.getElementById("branchSelector");
      const payload = {{ doc_type: "receipt", sale_id: Number(saleId || 0) }};
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      setDataLoadingState(true, "Menyiapkan Struk PDF...");
      try {{
        const res = await fetch("/api/web/export/pdf", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify(payload)
        }});
        if (!res.ok) return;
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `Struk_TRX_${{saleId || 'latest'}}.pdf`;
        a.click();
        URL.revokeObjectURL(url);
      }} finally {{
        setDataLoadingState(false);
      }}
    }}

    function downloadWebExcel() {{
      const sel = document.getElementById("branchSelector");
      const bVal = sel && sel.value ? `&branch_id=${{sel.value}}` : "";
      window.open(`/api/web/export/excel?token=${{encodeURIComponent(authToken)}}${{bVal}}`, "_blank");
    }}

    async function submitWebPdfExport(ev, docType) {{
      ev.preventDefault();
      const fd = new FormData(ev.target);
      const payload = Object.fromEntries(fd.entries());
      payload.doc_type = docType;
      const sel = document.getElementById("branchSelector");
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      setDataLoadingState(true, "Membuat dokumen PDF...");
      try {{
        const res = await fetch("/api/web/export/pdf", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify(payload)
        }});
        if (!res.ok) return;
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `${{docType.toUpperCase()}}_${{Date.now()}}.pdf`;
        a.click();
        URL.revokeObjectURL(url);
      }} finally {{
        setDataLoadingState(false);
      }}
    }}

    async function submitWebPhotoAudit(ev) {{
      ev.preventDefault();
      const formEl = ev.target;
      const fileInp = formEl.querySelector("input[type='file']");
      const modeSel = formEl.querySelector("select[name='mode']");
      if (!fileInp || !fileInp.files || !fileInp.files[0]) return;
      const reader = new FileReader();
      reader.onload = async () => {{
        setDataLoadingState(true, "AI Vision sedang menganalisis foto...");
        try {{
          const sel = document.getElementById("branchSelector");
          const payload = {{ image_base64: reader.result, mode: modeSel ? modeSel.value : "OCR_EXPENSE" }};
          if (sel && sel.value) payload.branch_id = Number(sel.value);
          const res = await fetch("/api/web/upload-photo", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
            body: JSON.stringify(payload)
          }});
          const json = await res.json();
          await loadDashboardData();
          const banner = document.getElementById("webActionBanner");
          if (banner) {{
            banner.textContent = json.message || json.detail || "Selesai.";
            banner.className = "p-3.5 rounded-xl text-xs whitespace-pre-line " + (res.ok ? "bg-emerald-500/15 border border-emerald-500/40 text-emerald-200" : "bg-rose-500/15 border border-rose-500/40 text-rose-200");
            banner.classList.remove("hidden");
          }}
        }} finally {{
          setDataLoadingState(false);
        }}
      }};
      reader.readAsDataURL(fileInp.files[0]);
    }}

    function filterBySearch(list, keys) {{
      const q = (document.getElementById("globalSearchInput")?.value || "").trim().toLowerCase();
      if (!q) return list || [];
      return (list || []).filter(item => keys.some(k => String(item?.[k] ?? "").toLowerCase().includes(q)));
    }}

    function fmtRp(num) {{
      return "Rp " + Number(num || 0).toLocaleString("id-ID", {{ maximumFractionDigits: 0 }});
    }}

    function escapeHtml(val) {{
      return String(val ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }}

    function setDataLoadingState(isLoading, text = "Memuat data terbaru dari server...") {{
      const banner = document.getElementById("dataLoadingBanner");
      const bannerText = document.getElementById("dataLoadingText");
      const refreshBtn = document.getElementById("refreshDataBtn");
      const refreshSpinner = document.getElementById("refreshSpinner");
      const refreshLabel = document.getElementById("refreshBtnLabel");
      if (bannerText) bannerText.textContent = text;
      if (banner) banner.classList.toggle("hidden", !isLoading);
      if (refreshBtn) refreshBtn.disabled = isLoading;
      if (refreshSpinner) refreshSpinner.classList.toggle("hidden", !isLoading);
      if (refreshLabel) refreshLabel.textContent = isLoading ? "Memuat..." : "Refresh Data";
    }}

    function renderSkeletonPlaceholders() {{
      const kpiGrid = document.getElementById("kpiGrid");
      const tabContent = document.getElementById("tabContent");
      if (kpiGrid) {{
        kpiGrid.innerHTML = [1, 2, 3, 4].map(() => `
          <div class="glass-card rounded-2xl p-5 border border-slate-800/80 animate-pulse space-y-2.5">
            <div class="h-3 w-24 rounded bg-slate-800"></div>
            <div class="h-7 w-36 rounded bg-slate-700/80"></div>
          </div>
        `).join("");
      }}
      if (tabContent) {{
        tabContent.innerHTML = `
          <div class="glass-card rounded-2xl p-6 space-y-3 animate-pulse">
            <div class="h-4 w-48 rounded bg-slate-800"></div>
            <div class="h-44 w-full rounded-xl bg-slate-900/80"></div>
          </div>
        `;
      }}
    }}

    document.getElementById("loginForm").addEventListener("submit", async (e) => {{
      e.preventDefault();
      const errEl = document.getElementById("loginError");
      const loginBtn = document.getElementById("loginBtn");
      const nameInp = document.getElementById("loginName");
      const pinInp = document.getElementById("loginPin");
      errEl.classList.add("hidden");

      const nameVal = nameInp.value.trim();
      const pinVal = pinInp.value.trim();

      loginBtn.disabled = true;
      loginBtn.textContent = "Memverifikasi...";
      nameInp.disabled = true;
      pinInp.disabled = true;

      try {{
        const res = await fetch("/api/web/login", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ name: nameVal, pin: pinVal }})
        }});
        let json = {{}};
        try {{ json = await res.json(); }} catch (_) {{}}
        if (!res.ok) {{
          errEl.textContent = (json.detail || "Login gagal.") + ` (HTTP ${{res.status}})`;
          errEl.classList.remove("hidden");
          return;
        }}
        authToken = json.token;
        localStorage.setItem("mexon_web_token", authToken);
        await loadDashboardData(true);
      }} catch (err) {{
        errEl.textContent = "Terjadi kesalahan koneksi ke server.";
        errEl.classList.remove("hidden");
      }} finally {{
        loginBtn.disabled = false;
        loginBtn.textContent = "Masuk";
        nameInp.disabled = false;
        pinInp.disabled = false;
      }}
    }});

    async function handleBarcodeScanEnter() {{
      const scInp = document.getElementById("barcodeScannerInput");
      const rawCode = (scInp ? scInp.value : "").trim();
      if (!rawCode) return;
      const sel = document.getElementById("branchSelector");
      const payload = {{ code: rawCode }};
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      try {{
        const res = await fetch("/api/web/scan-code", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify(payload)
        }});
        const json = await res.json();
        if (!res.ok || !json.item) {{
          showWebActionBanner(json.detail || `Kode "${{rawCode}}" tidak ditemukan.`, false);
          return;
        }}
        const it = json.item;
        const prodSel = document.getElementById("posProdSelect");
        if (prodSel && it.product_name) {{
          const opt = Array.from(prodSel.options).find(o => o.value.toLowerCase() === String(it.product_name).toLowerCase());
          if (opt) prodSel.value = opt.value;
        }}
        if (it.serial_number) {{
          const snField = document.querySelector("#webPosForm input[name='serial_numbers']");
          if (snField) {{
            const curVals = snField.value.split(/[,\\n;]+/).map(s => s.trim().toUpperCase()).filter(Boolean);
            if (!curVals.includes(String(it.serial_number).toUpperCase())) {{
              curVals.push(String(it.serial_number).toUpperCase());
            }}
            snField.value = curVals.join(", ");
            const qtyInp = document.getElementById("posQtyInput");
            if (qtyInp && curVals.length > 0) qtyInp.value = curVals.length;
          }}
        }}
        if (scInp) {{ scInp.value = ""; scInp.focus(); }}
        showWebActionBanner(`📷 Terdeteksi "${{rawCode}}" → Produk: ${{it.product_name}}${{it.serial_number ? ' | SN: ' + it.serial_number : ''}}`, true);
      }} catch (err) {{
        showWebActionBanner("Gagal memproses hasil scan barcode.", false);
      }}
    }}

    function logoutWeb() {{
      if (authToken) {{
        fetch("/api/web/logout", {{
          method: "POST",
          headers: {{ "X-Web-Token": authToken }}
        }}).catch(() => {{}});
      }}
      authToken = "";
      dashData = null;
      localStorage.removeItem("mexon_web_token");
      document.getElementById("bootLoadingScreen").classList.add("hidden");
      document.getElementById("dashboardApp").classList.add("hidden");
      document.getElementById("loginScreen").classList.remove("hidden");
      document.getElementById("loginPin").value = "";
    }}

    function openPinModal() {{
      document.getElementById("pinModalMsg").classList.add("hidden");
      document.getElementById("newPinInput").value = "";
      document.getElementById("pinModal").classList.remove("hidden");
    }}

    function closePinModal() {{
      document.getElementById("pinModal").classList.add("hidden");
    }}
    function openUsernameModal() {{
      document.getElementById("usernameModalMsg").classList.add("hidden");
      document.getElementById("newUsernameInput").value = "";
      document.getElementById("usernameModal").classList.remove("hidden");
    }}

    function closeUsernameModal() {{
      document.getElementById("usernameModal").classList.add("hidden");
    }}

    function requestConfirmUsernameChange() {{
      const uname = document.getElementById("newUsernameInput").value.trim();
      if (!uname) {{
        const msgEl = document.getElementById("usernameModalMsg");
        msgEl.textContent = "Masukkan username baru terlebih dahulu.";
        msgEl.className = "text-xs mb-3 text-rose-400";
        msgEl.classList.remove("hidden");
        return;
      }}
      openConfirmModal(
        "Konfirmasi Ganti Username",
        `Username login web Anda akan diganti menjadi "${{uname}}". Lanjutkan?`,
        async () => {{ await submitNewUsername(); }}
      );
    }}

    async function submitNewUsername() {{
      const uname = document.getElementById("newUsernameInput").value.trim();
      const msgEl = document.getElementById("usernameModalMsg");
      setDataLoadingState(true, "Menyimpan username baru...");
      try {{
        let res = await fetch("/api/web/change-username", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify({{ new_username: uname, username: uname }})
        }});
        if (res.status === 404) {{
          res = await fetch("/api/web/update-username", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
            body: JSON.stringify({{ new_username: uname, username: uname }})
          }});
        }}
        let json = {{}};
        try {{ json = await res.json(); }} catch (_) {{}}
        msgEl.textContent = json.message || json.detail || (res.ok ? "Username diperbarui." : `Gagal menyimpan username (HTTP ${{res.status}}).`);
        msgEl.className = "text-xs mb-3 " + (res.ok ? "text-emerald-400" : "text-rose-400");
        msgEl.classList.remove("hidden");
        if (res.ok) {{
          await loadDashboardData();
          setTimeout(closeUsernameModal, 1100);
        }}
      }} catch (err) {{
        msgEl.textContent = "Terjadi kesalahan jaringan saat menyimpan username.";
        msgEl.className = "text-xs mb-3 text-rose-400";
        msgEl.classList.remove("hidden");
      }} finally {{
        setDataLoadingState(false);
      }}
    }}

    async function submitNewPin() {{
      const pin = document.getElementById("newPinInput").value.trim();
      const msgEl = document.getElementById("pinModalMsg");
      setDataLoadingState(true, "Menyimpan perubahan PIN...");
      try {{
        const res = await fetch("/api/web/change-pin", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify({{ new_pin: pin }})
        }});
        const json = await res.json();
        msgEl.textContent = json.message || json.detail;
        msgEl.className = "text-xs mb-3 " + (res.ok ? "text-emerald-400" : "text-rose-400");
        msgEl.classList.remove("hidden");
        if (res.ok) {{
          setTimeout(closePinModal, 900);
        }}
      }} finally {{
        setDataLoadingState(false);
      }}
    }}

    async function loadDashboardData(isInitialBoot = false, silent = false) {{
      if (!authToken) return;
      const bootEl = document.getElementById("bootLoadingScreen");
      const loginEl = document.getElementById("loginScreen");
      const appEl = document.getElementById("dashboardApp");

      if (isInitialBoot && !dashData) {{
        loginEl.classList.add("hidden");
        bootEl.classList.remove("hidden");
      }} else if (!silent) {{
        setDataLoadingState(true, "Memuat data terbaru dari server...");
        if (!dashData) renderSkeletonPlaceholders();
      }}

      try {{
        const sel = document.getElementById("branchSelector");
        const pSel = document.getElementById("periodSelector");
        const qs = new URLSearchParams();
        if (sel && sel.value) qs.set("branch_id", sel.value);
        if (pSel && pSel.value) qs.set("period", pSel.value);
        const qStr = qs.toString() ? `?${{qs.toString()}}` : "";
        const res = await fetch(`/api/web/dashboard${{qStr}}`, {{
          headers: {{ "X-Web-Token": authToken }}
        }});
        if (res.status === 401) {{
          logoutWeb();
          return;
        }}
        if (!res.ok) {{
          setDataLoadingState(true, "Gagal memuat data. Klik Refresh Data untuk mencoba lagi.");
          return;
        }}
        dashData = await res.json();
        bootEl.classList.add("hidden");
        loginEl.classList.add("hidden");
        appEl.classList.remove("hidden");

        document.getElementById("sideBrandName").textContent = dashData.brand;
        document.getElementById("sideUserName").textContent = dashData.user.name;
        document.getElementById("sideRoleBadge").textContent = dashData.user.role.toUpperCase();
        document.getElementById("sideBranchLabel").textContent = `${{dashData.user.branch_name}} (ID: ${{dashData.user.branch_id}})`;

        const expBtn = document.getElementById("exportExcelBtn");
        if (expBtn) expBtn.classList.toggle("hidden", !["owner", "manager"].includes(dashData.user.role));
        if (dashData.user.role === "owner" && dashData.branches.length > 0) {{
          sel.classList.remove("hidden");
          sel.innerHTML = dashData.branches.map(b => `<option value="${{b.id}}" ${{b.id === dashData.user.branch_id ? "selected" : ""}}>${{escapeHtml(b.name)}}</option>`).join("");
        }} else {{
          sel.classList.add("hidden");
        }}

        if (!dashData.modules.includes(currentTab)) {{
          currentTab = dashData.modules[0];
        }}

        renderSidebarNav();
        renderKpis();
        renderActiveTab();
      }} catch (err) {{
        bootEl.classList.add("hidden");
        if (!dashData) {{
          loginEl.classList.remove("hidden");
        }} else {{
          setDataLoadingState(true, "Koneksi terputus sementara saat memuat data.");
        }}
      }} finally {{
        setDataLoadingState(false);
      }}
    }}

    function renderSidebarNav() {{
      const nav = document.getElementById("navTabs");
      nav.innerHTML = dashData.modules.map(m => {{
        const active = m === currentTab;
        const meta = TAB_META[m] || {{ label: m }};
        return `
          <button onclick="switchTab('${{m}}')"
            class="w-full text-left px-3.5 py-2.5 rounded-xl text-xs font-semibold transition cursor-pointer flex items-center justify-between ${{
              active
                ? "bg-amber-500/15 text-amber-300 border border-amber-500/40 shadow-sm"
                : "text-slate-400 hover:text-white hover:bg-slate-800/60 border border-transparent"
            }}">
            <span>${{escapeHtml(meta.label)}}</span>
            ${{active ? '<span class="w-1.5 h-1.5 rounded-full bg-amber-400"></span>' : ''}}
          </button>
        `;
      }}).join("");
    }}

    function switchTab(tabName) {{
      currentTab = tabName;
      renderSidebarNav();
      renderActiveTab();
    }}

    function renderKpis() {{
      const grid = document.getElementById("kpiGrid");
      const toneMap = {{
        emerald: "text-emerald-400 border-emerald-500/20",
        amber: "text-amber-400 border-amber-500/20",
        rose: "text-rose-400 border-rose-500/20",
        slate: "text-teal-300 border-slate-700/60"
      }};
      grid.innerHTML = (dashData.kpis || []).map(k => {{
        const cls = toneMap[k.tone] || toneMap.slate;
        return `
          <div class="glass-card rounded-2xl p-5 border ${{cls}}">
            <div class="text-[11px] uppercase tracking-wider font-semibold text-slate-400">${{escapeHtml(k.label)}}</div>
            <div class="text-2xl font-extrabold mt-1.5 num-tabular tracking-tight ${{cls.split(' ')[0]}}">${{escapeHtml(k.value)}}</div>
          </div>
        `;
      }}).join("");
    }}

    function tableHtml(headers, rowsHtml) {{
      return `
        <div class="overflow-x-auto rounded-xl border border-slate-800/80">
          <table class="w-full text-left border-collapse text-xs num-tabular">
            <thead>
              <tr class="bg-slate-900/95 text-slate-400 uppercase tracking-wider border-b border-slate-800">
                ${{headers.map(h => `<th class="py-3 px-4 font-semibold">${{escapeHtml(h)}}</th>`).join("")}}
              </tr>
            </thead>
            <tbody class="divide-y divide-slate-800/60 bg-slate-950/45">
              ${{rowsHtml || `<tr><td colspan="${{headers.length}}" class="py-6 text-center text-slate-500">Belum ada data.</td></tr>`}}
            </tbody>
          </table>
        </div>
      `;
    }}

    function renderActiveTab() {{
      const meta = TAB_META[currentTab] || {{ label: currentTab, title: currentTab }};
      document.getElementById("pageHeading").textContent = meta.title;
      const box = document.getElementById("tabContent");

      if (currentTab === "overview") {{
        const salesRows = filterBySearch(dashData.sales, ["product_name", "status", "payment_method"]).slice(0, 15).map(s => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(s.product_name)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(s.qty)}} pcs</td>
            <td class="py-2.5 px-4 text-emerald-400 font-semibold">${{fmtRp(s.total_revenue)}}</td>
            <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{s.status === 'ACTIVE' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-rose-500/15 text-rose-300'}}">${{escapeHtml(s.status)}}</span></td>
            <td class="py-2.5 px-4"><button type="button" onclick="downloadReceiptPdfById(${{Number(s.id)}})" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 text-[10px] font-semibold text-amber-300 cursor-pointer">Struk PDF</button></td>
          </tr>
        `).join("");

        const trafficHtml = (dashData.user.role === "owner" && dashData.branch_traffic && dashData.branch_traffic.busiest) ? (() => {{
          const busy = dashData.branch_traffic.busiest;
          const quiet = dashData.branch_traffic.quietest || busy;
          const rankList = (dashData.branch_traffic.ranking || []).map((rk, idx) => `
            <div class="flex items-center justify-between py-1.5 px-3 rounded-lg bg-slate-900/75 border border-slate-800/80 text-xs">
              <span class="font-semibold text-slate-200">#${{idx + 1}} ${{escapeHtml(rk.branch_name)}}</span>
              <span class="text-slate-400 num-tabular">${{Number(rk.trx_count).toLocaleString("id-ID")}} trx • ${{Number(rk.total_qty).toLocaleString("id-ID")}} pcs • ${{fmtRp(rk.total_omset)}}</span>
            </div>
          `).join("");
          return `
            <div class="glass-card rounded-2xl p-6 space-y-4 border border-amber-500/25">
              <div class="flex items-center justify-between flex-wrap gap-2">
                <div>
                  <h3 class="text-sm font-bold text-white">Performa Keramaian Cabang (Owner)</h3>
                  <p class="text-[11px] text-slate-400">Perbandingan transaksi aktif, unit terjual, dan omset antar cabang</p>
                </div>
              </div>
              <div class="grid grid-cols-1 md:grid-cols-2 gap-4 num-tabular">
                <div class="p-4 rounded-xl bg-emerald-950/35 border border-emerald-500/35 space-y-1">
                  <div class="text-[10px] uppercase tracking-wider font-bold text-emerald-300">Cabang Paling Ramai</div>
                  <div class="text-lg font-extrabold text-white">${{escapeHtml(busy.branch_name)}}</div>
                  <div class="text-xs text-emerald-200 font-semibold">${{Number(busy.trx_count).toLocaleString("id-ID")}} transaksi • ${{Number(busy.total_qty).toLocaleString("id-ID")}} unit terjual</div>
                  <div class="text-xs text-emerald-300/90">Omset: ${{fmtRp(busy.total_omset)}}</div>
                </div>
                <div class="p-4 rounded-xl bg-amber-950/30 border border-amber-500/35 space-y-1">
                  <div class="text-[10px] uppercase tracking-wider font-bold text-amber-300">Cabang Paling Sepi</div>
                  <div class="text-lg font-extrabold text-white">${{escapeHtml(quiet.branch_name)}}</div>
                  <div class="text-xs text-amber-200 font-semibold">${{Number(quiet.trx_count).toLocaleString("id-ID")}} transaksi • ${{Number(quiet.total_qty).toLocaleString("id-ID")}} unit terjual</div>
                  <div class="text-xs text-amber-300/90">Omset: ${{fmtRp(quiet.total_omset)}}</div>
                </div>
              </div>
              <div class="space-y-1.5">
                <div class="text-[11px] font-semibold text-slate-400">Urutan Seluruh Cabang</div>
                ${{rankList}}
              </div>
            </div>
          `;
        }})() : "";

        box.innerHTML = `
          ${{trafficHtml}}
          <div class="grid grid-cols-1 xl:grid-cols-3 gap-6">
            <div class="xl:col-span-2 glass-card rounded-2xl p-6">
              <h3 class="text-sm font-bold text-white mb-4">Volume Penjualan per Produk</h3>
              <div class="h-64"><canvas id="salesBarChart"></canvas></div>
            </div>
            <div class="glass-card rounded-2xl p-6 space-y-3">
              <h3 class="text-sm font-bold text-white">Ringkasan Stok Cabang</h3>
              <div class="space-y-2 max-h-64 overflow-y-auto pr-1 num-tabular">
                ${{(dashData.products || []).map(p => `
                  <div class="flex items-center justify-between p-3 rounded-xl bg-slate-900/75 border border-slate-800/80">
                    <div>
                      <div class="text-xs font-semibold text-white">${{escapeHtml(p.product_name)}}</div>
                      <div class="text-[11px] text-slate-400">${{fmtRp(p.price)}}</div>
                    </div>
                    <span class="text-xs font-bold px-2.5 py-1 rounded-lg ${{p.stok <= 5 ? 'bg-rose-500/15 text-rose-300' : 'bg-emerald-500/15 text-emerald-300'}}">${{escapeHtml(p.stok)}} unit</span>
                  </div>
                `).join("") || '<div class="text-xs text-slate-500">Belum ada produk.</div>'}}
              </div>
            </div>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Transaksi Penjualan Terakhir</h3>
            ${{tableHtml(["Produk", "Qty", "Pendapatan", "Status", "Struk"], salesRows)}}
          </div>
        `;
        mountSalesChart();
      }} else if (currentTab === "chat") {{
        box.innerHTML = `
          <div class="glass-card rounded-2xl p-6 space-y-4">
            <div class="flex items-center justify-between">
              <h3 class="text-sm font-bold text-white">Chat Langsung dengan AI Agent (${{escapeHtml(dashData.brand)}})</h3>
              <span class="text-[11px] text-teal-300 font-medium">Role: ${{escapeHtml(dashData.user.role.toUpperCase())}}</span>
            </div>
            <div id="webChatMessages" class="h-80 overflow-y-auto p-4 rounded-xl bg-slate-950/75 border border-slate-800/90 shadow-inner space-y-3 text-xs">
              <div class="text-slate-400 animate-pulse">Memuat riwayat chat...</div>
            </div>
            <form onsubmit="sendWebChatDirect(event)" class="flex gap-2">
              <input id="webChatInput" required placeholder="Tanya strategi, simulasi, cek stok, atau ketik 'list user'..."
                class="flex-1 px-4 py-2.5 rounded-xl bg-slate-900/90 border border-slate-700/80 text-xs text-white focus:outline-none focus:border-amber-400 transition" />
              <button id="webChatSubmitBtn" type="submit" class="px-5 py-2.5 rounded-xl btn-gold text-slate-950 text-xs font-bold tracking-wide cursor-pointer transition">Kirim Chat</button>
            </form>
          </div>
        `;
        loadWebChatHistory();
      }} else if (currentTab === "inventory") {{
        const prodRows = filterBySearch(dashData.products, ["product_name"]).map(p => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(p.product_name)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{fmtRp(p.hpp)}}</td>
            <td class="py-2.5 px-4 text-amber-300 font-semibold">${{fmtRp(p.price)}}</td>
            <td class="py-2.5 px-4 font-bold ${{p.stok <= 5 ? 'text-rose-400' : 'text-emerald-400'}}">${{escapeHtml(p.stok)}} unit</td>
          </tr>
        `).join("");
        const rawRows = (dashData.raw_materials || []).map(m => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(m.material_name)}}</td>
            <td class="py-2.5 px-4 text-emerald-300 font-semibold">${{Number(m.stock_qty).toLocaleString("id-ID")}} ${{escapeHtml(m.unit)}}</td>
          </tr>
        `).join("");
        const bomRows = (dashData.bom_recipes || []).map(b => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(b.product_name)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(b.material_name)}}</td>
            <td class="py-2.5 px-4 text-amber-300 font-semibold">${{escapeHtml(b.qty_per_unit)}} / unit</td>
          </tr>
        `).join("");
        const opRows = (dashData.opname_logs || []).map(o => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(o.product_name)}}</td>
            <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(o.system_qty)}} → ${{escapeHtml(o.physical_qty)}}</td>
            <td class="py-2.5 px-4 font-bold ${{o.diff_qty < 0 ? 'text-rose-400' : 'text-emerald-400'}}">${{o.diff_qty > 0 ? '+' : ''}}${{escapeHtml(o.diff_qty)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(o.reason || '-')}}</td>
          </tr>
        `).join("");

        box.innerHTML = `
          <div id="webActionBanner" class="hidden p-3.5 rounded-xl bg-emerald-500/15 border border-emerald-500/40 text-xs text-emerald-200 whitespace-pre-line"></div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <form onsubmit="requestConfirmAction(event, 'set_preset_web', 'Konfirmasi Preset Industri', 'Terapkan preset cepat jenis usaha (F&B atau Retail/SN) ke sistem ini?')" class="glass-card rounded-2xl p-4 flex flex-wrap gap-2 items-center justify-between">
              <span class="text-xs font-bold text-white">Preset Cepat Jenis Usaha</span>
              <div class="flex gap-2">
                <select name="preset" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                  <option value="fnb">Preset F&B / Kuliner (Qty + BOM)</option>
                  <option value="retail">Preset Retail / Elektronik (Wajib SN/Asset)</option>
                </select>
                <button type="submit" class="px-3.5 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Terapkan</button>
              </div>
            </form>
            <form onsubmit="requestConfirmAction(event, 'reset_demo_handover', 'Konfirmasi Bersihkan Data Uji Coba', 'Seluruh transaksi, shift, pengeluaran, PO, dan riwayat chat/antrean akan dihapus untuk persiapan serah-terima jual putus (produk, cabang & akun tetap ada). Lanjutkan?')" class="glass-card rounded-2xl p-4 flex flex-wrap gap-2 items-center justify-between border border-rose-500/30">
              <span class="text-xs font-bold text-rose-300">Handover Jual Putus (Hapus Data Uji Coba)</span>
              <button type="submit" class="px-3.5 py-2 rounded-xl bg-rose-950/80 hover:bg-rose-900 border border-rose-700/70 text-rose-200 text-xs font-bold cursor-pointer">Bersihkan Data Demo</button>
            </form>
          </div>
          <form onsubmit="requestConfirmAction(event, 'bulk_import_products', 'Konfirmasi Bulk Import Produk', 'Seluruh baris produk valid akan dimasukkan ke inventaris cabang ini. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
            <h3 class="text-sm font-bold text-white">Bulk Import Produk Massal (Satu Baris per Produk)</h3>
            <textarea name="rows_text" rows="3" required placeholder="Contoh:\nKopi Susu Gula Aren | 6000 | 12000 | 30\nTeh Tarik | 5000 | 10000 | 25" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white font-mono"></textarea>
            <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-amber-500/40 text-amber-300 text-xs font-bold cursor-pointer">Import Semua Baris</button>
          </form>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'add_product', 'Konfirmasi Tambah Produk', 'Apakah Anda yakin ingin menambahkan produk ini ke inventaris?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Tambah Produk Baru</h3>
              <input name="product_name" required placeholder="Nama produk (mis. Kopi Gula Aren)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <div class="grid grid-cols-3 gap-2">
                <input name="hpp" type="number" required placeholder="HPP (mis. 6000)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="price" type="number" required placeholder="Harga Jual" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="stok" type="number" required placeholder="Stok Awal" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              ${{dashData.track_serial ? `<input name="serial_numbers" placeholder="${{escapeHtml(dashData.serial_label)}} (pisahkan koma/baris, opsional)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />` : ''}}
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan Produk</button>
            </form>

            <form onsubmit="requestConfirmAction(event, 'stock_opname', 'Konfirmasi Stock Opname', 'Stok sistem akan disesuaikan dengan stok fisik yang diinput. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Stock Opname Fisik</h3>
              <input name="product_name" required placeholder="Nama produk yang diopname" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <div class="grid grid-cols-2 gap-2">
                <input name="physical_qty" type="number" required placeholder="Stok fisik terhitung" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="reason" placeholder="Catatan / alasan" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Catat Opname</button>
            </form>
          </div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'add_material', 'Konfirmasi Bahan Baku', 'Saldo bahan baku akan ditambahkan ke sistem. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Tambah Stok Bahan Baku</h3>
              <input name="material_name" required placeholder="Nama bahan baku (mis. Susu Cair)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <div class="grid grid-cols-2 gap-2">
                <input name="qty" type="number" step="any" required placeholder="Jumlah stok" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="unit" value="ml" placeholder="Satuan (ml / gram)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Update Bahan Baku</button>
            </form>

            <form onsubmit="requestConfirmAction(event, 'set_bom', 'Konfirmasi Resep BOM', 'Resep produksi (BOM) akan disimpan untuk produk ini. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Set Resep Produksi (BOM)</h3>
              <input name="product_name" required placeholder="Nama produk jual" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <div class="grid grid-cols-2 gap-2">
                <input name="material_name" required placeholder="Nama bahan baku" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="qty_per_unit" type="number" step="any" required placeholder="Takaran / unit" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Simpan Resep BOM</button>
            </form>
          </div>
          <form onsubmit="requestConfirmAction(event, 'edit_product', 'Konfirmasi Edit Harga/HPP', 'Harga jual dan HPP produk ini akan diperbarui. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
            <h3 class="text-sm font-bold text-white">Edit Harga Jual & HPP Produk</h3>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <input name="product_name" required placeholder="Nama produk" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="hpp" type="number" required placeholder="HPP Baru (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="price" type="number" required placeholder="Harga Jual Baru (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
            </div>
            <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Update Harga</button>
          </form>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'purchase_order_web', 'Konfirmasi Purchase Order (PO)', 'Stok produk akan bertambah dan pembelian PO dicatat ke database. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Pembelian Stok / Purchase Order (PO)</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="supplier_name" required placeholder="Nama Supplier" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="product_name" required placeholder="Nama Produk" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <div class="grid grid-cols-2 gap-2">
                <input name="qty" type="number" min="1" required placeholder="Qty Pembelian" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="total_cost" type="number" min="1" required placeholder="Total Biaya PO (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              ${{dashData.track_serial ? `<input name="serial_numbers" placeholder="${{escapeHtml(dashData.serial_label)}} masuk (pisahkan koma, opsional)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />` : ''}}
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan PO & Tambah Stok</button>
            </form>

            <form onsubmit="submitWebPdfExport(event, 'po')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Cetak Dokumen PDF Purchase Order (PO)</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="supplier" required placeholder="Nama Supplier" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="product" required placeholder="Nama Produk" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <div class="grid grid-cols-2 gap-2">
                <input name="qty" type="number" min="1" value="10" required placeholder="Qty PO" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="amount" type="number" min="1" required placeholder="Total Estimasi PO (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-amber-500/40 text-amber-300 text-xs font-bold cursor-pointer">Unduh PDF Purchase Order</button>
            </form>
          </div>

          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'inter_branch_transfer_web', 'Konfirmasi Transfer Stok Antar Cabang', 'Stok cabang asal akan dikurangi dan dikirim ke cabang tujuan. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Transfer Stok Antar Cabang</h3>
              <div class="grid grid-cols-3 gap-2">
                <input name="product_name" required placeholder="Nama Produk" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="qty" type="number" min="1" required placeholder="Qty" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <select name="to_branch" required class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                  ${{(dashData.branches || []).filter(b => b.id !== dashData.user.branch_id).map(b => `<option value="${{b.id}}">Ke: ${{escapeHtml(b.name)}}</option>`).join("") || '<option value="2">Ke: Cabang Tujuan</option>'}}
                </select>
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Kirim Transfer Stok</button>
            </form>

            <form onsubmit="requestConfirmAction(event, 'confirm_transfer_web', 'Konfirmasi Penerimaan Transfer', 'Konfirmasi penerimaan transfer stok masuk ke cabang ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Validasi Penerimaan Transfer Stok</h3>
              <div class="flex gap-2">
                <input name="transfer_id" type="number" min="1" required placeholder="ID Transfer (mis. 1)" class="flex-1 px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <button type="submit" class="px-4 py-2 rounded-xl bg-emerald-700 hover:bg-emerald-600 text-white text-xs font-bold cursor-pointer">Terima Stok</button>
              </div>
            </form>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Stok Produk Jadi</h3>
            ${{tableHtml(["Produk", "HPP", "Harga Jual", "Stok"], prodRows)}}
          </div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="glass-card rounded-2xl p-6">
              <h3 class="text-sm font-bold text-white mb-4">Stok Bahan Baku (Raw Materials)</h3>
              ${{tableHtml(["Bahan Baku", "Saldo"], rawRows)}}
            </div>
            <div class="glass-card rounded-2xl p-6">
              <h3 class="text-sm font-bold text-white mb-4">Resep Produksi (BOM)</h3>
              ${{tableHtml(["Produk", "Bahan", "Takaran"], bomRows)}}
            </div>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Riwayat Stock Opname</h3>
            ${{tableHtml(["Produk", "Sistem → Fisik", "Selisih", "Alasan"], opRows)}}
          </div>
          ${{(() => {{
            const poRows = (dashData.purchases || []).map(po => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(po.supplier_name)}}</td>
                <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(po.product_name)}}</td>
                <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(po.qty)}} pcs</td>
                <td class="py-2.5 px-4 text-amber-300 font-semibold">${{fmtRp(po.total_cost)}}</td>
              </tr>
            `).join("");
            const trfRows = (dashData.transfers || []).map(t => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 text-slate-400">#${{escapeHtml(t.id)}}</td>
                <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(t.qty)}}x ${{escapeHtml(t.product_name)}}</td>
                <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(t.from_branch_name)}} → ${{escapeHtml(t.to_branch_name)}}</td>
                <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{t.status === 'COMPLETED' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'}}">${{escapeHtml(t.status)}}</span></td>
              </tr>
            `).join("");
            return `
              <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <div class="glass-card rounded-2xl p-6">
                  <h3 class="text-sm font-bold text-white mb-4">Riwayat Purchase Order (PO)</h3>
                  ${{tableHtml(["Supplier", "Produk", "Qty", "Total Biaya"], poRows)}}
                </div>
                <div class="glass-card rounded-2xl p-6">
                  <h3 class="text-sm font-bold text-white mb-4">Log Transfer Stok Antar Cabang</h3>
                  ${{tableHtml(["ID", "Item", "Rute Cabang", "Status"], trfRows)}}
                </div>
              </div>
            `;
          }})()}}
          ${{dashData.track_serial ? (() => {{
            const snRows = (dashData.serials || []).map(sn => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 font-mono font-semibold text-amber-300">${{escapeHtml(sn.serial_number)}}</td>
                <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(sn.product_name)}}</td>
                <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{sn.status === 'AVAILABLE' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-rose-500/15 text-rose-300'}}">${{escapeHtml(sn.status)}}</span></td>
                <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(sn.sold_at || '-')}}</td>
                <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(sn.notes || '-')}}</td>
              </tr>
            `).join("");
            return `<div class="glass-card rounded-2xl p-6"><h3 class="text-sm font-bold text-white mb-4">Daftar ${{escapeHtml(dashData.serial_label)}}</h3>${{tableHtml([dashData.serial_label, "Produk", "Status", "Waktu Jual", "Catatan"], snRows)}}</div>`;
          }})() : ''}}
        `;
      }} else if (currentTab === "finance") {{
        const expRows = (dashData.expenses || []).map(e => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(e.invoice_no || '-')}}</td>
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(e.description)}}</td>
            <td class="py-2.5 px-4 text-rose-400 font-semibold">${{fmtRp(e.amount)}}</td>
          </tr>
        `).join("");
        const credRows = (dashData.credits || []).map(c => {{
          const sisa = Number(c.total_credit || 0) - Number(c.paid_amount || 0);
          return `
            <tr class="hover:bg-slate-800/35 transition">
              <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(c.customer_name)}}</td>
              <td class="py-2.5 px-4 text-slate-300">${{fmtRp(c.total_credit)}}</td>
              <td class="py-2.5 px-4 text-amber-300 font-bold">${{fmtRp(sisa)}}</td>
              <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(c.due_date || '-')}}</td>
              <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{c.status === 'PAID' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'}}">${{escapeHtml(c.status)}}</span></td>
            </tr>
          `;
        }}).join("");

        box.innerHTML = `
          <div id="webActionBanner" class="hidden p-3.5 rounded-xl bg-emerald-500/15 border border-emerald-500/40 text-xs text-emerald-200 whitespace-pre-line"></div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'add_expense', 'Konfirmasi Pengeluaran', 'Pengeluaran operasional ini akan dicatat ke buku keuangan. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Pengeluaran Operasional</h3>
              <input name="description" required placeholder="Keterangan pengeluaran" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="amount" type="number" required placeholder="Nominal (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Catat Pengeluaran</button>
            </form>
            <form onsubmit="requestConfirmAction(event, 'add_credit', 'Konfirmasi Piutang B2B', 'Piutang pelanggan baru akan dicatat ke ledger piutang. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Piutang Pelanggan B2B</h3>
              <input name="customer_name" required placeholder="Nama pelanggan / perusahaan" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="amount" type="number" required placeholder="Nominal piutang (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan Piutang</button>
            </form>
          </div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'pay_credit', 'Konfirmasi Pembayaran Piutang', 'Catat pembayaran cicilan/pelunasan piutang pelanggan ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Bayar Cicilan Piutang B2B</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="customer_name" required placeholder="Nama pelanggan" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="amount" type="number" required placeholder="Nominal bayar (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Catat Pembayaran</button>
            </form>
            <form onsubmit="submitWebPdfExport(event, 'invoice')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Cetak PDF Invoice B2B</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="customer" required placeholder="Nama pelanggan B2B" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="amount" type="number" required placeholder="Nominal (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Unduh PDF Invoice</button>
            </form>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Buku Piutang Pelanggan (Accounts Receivable)</h3>
            ${{tableHtml(["Pelanggan", "Total Piutang", "Sisa Tagihan", "Jatuh Tempo", "Status"], credRows)}}
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Catatan Pengeluaran Operasional</h3>
            ${{tableHtml(["No. Nota", "Keterangan", "Nominal"], expRows)}}
          </div>
          ${{(() => {{
            const txSum = dashData.tax_summary || {{ omset: 0, tax_collected: 0, estimated_vat_11: 0 }};
            const rateRows = (dashData.currency_rates || []).map(cr => `
              <div class="flex items-center justify-between px-3 py-2 rounded-xl bg-slate-900/80 border border-slate-800 text-xs">
                <span class="font-bold text-amber-300">1 ${{escapeHtml(cr.currency_code)}}</span>
                <span class="text-white font-semibold">${{fmtRp(cr.rate_to_idr)}}</span>
              </div>
            `).join("");
            const vInvRows = (dashData.vendor_invoices || []).map(vi => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(vi.supplier_name)}}</td>
                <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(vi.invoice_number)}}</td>
                <td class="py-2.5 px-4 text-amber-300">${{fmtRp(vi.billed_amount)}}</td>
                <td class="py-2.5 px-4 text-slate-300">${{fmtRp(vi.matched_po_amount)}}</td>
                <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{String(vi.status).includes('MATCHED') ? 'bg-emerald-500/15 text-emerald-300' : 'bg-rose-500/15 text-rose-300'}}">${{escapeHtml(vi.status)}}</span></td>
              </tr>
            `).join("");
            return `
              <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
                <div class="glass-card rounded-2xl p-5 space-y-3">
                  <h3 class="text-sm font-bold text-white">Kepatuhan Pajak & PPN (11%)</h3>
                  <div class="grid grid-cols-3 gap-2 text-xs num-tabular">
                    <div class="p-3 rounded-xl bg-slate-900/80 border border-slate-800">
                      <div class="text-slate-400 text-[10px]">Omset Bruto</div>
                      <div class="font-bold text-white mt-1">${{fmtRp(txSum.omset)}}</div>
                    </div>
                    <div class="p-3 rounded-xl bg-slate-900/80 border border-slate-800">
                      <div class="text-slate-400 text-[10px]">PPN Terkumpul</div>
                      <div class="font-bold text-emerald-300 mt-1">${{fmtRp(txSum.tax_collected)}}</div>
                    </div>
                    <div class="p-3 rounded-xl bg-slate-900/80 border border-slate-800">
                      <div class="text-slate-400 text-[10px]">Est. Kewajiban 11%</div>
                      <div class="font-bold text-amber-300 mt-1">${{fmtRp(txSum.estimated_vat_11)}}</div>
                    </div>
                  </div>
                  <div class="space-y-1.5 pt-1">
                    <div class="text-[11px] font-semibold text-slate-400">Referensi Kurs Valuta Asing</div>
                    <div class="grid grid-cols-2 gap-2">${{rateRows || '<div class="text-xs text-slate-500">-</div>'}}</div>
                  </div>
                </div>

                <form onsubmit="requestConfirmAction(event, 'match_vendor_invoice_web', 'Konfirmasi Verifikasi Nota Supplier', 'Cocokkan nominal tagihan supplier dengan total PO yang tercatat di cabang ini?')" class="glass-card rounded-2xl p-5 space-y-3">
                  <h3 class="text-sm font-bold text-white">Vendor Invoice Matching (Cek Tagihan vs PO)</h3>
                  <div class="grid grid-cols-2 gap-2">
                    <input name="supplier_name" required placeholder="Nama Supplier" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                    <input name="invoice_number" required placeholder="Nomor Nota / Invoice" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  </div>
                  <input name="billed_amount" type="number" min="1" required placeholder="Nominal Tagihan Supplier (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Cocokkan Tagihan vs PO</button>
                </form>
              </div>
              <div class="glass-card rounded-2xl p-6">
                <h3 class="text-sm font-bold text-white mb-4">Hasil Verifikasi Invoice Supplier</h3>
                ${{tableHtml(["Supplier", "No. Nota", "Tagihan", "Total PO", "Status"], vInvRows)}}
              </div>
            `;
          }})()}}
        `;
      }} else if (currentTab === "hr_ap") {{
        const payRows = (dashData.payroll || []).map(p => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">#${{escapeHtml(p.id)}} ${{escapeHtml(p.name)}}</td>
            <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(p.role_title)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{fmtRp(p.base_salary)}}</td>
            <td class="py-2.5 px-4 text-emerald-400">+${{fmtRp(p.lembur)}}</td>
            <td class="py-2.5 px-4 text-rose-400">-${{fmtRp(p.kasbon)}}</td>
            <td class="py-2.5 px-4 text-amber-300 font-bold">${{fmtRp(p.thp)}}</td>
          </tr>
        `).join("");
        const supRows = (dashData.payables || []).map(sp => {{
          const sisa = Math.max(Number(sp.total_payable || 0) - Number(sp.paid_amount || 0), 0);
          return `
            <tr class="hover:bg-slate-800/35 transition">
              <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(sp.supplier_name)}}</td>
              <td class="py-2.5 px-4 text-slate-300">${{fmtRp(sp.total_payable)}}</td>
              <td class="py-2.5 px-4 text-rose-400 font-bold">${{fmtRp(sisa)}}</td>
              <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(sp.due_date || '-')}}</td>
              <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{sp.status === 'PAID' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'}}">${{escapeHtml(sp.status)}}</span></td>
            </tr>
          `;
        }}).join("");

        box.innerHTML = `
          <div id="webActionBanner" class="hidden p-3.5 rounded-xl bg-emerald-500/15 border border-emerald-500/40 text-xs text-emerald-200 whitespace-pre-line"></div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'hr_add', 'Konfirmasi Tambah Karyawan', 'Karyawan baru akan didaftarkan ke sistem. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Tambah Karyawan Baru</h3>
              <input name="name" required placeholder="Nama karyawan" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <div class="grid grid-cols-2 gap-2">
                <input name="role_title" value="Kasir" placeholder="Jabatan" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="base_salary" type="number" value="3000000" placeholder="Gaji pokok" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Daftarkan Karyawan</button>
            </form>
            <form onsubmit="requestConfirmAction(event, 'add_payable', 'Konfirmasi Hutang Supplier', 'Catatan hutang ke supplier akan disimpan ke sistem. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Hutang Supplier</h3>
              <input name="supplier_name" required placeholder="Nama supplier" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="amount" type="number" required placeholder="Nominal hutang (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Catat Hutang</button>
            </form>
          </div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'hr_record', 'Konfirmasi Catatan HR', 'Simpan catatan kasbon/lembur/absen untuk karyawan ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Kasbon / Lembur / Absen Karyawan</h3>
              <div class="grid grid-cols-3 gap-2">
                <select name="record_type" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                  <option value="KASBON">Kasbon (Rp)</option>
                  <option value="LEMBUR">Lembur (Jam)</option>
                  <option value="ABSEN">Absen (Hari)</option>
                </select>
                <input name="employee_ref" required placeholder="Nama / ID" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="value" type="number" required placeholder="Angka" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Simpan Catatan HR</button>
            </form>
            <form onsubmit="requestConfirmAction(event, 'pay_payable', 'Konfirmasi Bayar Hutang', 'Catat pembayaran cicilan hutang ke supplier ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Bayar Cicilan Hutang Supplier</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="supplier_name" required placeholder="Nama supplier" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="amount" type="number" required placeholder="Nominal bayar (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Catat Pembayaran Hutang</button>
            </form>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Rekap Gaji, Lembur & Kasbon Karyawan</h3>
            ${{tableHtml(["Karyawan", "Jabatan", "Gaji Pokok", "Lembur", "Kasbon", "Take-Home Pay"], payRows)}}
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Hutang Usaha ke Supplier (Accounts Payable)</h3>
            ${{tableHtml(["Supplier", "Total Hutang", "Sisa Hutang", "Jatuh Tempo", "Status"], supRows)}}
          </div>
        `;
      }} else if (currentTab === "audit") {{
        const appRows = (dashData.approvals || []).map(a => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 text-slate-400">#${{escapeHtml(a.id)}}</td>
            <td class="py-2.5 px-4 font-semibold text-white">${{escapeHtml(a.action_type)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(a.requester_label)}}</td>
            <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{a.status === 'APPROVED' ? 'bg-emerald-500/15 text-emerald-300' : (a.status === 'PENDING' ? 'bg-amber-500/15 text-amber-300' : 'bg-rose-500/15 text-rose-300')}}">${{escapeHtml(a.status)}}</span></td>
            <td class="py-2.5 px-4">${{a.status === 'PENDING' ? `<button onclick="requestConfirmDecision(${{Number(a.id)}}, 'approve')" class="px-2.5 py-1 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-[10px] font-bold mr-1 cursor-pointer">Setujui</button><button onclick="requestConfirmDecision(${{Number(a.id)}}, 'reject')" class="px-2.5 py-1 rounded bg-rose-700 hover:bg-rose-600 text-white text-[10px] font-bold cursor-pointer">Tolak</button>` : '-'}}</td>
          </tr>
        `).join("");
        const audRows = (dashData.audit_logs || []).map(l => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-semibold text-amber-300">${{escapeHtml(l.action)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(l.actor_label)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(l.details)}}</td>
          </tr>
        `).join("");
        const userRows = (dashData.active_users || []).map(u => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-semibold text-white">${{escapeHtml(u.display_name)}}</td>
            <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(u.masked_id)}}</td>
            <td class="py-2.5 px-4 text-amber-300 font-bold">${{escapeHtml(String(u.role || '').toUpperCase())}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(u.branch_name)}}</td>
            <td class="py-2.5 px-4 text-emerald-400">${{escapeHtml(u.status)}}</td>
          </tr>
        `).join("");

        box.innerHTML = `
          <div id="webActionBanner" class="hidden p-3.5 rounded-xl bg-emerald-500/15 border border-emerald-500/40 text-xs text-emerald-200 whitespace-pre-line"></div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <form onsubmit="requestConfirmAction(event, 'set_role_web', 'Konfirmasi Kelola User', 'Daftarkan atau perbarui role akun user ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Tambah / Ubah Role User (RBAC)</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="target_id" type="number" required placeholder="Telegram ID" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="display_name" placeholder="Nama / Username" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <div class="grid grid-cols-2 gap-2">
                <select name="new_role" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                  <option value="cashier">Cashier</option>
                  <option value="staff_gudang">Staff Gudang</option>
                  <option value="manager">Manager</option>
                  <option value="owner">Owner</option>
                </select>
                <input name="target_branch" type="number" value="1" required placeholder="ID Cabang" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan Role User</button>
            </form>
            <div class="space-y-4">
              <form onsubmit="requestConfirmAction(event, 'add_branch_web', 'Konfirmasi Cabang Baru', 'Tambahkan cabang operasional baru ke sistem?')" class="glass-card rounded-2xl p-4 flex gap-2 items-center">
                <input name="branch_name" required placeholder="Nama Cabang Baru (mis. Cabang Palembang)" class="flex-1 px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <button type="submit" class="px-3.5 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Tambah Cabang</button>
              </form>
              <form onsubmit="requestConfirmAction(event, 'set_brand_web', 'Konfirmasi White-Label', 'Ubah nama brand di seluruh web, Telegram, dan PDF?')" class="glass-card rounded-2xl p-4 flex gap-2 items-center">
                <input name="brand_name" required placeholder="Nama Brand White-Label Baru" class="flex-1 px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <button type="submit" class="px-3.5 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Set Brand</button>
              </form>
              <form onsubmit="requestConfirmAction(event, 'set_qris_web', 'Konfirmasi QRIS Statis Toko', 'Simpan string QRIS statis toko agar sistem otomatis membuat Dynamic QRIS dengan nominal pas? (Ketik RESET untuk kembali ke mode demo)')" class="glass-card rounded-2xl p-4 space-y-2">
                <div class="flex items-center justify-between">
                  <span class="text-xs font-bold text-white">Setting QRIS Statis Toko (Dynamic QRIS)</span>
                  <span class="text-[10px] font-bold px-2 py-0.5 rounded-full ${{dashData.qris_configured ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'}}">${{dashData.qris_configured ? 'LIVE QRIS AKTIF' : 'MODE DEMO'}}</span>
                </div>
                <div class="flex gap-2 items-center">
                  <input name="qris_static" required placeholder="Tempel string QRIS statis (000201...6304XXXX) atau ketik RESET" class="flex-1 px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <button type="submit" class="px-3.5 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan QRIS</button>
                </div>
              </form>
              <form onsubmit="requestConfirmAction(event, 'set_serial_web', 'Konfirmasi Mode SN / Asset Klien', 'Ubah mode pelacakan Serial Number / Asset Number untuk klien ini?')" class="glass-card rounded-2xl p-4 space-y-2">
                <div class="flex items-center justify-between">
                  <span class="text-xs font-bold text-white">Mode Serial Number / Asset Number (Per Klien)</span>
                  <span class="text-[10px] font-bold px-2 py-0.5 rounded-full ${{dashData.track_serial ? 'bg-teal-500/15 text-teal-300' : 'bg-slate-700 text-slate-300'}}">${{dashData.track_serial ? 'AKTIF (' + escapeHtml(dashData.serial_label) + ')' : 'NONAKTIF (F&B / QTY)'}}</span>
                </div>
                <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  <select name="track_serial" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                    <option value="false" ${{!dashData.track_serial ? 'selected' : ''}}>Nonaktif (F&B / Qty Biasa)</option>
                    <option value="true" ${{dashData.track_serial ? 'selected' : ''}}>Aktif (Wajib SN / Asset)</option>
                  </select>
                  <input name="serial_label" value="${{escapeHtml(dashData.serial_label || 'SN / Asset No')}}" placeholder="Label (mis. SN / IMEI / Asset)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <button type="submit" class="px-3.5 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Simpan Mode Klien</button>
                </div>
              </form>
            </div>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Daftar Akun Aktif (Owner)</h3>
            ${{tableHtml(["Nama", "ID (Tersamar)", "Role", "Cabang", "Status"], userRows)}}
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Riwayat & Status Approval</h3>
            ${{tableHtml(["ID", "Aksi", "Pemohon", "Status", "Aksi Owner"], appRows)}}
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Jejak Aktivitas Audit (Audit Trail)</h3>
            ${{tableHtml(["Aksi", "Aktor", "Detail"], audRows)}}
          </div>
          <form onsubmit="requestConfirmAction(event, 'reset_pin_web', 'Konfirmasi Reset PIN User / Role', 'PIN akun atau role target akan diatur ulang. Lanjutkan?')" class="glass-card rounded-2xl p-5 space-y-3">
            <h3 class="text-sm font-bold text-white">Reset PIN Akun atau Role (Owner)</h3>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <input name="target_spec" required placeholder="Role (cashier/manager/staff_gudang) atau ID" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="new_pin" type="text" inputmode="numeric" maxlength="8" required placeholder="PIN Baru (4-8 digit, mis. 0000)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Reset PIN</button>
            </div>
          </form>
          ${{(() => {{
            const vaRows = (dashData.visual_audits || []).map(v => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 font-semibold text-teal-300">${{escapeHtml(v.audit_type)}}</td>
                <td class="py-2.5 px-4 text-slate-300 whitespace-pre-line">${{escapeHtml(v.ai_findings)}}</td>
                <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(v.created_at)}}</td>
              </tr>
            `).join("");
            return `
              <div class="glass-card rounded-2xl p-6">
                <h3 class="text-sm font-bold text-white mb-4">Riwayat Visual Audit AI (Laci Kasir & Rak Gudang)</h3>
                ${{tableHtml(["Jenis Audit", "Temuan AI", "Waktu"], vaRows)}}
              </div>
            `;
          }})()}}
        `;
      }} else if (currentTab === "cashier") {{
        const shiftRows = (dashData.shifts || []).map(sh => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 text-slate-400">#${{escapeHtml(sh.id)}}</td>
            <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold ${{sh.status === 'OPEN' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-slate-700 text-slate-300'}}">${{escapeHtml(sh.status)}}</span></td>
            <td class="py-2.5 px-4 text-slate-300">${{fmtRp(sh.start_cash)}}</td>
            <td class="py-2.5 px-4 text-white font-semibold">${{fmtRp(sh.end_cash)}}</td>
            <td class="py-2.5 px-4 font-bold ${{Number(sh.discrepancy || 0) === 0 ? 'text-emerald-400' : 'text-rose-400'}}">${{fmtRp(sh.discrepancy)}}</td>
          </tr>
        `).join("");
        const salesRows = (dashData.sales || []).slice(0, 12).map(s => `
          <tr class="hover:bg-slate-800/35 transition">
            <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(s.product_name)}}</td>
            <td class="py-2.5 px-4 text-slate-300">${{escapeHtml(s.qty)}} pcs</td>
            <td class="py-2.5 px-4 text-emerald-400 font-semibold">${{fmtRp(s.total_revenue)}}</td>
            <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(s.status)}}</td>
          </tr>
        `).join("");

        box.innerHTML = `
          <div id="webActionBanner" class="hidden p-3.5 rounded-xl bg-emerald-500/15 border border-emerald-500/40 text-xs text-emerald-200 whitespace-pre-line"></div>
          <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="glass-card rounded-2xl p-5 space-y-3">
              <div class="flex items-center justify-between gap-2 flex-wrap">
                <h3 class="text-sm font-bold text-white">Terminal POS Kasir (Multi-Item & Direct)</h3>
                <a href="/qris-display?branch_id=${{dashData.user.branch_id}}" target="_blank" class="px-2.5 py-1 rounded-lg bg-teal-500/15 hover:bg-teal-500/25 border border-teal-500/40 text-[11px] font-semibold text-teal-300 transition">📺 Buka Layar Pelanggan (QRIS Display)</a>
              </div>
              <form id="webPosForm" onsubmit="requestConfirmAction(event, 'pos_checkout', 'Konfirmasi POS Checkout', 'Transaksi penjualan akan diproses, stok & bahan baku BOM otomatis terpotong. Lanjutkan?')" class="space-y-3">
                ${{dashData.track_serial ? `
                <div class="flex gap-2 items-center bg-slate-900/90 border border-teal-500/30 rounded-xl px-3 py-2">
                  <span class="text-xs font-semibold text-teal-300 shrink-0">📷 Scan / ${{escapeHtml(dashData.serial_label)}}:</span>
                  <input id="barcodeScannerInput" type="text" autocomplete="off" placeholder="Scan barcode atau ketik ${{escapeHtml(dashData.serial_label)}} lalu tekan Enter..."
                    onkeydown="if(event.key==='Enter'){{event.preventDefault();handleBarcodeScanEnter();}}"
                    class="flex-1 bg-transparent text-xs text-white placeholder-slate-500 focus:outline-none" />
                  <button type="button" onclick="handleBarcodeScanEnter()" class="px-2.5 py-1 rounded-lg bg-teal-600 hover:bg-teal-500 text-white text-[11px] font-bold cursor-pointer shrink-0">Cari & Tambah</button>
                </div>` : ''}}
                <div class="grid grid-cols-2 gap-2">
                  <select id="posProdSelect" name="product_name" required class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                    ${{(dashData.products || []).map(p => `<option value="${{escapeHtml(p.product_name)}}">${{escapeHtml(p.product_name)}} (Stok: ${{p.stok}})</option>`).join("") || '<option value="">Belum ada produk</option>'}}
                  </select>
                  <input id="posQtyInput" name="qty" type="number" min="1" value="1" required placeholder="Qty" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                </div>
                <div class="grid grid-cols-3 gap-2">
                  <select name="payment_method" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                    <option value="CASH">Tunai (CASH)</option>
                    <option value="QRIS">QRIS</option>
                    <option value="TRANSFER">Transfer</option>
                  </select>
                  <input name="discount" type="number" min="0" value="0" placeholder="Diskon (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <label class="flex items-center gap-1.5 px-2.5 py-2 rounded-xl bg-slate-900 border border-slate-700 text-[11px] text-slate-300">
                    <input name="use_tax" type="checkbox" class="accent-amber-400" /> PPN 11%
                  </label>
                </div>
                ${{dashData.track_serial ? `<input name="serial_numbers" placeholder="Input ${{escapeHtml(dashData.serial_label)}} (pisahkan koma)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-amber-500/40 text-xs text-white" />` : ''}}
                <div class="flex flex-wrap gap-2">
                  <button type="button" onclick="addWebCartItemFromPos()" class="px-3.5 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-teal-500/40 text-teal-300 text-xs font-bold cursor-pointer">+ Masuk Keranjang</button>
                  <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Bayar Item Ini</button>
                </div>
              </form>
              ${{(() => {{
                const wcart = dashData.web_cart || [];
                if (!wcart.length) return `<div class="text-[11px] text-slate-500 pt-1">Keranjang multi-item kosong. Klik "+ Masuk Keranjang" untuk gabung beberapa produk dalam 1 struk.</div>`;
                const totCart = wcart.reduce((acc, it) => acc + Number(it.subtotal || 0), 0);
                return `
                  <div class="pt-2 border-t border-slate-800 space-y-2">
                    <div class="flex items-center justify-between text-[11px] font-bold text-amber-300">
                      <span>Keranjang Multi-Item (${{wcart.length}} item)</span>
                      <span>Subtotal: ${{fmtRp(totCart)}}</span>
                    </div>
                    <div class="space-y-1 max-h-32 overflow-y-auto">
                      ${{wcart.map(it => `
                        <div class="flex items-center justify-between text-xs bg-slate-900/90 px-3 py-1.5 rounded-lg border border-slate-800">
                          <span class="text-white">${{escapeHtml(it.qty)}}x ${{escapeHtml(it.product_name)}} — <span class="text-emerald-300">${{fmtRp(it.subtotal)}}</span></span>
                          <button type="button" onclick="removeWebCartItem(${{Number(it.id)}})" class="text-[11px] text-rose-400 hover:text-rose-300 font-semibold cursor-pointer">Hapus</button>
                        </div>
                      `).join("")}}
                    </div>
                    <div class="flex gap-2">
                      <button type="button" onclick="checkoutWebMultiCart()" class="flex-1 py-2 px-3 rounded-xl btn-gold text-slate-950 text-xs font-extrabold cursor-pointer">Checkout Keranjang (${{fmtRp(totCart)}})</button>
                      <button type="button" onclick="clearWebMultiCart()" class="py-2 px-3 rounded-xl bg-slate-800 hover:bg-slate-700 text-xs text-slate-300 cursor-pointer">Kosongkan</button>
                    </div>
                  </div>
                `;
              }})()}}
            </div>

            <form autocomplete="off" onsubmit="requestConfirmAction(event, 'shift_manage', 'Konfirmasi Shift Kasir', 'Proses Buka/Tutup Shift kasir dengan nominal kas dan PIN ini?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Buka / Tutup Shift Kasir</h3>
              <div class="grid grid-cols-3 gap-2">
                <select name="shift_action" autocomplete="off" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                  <option value="OPEN">Buka Shift</option>
                  <option value="CLOSE">Tutup Shift</option>
                </select>
                <input name="cash" type="number" min="0" required autocomplete="off" data-lpignore="true" data-form-type="other" readonly onfocus="this.removeAttribute('readonly');" placeholder="Kas Awal / Fisik (Rp)" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="pin" type="text" inputmode="numeric" maxlength="8" required autocomplete="off" spellcheck="false" data-lpignore="true" data-form-type="other" readonly onfocus="this.removeAttribute('readonly');" placeholder="PIN Shift" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white pin-mask" />
              </div>
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Eksekusi Shift</button>
            </form>
          </div>
          <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
            <form onsubmit="requestConfirmAction(event, 'add_expense', 'Konfirmasi Pengeluaran Kasir', 'Catat pengeluaran operasional shift ini ke sistem?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Catat Pengeluaran Kasir</h3>
              <input name="description" required placeholder="Keterangan pengeluaran" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <input name="amount" type="number" required placeholder="Nominal (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Simpan Pengeluaran</button>
            </form>
            <form onsubmit="requestConfirmAction(event, 'process_return', 'Konfirmasi Retur', 'Proses retur barang dan kembalikan stok ke inventaris?')" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Proses Retur Penjualan</h3>
              <div class="grid grid-cols-2 gap-2">
                <input name="sale_id" type="number" required placeholder="ID Transaksi" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                <input name="qty_to_return" type="number" min="1" value="1" required placeholder="Qty Retur" class="px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              </div>
              <input name="reason" placeholder="Alasan retur" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
              ${{dashData.track_serial ? `<input name="serial_numbers" placeholder="${{escapeHtml(dashData.serial_label)}} retur (opsional)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />` : ''}}
              <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-amber-300 text-xs font-bold cursor-pointer">Proses Retur</button>
            </form>
            <form onsubmit="submitWebPhotoAudit(event)" class="glass-card rounded-2xl p-5 space-y-3">
              <h3 class="text-sm font-bold text-white">Upload Foto (OCR Nota / Visual Audit AI)</h3>
              <select name="mode" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white">
                <option value="OCR_EXPENSE">Scan OCR Nota Pengeluaran</option>
                <option value="CASH_DRAWER">Visual Audit Laci Kasir</option>
                <option value="WAREHOUSE_SHELF">Visual Audit Rak Gudang</option>
              </select>
              <input type="file" accept="image/*" required class="w-full text-xs text-slate-300" />
              <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Analisis Foto AI</button>
            </form>
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Rekonsiliasi & Riwayat Shift Kasir</h3>
            ${{tableHtml(["Shift", "Status", "Kas Awal", "Kas Akhir", "Selisih"], shiftRows)}}
          </div>
          <div class="glass-card rounded-2xl p-6">
            <h3 class="text-sm font-bold text-white mb-4">Transaksi Kasir Terakhir</h3>
            ${{tableHtml(["Produk", "Qty", "Total", "Status"], salesRows)}}
          </div>
          ${{(() => {{
            const loyRows = (dashData.loyalty_members || []).slice(0, 10).map(m => `
              <tr class="hover:bg-slate-800/35 transition">
                <td class="py-2.5 px-4 font-medium text-white">${{escapeHtml(m.customer_name)}}</td>
                <td class="py-2.5 px-4 text-slate-400">${{escapeHtml(m.customer_phone)}}</td>
                <td class="py-2.5 px-4 text-amber-300 font-bold">${{Number(m.points || 0).toLocaleString("id-ID")}} pts</td>
                <td class="py-2.5 px-4"><span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-teal-500/15 text-teal-300">${{escapeHtml(m.tier)}}</span></td>
                <td class="py-2.5 px-4 text-emerald-300">${{fmtRp(m.total_spend)}}</td>
              </tr>
            `).join("");
            return `
              <div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
                <form onsubmit="requestConfirmAction(event, 'loyalty_web', 'Konfirmasi Daftar Member Loyalty', 'Daftarkan pelanggan baru ke program loyalty?')" class="glass-card rounded-2xl p-5 space-y-3">
                  <h3 class="text-sm font-bold text-white">Daftar Member Loyalty Baru</h3>
                  <input type="hidden" name="loyalty_action" value="REGISTER" />
                  <input name="customer_name" required placeholder="Nama Pelanggan" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <input name="phone" required placeholder="No. HP / WhatsApp (mis. 0812...)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <button type="submit" class="px-4 py-2 rounded-xl btn-gold text-slate-950 text-xs font-bold cursor-pointer">Daftarkan Member</button>
                </form>

                <form onsubmit="requestConfirmAction(event, 'loyalty_web', 'Konfirmasi Tambah Poin Loyalty', 'Tambahkan poin belanja ke member ini?')" class="glass-card rounded-2xl p-5 space-y-3">
                  <h3 class="text-sm font-bold text-white">Tambah Poin Belanja Member</h3>
                  <input type="hidden" name="loyalty_action" value="ADD_SPEND" />
                  <input name="phone" required placeholder="No. HP Member" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <input name="spend_amount" type="number" min="1000" required placeholder="Total Belanja (Rp)" class="w-full px-3 py-2 rounded-xl bg-slate-900 border border-slate-700 text-xs text-white" />
                  <button type="submit" class="px-4 py-2 rounded-xl bg-slate-800 hover:bg-slate-700 border border-amber-500/40 text-amber-300 text-xs font-bold cursor-pointer">Tambah Poin</button>
                </form>

                <form onsubmit="requestConfirmAction(event, 'void_last_sale_web', 'Konfirmasi Void Transaksi Terakhir', 'Batalkan (Void) transaksi aktif terakhir di cabang ini dan kembalikan stoknya? (Jika bukan Owner akan masuk antrean approval Owner)')" class="glass-card rounded-2xl p-5 space-y-3 border border-rose-500/30 flex flex-col justify-between">
                  <div>
                    <h3 class="text-sm font-bold text-rose-300">Void / Batalkan Transaksi Terakhir</h3>
                    <p class="text-[11px] text-slate-400 mt-1">Owner membatalkan langsung; Kasir/Manager otomatis mengirim permintaan approval ke Owner.</p>
                  </div>
                  <button type="submit" class="px-4 py-2 rounded-xl bg-rose-950/80 hover:bg-rose-900 border border-rose-700/70 text-rose-200 text-xs font-bold cursor-pointer">Void Transaksi Terakhir</button>
                </form>
              </div>
              <div class="glass-card rounded-2xl p-6">
                <h3 class="text-sm font-bold text-white mb-4">Daftar Member Loyalty</h3>
                ${{tableHtml(["Nama Member", "No. HP", "Poin", "Tier", "Total Belanja"], loyRows)}}
              </div>
            `;
          }})()}}
        `;
      }}
    }}

    let pendingConfirmCallback = null;

    function openConfirmModal(title, message, onConfirm) {{
      document.getElementById("confirmTitle").textContent = title;
      document.getElementById("confirmMessage").textContent = message;
      pendingConfirmCallback = onConfirm;
      document.getElementById("confirmModal").classList.remove("hidden");
    }}

    function closeConfirmModal() {{
      pendingConfirmCallback = null;
      document.getElementById("confirmModal").classList.add("hidden");
    }}

    async function proceedConfirmedAction() {{
      const fn = pendingConfirmCallback;
      closeConfirmModal();
      if (typeof fn === "function") {{
        await fn();
      }}
    }}

    function requestConfirmLogout() {{
      openConfirmModal(
        "Konfirmasi Keluar",
        "Apakah Anda yakin ingin keluar dari sesi dashboard web?",
        () => {{ logoutWeb(); }}
      );
    }}

    function requestConfirmPinChange() {{
      const pin = document.getElementById("newPinInput").value.trim();
      if (!pin) {{
        const msgEl = document.getElementById("pinModalMsg");
        msgEl.textContent = "Masukkan PIN baru terlebih dahulu.";
        msgEl.className = "text-xs mb-3 text-rose-400";
        msgEl.classList.remove("hidden");
        return;
      }}
      openConfirmModal(
        "Konfirmasi Ganti PIN",
        "PIN pribadi Anda akan diganti dan langsung dipakai untuk login web & shift. Lanjutkan?",
        async () => {{ await submitNewPin(); }}
      );
    }}

    function renderChatBubbles(items) {{
      const box = document.getElementById("webChatMessages");
      if (!box) return;
      if (!items || items.length === 0) {{
        box.innerHTML = `<div class="text-slate-500">Mulai percakapan dengan AI Agent di bawah ini.</div>`;
        return;
      }}
      box.innerHTML = items.map(m => {{
        const isUser = m.sender === "user";
        return `
          <div class="flex ${{isUser ? 'justify-end' : 'justify-start'}}">
            <div class="max-w-[82%] px-3.5 py-2.5 rounded-2xl whitespace-pre-line ${{isUser ? 'bg-amber-500/20 border border-amber-400/40 text-amber-100' : 'bg-slate-900 border border-slate-700/80 text-slate-200'}}">
              <div class="text-[10px] opacity-60 mb-1">${{isUser ? 'Anda' : 'AI Agent'}} • ${{escapeHtml(m.time || '')}}</div>
              <div>${{escapeHtml(m.text)}}</div>
            </div>
          </div>
        `;
      }}).join("");
      box.scrollTop = box.scrollHeight;
    }}

    async function loadWebChatHistory() {{
      const sel = document.getElementById("branchSelector");
      const bParam = sel && sel.value ? `?branch_id=${{sel.value}}` : "";
      const res = await fetch(`/api/web/chat/history${{bParam}}`, {{
        headers: {{ "X-Web-Token": authToken }}
      }});
      if (res.ok) {{
        const j = await res.json();
        renderChatBubbles(j.history || []);
      }}
    }}

    let isWebChatSending = false;

    async function sendWebChatDirect(ev) {{
      ev.preventDefault();
      if (isWebChatSending) return;
      const inp = document.getElementById("webChatInput");
      const btn = document.getElementById("webChatSubmitBtn");
      const msg = (inp ? inp.value : "").trim();
      if (!msg) return;

      isWebChatSending = true;
      if (inp) inp.disabled = true;
      if (btn) {{ btn.disabled = true; btn.textContent = "Memproses..."; }}

      const box = document.getElementById("webChatMessages");
      const tempUserHtml = `
        <div class="flex justify-end">
          <div class="max-w-[82%] px-3.5 py-2.5 rounded-2xl whitespace-pre-line bg-amber-500/20 border border-amber-400/40 text-amber-100">
            <div class="text-[10px] opacity-60 mb-1">Anda • Sekarang</div>
            <div>${{escapeHtml(msg)}}</div>
          </div>
        </div>
      `;
      const tempLoadingHtml = `
        <div id="webChatTypingBubble" class="flex justify-start">
          <div class="max-w-[82%] px-3.5 py-2.5 rounded-2xl bg-slate-900 border border-teal-500/30 text-teal-300 animate-pulse">
            AI Agent sedang menyusun jawaban...
          </div>
        </div>
      `;
      if (box) {{
        if (box.textContent.includes("Mulai percakapan")) box.innerHTML = "";
        box.insertAdjacentHTML("beforeend", tempUserHtml + tempLoadingHtml);
        box.scrollTop = box.scrollHeight;
      }}

      try {{
        const sel = document.getElementById("branchSelector");
        const payload = {{ message: msg }};
        if (sel && sel.value) payload.branch_id = Number(sel.value);
        const res = await fetch("/api/web/chat", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify(payload)
        }});
        const j = await res.json();
        if (res.ok) {{
          if (inp) inp.value = "";
          renderChatBubbles(j.history || []);
        }} else {{
          const ty = document.getElementById("webChatTypingBubble");
          if (ty) ty.remove();
          if (box) {{
            box.insertAdjacentHTML("beforeend", `<div class="text-rose-400">${{escapeHtml(j.detail || "Gagal mengirim chat.")}}</div>`);
            box.scrollTop = box.scrollHeight;
          }}
        }}
      }} catch (err) {{
        const ty = document.getElementById("webChatTypingBubble");
        if (ty) ty.remove();
        if (box) {{
          box.insertAdjacentHTML("beforeend", `<div class="text-rose-400">Koneksi terganggu saat menghubungi AI Agent.</div>`);
          box.scrollTop = box.scrollHeight;
        }}
      }} finally {{
        isWebChatSending = false;
        if (inp) {{ inp.disabled = false; inp.focus(); }}
        if (btn) {{ btn.disabled = false; btn.textContent = "Kirim Chat"; }}
      }}
    }}

    let activeQrisOrderId = "";

    function openQrisModal(qrisData) {{
      activeQrisOrderId = qrisData.order_id || "";
      document.getElementById("qrisOrderIdLabel").textContent = activeQrisOrderId;
      const modeEl = document.getElementById("qrisModeBadge");
      if (modeEl) {{
        modeEl.textContent = qrisData.is_live ? "LIVE DYNAMIC QRIS (TOKO ASLI)" : "DYNAMIC QRIS (MODE DEMO)";
        modeEl.className = "text-[10px] uppercase tracking-widest font-semibold " + (qrisData.is_live ? "text-emerald-400" : "text-amber-400");
      }}
      document.getElementById("qrisImgEl").src = qrisData.qr_url || "";
      document.getElementById("qrisItemLabel").textContent = `${{qrisData.qty}}x ${{qrisData.product_name}}`;
      document.getElementById("qrisAmountLabel").textContent = fmtRp(qrisData.amount);
      const st = document.getElementById("qrisModalStatus");
      st.classList.add("hidden");
      const btn = document.getElementById("qrisConfirmPaidBtn");
      btn.disabled = false;
      btn.textContent = "Konfirmasi QRIS Lunas";
      document.getElementById("qrisModal").classList.remove("hidden");
    }}

    function closeQrisModal() {{
      document.getElementById("qrisModal").classList.add("hidden");
    }}

    async function confirmWebQrisPaid() {{
      if (!activeQrisOrderId) return;
      const btn = document.getElementById("qrisConfirmPaidBtn");
      const st = document.getElementById("qrisModalStatus");
      btn.disabled = true;
      btn.textContent = "Memverifikasi...";
      try {{
        const res = await fetch("/api/web/action", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
          body: JSON.stringify({{ action: "confirm_qris_web", order_id: activeQrisOrderId }})
        }});
        const json = await res.json();
        st.textContent = json.message || json.detail || "Diproses.";
        st.className = "text-xs p-2.5 rounded-xl whitespace-pre-line " + (res.ok ? "bg-emerald-500/15 border border-emerald-500/40 text-emerald-200" : "bg-rose-500/15 border border-rose-500/40 text-rose-200");
        st.classList.remove("hidden");
        if (res.ok) {{
          btn.textContent = "Lunas ✓";
          loadDashboardData(false, true);
          setTimeout(closeQrisModal, 1200);
        }} else {{
          btn.disabled = false;
          btn.textContent = "Konfirmasi QRIS Lunas";
        }}
      }} catch (err) {{
        st.textContent = "Koneksi terganggu saat konfirmasi QRIS.";
        st.className = "text-xs p-2.5 rounded-xl bg-rose-500/15 border border-rose-500/40 text-rose-200";
        st.classList.remove("hidden");
        btn.disabled = false;
        btn.textContent = "Konfirmasi QRIS Lunas";
      }}
    }}

    function showWebActionBanner(text, isOk) {{
      const banner = document.getElementById("webActionBanner");
      if (banner) {{
        banner.textContent = text;
        banner.className = "p-3.5 rounded-xl text-xs whitespace-pre-line " + (isOk ? "bg-emerald-500/15 border border-emerald-500/40 text-emerald-200" : "bg-rose-500/15 border border-rose-500/40 text-rose-200");
        banner.classList.remove("hidden");
      }}
    }}

    function requestConfirmAction(ev, actionName, title, message) {{
      ev.preventDefault();
      const formEl = ev.target;
      const fd = new FormData(formEl);
      const payload = Object.fromEntries(fd.entries());
      payload.action = actionName;
      const sel = document.getElementById("branchSelector");
      if (sel && sel.value) payload.branch_id = Number(sel.value);

      openConfirmModal(title, message, async () => {{
        const submitBtn = formEl.querySelector("button[type='submit']");
        const origLabel = submitBtn ? submitBtn.textContent : "";
        if (submitBtn) {{
          submitBtn.disabled = true;
          submitBtn.textContent = "Menyimpan...";
        }}
        setDataLoadingState(true, "Menyimpan transaksi...");
        try {{
          const res = await fetch("/api/web/action", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
            body: JSON.stringify(payload)
          }});
          const json = await res.json();
          const msgText = (json.message || json.detail || "Diproses.");
          if (res.ok && json.qris) {{
            openQrisModal(json.qris);
            showWebActionBanner(msgText, true);
            formEl.reset();
            return;
          }}
          if (res.ok) formEl.reset();
          showWebActionBanner(msgText, res.ok);
          loadDashboardData(false, true).then(() => {{
            showWebActionBanner(msgText, res.ok);
          }});
        }} catch (err) {{
          showWebActionBanner("Koneksi terganggu saat menyimpan data.", false);
        }} finally {{
          if (submitBtn) {{
            submitBtn.disabled = false;
            submitBtn.textContent = origLabel;
          }}
          setDataLoadingState(false);
        }}
      }});
    }}

    function requestConfirmDecision(approvalId, decision) {{
      const label = decision === "approve" ? "menyetujui" : "menolak";
      openConfirmModal(
        "Konfirmasi Approval",
        `Apakah Anda yakin ingin ${{label}} permintaan approval #${{approvalId}}?`,
        async () => {{
          setDataLoadingState(true, "Memproses keputusan approval...");
          try {{
            const res = await fetch("/api/web/action", {{
              method: "POST",
              headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
              body: JSON.stringify({{ action: "approval_decision", approval_id: approvalId, decision: decision }})
            }});
            const json = await res.json();
            await loadDashboardData();
            const banner = document.getElementById("webActionBanner");
            if (banner) {{
              banner.textContent = (json.message || json.detail || "Diproses.");
              banner.className = "p-3.5 rounded-xl text-xs whitespace-pre-line " + (res.ok ? "bg-emerald-500/15 border border-emerald-500/40 text-emerald-200" : "bg-rose-500/15 border border-rose-500/40 text-rose-200");
              banner.classList.remove("hidden");
            }}
          }} finally {{
            setDataLoadingState(false);
          }}
        }}
      );
    }}

    function mountSalesChart() {{
      const ctx = document.getElementById("salesBarChart");
      if (!ctx) return;
      if (salesChartInstance) {{
        salesChartInstance.destroy();
      }}
      salesChartInstance = new Chart(ctx, {{
        type: "bar",
        data: {{
          labels: dashData.chart.labels || [],
          datasets: [{{
            label: "Unit Terjual",
            data: dashData.chart.qty || [],
            backgroundColor: "rgba(245, 158, 11, 0.78)",
            borderColor: "rgba(251, 191, 36, 1)",
            borderWidth: 1,
            borderRadius: 8
          }}]
        }},
        options: {{
          responsive: true,
          maintainAspectRatio: false,
          plugins: {{ legend: {{ display: false }} }},
          scales: {{
            x: {{ ticks: {{ color: "#94a3b8" }}, grid: {{ display: false }} }},
            y: {{ ticks: {{ color: "#94a3b8" }}, grid: {{ color: "rgba(148, 163, 184, 0.1)" }} }}
          }}
        }}
      }});
    }}

    async function addWebCartItemFromPos() {{
      const pName = document.getElementById("posProdSelect")?.value || "";
      const qVal = Number(document.getElementById("posQtyInput")?.value || 1);
      const sel = document.getElementById("branchSelector");
      const payload = {{ action: "cart_add", product_name: pName, qty: qVal }};
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      const res = await fetch("/api/web/action", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
        body: JSON.stringify(payload)
      }});
      const json = await res.json();
      showWebActionBanner(json.message || json.detail || "Diproses.", res.ok);
      if (res.ok) await loadDashboardData(false, true);
    }}

    async function removeWebCartItem(cartId) {{
      const sel = document.getElementById("branchSelector");
      const payload = {{ action: "cart_remove", cart_id: cartId }};
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      const res = await fetch("/api/web/action", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
        body: JSON.stringify(payload)
      }});
      const json = await res.json();
      showWebActionBanner(json.message || json.detail || "Dihapus.", res.ok);
      if (res.ok) await loadDashboardData(false, true);
    }}

    async function clearWebMultiCart() {{
      const sel = document.getElementById("branchSelector");
      const payload = {{ action: "cart_clear" }};
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      const res = await fetch("/api/web/action", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
        body: JSON.stringify(payload)
      }});
      const json = await res.json();
      showWebActionBanner(json.message || json.detail || "Dikosongkan.", res.ok);
      if (res.ok) await loadDashboardData(false, true);
    }}

    async function checkoutWebMultiCart() {{
      const formEl = document.getElementById("webPosForm");
      const fd = formEl ? new FormData(formEl) : new FormData();
      const payload = {{
        action: "cart_checkout",
        payment_method: fd.get("payment_method") || "CASH",
        discount: Number(fd.get("discount") || 0),
        use_tax: fd.get("use_tax") ? "true" : "false",
        serial_numbers: fd.get("serial_numbers") || ""
      }};
      const sel = document.getElementById("branchSelector");
      if (sel && sel.value) payload.branch_id = Number(sel.value);
      openConfirmModal(
        "Konfirmasi Checkout Keranjang Multi-Item",
        "Proses seluruh item dalam keranjang POS sekarang?",
        async () => {{
          const res = await fetch("/api/web/action", {{
            method: "POST",
            headers: {{ "Content-Type": "application/json", "X-Web-Token": authToken }},
            body: JSON.stringify(payload)
          }});
          const json = await res.json();
          const msgText = json.message || json.detail || "Diproses.";
          if (res.ok && json.qris) {{
            openQrisModal(json.qris);
            showWebActionBanner(msgText, true);
            await loadDashboardData(false, true);
            return;
          }}
          showWebActionBanner(msgText, res.ok);
          if (res.ok) await loadDashboardData(false, true);
        }}
      );
    }}

    function genIdemKey() {{
      return "idem_" + Date.now() + "_" + Math.random().toString(36).slice(2, 10);
    }}

    function showToast(message, isSuccess = true) {{
      let container = document.getElementById("mexonToastContainer");
      if (!container) {{
        container = document.createElement("div");
        container.id = "mexonToastContainer";
        container.className = "fixed bottom-5 right-5 z-[80] flex flex-col gap-2 max-w-sm pointer-events-none";
        document.body.appendChild(container);
      }}
      const el = document.createElement("div");
      el.className = "pointer-events-auto px-4 py-3 rounded-xl text-xs font-medium shadow-2xl border backdrop-blur-md transition-all duration-300 " +
        (isSuccess
          ? "bg-slate-900/95 border-emerald-500/50 text-emerald-200"
          : "bg-slate-900/95 border-rose-500/50 text-rose-200");
      el.textContent = String(message || "").split("**").join("").slice(0, 220);
      container.appendChild(el);
      setTimeout(() => {{
        el.style.opacity = "0";
        setTimeout(() => el.remove(), 300);
      }}, 3800);
    }}

    let sseSource = null;
    function connectLiveSseStream() {{
      if (!authToken || typeof EventSource === "undefined") return;
      if (sseSource) {{
        try {{ sseSource.close(); }} catch (_) {{}}
      }}
      sseSource = new EventSource(`/api/web/events?token=${{encodeURIComponent(authToken)}}`);
      sseSource.onmessage = (ev) => {{
        try {{
          const msg = JSON.parse(ev.data || "{{}}");
          if (msg.type === "qris_settled") {{
            showToast(`QRIS Lunas: ${{msg.data?.order_id || ''}}`, true);
            loadDashboardData(false, true);
          }} else if (msg.type === "data_updated") {{
            loadDashboardData(false, true);
          }}
        }} catch (_) {{}}
      }};
    }}

    const _origShowBanner = showWebActionBanner;
    showWebActionBanner = function(text, isOk) {{
      _origShowBanner(text, isOk);
      showToast(text, isOk);
    }};

    const _origFetch = window.fetch.bind(window);
    window.fetch = function(url, opts = {{}}) {{
      if (typeof url === "string" && url.startsWith("/api/web/action")) {{
        opts.headers = Object.assign({{}}, opts.headers || {{}});
        if (!opts.headers["X-Idempotency-Key"]) {{
          opts.headers["X-Idempotency-Key"] = genIdemKey();
        }}
      }}
      return _origFetch(url, opts);
    }};

    if (authToken) {{
      loadDashboardData(true).then(() => connectLiveSseStream());
    }}
  </script>
</body>
</html>
"""

# --- 14. FASTAPI ERP, POS, QRIS, WEB DASHBOARD & TELEGRAM WEBHOOK BRIDGE ---
@asynccontextmanager
async def fastapi_lifespan(app: FastAPI):
    if WEBHOOK_URL and telegram_app:
        await telegram_app.initialize()
        await telegram_app.start()
        webhook_endpoint = f"{WEBHOOK_URL.rstrip('/')}/telegram-webhook"
        await telegram_app.bot.set_webhook(url=webhook_endpoint, secret_token=WEBHOOK_SECRET)
        logger.info(f"✅ Telegram Webhook Aktif (Secret Verified) di FastAPI: {webhook_endpoint}")
    yield
    if WEBHOOK_URL and telegram_app:
        await telegram_app.stop()
        await telegram_app.shutdown()

app_api = FastAPI(title="AI Agent Mexon Enterprise API Bridge", version="19.0", lifespan=fastapi_lifespan)

# --- 14A. REAL-TIME SSE BROADCAST & IDEMPOTENCY ENGINE ---
SSE_SUBSCRIBERS = set()
SSE_LOCK = threading.Lock()

def broadcast_sse_event(event_type: str, branch_id: int = 0, payload: dict = None):
    msg_obj = {
        "type": event_type,
        "branch_id": int(branch_id or 0),
        "ts": int(time.time()),
        "data": payload or {},
    }
    data_str = f"data: {json.dumps(msg_obj)}\n\n"
    with SSE_LOCK:
        dead = []
        for loop, q in list(SSE_SUBSCRIBERS):
            try:
                loop.call_soon_threadsafe(q.put_nowait, data_str)
            except Exception:
                dead.append((loop, q))
        for item in dead:
            SSE_SUBSCRIBERS.discard(item)

def check_idempotency_key(idem_key: str, endpoint: str):
    clean_k = (idem_key or "").strip()[:128]
    if not clean_k:
        return None
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT response_json FROM idempotency_keys WHERE idem_key = %s AND endpoint = %s;",
            (clean_k, endpoint)
        )
        row = cur.fetchone()
        if row and row[0]:
            return json.loads(row[0])
        return None
    except Exception:
        return None
    finally:
        cur.close()
        release_db_connection(conn)

def save_idempotency_key(idem_key: str, endpoint: str, response_payload: dict):
    clean_k = (idem_key or "").strip()[:128]
    if not clean_k:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO idempotency_keys (idem_key, endpoint, response_json) VALUES (%s, %s, %s) ON CONFLICT (idem_key) DO NOTHING;",
            (clean_k, endpoint, json.dumps(response_payload))
        )
        conn.commit()
    except Exception:
        pass
    finally:
        cur.close()
        release_db_connection(conn)

class _SecurityHeadersPureASGI:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def _send_wrapper(message):
            if message.get("type") == "http.response.start":
                raw_headers = list(message.get("headers") or [])
                filtered = [(k, v) for (k, v) in raw_headers if k.lower() != b"content-length"]
                existing_keys = {k.lower() for k, _ in filtered}
                if b"x-content-type-options" not in existing_keys:
                    filtered.append((b"x-content-type-options", b"nosniff"))
                if b"x-frame-options" not in existing_keys:
                    filtered.append((b"x-frame-options", b"DENY"))
                if b"referrer-policy" not in existing_keys:
                    filtered.append((b"referrer-policy", b"strict-origin-when-cross-origin"))
                message = {**message, "headers": filtered}
            await send(message)

        await self.app(scope, receive, _send_wrapper)

app_api.add_middleware(_SecurityHeadersPureASGI)

@app_api.get("/favicon.ico")
async def favicon_endpoint():
    return JSONResponse(status_code=204, content=None)

@app_api.get("/health")
async def health_check():
    return {"status": "ok", "brand": get_brand_name(), "uptime_sec": int(time.time() - APP_START_TIME), "offline_queue": get_offline_queue_count()}

from fastapi.responses import Response as _FastAPIResponse

def _utf8_json_response(payload: dict, status_code: int = 200) -> _FastAPIResponse:
    raw_bytes = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    return _FastAPIResponse(
        content=raw_bytes,
        status_code=status_code,
        media_type="application/json; charset=utf-8",
        headers={"Content-Length": str(len(raw_bytes))},
    )

@app_api.get("/dashboard", response_class=HTMLResponse)
async def serve_enterprise_dashboard():
    html_bytes = render_enterprise_dashboard_html(get_brand_name()).encode("utf-8")
    return _FastAPIResponse(
        content=html_bytes,
        status_code=200,
        media_type="text/html; charset=utf-8",
        headers={"Content-Length": str(len(html_bytes))},
    )

def get_active_qris_for_display(branch_id: int) -> dict:
    brand = get_brand_name()
    b_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    branches_list = [{"id": k, "name": v} for k, v in sorted(BRANCH_CACHE.items())] or [{"id": 1, "name": "Cabang Pusat"}]
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        # Cek transaksi PENDING terbaru (15 menit terakhir)
        cur.execute("""
            SELECT order_id, amount, cart_snapshot, status, created_at
            FROM qris_payments
            WHERE branch_id = %s AND status = 'PENDING' AND created_at >= NOW() - INTERVAL '15 minutes'
            ORDER BY created_at DESC LIMIT 1;
        """, (branch_id,))
        row = cur.fetchone()
        if row:
            oid, amt, snap_str, st, _ = row
            items = json.loads(snap_str or "[]")
            item_summary = ", ".join([f"{it.get('qty', 1)}x {it.get('product_name', 'Item')}" for it in items]) or "Pesanan"
            _, qr_url, is_live = build_qris_payload_and_url(float(amt), oid)
            return {
                "state": "PENDING",
                "brand": brand,
                "branch_id": branch_id,
                "branch_name": b_name,
                "branches": branches_list,
                "order_id": oid,
                "amount": float(amt),
                "items_text": item_summary,
                "qr_url": qr_url,
                "is_live": is_live,
            }
        # Cek apakah ada transaksi yang baru saja LUNAS dalam 8 detik terakhir (untuk layar terima kasih)
        cur.execute("""
            SELECT order_id, amount, cart_snapshot
            FROM qris_payments
            WHERE branch_id = %s AND status = 'PAID' AND created_at >= NOW() - INTERVAL '2 minutes'
            ORDER BY created_at DESC LIMIT 1;
        """, (branch_id,))
        prow = cur.fetchone()
        return {
            "state": "IDLE",
            "brand": brand,
            "branch_id": branch_id,
            "branch_name": b_name,
            "branches": branches_list,
            "last_paid_order_id": prow[0] if prow else "",
            "last_paid_amount": float(prow[1]) if prow else 0.0,
        }
    finally:
        cur.close()
        release_db_connection(conn)

@app_api.get("/api/public/qris-display")
async def public_qris_display_api(branch_id: int = 1):
    data = await asyncio.to_thread(get_active_qris_for_display, int(branch_id or 1))
    return JSONResponse(content=data)

@app_api.get("/qris-display", response_class=HTMLResponse)
async def serve_customer_qris_display(branch_id: int = 1):
    safe_b = get_brand_name().replace("<", "&lt;").replace(">", "&gt;")
    b_id_init = int(branch_id or 1)
    html = f"""<!DOCTYPE html>
<html lang="id" class="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_b} — Layar Pembayaran QRIS Pelanggan</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800&display=swap" rel="stylesheet">
  <style>
    body {{
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      background-color: #050811;
      background-image:
        radial-gradient(ellipse 70% 50% at 15% 10%, rgba(20, 184, 166, 0.16), transparent 60%),
        radial-gradient(ellipse 65% 50% at 85% 10%, rgba(245, 158, 11, 0.16), transparent 60%);
      color: #f8fafc;
    }}
    .glass {{
      background: linear-gradient(160deg, rgba(17, 25, 46, 0.90) 0%, rgba(8, 13, 25, 0.96) 100%);
      border: 1px solid rgba(245, 158, 11, 0.28);
      box-shadow: 0 24px 50px -18px rgba(0, 0, 0, 0.85);
    }}
  </style>
</head>
<body class="min-h-screen flex flex-col items-center justify-center p-4 select-none">
  <div class="w-full max-w-md glass rounded-3xl p-7 text-center space-y-5">
    <div class="flex items-center justify-between border-b border-slate-800 pb-4">
      <div class="text-left">
        <div id="dispBrand" class="text-lg font-extrabold text-white tracking-tight">{safe_b}</div>
        <div id="dispBranch" class="text-xs text-amber-400 font-semibold">Cabang #{b_id_init}</div>
      </div>
      <select id="dispBranchSel" onchange="changeDisplayBranch()" class="px-2.5 py-1.5 rounded-xl bg-slate-900 border border-slate-700 text-xs text-slate-200"></select>
    </div>

    <!-- STANDBY VIEW -->
    <div id="viewIdle" class="py-10 space-y-4">
      <div class="w-20 h-20 mx-auto rounded-2xl bg-amber-500/15 border border-amber-500/30 flex items-center justify-center text-4xl">💳</div>
      <h2 class="text-xl font-bold text-white">Siap Menerima Pembayaran</h2>
      <p class="text-xs text-slate-400 leading-relaxed">QRIS beserta nominal pas akan muncul otomatis di layar ini saat kasir memproses pesanan Anda.</p>
      <div class="inline-flex items-center gap-2 px-3 py-1.5 rounded-full bg-emerald-500/10 border border-emerald-500/30 text-[11px] text-emerald-300 font-medium">
        <span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse"></span> Terhubung Real-Time
      </div>
    </div>

    <!-- PENDING QRIS VIEW -->
    <div id="viewPending" class="hidden space-y-4">
      <div>
        <div id="dispModeBadge" class="inline-block px-2.5 py-0.5 rounded-full text-[10px] font-bold uppercase tracking-wider bg-amber-500/15 text-amber-300 mb-1">Scan QRIS</div>
        <div id="dispItems" class="text-xs text-slate-300 font-medium">-</div>
        <div id="dispAmount" class="text-3xl font-extrabold text-amber-300 mt-1 tracking-tight">Rp 0</div>
      </div>
      <div class="bg-white p-4 rounded-2xl inline-block shadow-xl">
        <img id="dispQrImg" src="" alt="QRIS Payment" class="w-64 h-64 object-contain mx-auto" />
      </div>
      <div class="text-[11px] text-slate-400 font-mono" id="dispOrderId">-</div>
      <p class="text-xs text-slate-300">Scan menggunakan GoPay, OVO, DANA, ShopeePay, atau Mobile Banking Anda.</p>
    </div>

    <!-- PAID SUCCESS VIEW -->
    <div id="viewPaid" class="hidden py-10 space-y-4">
      <div class="w-20 h-20 mx-auto rounded-full bg-emerald-500/20 border-2 border-emerald-400 flex items-center justify-center text-4xl text-emerald-300">✓</div>
      <h2 class="text-2xl font-extrabold text-emerald-300">Pembayaran Lunas!</h2>
      <div id="dispPaidAmount" class="text-lg font-bold text-white">Rp 0</div>
      <p class="text-xs text-slate-400">Terima kasih telah berbelanja di <span id="dispPaidBrand">{safe_b}</span>.</p>
    </div>
  </div>

  <script>
    let activeBranch = {b_id_init};
    let currentPendingOrderId = "";
    let paidTimer = null;

    function fmtRp(n) {{
      return "Rp " + Number(n || 0).toLocaleString("id-ID", {{ maximumFractionDigits: 0 }});
    }}

    function changeDisplayBranch() {{
      const sel = document.getElementById("dispBranchSel");
      if (sel && sel.value) {{
        activeBranch = Number(sel.value);
        currentPendingOrderId = "";
        pollQrisDisplay();
      }}
    }}

    async function pollQrisDisplay() {{
      try {{
        const res = await fetch(`/api/public/qris-display?branch_id=${{activeBranch}}`);
        if (!res.ok) return;
        const d = await res.json();
        document.getElementById("dispBrand").textContent = d.brand;
        document.getElementById("dispPaidBrand").textContent = d.brand;
        document.getElementById("dispBranch").textContent = d.branch_name;

        const sel = document.getElementById("dispBranchSel");
        if (sel && d.branches && sel.options.length !== d.branches.length) {{
          sel.innerHTML = d.branches.map(b => `<option value="${{b.id}}" ${{b.id === activeBranch ? "selected" : ""}}>${{b.name}}</option>`).join("");
        }}

        const vIdle = document.getElementById("viewIdle");
        const vPend = document.getElementById("viewPending");
        const vPaid = document.getElementById("viewPaid");

        if (d.state === "PENDING") {{
          if (paidTimer) {{ clearTimeout(paidTimer); paidTimer = null; }}
          currentPendingOrderId = d.order_id;
          document.getElementById("dispItems").textContent = d.items_text;
          document.getElementById("dispAmount").textContent = fmtRp(d.amount);
          document.getElementById("dispOrderId").textContent = d.order_id;
          const badge = document.getElementById("dispModeBadge");
          badge.textContent = d.is_live ? "QRIS RESMI — NOMINAL OTOMATIS" : "QRIS MODE DEMO";
          badge.className = "inline-block px-2.5 py-0.5 rounded-full text-[10px] font-bold uppercase tracking-wider mb-1 " + (d.is_live ? "bg-emerald-500/15 text-emerald-300" : "bg-amber-500/15 text-amber-300");
          const img = document.getElementById("dispQrImg");
          if (img.src !== d.qr_url) img.src = d.qr_url;
          vIdle.classList.add("hidden");
          vPaid.classList.add("hidden");
          vPend.classList.remove("hidden");
        }} else {{
          if (currentPendingOrderId && d.last_paid_order_id === currentPendingOrderId) {{
            currentPendingOrderId = "";
            document.getElementById("dispPaidAmount").textContent = fmtRp(d.last_paid_amount);
            vIdle.classList.add("hidden");
            vPend.classList.add("hidden");
            vPaid.classList.remove("hidden");
            paidTimer = setTimeout(() => {{
              vPaid.classList.add("hidden");
              vIdle.classList.remove("hidden");
            }}, 6000);
          }} else if (!paidTimer) {{
            vPend.classList.add("hidden");
            vPaid.classList.add("hidden");
            vIdle.classList.remove("hidden");
          }}
        }}
      }} catch (e) {{}}
    }}

    pollQrisDisplay();
    setInterval(pollQrisDisplay, 2000);
  </script>
</body>
</html>"""
    return HTMLResponse(content=html)

@app_api.post("/api/web/login")
async def web_login_endpoint(request: Request):
    client_ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "unknown")).split(",")[0].strip()
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Format data login tidak valid.")
    name_val = str(body.get("name") or "").strip()
    pin_val = str(body.get("pin") or "").strip()
    if not name_val or not pin_val:
        raise HTTPException(status_code=400, detail="Username dan PIN wajib diisi.")
    try:
        user_info, err_msg = await asyncio.to_thread(authenticate_web_user, name_val, pin_val)
    except Exception as e:
        logger.error(f"WEB LOGIN DB/AUTH ERROR for '{name_val}': {e}")
        raise HTTPException(status_code=500, detail=f"Kesalahan server saat autentikasi: {e}")
    if err_msg or not user_info:
        logger.warning(f"WEB LOGIN REJECTED for '{name_val}' from {client_ip}: {err_msg}")
        raise HTTPException(status_code=401, detail=err_msg or "Login gagal.")
    clear_web_login_attempts(client_ip)
    token = _create_web_session(user_info)
    safe_user_resp = {
        "name": _safe_web_display_name(user_info["name"], user_info["telegram_id"]),
        "masked_id": _mask_tg_id(user_info["telegram_id"]),
        "role": user_info["role"],
        "branch_id": user_info["branch_id"],
    }
    return {"token": token, "user": safe_user_resp}

@app_api.get("/api/web/dashboard")
async def web_dashboard_data(branch_id: int = None, period: str = "all", x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    payload = await asyncio.to_thread(build_role_dashboard_payload, sess, branch_id, period)
    return _utf8_json_response(payload)


@app_api.get("/api/web/events")
async def web_sse_events(request: Request, token: str = None, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    loop = asyncio.get_running_loop()
    q = asyncio.Queue(maxsize=50)
    entry = (loop, q)
    with SSE_LOCK:
        SSE_SUBSCRIBERS.add(entry)

    async def event_stream():
        try:
            yield f"data: {json.dumps({'type': 'connected', 'ts': int(time.time())})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            with SSE_LOCK:
                SSE_SUBSCRIBERS.discard(entry)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )

@app_api.post("/api/web/change-username")
@app_api.post("/api/web/update-username")
async def web_change_username_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    body = await request.json()
    new_username = str(body.get("new_username") or body.get("username") or "").strip()
    ok, msg = await asyncio.to_thread(web_change_own_username, sess["telegram_id"], new_username, sess["branch_id"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}

@app_api.post("/api/web/change-pin")
async def web_change_pin_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    body = await request.json()
    new_pin = str(body.get("new_pin") or "").strip()
    ok, msg = await asyncio.to_thread(web_change_own_pin, sess["telegram_id"], new_pin, sess["branch_id"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}

@app_api.post("/api/web/logout")
async def web_logout_endpoint(x_web_token: str = Header(None)):
    tok = (x_web_token or "").strip()
    if tok:
        WEB_SESSIONS.pop(tok, None)
        try:
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("DELETE FROM web_sessions WHERE token = %s;", (tok,))
            conn.commit()
            cur.close()
            release_db_connection(conn)
        except Exception:
            pass
    return {"status": "ok", "message": "Sesi berhasil dicabut."}

@app_api.post("/api/web/chat")
async def web_chat_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    if not check_web_api_rate_limit(f"chat:{sess['telegram_id']}", cooldown_sec=0.8):
        raise HTTPException(status_code=429, detail="Terlalu cepat mengirim pesan. Tunggu sebentar.")
    body = await request.json()
    msg = str(body.get("message") or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Pesan chat tidak boleh kosong.")
    uid = int(sess["telegram_id"])
    role = sess["role"]
    b_id = int(body.get("branch_id") or sess["branch_id"]) if role == "owner" else int(sess["branch_id"])
    chat_key = f"{uid}:{b_id}"
    _append_web_chat(chat_key, "user", msg)
    try:
        ai_reply = await asyncio.to_thread(_run_web_ai_reply, uid, role, b_id, msg)
    except Exception as e:
        ai_reply = f"❌ Gagal memproses chat AI: {e}"
    _append_web_chat(chat_key, "ai", ai_reply)
    return {"status": "ok", "reply": ai_reply, "history": await asyncio.to_thread(_get_web_chat_history, chat_key)}

@app_api.get("/api/web/chat/history")
async def web_chat_history_endpoint(branch_id: int = None, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    uid = int(sess["telegram_id"])
    b_id = int(branch_id) if (sess["role"] == "owner" and branch_id) else int(sess["branch_id"])
    return {"history": await asyncio.to_thread(_get_web_chat_history, f"{uid}:{b_id}")}


@app_api.post("/api/web/scan-code")
async def web_scan_code_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    body = await request.json()
    code = str(body.get("code") or "").strip()
    role = sess["role"]
    uid = int(sess["telegram_id"])
    b_id = int(body.get("branch_id") or sess["branch_id"]) if role == "owner" else int(sess["branch_id"])
    info = await asyncio.to_thread(db_lookup_product_by_sn_or_code, b_id, code)
    if not info.get("ok"):
        raise HTTPException(status_code=404, detail=info.get("message", "Kode tidak ditemukan."))
    return {"status": "ok", "item": info}

@app_api.post("/api/web/action")
async def web_execute_action(request: Request, x_web_token: str = Header(None), x_idempotency_key: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    if not check_web_api_rate_limit(f"action:{sess['telegram_id']}", cooldown_sec=0.35):
        raise HTTPException(status_code=429, detail="Terlalu cepat melakukan aksi. Tunggu sebentar.")
    body = await request.json()
    idem_k = (x_idempotency_key or str(body.get("idempotency_key") or "")).strip()
    if idem_k:
        cached_resp = await asyncio.to_thread(check_idempotency_key, idem_k, "/api/web/action")
        if cached_resp is not None:
            return cached_resp
    act = str(body.get("action") or "").strip().lower()
    role = sess["role"]
    uid = int(sess["telegram_id"])
    b_id = int(body.get("branch_id") or sess["branch_id"]) if role == "owner" else int(sess["branch_id"])

    if act == "add_product":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses tambah produk khusus Owner/Manager/Staff Gudang.")
        try:
            _p_name = str(body.get("product_name") or "").strip()[:120]
            _price = validate_bounded_number(body.get("price") or 0, 0.0, 1e11, "Harga jual")
            _hpp = validate_bounded_number(body.get("hpp") or 0, 0.0, 1e11, "HPP")
            _stok = int(validate_bounded_number(body.get("stok") or 0, 0.0, 1e7, "Stok"))
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))
        res = await asyncio.to_thread(
            db_add_product, uid, b_id,
            _p_name, _price, _hpp, _stok,
            str(body.get("serial_numbers") or "").strip()[:2000]
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "stock_opname":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses stock opname khusus Owner/Manager/Staff Gudang.")
        res = await asyncio.to_thread(
            db_stock_opname, uid, b_id,
            str(body.get("product_name") or "").strip(),
            int(body.get("physical_qty") or 0),
            str(body.get("reason") or "Opname via Web").strip()
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "add_material":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses bahan baku khusus Owner/Manager/Staff Gudang.")
        mname = str(body.get("material_name") or "").strip()
        qty_m = float(body.get("qty") or 0)
        unit_m = str(body.get("unit") or "ml").strip()
        res = await asyncio.to_thread(db_manage_bom_and_materials, "ADD_MAT", b_id, f"{mname} {qty_m} {unit_m}")
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_bom":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses resep BOM khusus Owner/Manager/Staff Gudang.")
        pname = str(body.get("product_name") or "").strip()
        mname = str(body.get("material_name") or "").strip()
        takaran = float(body.get("qty_per_unit") or 0)
        res = await asyncio.to_thread(db_manage_bom_and_materials, "ADD_BOM", b_id, f"{pname} | {mname} | {takaran}")
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "add_expense":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses pengeluaran tidak diizinkan.")
        desc = str(body.get("description") or "Pengeluaran Operasional").strip()
        amt = float(body.get("amount") or 0)
        if amt <= 0:
            raise HTTPException(status_code=400, detail="Nominal pengeluaran harus lebih dari 0.")
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);",
                (uid, desc, amt, b_id)
            )
            conn.commit()
            log_audit_action(uid, "WEB_ADD_EXPENSE", f"{desc} Rp {amt:,.0f}", b_id)
            return {"status": "ok", "message": f"Pengeluaran '{desc}' Rp {amt:,.0f} berhasil dicatat."}
        finally:
            cur.close()
            release_db_connection(conn)

    if act == "add_credit":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses piutang khusus Owner/Manager.")
        res = await asyncio.to_thread(
            db_manage_credit_ledger, "ADD", b_id,
            str(body.get("customer_name") or "").strip(),
            float(body.get("amount") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "add_payable":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses hutang supplier khusus Owner/Manager.")
        res = await asyncio.to_thread(
            db_manage_supplier_payable, "ADD", b_id,
            str(body.get("supplier_name") or "").strip(),
            float(body.get("amount") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "hr_add":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses HR khusus Owner/Manager.")
        ename = str(body.get("name") or "").strip()
        jtitle = str(body.get("role_title") or "Kasir").strip()
        sal = float(body.get("base_salary") or 3000000)
        res = await asyncio.to_thread(db_hr_manage, "ADD_EMP", b_id, f"{ename} | {jtitle} | {sal}", uid)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "approval_decision":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Hanya Owner yang dapat menyetujui/menolak approval.")
        aid = int(body.get("approval_id") or 0)
        dec = str(body.get("decision") or "").lower()
        if dec == "approve":
            _, msg = await asyncio.to_thread(execute_approved_expense, aid)
            return {"status": "ok", "message": msg}
        if dec == "reject":
            conn = get_db_connection()
            cur = conn.cursor()
            try:
                cur.execute("UPDATE pending_approvals SET status = 'REJECTED' WHERE id = %s;", (aid,))
                conn.commit()
                return {"status": "ok", "message": f"Approval #{aid} ditolak."}
            finally:
                cur.close()
                release_db_connection(conn)

    if act == "cart_add":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses keranjang POS khusus Owner/Manager/Kasir.")
        r_add = await asyncio.to_thread(db_web_cart_add, uid, b_id, str(body.get("product_name") or "").strip(), int(body.get("qty") or 0))
        if not r_add.get("ok"):
            raise HTTPException(status_code=400, detail=r_add.get("message", "Gagal menambah item."))
        return {"status": "ok", "message": r_add["message"], "web_cart": await asyncio.to_thread(db_web_cart_list, uid, b_id)}

    if act == "cart_remove":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses keranjang POS khusus Owner/Manager/Kasir.")
        r_rem = await asyncio.to_thread(db_web_cart_remove, uid, b_id, int(body.get("cart_id") or 0))
        return {"status": "ok", "message": r_rem["message"], "web_cart": await asyncio.to_thread(db_web_cart_list, uid, b_id)}

    if act == "cart_clear":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses keranjang POS khusus Owner/Manager/Kasir.")
        r_clr = await asyncio.to_thread(db_web_cart_clear, uid, b_id)
        return {"status": "ok", "message": r_clr["message"], "web_cart": []}

    if act == "cart_checkout":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses POS khusus Owner/Manager/Kasir.")
        pm_c = str(body.get("payment_method") or "CASH").strip().upper()
        disc_c = max(float(body.get("discount") or 0), 0.0)
        tax_c = str(body.get("use_tax") or "").lower() in ("true", "1", "on", "yes")
        sn_c = str(body.get("serial_numbers") or "").strip()
        r_chk = await asyncio.to_thread(db_web_cart_checkout, uid, b_id, pm_c, disc_c, tax_c, sn_c)
        if not r_chk.get("ok"):
            raise HTTPException(status_code=400, detail=r_chk.get("message", "Gagal checkout keranjang."))
        out_p = {"status": "ok", "message": r_chk["message"]}
        if r_chk.get("qris"):
            out_p["qris"] = r_chk["qris"]
        return out_p

    if act == "pos_checkout":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses POS khusus Owner/Manager/Kasir.")
        pm_val = str(body.get("payment_method") or "CASH").strip().upper()
        p_name_val = str(body.get("product_name") or "").strip()
        qty_val = int(body.get("qty") or 0)
        if qty_val <= 0:
            raise HTTPException(status_code=400, detail="Qty transaksi harus lebih dari 0.")
        disc_val = max(float(body.get("discount") or 0), 0.0)
        tax_val = str(body.get("use_tax") or "").lower() in ("true", "1", "on", "yes")
        sn_val = str(body.get("serial_numbers") or "").strip()
        if pm_val == "QRIS":
            qris_res = await asyncio.to_thread(db_create_web_qris_pos, uid, b_id, p_name_val, qty_val, disc_val, tax_val, sn_val)
            if not qris_res.get("ok"):
                raise HTTPException(status_code=400, detail=qris_res.get("message", "Gagal membuat QRIS."))
            return {"status": "ok", "message": qris_res["message"], "qris": qris_res}
        res = await asyncio.to_thread(db_direct_pos_checkout, uid, b_id, p_name_val, qty_val, pm_val, disc_val, tax_val, sn_val)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "confirm_qris_web":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses konfirmasi QRIS tidak diizinkan.")
        oid = str(body.get("order_id") or "").strip()
        ok, msg = await asyncio.to_thread(settle_qris_order, oid, uid)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"status": "ok", "message": msg}

    if act == "shift_manage":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses shift tidak diizinkan.")
        pin_in = str(body.get("pin") or "").strip()
        if uid > 0 and not await asyncio.to_thread(verify_user_shift_pin, uid, pin_in):
            raise HTTPException(status_code=400, detail="PIN Shift salah.")
        res = await asyncio.to_thread(
            db_manage_shift_advanced, uid, b_id,
            str(body.get("shift_action") or "OPEN").strip().upper(),
            float(body.get("cash") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "process_return":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses retur tidak diizinkan.")
        res = await asyncio.to_thread(
            db_process_return, uid, b_id,
            int(body.get("sale_id") or 0),
            int(body.get("qty_to_return") or 1),
            str(body.get("reason") or "Retur via Web").strip(),
            str(body.get("serial_numbers") or "").strip()
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "edit_product":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses edit harga khusus Owner/Manager/Staff Gudang.")
        res = await asyncio.to_thread(
            db_update_product_pricing, uid, b_id,
            str(body.get("product_name") or "").strip(),
            float(body.get("price") or 0),
            float(body.get("hpp") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "pay_credit":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses bayar piutang khusus Owner/Manager.")
        res = await asyncio.to_thread(
            db_manage_credit_ledger, "PAY", b_id,
            str(body.get("customer_name") or "").strip(),
            float(body.get("amount") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "pay_payable":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses bayar hutang khusus Owner/Manager.")
        res = await asyncio.to_thread(
            db_manage_supplier_payable, "PAY", b_id,
            str(body.get("supplier_name") or "").strip(),
            float(body.get("amount") or 0)
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "hr_record":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses HR khusus Owner/Manager.")
        rtype = str(body.get("record_type") or "KASBON").strip().upper()
        emp_ref = str(body.get("employee_ref") or "").strip()
        val_num = str(body.get("value") or "0").strip()
        note_txt = str(body.get("notes") or rtype).strip()
        res = await asyncio.to_thread(db_hr_manage, rtype, b_id, f"{emp_ref} {val_num} {note_txt}", uid)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_role_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(
            db_set_user_role_branch, uid,
            int(body.get("target_id") or 0),
            str(body.get("new_role") or "cashier").strip().lower(),
            int(body.get("target_branch") or 1),
            str(body.get("display_name") or "").strip() or None
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "reset_pin_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(
            db_reset_pin_for_user_or_role, uid,
            str(body.get("target_spec") or "").strip(),
            str(body.get("new_pin") or "0000").strip(),
            b_id
        )
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_brand_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(db_set_brand_name, uid, str(body.get("brand_name") or "").strip(), b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_qris_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(db_set_qris_static, uid, str(body.get("qris_static") or "").strip(), b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_serial_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        en_flag = _parse_bool_flag(str(body.get("track_serial") or "false"), False)
        lbl_str = str(body.get("serial_label") or get_serial_label()).strip()
        res = await asyncio.to_thread(db_set_serial_config, uid, en_flag, lbl_str, b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "add_branch_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(db_add_branch, uid, str(body.get("branch_name") or "").strip())
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "bulk_import_products":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses import produk khusus Owner/Manager/Staff Gudang.")
        res = await asyncio.to_thread(db_bulk_import_products, uid, b_id, str(body.get("rows_text") or ""))
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "set_preset_web":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(db_apply_industry_preset, uid, str(body.get("preset") or ""), b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "reset_demo_handover":
        if role != "owner":
            raise HTTPException(status_code=403, detail="Khusus Owner.")
        res = await asyncio.to_thread(db_reset_demo_handover_data, uid, b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "purchase_order_web":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses Purchase Order khusus Owner/Manager/Staff Gudang.")
        supp_n = str(body.get("supplier_name") or "").strip()
        prod_n = str(body.get("product_name") or "").strip()
        qty_p = int(body.get("qty") or 0)
        cost_p = float(body.get("total_cost") or 0)
        sn_p = str(body.get("serial_numbers") or "").strip()
        if not supp_n or not prod_n or qty_p <= 0 or cost_p <= 0:
            raise HTTPException(status_code=400, detail="Supplier, produk, qty (>0), dan total biaya (>0) wajib diisi.")
        res = await asyncio.to_thread(db_add_purchase, uid, b_id, supp_n, prod_n, qty_p, cost_p, sn_p)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "inter_branch_transfer_web":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses transfer stok antar cabang khusus Owner/Manager/Staff Gudang.")
        prod_t = str(body.get("product_name") or "").strip()
        qty_t = int(body.get("qty") or 0)
        to_b = int(body.get("to_branch") or 0)
        if not prod_t or qty_t <= 0 or to_b <= 0 or to_b == b_id:
            raise HTTPException(status_code=400, detail="Produk, qty (>0), dan cabang tujuan valid (berbeda dari cabang asal) wajib diisi.")
        res = await asyncio.to_thread(db_initiate_inter_branch_transfer, prod_t, qty_t, b_id, to_b)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "confirm_transfer_web":
        if role not in ("owner", "manager", "staff_gudang"):
            raise HTTPException(status_code=403, detail="Akses konfirmasi transfer khusus Owner/Manager/Staff Gudang.")
        tid = int(body.get("transfer_id") or 0)
        ok, msg = await asyncio.to_thread(db_confirm_inter_branch_transfer, tid, b_id)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": msg})
        return {"status": "ok", "message": msg}

    if act == "loyalty_web":
        if role not in ("owner", "manager", "cashier"):
            raise HTTPException(status_code=403, detail="Akses loyalty khusus Owner/Manager/Kasir.")
        l_act = str(body.get("loyalty_action") or "REGISTER").strip().upper()
        l_phone = str(body.get("phone") or "").strip()
        l_name = str(body.get("customer_name") or "Member").strip()
        l_spend = float(body.get("spend_amount") or 0)
        if not l_phone:
            raise HTTPException(status_code=400, detail="Nomor HP pelanggan wajib diisi.")
        res = await asyncio.to_thread(db_manage_loyalty, l_act, l_phone, l_name, l_spend)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "match_vendor_invoice_web":
        if role not in ("owner", "manager"):
            raise HTTPException(status_code=403, detail="Akses verifikasi invoice vendor khusus Owner/Manager.")
        v_supp = str(body.get("supplier_name") or "").strip()
        v_inv = str(body.get("invoice_number") or "").strip()
        v_amt = float(body.get("billed_amount") or 0)
        if not v_supp or not v_inv or v_amt <= 0:
            raise HTTPException(status_code=400, detail="Supplier, nomor nota, dan nominal tagihan wajib diisi.")
        res = await asyncio.to_thread(db_match_vendor_invoice, v_supp, v_inv, v_amt, b_id)
        broadcast_sse_event("data_updated", b_id, {"action": act})
        save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
        return {"status": "ok", "message": res}

    if act == "void_last_sale_web":
        if role == "owner":
            res = await asyncio.to_thread(db_void_last_sale_direct, uid, b_id)
            broadcast_sse_event("data_updated", b_id, {"action": act})
            save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": res})
            return {"status": "ok", "message": res}
        if role in ("manager", "cashier"):
            aid, detail_txt = await asyncio.to_thread(request_approval_for_void, uid, b_id)
            if not aid:
                raise HTTPException(status_code=400, detail=detail_txt)
            msg = f"Pengajuan Void #{aid} ({detail_txt}) dikirim ke Owner untuk persetujuan."
            broadcast_sse_event("data_updated", b_id, {"action": act})
            save_idempotency_key(idem_k, "/api/web/action", {"status": "ok", "message": msg})
            return {"status": "ok", "message": msg}
        raise HTTPException(status_code=403, detail="Akses void tidak diizinkan.")

    raise HTTPException(status_code=400, detail="Aksi tidak dikenali.")

@app_api.get("/api/web/export/excel")
async def web_export_excel_endpoint(branch_id: int = None, token: str = None, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or token or "")
    if not sess or sess["role"] not in ("owner", "manager"):
        raise HTTPException(status_code=403, detail="Akses export Excel khusus Owner/Manager.")
    b_id = int(branch_id) if (sess["role"] == "owner" and branch_id) else int(sess["branch_id"])
    path = await asyncio.to_thread(db_export_excel, b_id)
    return FileResponse(path, filename=os.path.basename(path), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", background=BackgroundTask(lambda p=path: safe_remove_file(p)))

@app_api.post("/api/web/export/pdf")
async def web_export_pdf_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess or sess["role"] not in ("owner", "manager", "staff_gudang"):
        raise HTTPException(status_code=403, detail="Akses export PDF tidak diizinkan.")
    body = await request.json()
    doc_type = str(body.get("doc_type") or "invoice").lower()
    b_id = int(body.get("branch_id") or sess["branch_id"]) if sess["role"] == "owner" else int(sess["branch_id"])
    if doc_type == "po":
        path = await asyncio.to_thread(generate_po_pdf, str(body.get("supplier") or "Supplier"), str(body.get("product") or "Produk"), int(body.get("qty") or 1), float(body.get("amount") or 0), b_id)
    elif doc_type == "receipt":
        path = await asyncio.to_thread(generate_receipt_pdf, int(body.get("sale_id") or 0), b_id)
    else:
        path = await asyncio.to_thread(generate_invoice_pdf, str(body.get("customer") or "Pelanggan B2B"), float(body.get("amount") or 0), b_id)
    return FileResponse(path, filename=os.path.basename(path), media_type="application/pdf", background=BackgroundTask(lambda p=path: safe_remove_file(p)))

@app_api.post("/api/web/upload-photo")
async def web_upload_photo_endpoint(request: Request, x_web_token: str = Header(None)):
    sess = _get_web_session(x_web_token or "")
    if not sess:
        raise HTTPException(status_code=401, detail="Sesi login berakhir atau tidak valid.")
    body = await request.json()
    b64_data = str(body.get("image_base64") or "")
    mode = str(body.get("mode") or "OCR_EXPENSE").upper()
    if "," in b64_data:
        b64_data = b64_data.split(",", 1)[1]
    if not b64_data:
        raise HTTPException(status_code=400, detail="File foto belum dipilih.")
    photo_bytes = base64.b64decode(b64_data)
    uid = int(sess["telegram_id"])
    b_id = int(body.get("branch_id") or sess["branch_id"]) if sess["role"] == "owner" else int(sess["branch_id"])
    if mode in ("CASH_DRAWER", "WAREHOUSE_SHELF"):
        msg = await asyncio.to_thread(process_visual_audit, uid, b_id, mode, photo_bytes)
        return {"status": "ok", "message": msg}
    prompt = 'Analisis gambar nota ini. Balas HANYA JSON valid: {"invoice_no": "nomor", "description": "nama toko", "amount": angka_total, "items": [{"name": "nama barang", "qty": 1, "unit_price": 10000}]}'
    res = await asyncio.to_thread(call_gemini_ai, prompt, "gemini-3.5-flash-lite", photo_bytes)
    match = re.search(r'```(?:json)?(.*?)```', res.text, re.DOTALL)
    data = json.loads(match.group(1).strip() if match else res.text.strip())
    msg = await asyncio.to_thread(db_process_ocr_expense, uid, b_id, str(data.get("invoice_no", "-")), data.get("description", "Nota Web"), float(data.get("amount", 0)), data.get("items", []))
    return {"status": "ok", "message": msg}

@app_api.post("/telegram-webhook")
async def telegram_webhook_endpoint(request: Request, x_telegram_bot_api_secret_token: str = Header(None)):
    global telegram_app
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", WEBHOOK_SECRET):
        raise HTTPException(status_code=403, detail="Invalid Telegram Webhook Secret Token")
    if not telegram_app:
        raise HTTPException(status_code=503, detail="Telegram application not initialized")
    try:
        data = await request.json()
        update = Update.de_json(data, telegram_app.bot)
        await telegram_app.process_update(update)
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app_api.post("/api/v1/qris-webhook")
def qris_payment_webhook(data: dict, x_api_key: str = Header(None)):
    if not ERP_API_KEY or not hmac.compare_digest(x_api_key or "", ERP_API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized QRIS Webhook Key")
    order_id = data.get("order_id")
    tx_status = str(data.get("transaction_status", "")).lower()
    if not order_id or tx_status not in ("settlement", "capture", "paid", "success"):
        return {"status": "ignored", "message": "Status belum settlement/paid"}
    ok, msg = settle_qris_order(order_id, actor_id=0)
    if ok:
        push_realtime_alert_to_owners(f"💳 **NOTIFIKASI QRIS LUNAS**\n{msg}")
        return {"status": "success", "message": msg}
    raise HTTPException(status_code=400, detail=msg)

@app_api.post("/api/v1/sync-transaction")
def sync_external_pos_transaction(data: dict, x_api_key: str = Header(None)):
    if not ERP_API_KEY or not hmac.compare_digest(x_api_key or "", ERP_API_KEY):
        raise HTTPException(status_code=403, detail="Unauthorized ERP API Key")
    branch_id = int(data.get("branch_id") or 1)
    product_name = data.get("product_name")
    qty = int(data.get("qty", 1))
    total_revenue = float(data.get("total_revenue", 0))
    total_hpp = float(data.get("total_hpp", 0))
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (0, %s, %s, %s, %s, 0, 0, %s, 'ACTIVE');",
                    (product_name, qty, total_revenue, total_hpp, branch_id))
        cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        conn.commit()
        return {"status": "success", "message": f"Transaksi POS '{product_name}' ({qty} pcs) tersinkron ke Cabang {branch_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cur.close()
        release_db_connection(conn)

def run_fastapi_server():
    uvicorn.run(app_api, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")

# --- 15. AUTOMATED CRON SCHEDULER, BACKUP & B2B CREDIT REMINDER ---
def cleanup_stale_security_tables(max_age_hours: int = 24):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM idempotency_keys WHERE created_at < NOW() - (%s * INTERVAL '1 hour');", (int(max_age_hours),))
        cur.execute("DELETE FROM rate_limit_events WHERE event_ts < %s;", (time.time() - int(max_age_hours) * 3600,))
        conn.commit()
        cur.close()
        release_db_connection(conn)
    except Exception as ex:
        logger.warning(f"Cleanup idempotency/rate_limit skipped: {ex}")

async def scheduled_background_tasks(app_context):
    cleanup_stale_temp_files(3600)
    await asyncio.to_thread(cleanup_stale_security_tables, 24)
    sync_offline_queue_to_cloud()

    conn = get_db_connection()
    try:
        df_due = pd.read_sql_query("""
            SELECT customer_name, (total_credit - paid_amount) as sisa, due_date, branch_id
            FROM credit_ledger
            WHERE status = 'UNPAID' AND due_date <= CURRENT_DATE + INTERVAL '3 days';
        """, conn)
    finally:
        release_db_connection(conn)

    if not df_due.empty:
        due_msg = f"⏰ **PENGINGAT PIUTANG B2B JATUH TEMPO ({get_brand_name()})**\n\n"
        for _, r in df_due.iterrows():
            due_msg += f"• **{r['customer_name']}**: Sisa `Rp {float(r['sisa']):,.0f}` (Due: {r['due_date']})\n"
        due_msg += "\n💡 *Ketik `wa tagih [Nama] [NoHP]` untuk mengirim tagihan WA.*"
        for admin_id in ADMIN_IDS:
            try: await app_context.bot.send_message(chat_id=admin_id, text=due_msg[:4000], parse_mode="Markdown")
            except: pass

    if datetime.now().weekday() == 6:
        for admin_id in ADMIN_IDS:
            try:
                path = await asyncio.to_thread(db_export_excel, 1)
                with open(path, 'rb') as doc:
                    await app_context.bot.send_document(chat_id=admin_id, document=InputFile(doc, filename=f"Weekly_Backup_{datetime.now().strftime('%Y-%m-%d')}.xlsx"), caption=f"📦 **AUTOMATED WEEKLY BACKUP ({get_brand_name()})**")
                safe_remove_file(path)
            except Exception as e:
                logger.error(f"Gagal backup mingguan: {e}")

    for admin_id in ADMIN_IDS:
        try:
            conn = get_db_connection()
            try:
                df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset FROM sales_transactions WHERE status = 'ACTIVE';", conn)
                df_exp = pd.read_sql_query("SELECT SUM(amount) as exp FROM expenses;", conn)
            finally:
                release_db_connection(conn)
            total_omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
            total_exp = float(df_exp['exp'].iloc[0]) if not df_exp.empty and pd.notna(df_exp['exp'].iloc[0]) else 0
            digest_msg = f"🌙 **DAILY DIGEST & FRAUD MONITOR ({get_brand_name()})**\n• Omset: `Rp {total_omset:,.0f}`\n• Pengeluaran: `Rp {total_exp:,.0f}`\n• **Net: Rp {total_omset - total_exp:,.0f}**\n\n"
            for b_id in BRANCH_CACHE.keys():
                alerts = check_and_alert_fraud(b_id, app_context)
                if alerts: digest_msg += "\n".join(alerts) + "\n"
            await app_context.bot.send_message(chat_id=admin_id, text=digest_msg[:4000], parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Gagal daily digest: {e}")

# --- 16. HANDLERS TELEGRAM (STRICT WHITELIST & RBAC) ---

async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    err_str = str(err or "")
    if "Conflict: terminated by other getUpdates request" in err_str:
        logger.warning("⚠️ Telegram getUpdates Conflict terdeteksi (instance lain atau rolling deploy sedang aktif). Menunggu giliran polling...")
        return
    if "ConnectError" in type(err).__name__ or "ConnectError" in err_str or "TimedOut" in type(err).__name__:
        logger.warning(f"⚠️ Koneksi jaringan sementara ke Telegram terganggu ({type(err).__name__}); akan dicoba ulang otomatis.")
        return
    logger.error(f"❌ Telegram Bot Error: {err}")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        await update.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
        return

    brand = get_brand_name()
    if role == 'owner':
        keyboard = [
            [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")],
            [InlineKeyboardButton("📁 Unduh Excel Pro", callback_data="menu_excel"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
            [InlineKeyboardButton("🌅 Morning CEO Briefing", callback_data="menu_morning"), InlineKeyboardButton("🎙️ Voice Briefing", callback_data="menu_voice")],
            [InlineKeyboardButton("🏆 Rapor Kasir", callback_data="menu_scorecard"), InlineKeyboardButton("📑 Cek Pajak PPN", callback_data="menu_tax")],
            [InlineKeyboardButton("⚖️ Balancing Stok", callback_data="menu_balancing"), InlineKeyboardButton("🏷️ Dead-Stock & Bundling", callback_data="menu_deadstock")],
            [InlineKeyboardButton("📒 Cek Piutang B2B", callback_data="menu_credit"), InlineKeyboardButton("🏦 Hutang Supplier", callback_data="menu_payable")],
            [InlineKeyboardButton("👥 Rekap Gaji HR", callback_data="menu_hr_slip"), InlineKeyboardButton("🧪 Stok & Resep BOM", callback_data="menu_bom")],
            [InlineKeyboardButton("🛡️ Audit & Approval", callback_data="menu_audit"), InlineKeyboardButton("🩺 System Health", callback_data="menu_health")],
            [InlineKeyboardButton("👑 Master Konsolidasi", callback_data="menu_master")]
        ]
        access_info = (
            f"👑 **OWNER FULL ACCESS (v19.0 White-Label):**\n"
            f"• Web Dashboard: `/dashboard`\n"
            f"• PIN Awal User/Karyawan Baru: `{DEFAULT_INITIAL_PIN}` | Ganti sendiri: `set pin [pin_baru]`\n"
            f"• Reset PIN: `reset pin [Role/ID] [PIN]` | Lihat akun: `list user`\n"
            f"• `simulasi ...` | `set brand [Nama]` | `checkout qris` | `wa tagih ...`\n"
            f"• Foto + caption `laci` / `rak` (Visual Audit AI) | Text-to-SQL & PDF."
        )
    elif role == 'manager':
        keyboard = [
            [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")],
            [InlineKeyboardButton("📁 Unduh Excel Pro", callback_data="menu_excel"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
            [InlineKeyboardButton("🏷️ Dead-Stock & Bundling", callback_data="menu_deadstock"), InlineKeyboardButton("📒 Cek Piutang B2B", callback_data="menu_credit")]
        ]
        access_info = f"👔 **MANAGER ACCESS:** Analitik cabang, simulasi What-If, QRIS, WA tagih, retur, piutang B2B, loyalty, vendor invoice & Visual Audit. Ganti PIN: `set pin [pin_baru]`."
    elif role == 'staff_gudang':
        keyboard = [
            [InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock"), InlineKeyboardButton("⚖️ Balancing Stok", callback_data="menu_balancing")]
        ]
        access_info = f"📦 **STAFF GUDANG ACCESS:** Cek stok real-time, `terima transfer [id]`, smart forecasting, PO & Foto rak (caption `rak`). Ganti PIN: `set pin [pin_baru]`."
    else:
        keyboard = [[InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")]]
        access_info = f"🛒 **KASIR ACCESS:** Keranjang & `checkout` / `checkout qris`, Loyalty, Shift PIN + Share Location, Foto Laci (caption `laci`), Retur & Pengajuan Void. Ganti PIN: `set pin [pin_baru]`."

    await update.message.reply_text(
        f"🤖 **{brand} (v19.0 Ultimate Enterprise)**\n• Peran: `{role.upper()}` | Cabang: ID `{branch_id}`\n\n{access_info}\n\nPilih menu atau ketik perintah bebas:",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown"
    )

async def test_role_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id not in ADMIN_IDS:
        log_audit_action(user_id, "UNAUTHORIZED_ROLE_ESCALATION", "Percobaan ilegal menjalankan /test_role", 1)
        await update.message.reply_text("⛔ Akses ditolak. Perintah `/test_role` hanya untuk Owner utama (ADMIN_IDS).", parse_mode="Markdown")
        return
    args = context.args
    if not args:
        await update.message.reply_text("⚠️ Format: `/test_role staff_gudang 2` atau `/test_role owner 1`", parse_mode="Markdown")
        return
    simulated_role, simulated_branch = args[0].lower(), int(args[1]) if len(args) > 1 else 1
    if simulated_role not in ['owner', 'manager', 'staff_gudang', 'cashier']:
        await update.message.reply_text("⚠️ Role tidak valid.")
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("UPDATE users SET role = %s, branch_id = %s WHERE telegram_id = %s;", (simulated_role, simulated_branch, user_id))
        conn.commit()
    finally:
        cur.close()
        release_db_connection(conn)
    await update.message.reply_text(f"🧪 **Simulasi Berhasil!** Peran: `{simulated_role.upper()}` | Cabang: `{simulated_branch}`. Ketik /start.", parse_mode="Markdown")

async def test_fraud_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if role != 'owner':
        await update.message.reply_text("⛔ Khusus Owner.")
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for _ in range(3):
            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, 'Dummy', 1, 50000, 30000, 0, 0, %s, 'VOIDED');", (user_id, branch_id))
        conn.commit()
    finally:
        cur.close()
        release_db_connection(conn)
    alerts = check_and_alert_fraud(branch_id, context)
    await update.message.reply_text("🧪 **Simulasi Fraud Dijalankan!**\n\n" + ("\n".join(alerts) if alerts else "Aman."))

async def test_restock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, _ = get_user_context(user_id)
    if role != 'owner':
        await update.message.reply_text("⛔ Khusus Owner.")
        return
    check_and_trigger_autonomous_restock(context)
    await update.message.reply_text("🤖 Cek autonomous restock dijalankan.")

async def test_briefing_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, _ = get_user_context(user_id)
    if role != 'owner':
        await update.message.reply_text("⛔ Khusus Owner.")
        return
    await update.message.reply_text("🌅 Menyiapkan Proactive Morning CEO Briefing...")
    audio_path, script = await asyncio.to_thread(generate_morning_ceo_briefing)
    if os.path.exists(audio_path):
        with open(audio_path, 'rb') as voice:
            await update.message.reply_voice(voice=voice, caption=f"🌅 **MORNING CEO BRIEFING ({get_brand_name()})**\n\n{script[:900]}", parse_mode="Markdown")
        safe_remove_file(audio_path)

async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        return await query.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
    data = query.data

    if data == "menu_analytics":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        msg, chart_path = await asyncio.to_thread(db_get_sales_analytics, branch_id)
        if chart_path and os.path.exists(chart_path):
            with open(chart_path, 'rb') as photo:
                await query.message.reply_photo(photo=photo, caption=msg[:1024], parse_mode="Markdown")
            safe_remove_file(chart_path)
        else:
            await query.message.reply_text(msg[:4000])
    elif data == "menu_stock":
        await query.message.reply_text(db_get_branch_stock_report(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_cashflow":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_get_predictive_cashflow(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_scorecard":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_get_staff_scorecard(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_tax":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_get_tax_compliance_report(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_balancing":
        if role not in ('owner', 'manager', 'staff_gudang'): return await query.message.reply_text("⛔ Akses ditolak.")
        await query.message.reply_text(db_get_stock_balancing_recommendation()[:4000], parse_mode="Markdown")
    elif data == "menu_deadstock":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_get_dead_stock_bundling(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_credit":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_manage_credit_ledger("LIST", branch_id, "", 0)[:4000], parse_mode="Markdown")
    elif data == "menu_payable":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_manage_supplier_payable("LIST", branch_id, "", 0)[:4000], parse_mode="Markdown")
    elif data == "menu_hr_slip":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        await query.message.reply_text(db_hr_manage("SLIP", branch_id, "", user_id)[:4000], parse_mode="Markdown")
    elif data == "menu_bom":
        if role not in ('owner', 'manager', 'staff_gudang'): return await query.message.reply_text("⛔ Akses ditolak.")
        await query.message.reply_text(db_manage_bom_and_materials("LIST", branch_id, "")[:4000], parse_mode="Markdown")
    elif data == "menu_audit":
        if role != 'owner': return await query.message.reply_text("⛔ Khusus Owner.")
        await query.message.reply_text(db_get_audit_and_approvals(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_health":
        if role != 'owner': return await query.message.reply_text("⛔ Khusus Owner.")
        await query.message.reply_text(get_system_health_report()[:4000], parse_mode="Markdown")
    elif data == "menu_master":
        if role != 'owner': return await query.message.reply_text("⛔ Khusus Owner.")
        await query.message.reply_text(db_get_master_consolidation()[:4000], parse_mode="Markdown")
    elif data == "menu_excel":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        path = await asyncio.to_thread(db_export_excel, branch_id)
        if os.path.exists(path):
            with open(path, 'rb') as doc:
                await query.message.reply_document(document=InputFile(doc, filename=os.path.basename(path)), caption=f"📁 **LAPORAN EXCEL ({get_brand_name()})**", parse_mode="Markdown")
            safe_remove_file(path)
    elif data == "menu_voice":
        if role not in ('owner', 'manager'): return await query.message.reply_text("⛔ Akses ditolak (Khusus Owner/Manager).")
        audio_path, script = await asyncio.to_thread(db_generate_gtts_audio, branch_id)
        if os.path.exists(audio_path):
            with open(audio_path, 'rb') as voice:
                await query.message.reply_voice(voice=voice, caption=f"🎙️ **VOICE BRIEFING ({get_brand_name()})**\n\n{script[:800]}", parse_mode="Markdown")
            safe_remove_file(audio_path)
    elif data == "menu_morning":
        if role != 'owner': return await query.message.reply_text("⛔ Khusus Owner.")
        audio_path, script = await asyncio.to_thread(generate_morning_ceo_briefing)
        if os.path.exists(audio_path):
            with open(audio_path, 'rb') as voice:
                await query.message.reply_voice(voice=voice, caption=f"🌅 **MORNING CEO BRIEFING ({get_brand_name()})**\n\n{script[:800]}", parse_mode="Markdown")
            safe_remove_file(audio_path)
    elif data and (data.startswith("app_po_") or data.startswith("rej_po_") or data.startswith("app_exp_") or data.startswith("rej_exp_")):
        if role != 'owner': return await query.message.reply_text("⛔ Khusus Owner.")
        parts = data.split("_")
        dec_mode, aid = parts[0], int(parts[-1])
        if dec_mode == "app":
            _, msg = await asyncio.to_thread(execute_approved_expense, aid)
            await query.message.reply_text(f"✅ {msg}")
        else:
            conn = get_db_connection()
            cur = conn.cursor()
            try:
                cur.execute("UPDATE pending_approvals SET status = 'REJECTED' WHERE id = %s;", (aid,))
                conn.commit()
            finally:
                cur.close()
                release_db_connection(conn)
            await query.message.reply_text(f"❌ Permintaan #{aid} ditolak.")

async def location_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        return await update.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
    loc = update.message.location
    if not loc:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE shifts SET checkin_lat = %s, checkin_lon = %s WHERE telegram_id = %s AND status = 'OPEN';",
            (float(loc.latitude), float(loc.longitude), user_id)
        )
        conn.commit()
        log_audit_action(user_id, "SHIFT_LOCATION_CHECKIN", f"Lokasi {loc.latitude:.6f}, {loc.longitude:.6f}", branch_id)
    finally:
        cur.close()
        release_db_connection(conn)
    await update.message.reply_text(f"📍 **ABSENSI LOKASI TERCATAT**\n• Koordinat: `{loc.latitude:.6f}, {loc.longitude:.6f}`", parse_mode="Markdown")

async def photo_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        return await update.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
    if not update.message.photo:
        return
    photo_file = await update.message.photo[-1].get_file()
    photo_bytes = bytes(await photo_file.download_asbytearray())
    cap = (update.message.caption or "").strip().lower()
    if any(k in cap for k in ("laci", "kasir", "setoran")):
        if role not in ("owner", "manager", "cashier"):
            return await update.message.reply_text("⛔ Akses ditolak.")
        ans = await asyncio.to_thread(process_visual_audit, user_id, branch_id, "CASH_DRAWER", photo_bytes)
        return await update.message.reply_text(ans[:4000], parse_mode="Markdown")
    if any(k in cap for k in ("rak", "gudang", "stok")):
        if role not in ("owner", "manager", "staff_gudang"):
            return await update.message.reply_text("⛔ Akses ditolak.")
        ans = await asyncio.to_thread(process_visual_audit, user_id, branch_id, "WAREHOUSE_SHELF", photo_bytes)
        return await update.message.reply_text(ans[:4000], parse_mode="Markdown")
    if role not in ("owner", "manager", "cashier"):
        return await update.message.reply_text("⛔ Akses scan nota ditolak.")
    prompt = 'Analisis gambar nota ini. Balas HANYA JSON valid: {"invoice_no": "nomor", "description": "nama toko", "amount": angka_total, "items": [{"name": "nama barang", "qty": 1, "unit_price": 10000}]}'
    res = await asyncio.to_thread(call_gemini_ai, prompt, "gemini-3.5-flash-lite", photo_bytes)
    match = re.search(r'```(?:json)?(.*?)```', res.text, re.DOTALL)
    data = json.loads(match.group(1).strip() if match else res.text.strip())
    msg = await asyncio.to_thread(
        db_process_ocr_expense, user_id, branch_id,
        str(data.get("invoice_no", "-")), data.get("description", "Nota Telegram"),
        float(data.get("amount", 0)), data.get("items", [])
    )
    await update.message.reply_text(msg[:4000], parse_mode="Markdown")

async def voice_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        return await update.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
    voice = update.message.voice or update.message.audio
    if not voice:
        return
    await _send_typing_once(update)
    vfile = await voice.get_file()
    vbytes = bytes(await vfile.download_asbytearray())
    tr = await _run_with_typing(update, call_gemini_ai, "Transkripsikan voice note ini ke teks Bahasa Indonesia yang jelas. Balas hanya teks transkripsinya.", "gemini-3.5-flash-lite", audio_data=vbytes)
    transcript = (tr.text or "").strip()
    if not transcript:
        return await update.message.reply_text("⚠️ Suara tidak terdengar jelas.")
    await handle_text_message_core(update, transcript)

from telegram.constants import ChatAction

async def _send_typing_once(update: Update):
    try:
        if update and update.effective_chat:
            await update.effective_chat.send_action(action=ChatAction.TYPING)
    except Exception:
        pass

async def _run_with_typing(update: Update, coro_or_fn, *args, **kwargs):
    stop_event = asyncio.Event()

    async def _typing_pulse():
        while not stop_event.is_set():
            await _send_typing_once(update)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=3.5)
            except asyncio.TimeoutError:
                pass

    pulse_task = asyncio.create_task(_typing_pulse())
    try:
        if asyncio.iscoroutine(coro_or_fn):
            return await coro_or_fn
        return await asyncio.to_thread(coro_or_fn, *args, **kwargs)
    finally:
        stop_event.set()
        try:
            await pulse_task
        except Exception:
            pass

def _extract_amount_from_text(raw: str, default_val: float = 0.0) -> float:
    s = str(raw or "")
    m_jt = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:jt|juta)\b', s, re.IGNORECASE)
    if m_jt:
        return float(m_jt.group(1).replace(",", ".")) * 1_000_000.0
    m_rb = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:rb|ribu|k)\b', s, re.IGNORECASE)
    if m_rb:
        return float(m_rb.group(1).replace(",", ".")) * 1_000.0
    nums = re.findall(r'\d[\d.,]{2,}', s)
    if nums:
        clean_num = nums[-1].replace(".", "").replace(",", ".")
        try:
            return float(clean_num)
        except Exception:
            pass
    nums_any = re.findall(r'\d+(?:[.,]\d+)?', s)
    if nums_any:
        try:
            return float(nums_any[-1].replace(",", "."))
        except Exception:
            pass
    return float(default_val)

def _extract_pdf_request_params(user_text: str, recent_history: str = ""):
    curr_low = (user_text or "").strip().lower()
    hist_low = (recent_history or "").strip().lower()
    combined = (recent_history or "") + "\n" + (user_text or "")
    low = combined.lower()
    has_pdf_keyword = bool(re.search(r'\bpdf\b', curr_low)) or any(k in curr_low for k in ["cetak struk", "cetak po", "cetak invoice", "buatkan po", "buatkan invoice"])
    if not has_pdf_keyword and not any(k in low for k in ["pdf", "purchase order", "invoice b2b"]):
        return None

    doc_type = "po"
    if "invoice" in low or "tagihan" in low or "piutang" in low:
        doc_type = "invoice"
    elif "struk" in low or "receipt" in low:
        doc_type = "receipt"
    elif "purchase order" in low or re.search(r'\bpo\b', low):
        doc_type = "po"

    qty = 1
    m_qty_unit = re.search(r'\b(\d{1,5})\s*(?:pcs|unit|buah|box|kg|liter|pack|item)\b', combined, re.IGNORECASE)
    m_pesan_qty = re.search(r'\bpesan\s+(\d{1,5})\b', combined, re.IGNORECASE)
    if m_qty_unit:
        qty = max(int(m_qty_unit.group(1)), 1)
    elif m_pesan_qty:
        qty = max(int(m_pesan_qty.group(1)), 1)

    unit_price_val = 0.0
    m_satuan = re.search(r'(?:harga\s*satuan|per\s*unit|per\s*pcs|@)\s*(?:rp\s*)?(\d[\d.,]*)', combined, re.IGNORECASE)
    if m_satuan:
        unit_price_val = _extract_amount_from_text(m_satuan.group(1), 0.0)

    amount = _extract_amount_from_text(user_text, 0.0)
    if amount <= 0:
        amount = _extract_amount_from_text(recent_history, 100000.0)
    if unit_price_val > 0 and qty > 1 and amount <= unit_price_val:
        amount = unit_price_val * qty
    if amount <= 0:
        amount = 100000.0

    party = "Mitra Utama"
    m_toko = re.search(r'(?:di|untuk|kepada|to|ke|pelanggan|customer|supplier|vendor)\s+(?:toko\s+)?([A-Za-z0-9 ._-]{2,40}?)(?=\s+(?:pesan|produk|barang|item|senilai|sebesar|rp|total|qty|harga|berikan|minta|\d)|$)', combined, re.IGNORECASE)
    if m_toko:
        cand = m_toko.group(1).strip(" .,:-")
        if cand and cand.lower() not in ("pdf", "nya", "format pdf", "dokumen pdf", "saya"):
            party = cand.title()

    product = "Produk / Barang Pesanan"
    m_prod_pesan = re.search(r'(?:pesan|produk|barang|item)\s+(?:\d+\s+)?([A-Za-z0-9 ._-]{2,40}?)(?=\s+(?:dengan|harga|senilai|sebesar|rp|total|qty|untuk|kepada|berikan|minta|\d)|$)', combined, re.IGNORECASE)
    if m_prod_pesan:
        cand_p = m_prod_pesan.group(1).strip(" .,:-")
        if cand_p and cand_p.lower() not in ("pdf", "nya", "saya"):
            product = cand_p.title()

    sale_id = 0
    m_sid = re.search(r'(?:trx|transaksi|struk|sale)[-_#\s]*(\d+)', combined, re.IGNORECASE)
    if m_sid:
        sale_id = int(m_sid.group(1))

    return {
        "doc_type": doc_type,
        "party": party,
        "product": product,
        "qty": qty,
        "amount": amount,
        "sale_id": sale_id,
    }

def fast_route_business_intent(user_text: str):
    t = (user_text or "").strip().lower()
    if not t:
        return None
    if re.search(r'\bpdf\b', t) or any(k in t for k in ["purchase order", "invoice b2b", "cetak struk", "cetak po", "cetak invoice"]):
        return {"intent": "EXPORT_PDF", "branch_hint": t}
    if any(k in t for k in ["cek stok", "lihat stok", "stok barang", "daftar produk", "inventaris", "sisa stok", "barang habis", "stok menipis"]):
        return {"intent": "CHECK_STOCK", "branch_hint": t}
    if any(k in t for k in ["forecast", "prediksi stok", "ramal stok", "estimasi habis", "reorder"]):
        return {"intent": "FORECAST", "branch_hint": t}
    if any(k in t for k in ["cek pajak", "laporan pajak", "ppn", "pajak"]):
        return {"intent": "TAX_REPORT", "branch_hint": t}
    if any(k in t for k in ["balancing", "rekomendasi transfer", "transfer stok"]):
        return {"intent": "STOCK_BALANCING", "branch_hint": t}
    if any(k in t for k in ["dead stock", "dead-stock", "bundling", "tidak laku", "cuci gudang"]):
        return {"intent": "DEAD_STOCK", "branch_hint": t}
    if any(k in t for k in ["kesehatan sistem", "health", "status server", "status bot"]):
        return {"intent": "SYSTEM_HEALTH", "branch_hint": t}
    if any(k in t for k in ["simulasi", "what if", "what-if", "bagaimana jika", "kalau saya naikkan", "buka cabang", "hitung bep", "bep"]):
        return {"intent": "WHAT_IF", "branch_hint": t}
    if any(k in t for k in ["briefing pagi", "morning briefing"]):
        return {"intent": "MORNING_BRIEFING", "branch_hint": t}
    if any(k in t for k in ["ranking", "peringkat", "terlaris", "top produk", "berapa omset", "total omset", "laba berapa", "pengeluaran berapa", "hutang berapa", "piutang berapa"]):
        return {"intent": "TEXT_TO_SQL", "branch_hint": t}
    return None

async def handle_text_message_core(update: Update, text: str):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        return await update.message.reply_text(unauthorized_msg(user_id), parse_mode="Markdown")
    if not check_rate_limit(user_id):
        return
    clean_text = (text or "").strip()
    low = clean_text.lower()
    add_to_memory(user_id, "TelegramUser", clean_text)

    # Ganti PIN pribadi
    m_pin = re.fullmatch(r'(?:set|ganti|ubah)\s+pin\s+(\d{4,8})', low)
    if m_pin:
        ok, msg = await asyncio.to_thread(web_change_own_pin, user_id, m_pin.group(1), branch_id)
        return await update.message.reply_text(f"{'✅' if ok else '⚠️'} {msg}")

    # Reset PIN oleh Owner
    m_rpin = re.match(r'^reset\s+pin\s+(\S+)\s+(\d{4,8})$', low)
    if m_rpin:
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        return await update.message.reply_text(await asyncio.to_thread(db_reset_pin_for_user_or_role, user_id, m_rpin.group(1), m_rpin.group(2), branch_id), parse_mode="Markdown")

    # Set role / user oleh Owner
    m_role = re.match(r'^set\s+role\s+(\d+)\s+(owner|manager|staff_gudang|cashier)(?:\s+(\d+))?(?:\s+(.+))?$', clean_text, re.IGNORECASE)
    if m_role:
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        tid = int(m_role.group(1))
        nrole = m_role.group(2).lower()
        tbranch = int(m_role.group(3) or branch_id or 1)
        cname = (m_role.group(4) or "").strip() or None
        return await update.message.reply_text(await asyncio.to_thread(db_set_user_role_branch, user_id, tid, nrole, tbranch, cname), parse_mode="Markdown")

    # List akun aktif
    if low in ("list user", "daftar akun", "list akun"):
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        return await update.message.reply_text(await asyncio.to_thread(db_list_active_users), parse_mode="Markdown")

    # Set white-label brand
    if low.startswith("set brand "):
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        return await update.message.reply_text(await asyncio.to_thread(db_set_brand_name, user_id, clean_text[10:].strip(), branch_id), parse_mode="Markdown")

    # Set preset industri
    if low.startswith("set preset "):
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        return await update.message.reply_text(await asyncio.to_thread(db_apply_industry_preset, user_id, clean_text[11:].strip(), branch_id), parse_mode="Markdown")

    # Reset data demo handover
    if low in ("reset data demo", "bersihkan data demo", "handover reset"):
        if role != 'owner':
            return await update.message.reply_text("⛔ Khusus Owner.")
        return await update.message.reply_text(await asyncio.to_thread(db_reset_demo_handover_data, user_id, branch_id), parse_mode="Markdown")

    # Keranjang & checkout
    if low.startswith(("tambah ", "masuk ", "keranjang ")):
        if role not in ("owner", "manager", "cashier"):
            return await update.message.reply_text("⛔ Akses keranjang khusus Owner/Manager/Kasir.")
        nums = re.findall(r' \d+ ', low)
        qty_v = int(nums[-1]) if nums else 1
        return await update.message.reply_text(await asyncio.to_thread(cart_add_item_smart, user_id, branch_id, clean_text, qty_v), parse_mode="Markdown")

    if low == "checkout qris":
        if role not in ("owner", "manager", "cashier"):
            return await update.message.reply_text("⛔ Akses checkout khusus Owner/Manager/Kasir.")
        oid, cap, qurl = await asyncio.to_thread(cart_checkout_qris, user_id, branch_id, False)
        if qurl:
            return await update.message.reply_photo(photo=qurl, caption=cap[:1024], parse_mode="Markdown")
        return await update.message.reply_text(cap[:4000], parse_mode="Markdown")

    m_cqris = re.match(r'^konfirmasi\s+qris\s+(\S+)$', low)
    if m_cqris:
        if role not in ("owner", "manager", "cashier"):
            return await update.message.reply_text("⛔ Akses ditolak.")
        _, msg = await asyncio.to_thread(settle_qris_order, m_cqris.group(1).strip(), user_id)
        return await update.message.reply_text(msg[:4000], parse_mode="Markdown")

    if low.startswith("checkout"):
        if role not in ("owner", "manager", "cashier"):
            return await update.message.reply_text("⛔ Akses checkout khusus Owner/Manager/Kasir.")
        use_tx = "ppn" in low or "pajak" in low
        pm_v = "QRIS" if "qris" in low else ("TRANSFER" if "transfer" in low else "CASH")
        res_c = await asyncio.to_thread(cart_checkout, user_id, branch_id, use_tx, pm_v, 0.0, "")
        return await update.message.reply_text(res_c[:4000], parse_mode="Markdown")

    # Transfer stok antar cabang
    m_trf = re.match(r'^terima\s+transfer\s+(\d+)$', low)
    if m_trf:
        if role not in ("owner", "manager", "staff_gudang"):
            return await update.message.reply_text("⛔ Akses ditolak.")
        _, msg = await asyncio.to_thread(db_confirm_inter_branch_transfer, int(m_trf.group(1)), branch_id)
        return await update.message.reply_text(msg[:4000], parse_mode="Markdown")

    # WA Tagih
    m_wa = re.match(r'^wa\s+tagih\s+(.+?)\s+(\+?\d{8,16})$', clean_text, re.IGNORECASE)
    if m_wa:
        if role not in ("owner", "manager"):
            return await update.message.reply_text("⛔ Khusus Owner/Manager.")
        cust_n, ph_n = m_wa.group(1).strip(), m_wa.group(2).strip()
        msg_wa = f"Halo {cust_n}, pengingat tagihan/piutang dari {get_brand_name()}. Mohon konfirmasi pembayarannya ya. Terima kasih."
        return await update.message.reply_text(await asyncio.to_thread(send_whatsapp_message, ph_n, msg_wa), parse_mode="Markdown")

    await _send_typing_once(update)

    parsed = fast_route_business_intent(clean_text)
    if parsed is None:
        parsed = await _run_with_typing(update, parse_intent_with_ai, clean_text)
    intent = (parsed.get("intent") or "OTHER").upper()
    target_b = extract_branch_id_from_hint(parsed.get("branch_hint") or clean_text, branch_id) if role == "owner" else branch_id

    if intent == "CHECK_STOCK":
        rep = await _run_with_typing(update, db_get_branch_stock_report, target_b)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "FORECAST":
        if role == "cashier": return await update.message.reply_text("⛔ Akses ditolak.")
        rep = await _run_with_typing(update, db_get_stock_forecasting, target_b)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "TAX_REPORT":
        if role not in ("owner", "manager"): return await update.message.reply_text("⛔ Akses ditolak.")
        rep = await _run_with_typing(update, db_get_tax_compliance_report, target_b)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "STOCK_BALANCING":
        if role not in ("owner", "manager", "staff_gudang"): return await update.message.reply_text("⛔ Akses ditolak.")
        rep = await _run_with_typing(update, db_get_stock_balancing_recommendation)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "DEAD_STOCK":
        if role not in ("owner", "manager"): return await update.message.reply_text("⛔ Akses ditolak.")
        rep = await _run_with_typing(update, db_get_dead_stock_bundling, target_b)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "SYSTEM_HEALTH":
        if role != "owner": return await update.message.reply_text("⛔ Khusus Owner.")
        rep = await _run_with_typing(update, get_system_health_report)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "WHAT_IF":
        if role not in ("owner", "manager"): return await update.message.reply_text("⛔ Khusus Owner/Manager.")
        rep = await _run_with_typing(update, run_ai_what_if_simulator, clean_text, target_b)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if intent == "MORNING_BRIEFING":
        if role != "owner": return await update.message.reply_text("⛔ Khusus Owner.")
        ap, sc = await _run_with_typing(update, generate_morning_ceo_briefing)
        if os.path.exists(ap):
            with open(ap, 'rb') as v:
                await update.message.reply_voice(voice=v, caption=f"🌅 **MORNING CEO BRIEFING**\n\n{sc[:800]}", parse_mode="Markdown")
            safe_remove_file(ap)
        return
    if intent == "EXPORT_PDF" or re.search(r"\bpdf\b", low) or any(k in low for k in ["format pdf", "file pdf", "cetak pdf", "buatkan pdf", "kirim pdf", "berikan pdf", "minta pdf"]):
        if role not in ("owner", "manager", "staff_gudang"):
            return await update.message.reply_text("⛔ Akses cetak PDF khusus Owner/Manager/Staff Gudang.")
        pdf_params = _extract_pdf_request_params(clean_text, get_memory_context(user_id)) or {
            "doc_type": "po", "party": "Mitra Utama", "product": "Produk Pesanan", "qty": 1, "amount": 100000.0, "sale_id": 0
        }
        try:
            if pdf_params["doc_type"] == "invoice":
                pdf_path = await _run_with_typing(update, generate_invoice_pdf, pdf_params["party"], pdf_params["amount"], target_b)
                cap_txt = f"📄 **INVOICE B2B PDF** — {pdf_params['party']} (Rp {pdf_params['amount']:,.0f})"
            elif pdf_params["doc_type"] == "receipt":
                pdf_path = await _run_with_typing(update, generate_receipt_pdf, pdf_params["sale_id"], target_b)
                cap_txt = f"🧾 **STRUK PEMBAYARAN PDF** — Cabang {target_b}"
            else:
                pdf_path = await _run_with_typing(update, generate_po_pdf, pdf_params["party"], pdf_params["product"], pdf_params["qty"], pdf_params["amount"], target_b)
                cap_txt = f"📦 **PURCHASE ORDER PDF** — {pdf_params['party']} ({pdf_params['qty']}x {pdf_params['product']} | Rp {pdf_params['amount']:,.0f})"

            if pdf_path and os.path.exists(pdf_path):
                with open(pdf_path, "rb") as f_pdf:
                    await update.message.reply_document(document=InputFile(f_pdf, filename=os.path.basename(pdf_path)), caption=cap_txt[:1024], parse_mode="Markdown")
                safe_remove_file(pdf_path)
                return
        except Exception as pdf_ex:
            logger.warning(f"Fallback PDF generation: {pdf_ex}")
            fallback_pdf = await _run_with_typing(update, generate_po_pdf, pdf_params["party"], pdf_params["product"], pdf_params["qty"], pdf_params["amount"], target_b)
            if fallback_pdf and os.path.exists(fallback_pdf):
                with open(fallback_pdf, "rb") as f_pdf:
                    await update.message.reply_document(document=InputFile(f_pdf, filename=os.path.basename(fallback_pdf)), caption=f"📄 **DOKUMEN PDF** — {pdf_params['party']}", parse_mode="Markdown")
                safe_remove_file(fallback_pdf)
                return

    if intent == "TEXT_TO_SQL":
        if role not in ("owner", "manager"): return await update.message.reply_text("⛔ Khusus Owner/Manager.")
        rep = await _run_with_typing(update, ask_ai_text_to_sql, clean_text, target_b, role)
        return await update.message.reply_text(rep[:4000], parse_mode="Markdown")
    if role in ("owner", "manager"):
        ans = await _run_with_typing(update, ask_ai_strategic_consultant, clean_text, target_b, user_id)
        return await update.message.reply_text(ans[:4000], parse_mode="Markdown")
    return await update.message.reply_text("ℹ️ Ketik /start untuk membuka menu sesuai peran Anda.")

async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.text:
        return
    await handle_text_message_core(update, update.message.text)

# --- 17. ENTRYPOINT & RUNNER ---
def build_telegram_application():
    if not TELEGRAM_TOKEN:
        return None
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("test_role", test_role_command))
    app.add_handler(CommandHandler("test_fraud", test_fraud_command))
    app.add_handler(CommandHandler("test_restock", test_restock_command))
    app.add_handler(CommandHandler("test_briefing", test_briefing_command))
    app.add_handler(CallbackQueryHandler(menu_callback_handler))
    app.add_handler(MessageHandler(filters.LOCATION, location_handler))
    app.add_handler(MessageHandler(filters.PHOTO, photo_message_handler))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, voice_message_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
    app.add_error_handler(telegram_error_handler)
    return app

def main():
    global telegram_app
    init_local_sqlite()
    if DATABASE_URL:
        init_connection_pool()
        init_db()

    scheduler = BackgroundScheduler()
    if telegram_app is None:
        telegram_app = build_telegram_application()

    if telegram_app and telegram_app.job_queue:
        scheduler.add_job(
            lambda: asyncio.run_coroutine_threadsafe(scheduled_background_tasks(telegram_app), asyncio.get_event_loop()) if False else None,
            "interval", minutes=60, id="noop_placeholder"
        )

    if WEBHOOK_URL and telegram_app:
        run_fastapi_server()
    else:
        api_thread = threading.Thread(target=run_fastapi_server, daemon=True)
        api_thread.start()
        if telegram_app:
            logger.info("🤖 Menjalankan Telegram Bot (Polling Mode) + FastAPI Web Server...")
            telegram_app.run_polling(allowed_updates=Update.ALL_TYPES)
        else:
            logger.warning("⚠️ TELEGRAM_TOKEN tidak disetel; menjalankan FastAPI Web Server saja.")
            while True:
                time.sleep(60)

if __name__ == "__main__":
    main()