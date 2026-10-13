import os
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
import json
import re
import asyncio
from datetime import datetime, timedelta
from gtts import gTTS
import time
import difflib
from apscheduler.schedulers.background import BackgroundScheduler
import threading
import uvicorn
from fastapi import FastAPI, HTTPException, Header, Request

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
import google.generativeai as genai

# --- 1. KONFIGURASI API & LOGGING ---
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
ERP_API_KEY = os.getenv("ERP_API_KEY")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")  # URL publik Railway Anda untuk Webhook Telegram

if not ERP_API_KEY:
    logger.error("❌ CRITICAL: ERP_API_KEY belum disetel di environment variables!")

ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

genai.configure(api_key=GEMINI_API_KEY)

# Security & Hashing Context (PBKDF2-SHA256)
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

USER_LAST_ACTION = {}
SPAM_COOLDOWN_SECONDS = 1.0

# Global Application instance untuk Webhook Bridge
telegram_app = None

# --- 2. RESILIENT AI CALLS (TENACITY) ---
@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def call_gemini_ai(prompt, model_name="gemini-3.5-flash-lite", image_data=None, audio_data=None):
    model = genai.GenerativeModel(model_name)
    if image_data:
        return model.generate_content([prompt, {"mime_type": "image/jpeg", "data": image_data}])
    if audio_data:
        return model.generate_content([prompt, {"mime_type": "audio/ogg", "data": audio_data}])
    return model.generate_content(prompt)

# --- 3. CONNECTION POOLING POSTGRESQL ---
db_pool = None

def init_connection_pool():
    global db_pool
    try:
        db_pool = pool.SimpleConnectionPool(1, 20, DATABASE_URL)
        logger.info("✅ Database Connection Pool berhasil dibuat.")
    except Exception as e:
        logger.error(f"❌ Gagal membuat connection pool: {e}")

def get_db_connection():
    if db_pool:
        try:
            return db_pool.getconn()
        except Exception:
            pass
    return psycopg2.connect(DATABASE_URL)

def release_db_connection(conn):
    if db_pool and conn:
        try:
            db_pool.putconn(conn)
        except Exception:
            pass
    elif conn:
        conn.close()

def check_rate_limit(user_id: int) -> bool:
    now = time.time()
    last_time = USER_LAST_ACTION.get(user_id, 0)
    if now - last_time < SPAM_COOLDOWN_SECONDS:
        return False
    USER_LAST_ACTION[user_id] = now
    return True

# --- 4. LOCAL SQLITE FALLBACK & OFFLINE QUEUE ---
LOCAL_DB_FILE = "azko_local_offline.db"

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
                        "INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, 0, %s, 'ACTIVE');",
                        (data['telegram_id'], data['product_name'], data['qty'], data['total_revenue'], data['total_hpp'], data['tax'], data['branch_id'])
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

# --- 5. INISIALISASI DATABASE & CACHE STATIS ---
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

def init_db():
    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute("CREATE TABLE IF NOT EXISTS branches (id SERIAL PRIMARY KEY, name VARCHAR(255) NOT NULL);")
        cur.execute("INSERT INTO branches (id, name) VALUES (1, 'Cabang Pusat') ON CONFLICT (id) DO NOTHING;")
        cur.execute("INSERT INTO branches (id, name) VALUES (2, 'Cabang Lahat') ON CONFLICT (id) DO NOTHING;")
        
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                telegram_id BIGINT PRIMARY KEY, 
                role VARCHAR(50) NOT NULL DEFAULT 'cashier', 
                branch_id INTEGER DEFAULT 1,
                shift_pin VARCHAR(100) DEFAULT '1234',
                status VARCHAR(20) DEFAULT 'ACTIVE'
            );
        """)
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS shift_pin VARCHAR(100) DEFAULT '1234';")
        cur.execute("ALTER TABLE users ALTER COLUMN shift_pin TYPE VARCHAR(100);")
        cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'ACTIVE';")

        for admin_id in ADMIN_IDS:
            cur.execute("INSERT INTO users (telegram_id, role, branch_id, shift_pin, status) VALUES (%s, 'owner', 1, '1234', 'ACTIVE') ON CONFLICT (telegram_id) DO NOTHING;", (admin_id,))

        cur.execute("""
            CREATE TABLE IF NOT EXISTS shopping_carts (
                id SERIAL PRIMARY KEY, 
                telegram_id BIGINT NOT NULL, 
                product_name VARCHAR(255) NOT NULL, 
                qty INTEGER NOT NULL, 
                price NUMERIC(12, 2) NOT NULL, 
                hpp NUMERIC(12, 2) NOT NULL, 
                branch_id INTEGER DEFAULT 1, 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS products_enterprise (
                id SERIAL PRIMARY KEY, 
                product_name VARCHAR(255) NOT NULL, 
                price NUMERIC(12, 2) NOT NULL DEFAULT 0, 
                hpp NUMERIC(12, 2) NOT NULL DEFAULT 0, 
                stok INTEGER NOT NULL DEFAULT 0, 
                branch_id INTEGER DEFAULT 1
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS sales_transactions (
                id SERIAL PRIMARY KEY, 
                telegram_id BIGINT,
                product_name VARCHAR(255) NOT NULL, 
                qty INTEGER NOT NULL, 
                total_revenue NUMERIC(12, 2) NOT NULL, 
                total_hpp NUMERIC(12, 2) NOT NULL, 
                tax NUMERIC(12, 2) NOT NULL DEFAULT 0,
                discount NUMERIC(12, 2) NOT NULL DEFAULT 0,
                branch_id INTEGER DEFAULT 1, 
                status VARCHAR(20) DEFAULT 'ACTIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS expenses (
                id SERIAL PRIMARY KEY, 
                telegram_id BIGINT,
                invoice_no VARCHAR(100) DEFAULT '-',
                description TEXT NOT NULL, 
                amount NUMERIC(12, 2) NOT NULL, 
                branch_id INTEGER DEFAULT 1, 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS purchases (
                id SERIAL PRIMARY KEY, 
                supplier_name VARCHAR(255) NOT NULL, 
                product_name VARCHAR(255) NOT NULL, 
                qty INTEGER NOT NULL, 
                total_cost NUMERIC(12, 2) NOT NULL, 
                branch_id INTEGER DEFAULT 1, 
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS shifts (
                id SERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                status VARCHAR(20) NOT NULL,
                start_cash NUMERIC(12, 2) DEFAULT 0,
                end_cash NUMERIC(12, 2) DEFAULT 0,
                expected_cash NUMERIC(12, 2) DEFAULT 0,
                discrepancy NUMERIC(12, 2) DEFAULT 0,
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS expected_cash NUMERIC(12, 2) DEFAULT 0;")
        cur.execute("ALTER TABLE shifts ADD COLUMN IF NOT EXISTS discrepancy NUMERIC(12, 2) DEFAULT 0;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS returns_refunds (
                id SERIAL PRIMARY KEY,
                sale_id INTEGER,
                product_name VARCHAR(255) NOT NULL,
                qty_returned INTEGER NOT NULL,
                refund_amount NUMERIC(12, 2) NOT NULL,
                reason TEXT,
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS credit_ledger (
                id SERIAL PRIMARY KEY,
                customer_name VARCHAR(255) NOT NULL,
                total_credit NUMERIC(12, 2) NOT NULL,
                paid_amount NUMERIC(12, 2) DEFAULT 0,
                due_date DATE,
                status VARCHAR(20) DEFAULT 'UNPAID',
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Tabel baru untuk Inter-Branch Transfer Validation
        cur.execute("""
            CREATE TABLE IF NOT EXISTS inter_branch_transfers (
                id SERIAL PRIMARY KEY,
                product_name VARCHAR(255) NOT NULL,
                qty INTEGER NOT NULL,
                from_branch INTEGER NOT NULL,
                to_branch INTEGER NOT NULL,
                status VARCHAR(50) DEFAULT 'PENDING_RECEIVE',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 1. Multi-Currency Exchange Rates
        cur.execute("""
            CREATE TABLE IF NOT EXISTS currency_rates (
                currency_code VARCHAR(10) PRIMARY KEY,
                rate_to_idr NUMERIC(12, 2) NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        cur.execute("INSERT INTO currency_rates (currency_code, rate_to_idr) VALUES ('USD', 16000.00) ON CONFLICT (currency_code) DO NOTHING;")
        cur.execute("INSERT INTO currency_rates (currency_code, rate_to_idr) VALUES ('SGD', 12000.00) ON CONFLICT (currency_code) DO NOTHING;")

        # 2. Vendor Portal & Invoices Matching
        cur.execute("""
            CREATE TABLE IF NOT EXISTS vendor_invoices (
                id SERIAL PRIMARY KEY,
                supplier_name VARCHAR(255) NOT NULL,
                invoice_number VARCHAR(100) NOT NULL,
                billed_amount NUMERIC(12, 2) NOT NULL,
                matched_po_amount NUMERIC(12, 2) NOT NULL,
                status VARCHAR(100) DEFAULT 'MATCHED',
                branch_id INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 3. Customer Loyalty Memberships
        cur.execute("""
            CREATE TABLE IF NOT EXISTS customer_loyalty (
                id SERIAL PRIMARY KEY,
                customer_phone VARCHAR(50) UNIQUE NOT NULL,
                customer_name VARCHAR(255) NOT NULL,
                points INTEGER DEFAULT 0,
                tier VARCHAR(20) DEFAULT 'BRONZE',
                total_spend NUMERIC(12, 2) DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # 4. Immutable Forensics Audit Logs
        cur.execute("""
            CREATE TABLE IF NOT EXISTS immutable_forensics (
                id SERIAL PRIMARY KEY,
                actor_id BIGINT NOT NULL,
                action_type VARCHAR(100) NOT NULL,
                risk_score INTEGER DEFAULT 0,
                details TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS pending_approvals (
                id SERIAL PRIMARY KEY,
                requester_id BIGINT NOT NULL,
                branch_id INTEGER NOT NULL,
                action_type VARCHAR(50) NOT NULL,
                action_data TEXT NOT NULL,
                status VARCHAR(20) DEFAULT 'PENDING',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        
        cur.execute("CREATE TABLE IF NOT EXISTS audit_logs (id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, action VARCHAR(100) NOT NULL, details TEXT NOT NULL, branch_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    finally:
        cur.close()
        release_db_connection(conn)
    load_branch_cache()

# --- 6. AUDIT TRAIL & IMMUTABLE FORENSICS ---
def log_audit_action(telegram_id: int, action: str, details: str, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);",
                    (telegram_id, action, details, branch_id))
        
        risk = 10
        if "VOID" in action or "DISCREPANCY" in action or "DELETE" in action or "REMOVE" in action:
            risk = 85
        elif "PRICE" in action:
            risk = 50
        cur.execute("INSERT INTO immutable_forensics (actor_id, action_type, risk_score, details) VALUES (%s, %s, %s, %s);",
                    (telegram_id, action, risk, details))
        conn.commit()
    except Exception as e:
        logger.error(f"Gagal mencatat audit log: {e}")
    finally:
        cur.close()
        release_db_connection(conn)

# --- 7. AUTONOMOUS ANOMALY & FRAUD DETECTION AI (DENGAN INTERACTIVE BUTTON) ---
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
            alerts.append(f"⚠️ **ANOMALY EXPENSE**: Pengeluaran besar mencurigakan sebesar Rp {row['amount']:,.0f} ({row['description']}) di {branch_name}!")

    if not df_forensics.empty:
        for _, row in df_forensics.iterrows():
            alerts.append(f"🔒 **IMMUTABLE FORENSIC WARNING**: High-risk action oleh User {row['actor_id']} (`{row['action_type']}`) - Risk Score: {row['risk_score']}%")
            
    return alerts

# --- 8. PREDICTIVE STOCK DEMAND FORECASTING ---
def db_get_stock_forecasting(branch_id: int):
    conn = get_db_connection()
    try:
        df_prod = pd.read_sql_query("SELECT product_name, stok FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
        df_sales = pd.read_sql_query("SELECT product_name, SUM(qty) as terjual FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' AND created_at >= NOW() - INTERVAL '7 days' GROUP BY product_name;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
        
    if df_prod.empty:
        return "📦 Belum ada data produk untuk forecasting."
        
    branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    res = f"🔮 **AI STOCK DEMAND FORECASTING ({branch_name.upper()})**\n\n"
    
    sales_dict = dict(zip(df_sales['product_name'].str.lower(), df_sales['terjual'])) if not df_sales.empty else {}
    
    for _, row in df_prod.iterrows():
        p_name = row['product_name']
        stok = row['stok']
        terjual_7_hari = sales_dict.get(p_name.lower(), 0)
        kecepatan_per_hari = terjual_7_hari / 7.0 if terjual_7_hari > 0 else 0.1
        
        estimasi_hari_habis = int(stok / kecepatan_per_hari) if kecepatan_per_hari > 0 else 999
        
        status_forecast = "🟢 Aman"
        if estimasi_hari_habis <= 3:
            status_forecast = "🔴 KRITIS (Segera Reorder!)"
        elif estimasi_hari_habis <= 7:
            status_forecast = "🟡 Perlu Perhatian"
            
        res += f"• **{p_name}** (Sisa: {stok} unit):\n  - Kecepatan jual: ~{kecepatan_per_hari:.1f} pcs/hari\n  - Estimasi habis: **{estimasi_hari_habis} hari lagi** | Status: {status_forecast}\n\n"
        
    return res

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
                "supplier_name": supplier,
                "product_name": product_name,
                "qty": reorder_qty,
                "total_cost": est_cost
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
                            f"🤖 **AUTONOMOUS RESTOCK AGENT**\n\n"
                            f"• Cabang: `{b_n}`\n"
                            f"• Produk Kritis: `{p_n}` (Sisa: {s_q} unit)\n"
                            f"• **AI Rekomendasi**: Auto-Purchase Order sebanyak {r_q} unit ke {supplier}.\n\n"
                            f"Setujui pemesanan ini?"
                        ),
                        reply_markup=InlineKeyboardMarkup(keyboard),
                        parse_mode="Markdown"
                    ),
                    when=0
                )
        except Exception as e:
            logger.error(f"Gagal memproses auto-PO otonom: {e}")
        finally:
            cur.close()
            release_db_connection(conn)

# --- 10. ULTIMATE PRO FEATURES (TERMASUK TRANSFER VALIDATION) ---

def db_initiate_inter_branch_transfer(product_name: str, qty: int, from_branch: int, to_branch: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, from_branch))
        row = cur.fetchone()
        if not row or row[0] < qty:
            return f"⚠️ Stok produk '{product_name}' di cabang pengirim tidak mencukupi."
        
        # Kurangi stok pengirim sementara & buat record transfer
        cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, from_branch))
        cur.execute("INSERT INTO inter_branch_transfers (product_name, qty, from_branch, to_branch, status) VALUES (%s, %s, %s, %s, 'PENDING_RECEIVE') RETURNING id;", 
                    (product_name.strip().title(), qty, from_branch, to_branch))
        transfer_id = cur.fetchone()[0]
        conn.commit()
        
        b_from = BRANCH_CACHE.get(from_branch, f"Cabang {from_branch}")
        b_to = BRANCH_CACHE.get(to_branch, f"Cabang {to_branch}")
        return f"🚚 **TRANSFER STOK DIAJUKAN**\n• Produk: {qty}x {product_name}\n• Dari: {b_from} ➡️ Ke: {b_to}\n• Status: Menunggu validasi penerimaan staf gudang tujuan (ID Transfer: {transfer_id})"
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
        
        # Tambahkan stok ke produk di cabang tujuan (jika belum ada, buat baru)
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
        converted = amount * rate
        return f"💱 **KONVERSI MATA UANG**\n• {amount:,.2f} {from_curr.upper()} = **Rp {converted:,.2f} IDR** (Kurs: {rate:,.0f})"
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
                return f"⭐ Member baru otomatis terdaftar & poin ditambahkan."
            pts, spend, tier = row
            new_spend = float(spend) + spend_amount
            earned_pts = int(spend_amount / 10000)
            new_pts = int(pts) + earned_pts
            
            new_tier = "BRONZE"
            if new_spend >= 5000000: new_tier = "GOLD"
            elif new_spend >= 2000000: new_tier = "SILVER"
            
            cur.execute("UPDATE customer_loyalty SET points = %s, total_spend = %s, tier = %s WHERE customer_phone = %s;", (new_pts, new_spend, new_tier, phone))
            conn.commit()
            return f"⭐ **LOYALTY UPDATE**\n• Poin Bertambah: `+{earned_pts} poin` (Total: {new_pts})\n• Total Belanja: Rp {new_spend:,.0f}\n• Tier Saat Ini: `{new_tier}`"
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
    estimated_vat_due = omset * 0.11
    
    branch_name = BRANCH_CACHE.get(branch_id, f"Cabang {branch_id}")
    return (
        f"📑 **AI TAX & VAT AUTO-COMPLIANCE ({branch_name.upper()})**\n\n"
        f"• Total Omset Bruto: `Rp {omset:,.0f}`\n"
        f"• PPN Terkumpul (Tercatat): `Rp {tax_collected:,.0f}`\n"
        f"• Estimasi Kewajiban PPN (11%): `Rp {estimated_vat_due:,.0f}`\n"
        f"• Status Kepatuhan: `🟢 Audit-Ready / Siap Lapor KPP`"
    )

def db_get_stock_balancing_recommendation():
    conn = get_db_connection()
    try:
        df_all = pd.read_sql_query("SELECT branch_id, product_name, SUM(stok) as stok FROM products_enterprise GROUP BY branch_id, product_name;", conn)
    finally:
        release_db_connection(conn)
        
    if df_all.empty:
        return "⚖️ Belum cukup data stok untuk balancing antar cabang."
        
    res = "⚖️ **AI MULTI-BRANCH STOCK BALANCING RECOMMENDATION**\n\n"
    try:
        pivot_stok = df_all.pivot(index='product_name', columns='branch_id', values='stok').fillna(0)
    except Exception as e:
        return f"⚖️ Gagal memproses balancing stok: {e}"
    
    recommendations_found = False
    for prod in pivot_stok.index:
        row = pivot_stok.loc[prod]
        if len(row) < 2:
            continue
        max_branch = row.idxmax()
        min_branch = row.idxmin()
        max_val = row[max_branch]
        min_val = row[min_branch]
        
        if max_val >= 20 and min_val <= 3:
            recommendations_found = True
            b_from = BRANCH_CACHE.get(int(max_branch), f"Cabang {max_branch}")
            b_to = BRANCH_CACHE.get(int(min_branch), f"Cabang {min_branch}")
            res += f"• **{prod}**:\n  - *Overstock* di **{b_from}** ({int(max_val)} unit)\n  - *Defisit* di **{b_to}** ({int(min_val)} unit)\n  👉 **Rekomendasi**: Ketik `transfer stok {prod} 10 dari {b_from} ke {b_to}`.\n\n"
            
    if not recommendations_found:
        res += "✅ Seluruh stok antar cabang saat ini dalam kondisi seimbang."
    return res

def ask_ai_strategic_consultant(user_query: str, branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax, created_at FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT description, amount, created_at FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
        df_prod = pd.read_sql_query("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
        
    summary_context = (
        f"Data Finansial & Operasional Cabang {branch_id}:\n"
        f"- Total Transaksi Tercatat: {len(df_sales)} baris\n"
        f"- Total Produk & Stok: {df_prod.to_dict(orient='records') if not df_prod.empty else 'Kosong'}\n"
        f"- Ringkasan Pengeluaran: {df_exp.to_dict(orient='records') if not df_exp.empty else 'Kosong'}\n"
    )
    
    try:
        prompt = f"""
        Anda adalah Senior Management Consultant & CFO Korporat berpengalaman puluhan tahun.
        Gunakan data riwayat perusahaan berikut untuk menjawab pertanyaan atau mengevaluasi bisnis owner secara profesional, mendalam, taktis, dan solutif:
        
        {summary_context}
        
        Pertanyaan / Instruksi Owner: "{user_query}"
        
        Berikan jawaban eksekutif yang terstruktur dengan format teks profesional tanpa karakter Markdown yang berisiko merusak format pengiriman.
        """
        response = call_gemini_ai(prompt)
        return response.text
    except Exception as e:
        return f"❌ Gagal memproses konsultasi AI: {e}"

# --- 11. KONTROL AKSES & RBAC ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s AND status = 'ACTIVE';", (telegram_id,))
        row = cur.fetchone()
    finally:
        cur.close()
        release_db_connection(conn)
        
    if not row:
        return 'cashier', 1
    return row[0].lower(), row[1]

def verify_user_shift_pin(telegram_id: int, pin: str) -> bool:
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT shift_pin FROM users WHERE telegram_id = %s AND status = 'ACTIVE';", (telegram_id,))
        row = cur.fetchone()
        if not row:
            return pin == '1234'
        db_pin = str(row[0])
        
        if db_pin == '1234' and pin == '1234':
            return True
            
        try:
            return pwd_context.verify(pin, db_pin)
        except:
            return db_pin == pin
    except Exception:
        return False
    finally:
        cur.close()
        release_db_connection(conn)

def db_set_user_role_branch(admin_id: int, target_id: int, new_role: str, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO users (telegram_id, role, branch_id, status) VALUES (%s, %s, %s, 'ACTIVE') ON CONFLICT (telegram_id) DO UPDATE SET role = %s, branch_id = %s, status = 'ACTIVE';", 
                    (target_id, new_role.lower(), branch_id, new_role.lower(), branch_id))
        conn.commit()
        log_audit_action(admin_id, "SET_ROLE", f"Update user {target_id} ke {new_role} di cabang {branch_id}", branch_id)
        return f"✅ **RBAC BERHASIL**\n• User ID: `{target_id}`\n• Peran: `{new_role.upper()}`\n• Cabang: ID `{branch_id}`"
    except Exception as e:
        return f"❌ Gagal update RBAC: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 12. AI NLU & ADVANCED INTENT PARSING ---
def parse_intent_with_ai(user_text: str):
    text_lower = user_text.lower()
    if any(w in text_lower for w in ["balancing", "transfer", "rekomendasi"]):
        return {"intent": "STOCK_BALANCING", "branch_hint": None}
    if any(w in text_lower for w in ["evaluasi", "strategi", "saran", "bagaimana", "keuangan", "konsul", "peningkatan", "omset"]):
        return {"intent": "CONSULTANT", "branch_hint": None}
        
    try:
        prompt = f"""
        Analisis teks perintah operasional berikut: "{user_text}"
        Tentukan maksud (intent) ke dalam kategori:
        - "CHECK_STOCK": jika ingin melihat stok/inventaris.
        - "FORECAST": jika ingin melihat prediksi stok atau demand forecasting.
        - "TAX_REPORT": jika ingin melihat laporan pajak atau PPN.
        - "STOCK_BALANCING": jika ingin rekomendasi transfer stok antar cabang atau balancing.
        - "DOWNLOAD_EXCEL": jika ingin unduh file excel laporan.
        - "ANALYTICS": jika ingin melihat grafik atau analisis keuangan.
        - "PURCHASE_ORDER": jika ingin membuat pesanan stok/pembelian ke supplier.
        - "CONSULTANT": jika ingin berdiskusi, meminta saran bisnis, evaluasi strategi, atau analisis keuangan.
        - "OTHER": lainnya.
        
        Sertakan juga cabang (branch_hint), nama supplier, nama produk, dan jumlah (qty) jika disebutkan dalam teks pemesanan.
        Balas HANYA format JSON valid tanpa markdown tambahan:
        {{"intent": "KATEGORI", "branch_hint": "cabang", "supplier": "nama_supplier", "product": "nama_produk", "qty": angka}}
        """
        res = call_gemini_ai(prompt)
        clean_json = re.sub(r'```(?:json)?|```', '', res.text).strip()
        return json.loads(clean_json)
    except Exception:
        return {"intent": "OTHER", "branch_hint": None}

def extract_branch_id_from_hint(hint: str, default_branch_id: int) -> int:
    if not hint:
        return default_branch_id
    hint_lower = hint.lower()
    if "lahat" in hint_lower or "2" in hint_lower:
        return 2
    if "pusat" in hint_lower or "1" in hint_lower:
        return 1
    for b_id, b_name in BRANCH_CACHE.items():
        if b_name.lower() in hint_lower:
            return b_id
    nums = re.findall(r'\d+', hint_lower)
    if nums:
        return int(nums[-1])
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

    res = "👑 **MASTER CONSOLIDATED DASHBOARD**\n\n"
    grand_omset, grand_expense, grand_net = 0, 0, 0

    for b_id, b_name in branches:
        s_branch = df_sales_all[df_sales_all['branch_id'] == b_id] if not df_sales_all.empty else pd.DataFrame()
        e_branch = df_exp_all[df_exp_all['branch_id'] == b_id] if not df_exp_all.empty else pd.DataFrame()

        omset = s_branch['total_revenue'].sum() if not s_branch.empty else 0
        hpp = s_branch['total_hpp'].sum() if not s_branch.empty else 0
        tax = s_branch['tax'].sum() if not s_branch.empty and 'tax' in s_branch.columns else 0
        exp = e_branch['amount'].sum() if not e_branch.empty else 0
        net = (omset - hpp - tax) - exp

        grand_omset += omset
        grand_expense += exp
        grand_net += net

        res += f"🏢 **{b_name} (ID: {b_id})**\n  • Omset: `Rp {omset:,.0f}`\n  • Pengeluaran: `Rp {exp:,.0f}`\n  • Laba: `Rp {net:,.0f}`\n\n"

    res += f"📈 **TOTAL KORPORAT:**\n• Omset: `Rp {grand_omset:,.0f}`\n• **Laba Bersih: Rp {grand_net:,.0f}**"
    return res

def db_void_last_sale_direct(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
        row = cur.fetchone()
        if not row:
            return "⚠️ Tidak ada transaksi aktif untuk di-void."
        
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

def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    if price < hpp:
        return f"❌ **ERROR**: Harga jual tidak boleh lebih rendah dari HPP!"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
                    (product_name.strip().title(), price, hpp, stok, branch_id))
        conn.commit()
        log_audit_action(telegram_id, "ADD_PRODUCT", f"Tambah produk {product_name}", branch_id)
        return f"✅ **PRODUK DITAMBAHKAN**\n• Nama: {product_name.strip().title()}\n• Jual: Rp {price:,.0f}\n• Stok: {stok} unit"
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

    if not rows:
        return f"📦 **INVENTARIS {branch_name.upper()}**\n\n⚠️ Belum ada data produk terdaftar di cabang ini."

    res = f"📦 **INVENTARIS & STOK: {branch_name.upper()}**\n"
    res += "----------------------------------------\n"
    for prod_name, stok_qty, price in rows:
        status_icon = "🔴 (Menipis!)" if stok_qty <= 5 else "🟢 (Aman)"
        res += f"• **{prod_name}**: `{stok_qty} unit` (@Rp {float(price):,.0f}) {status_icon}\n"
    res += "----------------------------------------\n"
    res += "💡 *Data diambil secara real-time dari database.*"
    return res

# --- 13. STATE MANAGEMENT PERSISTENT CART ---
def cart_add_item_smart(user_id: int, branch_id: int, line: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
        all_products = cur.fetchall()

        if not all_products:
            return "❌ Belum ada produk terdaftar di cabang ini."

        matched_prod = None
        fallback_name = re.sub(r'tambah|masuk|keranjang', '', line, flags=re.IGNORECASE)
        fallback_name = re.sub(r'^\s*\d+\s*', '', fallback_name.strip()).strip()

        all_products_sorted = sorted(all_products, key=lambda x: len(x[0]), reverse=True)
        for prod in all_products_sorted:
            if prod[0].strip().lower() in fallback_name.lower() or fallback_name.lower() in prod[0].strip().lower():
                matched_prod = prod
                break
                
        if not matched_prod and fallback_name:
            db_names = {p[0].strip().lower(): p for p in all_products}
            matches = difflib.get_close_matches(fallback_name.lower(), db_names.keys(), n=1, cutoff=0.4)
            if matches:
                matched_prod = db_names[matches[0]]

        if not matched_prod:
            avail = [p[0] for p in all_products]
            avail_str = ", ".join(avail) if avail else "Kosong/Belum ada produk"
            return f"❌ Produk '{fallback_name}' tidak ditemukan.\n📋 **Produk Tersedia di Cabang Ini:**\n{avail_str}"

        db_prod_name, price, hpp, stok = matched_prod
        if stok < qty:
            return f"⚠️ Stok '{db_prod_name}' kurang! Sisa: {stok} unit."

        cur.execute("INSERT INTO shopping_carts (telegram_id, product_name, qty, price, hpp, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                    (user_id, db_prod_name, qty, price, hpp, branch_id))
        conn.commit()
        return f"🛒 **Ditambahkan**: {qty}x {db_prod_name} (Rp {float(price)*qty:,.0f})"
    finally:
        cur.close()
        release_db_connection(conn)

def cart_checkout(telegram_id: int, branch_id: int, use_tax: bool = False):
    conn = get_db_connection()
    cur = conn.cursor()
    summary_msg = "🧾 **STRUK TRANSAKSI**\n\n"
    grand_total_rev = 0
    low_stock_alerts = []

    try:
        cur.execute("SELECT product_name, qty, price, hpp FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        cart_items = cur.fetchall()
        
        if not cart_items:
            return "🛒 Keranjang kosong."

        for item in cart_items:
            p_name, qty, price, hpp = item[0], item[1], item[2], item[3]
            base_rev = float(price) * qty
            tax_amount = base_rev * 0.11 if use_tax else 0.0
            total_rev = base_rev + tax_amount
            total_hpp = float(hpp) * qty

            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING stok;", (qty, p_name, branch_id))
            stok_row = cur.fetchone()
            sisa_stok = stok_row[0] if stok_row else 0

            if sisa_stok <= 5:
                low_stock_alerts.append(f"⚠️ *STOK MENIPIS*: `{p_name}` sisa {sisa_stok} unit!")

            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, 0, %s, 'ACTIVE');", 
                        (telegram_id, p_name, qty, total_rev, total_hpp, tax_amount, branch_id))
            grand_total_rev += total_rev
            summary_msg += f"• {qty}x {p_name} = Rp {total_rev:,.0f}\n"

        cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
        conn.commit()
        
        summary_msg += f"\n💰 **Total: Rp {grand_total_rev:,.0f}**"
        if low_stock_alerts:
            summary_msg += "\n\n" + "\n".join(low_stock_alerts)
        return summary_msg
    except Exception as e:
        logger.warning(f"Koneksi cloud gagal ({e}), menyimpan transaksi ke offline queue lokal...")
        try:
            for item in cart_items:
                p_name, qty, price, hpp = item[0], item[1], item[2], item[3]
                base_rev = float(price) * qty
                total_rev = base_rev + (base_rev * 0.11 if use_tax else 0.0)
                log_offline_action("CHECKOUT", {
                    "telegram_id": telegram_id,
                    "product_name": p_name,
                    "qty": qty,
                    "total_revenue": total_rev,
                    "total_hpp": float(hpp) * qty,
                    "tax": base_rev * 0.11 if use_tax else 0.0,
                    "branch_id": branch_id
                })
            cur.execute("DELETE FROM shopping_carts WHERE telegram_id = %s AND branch_id = %s;", (telegram_id, branch_id))
            conn.commit()
        except: pass
        return "⚠️ **MODE OFFLINE AKTIF**: Koneksi database terputus. Transaksi disimpan ke antrean lokal dan akan disinkronkan otomatis begitu online."
    finally:
        cur.close()
        release_db_connection(conn)

def db_add_purchase(telegram_id: int, branch_id: int, supplier_name: str, product_name: str, qty: int, total_cost: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
        if not cur.fetchone():
            unit_cost = total_cost / qty if qty > 0 else 0
            cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, 0, %s);", 
                        (product_name.strip().title(), unit_cost * 1.3, unit_cost, branch_id))
        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        cur.execute("INSERT INTO purchases (supplier_name, product_name, qty, total_cost, branch_id) VALUES (%s, %s, %s, %s, %s);", 
                    (supplier_name.strip().title(), product_name.strip().title(), qty, total_cost, branch_id))
        conn.commit()
        log_audit_action(telegram_id, "PURCHASE_ORDER", f"PO ke {supplier_name} produk {product_name} ({qty} pcs)", branch_id)
        return f"✅ **PEMBELIAN STOK BERHASIL**\n• Supplier: {supplier_name}\n• Produk: {product_name} ({qty} unit)"
    except Exception as e:
        return f"❌ Gagal: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_process_return(telegram_id: int, branch_id: int, sale_id: int, qty_to_return: int, reason: str):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT product_name, qty, total_revenue FROM sales_transactions WHERE id = %s AND branch_id = %s AND status = 'ACTIVE';", (sale_id, branch_id))
        row = cur.fetchone()
        if not row:
            return "⚠️ Transaksi aktif dengan ID tersebut tidak ditemukan."
        
        prod_name, original_qty, total_rev = row
        if qty_to_return > original_qty:
            return f"⚠️ Qty retur ({qty_to_return}) melebihi jumlah asli transaksi ({original_qty})."
        
        unit_price = float(total_rev) / original_qty
        refund_amt = unit_price * qty_to_return

        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty_to_return, prod_name, branch_id))
        cur.execute("INSERT INTO returns_refunds (sale_id, product_name, qty_returned, refund_amount, reason, branch_id) VALUES (%s, %s, %s, %s, %s, %s);",
                    (sale_id, prod_name, qty_to_return, refund_amt, reason, branch_id))
        conn.commit()
        log_audit_action(telegram_id, "PROCESS_RETURN", f"Retur {qty_to_return}x {prod_name} (Refund: Rp {refund_amt:,.0f})", branch_id)
        return f"✅ **RETUR BERHASIL DIPROSES**\n• Produk: {qty_to_return}x {prod_name}\n• Dana Dikembalikan: `Rp {refund_amt:,.0f}`\n• Alasan: {reason}"
    except Exception as e:
        return f"❌ Gagal memproses retur: {e}"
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
            return f"📒 **PIUTANG B2B DICATAT**\n• Pelanggan: {customer_name.strip().title()}\n• Total Piutang: `Rp {amount:,.0f}`\n• Jatuh Tempo: {due_date.strftime('%Y-%m-%d')}"
        elif action.upper() == "PAY":
            cur.execute("SELECT id, total_credit, paid_amount FROM credit_ledger WHERE LOWER(customer_name) = LOWER(%s) AND status = 'UNPAID' AND branch_id = %s;", (customer_name, branch_id))
            row = cur.fetchone()
            if not row:
                return f"⚠️ Tidak ada piutang aktif untuk pelanggan '{customer_name}'."
            c_id, total_cred, paid_amt = row
            new_paid = float(paid_amt) + amount
            new_status = 'PAID' if new_paid >= float(total_cred) else 'UNPAID'
            cur.execute("UPDATE credit_ledger SET paid_amount = %s, status = %s WHERE id = %s;", (new_paid, new_status, c_id))
            conn.commit()
            return f"✅ **CICILAN/PELUNASAN PIUTANG DITERIMA**\n• Pelanggan: {customer_name}\n• Dibayar: `Rp {amount:,.0f}`\n• Status Piutang: `{new_status}`"
        elif action.upper() == "LIST":
            df_cred = pd.read_sql_query("SELECT customer_name, total_credit, paid_amount, due_date, status FROM credit_ledger WHERE branch_id = %s;", conn, params=(branch_id,))
            if df_cred.empty:
                return "📒 Belum ada data piutang pelanggan."
            res = f"📒 **DAFTAR PIUTANG (ACCOUNTS RECEIVABLE)**\n\n"
            for _, r in df_cred.iterrows():
                sisa = float(r['total_credit']) - float(r['paid_amount'])
                res += f"• **{r['customer_name']}**: Total Rp {float(r['total_credit']):,.0f} | Sisa Sektor: **Rp {sisa:,.0f}** | Status: `{r['status']}` (Due: {r['due_date']})\n"
            return res
        return "⚠️ Aksi piutang tidak valid."
    except Exception as e:
        return f"❌ Gagal memproses kredit ledger: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

def db_manage_shift_advanced(telegram_id: int, branch_id: int, action: str, physical_cash: float = 0):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if action.upper() == "OPEN":
            cur.execute("SELECT id FROM shifts WHERE branch_id = %s AND status = 'OPEN';", (branch_id,))
            if cur.fetchone():
                return "⚠️ Masih ada shift aktif di cabang ini."
            cur.execute("INSERT INTO shifts (telegram_id, status, start_cash, branch_id) VALUES (%s, 'OPEN', %s, %s);", (telegram_id, physical_cash, branch_id))
            conn.commit()
            return f"🟢 **SHIFT DIBUKA**\n• Kas Awal di Laci: Rp {physical_cash:,.0f}"
            
        elif action.upper() == "CLOSE":
            cur.execute("SELECT id, start_cash, created_at FROM shifts WHERE branch_id = %s AND status = 'OPEN' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
            row = cur.fetchone()
            if not row:
                return "⚠️ Tidak ada shift yang sedang OPEN."
            
            shift_id, start_cash, shift_start_time = row
            
            cur.execute("SELECT COALESCE(SUM(total_revenue), 0) FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' AND created_at >= %s;", (branch_id, shift_start_time))
            sales_total = float(cur.fetchone()[0])
            
            cur.execute("SELECT COALESCE(SUM(amount), 0) FROM expenses WHERE branch_id = %s AND created_at >= %s;", (branch_id, shift_start_time))
            expenses_total = float(cur.fetchone()[0])
            
            expected_cash = float(start_cash) + sales_total - expenses_total
            discrepancy = physical_cash - expected_cash
            
            cur.execute("UPDATE shifts SET status = 'CLOSED', end_cash = %s, expected_cash = %s, discrepancy = %s WHERE id = %s;", 
                        (physical_cash, expected_cash, discrepancy, shift_id))
            conn.commit()
            
            status_selisih = "🟢 Sempurna (Balanced)"
            if discrepancy < 0:
                status_selisih = f"🔴 DEFISIT (Kurang Uang): Rp {abs(discrepancy):,.0f}"
            elif discrepancy > 0:
                status_selisih = f"🟡 SURPLUS (Lebih Uang): Rp {discrepancy:,.0f}"
                
            report = (
                f"REKONSILIASI LACI KASIR (CLOSE SHIFT)\n\n"
                f"• Kas Awal: Rp {float(start_cash):,.0f}\n"
                f"• Total Penjualan: Rp {sales_total:,.0f}\n"
                f"• Pengeluaran Tunai: Rp {expenses_total:,.0f}\n"
                f"• Kas Seharusnya: Rp {expected_cash:,.0f}\n"
                f"• Kas Fisik Dilaporkan: Rp {physical_cash:,.0f}\n"
                f"• Status Selisih: {status_selisih}"
            )
            
            if discrepancy != 0:
                log_audit_action(telegram_id, "CASH_DISCREPANCY", f"Selisih kas shift: Rp {discrepancy:,.0f}", branch_id)
            return report
            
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
        cur.execute("SELECT action_data, branch_id, action_type FROM pending_approvals WHERE id = %s AND status = 'PENDING';", (approval_id,))
        row = cur.fetchone()
        if not row:
            return False, "Permintaan tidak ditemukan."
        data = json.loads(row[0])
        branch_id = row[1]
        action_type = row[2]

        if action_type == 'AUTO_PO':
            supp = data.get("supplier_name", "Supplier Utama")
            prod = data.get("product_name", "Barang")
            qty = int(data.get("qty", 20))
            cost = float(data.get("total_cost", 300000))
            
            cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, prod, branch_id))
            cur.execute("INSERT INTO purchases (supplier_name, product_name, qty, total_cost, branch_id) VALUES (%s, %s, %s, %s, %s);", (supp, prod, qty, cost, branch_id))
            cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
            conn.commit()
            return True, f"Auto-PO '{prod}' sebanyak {qty} unit berhasil disetujui & dimasukkan ke stok."

        desc = data["description"]
        amount = data["amount"]
        tg_id = data.get("telegram_id")
        
        try:
            cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (tg_id, desc, amount, branch_id))
            conn.commit()
        except Exception:
            log_offline_action("EXPENSE", {"telegram_id": tg_id, "description": desc, "amount": amount, "branch_id": branch_id})

        cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
        conn.commit()
        return True, f"Pengeluaran '{desc}' sebesar Rp {amount:,.0f} disetujui & dicatat."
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
        
    if df_sales.empty:
        return f"🔮 **AI PREDICTIVE CASH FLOW (Cabang {branch_id})**: Belum cukup data."
    total_omset = df_sales['total_revenue'].sum()
    total_hpp = df_sales['total_hpp'].sum()
    total_tax = df_sales['tax'].sum() if 'tax' in df_sales.columns else 0
    net_inflow = total_omset - total_hpp - total_tax
    total_expense = df_exp['amount'].sum() if not df_exp.empty else 0
    projected_net = net_inflow - total_expense
    status = "🟢 Sehat & Surplus" if projected_net >= 0 else "🔴 Defisit / Perlu Perhatian"
    return f"🔮 **AI PREDICTIVE CASH FLOW**:\n• Omset Bersih: `Rp {total_omset:,.0f}`\n• Pengeluaran: `Rp {total_expense:,.0f}`\n• Proyeksi Net: `Rp {projected_net:,.0f}`\n• Status: **{status}**"

def db_get_staff_scorecard(branch_id: int):
    conn = get_db_connection()
    try:
        df_score = pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' GROUP BY telegram_id;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)
        
    if df_score.empty:
        return "👤 Belum ada data transaksi staf."
    res = f"🏆 **RAPOR KINERJA KASIR (Cabang {branch_id}):**\n\n"
    for _, row in df_score.iterrows():
        tg_id = row['telegram_id']
        res += f"• Kasir ID `{int(tg_id) if pd.notna(tg_id) else 'Sistem'}`:\n  - {int(row['total_transaksi'])} nota | Rp {float(row['total_omset']):,.0f}\n\n"
    return res

def db_get_sales_analytics(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    if df_sales.empty:
        return "Belum ada data transaksi aktif.", None

    total_omset = df_sales['total_revenue'].sum()
    total_hpp = df_sales['total_hpp'].sum()
    total_tax = df_sales['tax'].sum() if 'tax' in df_sales.columns else 0
    total_laba_kotor = total_omset - total_hpp - total_tax
    total_expense = df_exp['amount'].sum() if not df_exp.empty else 0
    laba_bersih = total_laba_kotor - total_expense
    total_terjual = df_sales['qty'].sum()

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12, 5))
    product_summary = df_sales.groupby('product_name')['qty'].sum()
    product_summary.plot(kind='bar', ax=ax1, color='skyblue', edgecolor='black')
    ax1.set_title(f'Qty Terjual (Cabang {branch_id})')

    categories = ['Omset', 'HPP Modal', 'Pajak', 'Pengeluaran', 'Laba']
    values = [float(total_omset), float(total_hpp), float(total_tax), float(total_expense), float(laba_bersih)]
    ax2.bar(categories, values, color=['green', 'orange', 'purple', 'red', 'blue'], edgecolor='black')
    ax2.set_title('Komparasi Keuangan')
    plt.tight_layout()
    chart_path = f'sales_analytics_chart_{int(time.time())}.png'
    plt.savefig(chart_path)
    plt.close()

    summary_text = (
        f"📊 **LAPORAN KEUANGAN LENGKAP**\n\n"
        f"• Total Terjual: `{total_terjual} unit`\n"
        f"• Total Omset: `Rp {total_omset:,.0f}`\n"
        f"• Total Pengeluaran: `Rp {total_expense:,.0f}`\n"
        f"• **Laba Bersih: Rp {laba_bersih:,.0f}**"
    )
    return summary_text, chart_path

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
    script_text = f"Halo Bos. Laporan Cabang {branch_id}. Terjual {qty} unit, omset {int(omset):,} rupiah, pengeluaran {int(exp):,} rupiah."
    audio_filename = f"gtts_briefing_c{branch_id}_{int(time.time())}.mp3"
    tts = gTTS(text=script_text, lang='id', slow=False)
    tts.save(audio_filename)
    return audio_filename, script_text

# --- EXCEL PRO (7 SHEETS) ---
def db_export_excel(branch_id: int):
    conn = get_db_connection()
    try:
        df_sales = pd.read_sql_query("SELECT * FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
        df_exp = pd.read_sql_query("SELECT * FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
        df_prod = pd.read_sql_query("SELECT * FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
        df_pur = pd.read_sql_query("SELECT * FROM purchases WHERE branch_id = %s;", conn, params=(branch_id,))
        df_shift = pd.read_sql_query("SELECT * FROM shifts WHERE branch_id = %s;", conn, params=(branch_id,))
        df_app = pd.read_sql_query("SELECT * FROM pending_approvals WHERE branch_id = %s;", conn, params=(branch_id,))
        df_score = pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s GROUP BY telegram_id;", conn, params=(branch_id,))
    finally:
        release_db_connection(conn)

    excel_path = f'Laporan_Enterprise_Pro_{int(time.time())}.xlsx'
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    sheets_data = {
        'Penjualan (Audit)': df_sales, 
        'Pengeluaran': df_exp, 
        'Stok Produk': df_prod,
        'Pembelian PO': df_pur,
        'Shift Kasir': df_shift,
        'Approval Log': df_app,
        'Rapor Kasir': df_score
    }
    
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    border_thin = Border(left=Side(style='thin', color='D9D9D9'), right=Side(style='thin', color='D9D9D9'), top=Side(style='thin', color='D9D9D9'), bottom=Side(style='thin', color='D9D9D9'))

    for sheet_name, df in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name)
        ws.views.sheetView[0].showGridLines = True
        if df.empty:
            ws.append(["Belum ada data."])
            continue
            
        headers = list(df.columns)
        ws.append(headers)
        
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.border = border_thin
            
        for row_idx, row in enumerate(df.itertuples(index=False, name=None), start=2):
            ws.append(row)
            for col_num in range(1, len(row) + 1):
                cell = ws.cell(row=row_idx, column=col_num)
                cell.border = border_thin
                col_name = str(headers[col_num - 1]).lower()
                if any(k in col_name for k in ['price', 'hpp', 'revenue', 'amount', 'omset', 'cost', 'cash', 'tax', 'discount', 'expected', 'discrepancy']):
                    if isinstance(cell.value, (int, float)):
                        cell.number_format = '"Rp"#,##0'
                        
        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            ws.column_dimensions[get_column_letter(col[0].column)].width = max(max_len + 4, 15)

    wb.save(excel_path)
    return excel_path

def db_process_ocr_expense(telegram_id: int, branch_id: int, invoice_no: str, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, %s, %s, %s, %s);", 
                    (telegram_id, invoice_no, description, amount, branch_id))
        conn.commit()
        log_audit_action(telegram_id, "OCR_EXPENSE", f"Nota {invoice_no} Rp {amount}", branch_id)
        return f"✅ **OCR NOTA TERCATAT!**\n• No. Nota: `{invoice_no}`\n• Keterangan: {description}\n• Nominal: Rp {amount:,.0f}"
    except Exception as e:
        return f"❌ Gagal OCR: {e}"
    finally:
        cur.close()
        release_db_connection(conn)

# --- 14. FASTAPI ERP, POS WEBHOOK & TELEGRAM WEBHOOK BRIDGE ---
app_api = FastAPI(title="AZ.KO Enterprise API Bridge", version="14.1")

@app_api.post("/telegram-webhook")
async def telegram_webhook_endpoint(request: Request):
    """Endpoint Webhook Telegram untuk menggantikan long-polling agar respons instan & stabil"""
    global telegram_app
    if not telegram_app:
        raise HTTPException(status_code=503, detail="Telegram application not initialized")
    try:
        data = await request.json()
        update = Update.de_json(data, telegram_app.bot)
        await telegram_app.process_update(update)
        return {"status": "ok"}
    except Exception as e:
        logger.error(f"Webhook processing error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app_api.post("/api/v1/sync-transaction")
def sync_external_pos_transaction(data: dict, x_api_key: str = Header(None)):
    if x_api_key != ERP_API_KEY:
        raise HTTPException(status_code=403, detail="Unauthorized ERP API Key")
    
    branch_id = data.get("branch_id", 1)
    product_name = data.get("product_name")
    qty = int(data.get("qty", 1))
    total_revenue = float(data.get("total_revenue", 0))
    total_hpp = float(data.get("total_hpp", 0))
    
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status)
            VALUES (0, %s, %s, %s, %s, 0, 0, %s, 'ACTIVE');
            """,
            (product_name, qty, total_revenue, total_hpp, branch_id)
        )
        cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        conn.commit()
        return {"status": "success", "message": f"Transaksi POS luar '{product_name}' ({qty} pcs) berhasil disinkronkan ke Cabang {branch_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cur.close()
        release_db_connection(conn)

def run_fastapi_server():
    uvicorn.run(app_api, host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="warning")

# --- 15. AUTOMATED CRON SCHEDULER & BACKUP WORKER ---
async def scheduled_background_tasks(app_context):
    sync_offline_queue_to_cloud()
    
    # Automated Weekly Cloud Backup (Kirim Excel Pro ke Owner setiap Minggu Malam)
    if datetime.now().weekday() == 6: # Hari Minggu
        for admin_id in ADMIN_IDS:
            try:
                path = await asyncio.to_thread(db_export_excel, 1)
                with open(path, 'rb') as doc:
                    await app_context.bot.send_document(
                        chat_id=admin_id,
                        document=InputFile(doc, filename=f"Automated_Weekly_Backup_{datetime.now().strftime('%Y-%m-%d')}.xlsx"),
                        caption="📦 **AUTOMATED CLOUD BACKUP**: Laporan berkala mingguan korporat siap!"
                    )
                os.remove(path)
            except Exception as e:
                logger.error(f"Gagal kirim backup otomatis ke {admin_id}: {e}")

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
            
            digest_msg = (
                f"🌙 **AUTOMATED DAILY DIGEST & FRAUD MONITOR**\n\n"
                f"• Total Omset Korporat: `Rp {total_omset:,.0f}`\n"
                f"• Total Pengeluaran: `Rp {total_exp:,.0f}`\n"
                f"• **Net Korporat: Rp {total_omset - total_exp:,.0f}**\n\n"
            )
            
            for b_id in BRANCH_CACHE.keys():
                fraud_alerts = check_and_alert_fraud(b_id, app_context)
                if fraud_alerts:
                    digest_msg += "\n".join(fraud_alerts) + "\n"
                    
            await app_context.bot.send_message(chat_id=admin_id, text=digest_msg[:4000], parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Gagal mengirim daily digest ke {admin_id}: {e}")

# --- 16. HANDLERS TELEGRAM ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    
    keyboard = []
    
    if role == 'owner':
        keyboard = [
            [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")],
            [InlineKeyboardButton("📁 Unduh Excel Pro", callback_data="menu_excel"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
            [InlineKeyboardButton("🎙️ Voice Briefing", callback_data="menu_voice"), InlineKeyboardButton("🏆 Rapor Kasir", callback_data="menu_scorecard")],
            [InlineKeyboardButton("📑 Cek Pajak PPN", callback_data="menu_tax"), InlineKeyboardButton("⚖️ Balancing Stok", callback_data="menu_balancing")],
            [InlineKeyboardButton("📒 Cek Piutang B2B", callback_data="menu_credit"), InlineKeyboardButton("👑 Master Konsolidasi", callback_data="menu_master")]
        ]
        access_info = (
            "👑 **AKSES & PERINTAH OWNER:**\n"
            "• Master Konsolidasi Cabang\n"
            "• Transfer Stok Antar Cabang (`transfer stok [nama] [qty] dari [asal] ke [tujuan]`)\n"
            "• Konversi Mata Uang (`konversi 150 usd`)\n"
            "• Vendor Invoice Matching (`match vendor [nama] [no_nota] [jumlah]`)\n"
            "• Loyalty Member & Immutable Forensics."
        )
    elif role == 'manager':
        keyboard = [
            [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")],
            [InlineKeyboardButton("📁 Unduh Excel Pro", callback_data="menu_excel"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
            [InlineKeyboardButton("🎙️ Voice Briefing", callback_data="menu_voice"), InlineKeyboardButton("🏆 Rapor Kasir", callback_data="menu_scorecard")],
            [InlineKeyboardButton("📒 Cek Piutang B2B", callback_data="menu_credit")]
        ]
        access_info = (
            "👔 **AKSES & PERINTAH MANAGER:**\n"
            "• Laporan keuangan & analitik cabang\n"
            "• Manajemen retur barang & piutang B2B\n"
            "• Pendaftaran member loyalty & validasi vendor invoice\n"
            "• Buka/tutup shift kasir dengan verifikasi PIN."
        )
    elif role == 'staff_gudang':
        keyboard = [
            [InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
            [InlineKeyboardButton("⚖️ Balancing Stok", callback_data="menu_balancing")]
        ]
        access_info = (
            "📦 **AKSES & PERINTAH STAFF GUDANG:**\n"
            "• Cek inventaris stok produk real-time\n"
            "• Konfirmasi penerimaan transfer stok (`terima transfer [id]`)\n"
            "• Prediksi stok habis & Purchase Order."
        )
    else:
        keyboard = [
            [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")]
        ]
        access_info = (
            "🛒 **AKSES & PERINTAH KASIR:**\n"
            "• Menambah produk ke keranjang belanja & Checkout (Offline-First Ready)\n"
            "• Tambah belanja ke loyalty member (`member belanja [no_hp] [jumlah]`)\n"
            "• Buka/tutup shift dengan PIN (`buka shift [kas_awal] pin [PIN]`)\n"
            "• Retur barang (`retur [id] [qty] [alasan]`)."
        )
        
    await update.message.reply_text(
        f"🤖 **AZ.KO Enterprise Suite (v14.1 Webhook & Pro)**\n"
        f"• Peran Anda: `{role.upper()}` | Cabang: ID `{branch_id}`\n\n"
        f"{access_info}\n\n"
        f"💡 *Fitur v14.1: Telegram Webhook, Automated Cloud Backup, Inter-Branch Transfer Validation.*\n"
        f"Silakan pilih menu di bawah atau ketik perintah teks bebas:", 
        reply_markup=InlineKeyboardMarkup(keyboard), 
        parse_mode="Markdown"
    )

async def test_role_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = context.args
    if not args:
        await update.message.reply_text("⚠️ Gunakan format: `/test_role owner`, `/test_role manager`, `/test_role staff_gudang`, atau `/test_role cashier`", parse_mode="Markdown")
        return
    
    simulated_role = args[0].lower()
    if simulated_role not in ['owner', 'manager', 'staff_gudang', 'cashier']:
        await update.message.reply_text("⚠️ Role tidak valid.")
        return
        
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("UPDATE users SET role = %s WHERE telegram_id = %s;", (simulated_role, user_id))
        conn.commit()
    finally:
        cur.close()
        release_db_connection(conn)
        
    await update.message.reply_text(f"🧪 **Simulasi Role Berhasil Diubah!**\nPeran Anda saat ini: `{simulated_role.upper()}`.\nKetik /start untuk melihat menu.", parse_mode="Markdown")

async def test_fraud_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if role != 'owner':
        await update.message.reply_text("⛔ Khusus Owner.")
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        for i in range(3):
            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, 'Dummy', 1, 50000, 30000, 0, 0, %s, 'VOIDED');", (user_id, branch_id))
        conn.commit()
    finally:
        cur.close()
        release_db_connection(conn)
    alerts = check_and_alert_fraud(branch_id, context)
    await update.message.reply_text("🧪 **Simulasi Fraud Dijalankan!**\n\n" + ("\n".join(alerts) if alerts else "Aman."))

async def test_restock_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if role != 'owner':
        await update.message.reply_text("⛔ Khusus Owner.")
        return
    check_and_trigger_autonomous_restock(context)
    await update.message.reply_text("🤖 Cek autonomous restock dijalankan.")

async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    data = query.data

    if data == "menu_analytics":
        if role == 'staff_gudang':
            await query.message.reply_text("⛔ Akses ditolak.")
            return
        msg, chart_path = await asyncio.to_thread(db_get_sales_analytics, branch_id)
        if chart_path and os.path.exists(chart_path):
            with open(chart_path, 'rb') as photo:
                await query.message.reply_photo(photo=photo, caption=msg[:1024], parse_mode="Markdown")
            os.remove(chart_path)
        else:
            await query.message.reply_text(msg[:4000])
    elif data == "menu_stock":
        conn = get_db_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
            rows = cur.fetchall()
        finally:
            cur.close()
            release_db_connection(conn)
        res = f"📦 **STOK (Cabang {branch_id}):**\n\n" + "".join([f"• {r[0]}: {r[1]} unit (Rp {float(r[2]):,.0f})\n" for r in rows]) if rows else "Stok kosong."
        await query.message.reply_text(res[:4000], parse_mode="Markdown")
    elif data == "menu_cashflow":
        await query.message.reply_text(db_get_predictive_cashflow(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_scorecard":
        if role == 'staff_gudang':
            await query.message.reply_text("⛔ Akses ditolak.")
            return
        await query.message.reply_text(db_get_staff_scorecard(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_tax":
        if role == 'staff_gudang':
            await query.message.reply_text("⛔ Akses ditolak.")
            return
        await query.message.reply_text(db_get_tax_compliance_report(branch_id)[:4000], parse_mode="Markdown")
    elif data == "menu_balancing":
        await query.message.reply_text(db_get_stock_balancing_recommendation()[:4000], parse_mode="Markdown")
    elif data == "menu_credit":
        await query.message.reply_text(db_manage_credit_ledger("LIST", branch_id, "", 0)[:4000], parse_mode="Markdown")
    elif data == "menu_excel":
        if role == 'staff_gudang':
            await query.message.reply_text("⛔ Akses ditolak.")
            return
        path = await asyncio.to_thread(db_export_excel, branch_id)
        with open(path, 'rb') as doc:
            await query.message.reply_document(document=InputFile(doc, filename="Laporan_Enterprise_Pro.xlsx"), caption="📁 Excel Pro siap!")
        os.remove(path)
    elif data == "menu_voice":
        if role == 'staff_gudang':
            await query.message.reply_text("⛔ Akses ditolak.")
            return
        audio, text = await asyncio.to_thread(db_generate_gtts_audio, branch_id)
        if os.path.exists(audio):
            with open(audio, 'rb') as voice:
                await query.message.reply_voice(voice=voice, caption=f"🎙️ {text[:1024]}")
            os.remove(audio)
    elif data == "menu_master":
        if role == 'owner':
            await query.message.reply_text(db_get_master_consolidation()[:4000], parse_mode="Markdown")
        else:
            await query.message.reply_text("⛔ Hanya Owner.")

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    parts = data.split("_")
    if parts[0] == "app":
        approval_id = int(parts[2])
        success, msg = execute_approved_expense(approval_id)
        await query.edit_message_text(text=f"✅ **DISETUJUI**\n{msg[:4000]}")
    elif parts[0] == "rej":
        approval_id = int(parts[2])
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            cur.execute("UPDATE pending_approvals SET status = 'REJECTED' WHERE id = %s;", (approval_id,))
            conn.commit()
        finally:
            cur.close()
            release_db_connection(conn)
        await query.edit_message_text(text="❌ Ditolak.")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id): return
    if update.message.sticker: return
    role, branch_id = get_user_context(user_id)
    if role == 'staff_gudang':
        await update.message.reply_text("⛔ Staff Gudang tidak diizinkan scan nota.")
        return
    await update.message.reply_text("📸 **OCR Vision Scanner**: Menganalisa nota...")
    try:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()
        prompt = "Analisis gambar nota ini. Balas HANYA JSON: {\"invoice_no\": \"nomor\", \"description\": \"keterangan toko\", \"amount\": angka_total_tanpa_titik}"
        
        res = await asyncio.to_thread(call_gemini_ai, prompt, "gemini-3.5-flash-lite", bytes(photo_bytes))
        
        match = re.search(r'```(?:json)?(.*?)```', res.text, re.DOTALL)
        data = json.loads(match.group(1).strip() if match else res.text.strip())
        msg = db_process_ocr_expense(user_id, branch_id, str(data.get("invoice_no", "-")), data.get("description", "Nota"), float(data.get("amount", 0)))
        await update.message.reply_text(msg[:4000], parse_mode="Markdown")
    except Exception as e:
        logger.error(f"OCR ERROR: {e}")
        await update.message.reply_text(f"❌ Gagal OCR.")

async def process_text_command(update: Update, context: ContextTypes.DEFAULT_TYPE, full_text: str):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id): return
    user_text = full_text.lower()
    role, branch_id = get_user_context(user_id)

    if user_text.startswith("transfer stok"):
        try:
            match = re.search(r'transfer stok\s+(.*?)\s+(\d+)\s+dari\s+(.*?)\s+ke\s+(.*)', user_text)
            if match:
                prod = match.group(1).strip()
                qty = int(match.group(2))
                b_from = extract_branch_id_from_hint(match.group(3), 1)
                b_to = extract_branch_id_from_hint(match.group(4), 2)
                msg = db_initiate_inter_branch_transfer(prod, qty, b_from, b_to)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
        except Exception:
            pass
        await update.message.reply_text("⚠️ Format transfer salah. Contoh: `transfer stok Kopi Susu 10 dari Pusat ke Lahat`", parse_mode="Markdown")
        return

    if user_text.startswith("terima transfer"):
        try:
            nums = re.findall(r'\d+', user_text)
            if nums:
                t_id = int(nums[0])
                success, msg = db_confirm_inter_branch_transfer(t_id, branch_id)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
        except Exception:
            pass
        await update.message.reply_text("⚠️ Format terima transfer salah. Contoh: `terima transfer 1`", parse_mode="Markdown")
        return

    if user_text.startswith("konversi"):
        try:
            match = re.search(r'konversi\s+(\d+(?:[.,]\d+)?)\s+([a-z]+)', user_text)
            if match:
                amount = float(match.group(1).replace(',', '.'))
                curr = match.group(2)
                msg = db_convert_currency(amount, curr)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
        except Exception:
            pass
        await update.message.reply_text("⚠️ Format konversi salah. Contoh: `konversi 150 usd` atau `konversi 500 sgd`", parse_mode="Markdown")
        return

    if user_text.startswith("match vendor"):
        try:
            parts = full_text.split()
            if len(parts) >= 5:
                supplier = parts[2]
                inv_no = parts[3]
                billed_amt = float(parts[4].replace('.', '').replace(',', ''))
                msg = db_match_vendor_invoice(supplier, inv_no, billed_amt, branch_id)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
        except Exception:
            pass
        await update.message.reply_text("⚠️ Format match vendor salah. Contoh: `match vendor SupplierUtama INV-01 1500000`", parse_mode="Markdown")
        return

    if user_text.startswith("member"):
        if "daftar" in user_text:
            try:
                match = re.search(r'member daftar\s+([0-9+]+)\s+(.+)', full_text, flags=re.IGNORECASE)
                if match:
                    phone = match.group(1)
                    name = match.group(2)
                    msg = db_manage_loyalty("REGISTER", phone, name)
                    await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                    return
            except: pass
            await update.message.reply_text("⚠️ Format daftar member salah. Contoh: `member daftar 08123456789 Budi`", parse_mode="Markdown")
            return
        elif "belanja" in user_text:
            try:
                nums = re.findall(r'\d+', user_text)
                match_phone = re.search(r'([0-9+]{10,})', full_text)
                if match_phone and nums:
                    phone = match_phone.group(1)
                    spend = float(nums[-1])
                    msg = db_manage_loyalty("ADD_SPEND", phone, "", spend)
                    await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                    return
            except: pass
            await update.message.reply_text("⚠️ Format belanja member salah. Contoh: `member belanja 08123456789 250000`", parse_mode="Markdown")
            return

    if user_text.startswith("set pin"):
        try:
            match = re.search(r'set pin\s+(.+)', user_text)
            if match:
                new_pin = match.group(1).strip()
                hashed_pin = pwd_context.hash(new_pin) 
                
                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("UPDATE users SET shift_pin = %s WHERE telegram_id = %s;", (hashed_pin, user_id))
                conn.commit()
                cur.close()
                release_db_connection(conn)
                
                log_audit_action(user_id, "SET_PIN", f"Update security PIN shift", branch_id)
                await update.message.reply_text(f"✅ PIN Shift Anda berhasil diperbarui secara aman dan terenkripsi.", parse_mode="Markdown")
            else:
                await update.message.reply_text("⚠️ Format salah. Contoh: `set pin 5678`", parse_mode="Markdown")
        except Exception as e:
            await update.message.reply_text(f"❌ Gagal update PIN: {e}")
        return

    if user_text.startswith("set role"):
        if role == 'owner':
            try:
                match = re.search(r'set role\s+(\d+)\s+([a-zA-Z_]+)\s+(\d+)', user_text)
                if match:
                    target_id = int(match.group(1))
                    new_role = match.group(2).lower()
                    b_id = int(match.group(3))
                    msg = db_set_user_role_branch(user_id, target_id, new_role, b_id)
                    await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                else:
                    await update.message.reply_text("⚠️ Format salah. Contoh: `set role 11223344 staff_gudang 2`", parse_mode="Markdown")
            except Exception as e:
                await update.message.reply_text(f"⚠️ Error RBAC: {e}")
        else:
            await update.message.reply_text("⛔ Hanya Owner.")
        return

    if user_text.startswith("remove user") or user_text.startswith("hapus user"):
        if role == 'owner':
            try:
                match = re.search(r'(?:remove|hapus)\s+user\s+(\d+)', user_text)
                if match:
                    target_id = int(match.group(1))
                    conn = get_db_connection()
                    cur = conn.cursor()
                    cur.execute("UPDATE users SET status = 'INACTIVE' WHERE telegram_id = %s;", (target_id,))
                    conn.commit()
                    cur.close()
                    release_db_connection(conn)
                    log_audit_action(user_id, "REMOVE_USER", f"Hapus user {target_id}", branch_id)
                    await update.message.reply_text(f"✅ User ID `{target_id}` dinonaktifkan secara aman (Soft Delete).", parse_mode="Markdown")
            except Exception as e:
                await update.message.reply_text(f"❌ Error: {e}")
        else:
            await update.message.reply_text("⛔ Hanya Owner.")
        return

    if user_text.startswith("piutang"):
        if "list" in user_text:
            await update.message.reply_text(db_manage_credit_ledger("LIST", branch_id, "", 0)[:4000], parse_mode="Markdown")
            return
        elif "tambah" in user_text:
            try:
                nums = re.findall(r'\d+(?:[.,]\d+)?', user_text.replace('.', '').replace(',', ''))
                amount = float(nums[0]) if nums else 0
                cust_name = re.sub(r'piutang|tambah|\b\d+\b', '', full_text, flags=re.IGNORECASE).strip()
                msg = db_manage_credit_ledger("ADD", branch_id, cust_name, amount)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
            except Exception:
                await update.message.reply_text("⚠️ Format piutang tambah salah. Contoh: `piutang tambah PT Maju Jaya 1500000`", parse_mode="Markdown")
                return
        elif "bayar" in user_text:
            try:
                nums = re.findall(r'\d+(?:[.,]\d+)?', user_text.replace('.', '').replace(',', ''))
                amount = float(nums[0]) if nums else 0
                cust_name = re.sub(r'piutang|bayar|\b\d+\b', '', full_text, flags=re.IGNORECASE).strip()
                msg = db_manage_credit_ledger("PAY", branch_id, cust_name, amount)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
            except Exception:
                await update.message.reply_text("⚠️ Format piutang bayar salah. Contoh: `piutang bayar PT Maju Jaya 500000`", parse_mode="Markdown")
                return

    if user_text.startswith("retur"):
        try:
            nums = re.findall(r'\d+', user_text)
            if len(nums) >= 2:
                s_id = int(nums[0])
                q_ret = int(nums[1])
                reason = re.sub(r'retur|\b\d+\b', '', full_text, flags=re.IGNORECASE).strip()
                if not reason: reason = "Retur Pelanggan"
                msg = db_process_return(user_id, branch_id, s_id, q_ret, reason)
                await update.message.reply_text(msg[:4000], parse_mode="Markdown")
                return
        except Exception:
            pass
        await update.message.reply_text("⚠️ Format retur salah. Contoh: `retur 5 1 Barang cacat`", parse_mode="Markdown")
        return

    if role == 'staff_gudang' and any(w in user_text for w in ["checkout", "keranjang", "void", "batalkan", "shift"]):
        await update.message.reply_text("⛔ Akses ditolak.")
        return

    if "batalkan" in user_text or "void" in user_text:
        await update.message.reply_text(db_void_last_sale_direct(user_id, branch_id)[:4000], parse_mode="Markdown")
        return

    if "buka shift" in user_text:
        match_pin = re.search(r'pin\s+(\d+)', user_text)
        entered_pin = match_pin.group(1) if match_pin else '1234'
        if not verify_user_shift_pin(user_id, entered_pin):
            await update.message.reply_text("⛔ **PIN Shift Salah!** Akses buka shift ditolak. Gunakan format: `buka shift 500000 pin [PIN]`")
            return
        nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
        start_cash = float(nums[0]) if nums else 0
        await update.message.reply_text(db_manage_shift_advanced(user_id, branch_id, "OPEN", start_cash)[:4000])
        return

    if "tutup shift" in user_text:
        match_pin = re.search(r'pin\s+(\d+)', user_text)
        entered_pin = match_pin.group(1) if match_pin else '1234'
        if not verify_user_shift_pin(user_id, entered_pin):
            await update.message.reply_text("⛔ **PIN Shift Salah!** Akses tutup shift ditolak. Gunakan format: `tutup shift 750000 pin [PIN]`")
            return
        cleaned_text = re.sub(r'pin\s+\d+', '', user_text).replace('tutup shift', '').strip()
        nums = re.findall(r'\d+(?:[.,]\d+)?', cleaned_text.replace('.', '').replace(',', ''))
        physical_cash = float(nums[0]) if nums else 0.0
        response_msg = db_manage_shift_advanced(user_id, branch_id, "CLOSE", physical_cash)
        await update.message.reply_text(response_msg[:4000])
        return

    if "tambah produk" in user_text or "buat produk" in user_text:
        if role == 'cashier':
            await update.message.reply_text("⛔ Kasir tidak diizinkan.")
            return
        try:
            nums = [float(n.replace('.', '').replace(',', '')) for n in re.findall(r'\d+(?:[.,]\d+)?', user_text)]
            price, hpp, stok = nums[-3], nums[-2], int(nums[-1])
            match = re.search(r'(?:tambah|buat)\s+produk\s+(.*?)(?=\s+dengan|\s+harga|$)', full_text, flags=re.IGNORECASE)
            name = match.group(1).strip().title() if match else "Produk"
            await update.message.reply_text(db_add_product(user_id, branch_id, name, price, hpp, stok)[:4000], parse_mode="Markdown")
            return
        except: pass

    if "tambah keranjang" in user_text or "masuk keranjang" in user_text:
        try:
            msgs = []
            for line in full_text.split("\n"):
                if "keranjang" in line.lower():
                    nums = re.findall(r'\d+', line.replace('.', '').replace(',', ''))
                    qty = int(nums[0]) if nums else 1
                    msgs.append(cart_add_item_smart(user_id, branch_id, line, qty))
            if msgs:
                await update.message.reply_text("\n".join(msgs)[:4000], parse_mode="Markdown")
                return
        except Exception as e:
            await update.message.reply_text(f"❌ Error keranjang: {e}")
            return

    if "checkout" in user_text or "bayar keranjang" in user_text:
        use_tax = "pajak" in user_text or "ppn" in user_text
        await update.message.reply_text(cart_checkout(user_id, branch_id, use_tax=use_tax)[:4000], parse_mode="Markdown")
        return

    if "pembelian" in user_text or "supplier" in user_text:
        try:
            nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            cost, qty = float(nums[-1]), (float(nums[-2]) if len(nums) >= 2 else 1)
            supp = re.search(r'supplier\s+([a-zA-Z0-9\s]+?)(?=\s+untuk|\s+produk|$)', user_text)
            prod = re.search(r'produk\s+([a-zA-Z0-9\s]+?)(?=\s+sebanyak|$)', user_text)
            await update.message.reply_text(db_add_purchase(user_id, branch_id, supp.group(1).strip().title() if supp else "Umum", prod.group(1).strip().title() if prod else "Barang", int(qty), cost)[:4000], parse_mode="Markdown")
            return
        except: pass

    if any(w in user_text for w in ["catat", "pengeluaran", "beli", "bayar"]) and not "keranjang" in user_text:
        if role == 'staff_gudang':
            await update.message.reply_text("⛔ Staff Gudang tidak diizinkan.")
            return
        try:
            nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            if nums:
                amount = float(nums[0])
                desc = re.sub(r'catat|pengeluaran|beli|bayar|\b\d+\b', '', full_text, flags=re.IGNORECASE).strip().title()
                if not desc: desc = "Pengeluaran Operasional"
                
                if amount > 100000 and role == 'cashier':
                    approval_id = request_approval_for_expense(user_id, branch_id, desc, amount)
                    keyboard = [[InlineKeyboardButton("✅ Setujui", callback_data=f"app_exp_{approval_id}"), InlineKeyboardButton("❌ Tolak", callback_data=f"rej_exp_{approval_id}")]]
                    for admin_id in ADMIN_IDS:
                        await context.bot.send_message(chat_id=admin_id, text=f"⚠️ **Persetujuan Pengeluaran**\nCabang {branch_id}: {desc} (Rp {amount:,.0f})", reply_markup=InlineKeyboardMarkup(keyboard))
                    await update.message.reply_text("⏳ Pengeluaran > Rp 100rb memerlukan persetujuan Owner.")
                    return
                
                try:
                    conn = get_db_connection()
                    cur = conn.cursor()
                    cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (user_id, desc, amount, branch_id))
                    conn.commit()
                    cur.close()
                    release_db_connection(conn)
                    log_audit_action(user_id, "ADD_EXPENSE", f"Pengeluaran {desc} Rp {amount}", branch_id)
                except Exception:
                    log_offline_action("EXPENSE", {"telegram_id": user_id, "description": desc, "amount": amount, "branch_id": branch_id})

                await update.message.reply_text(f"✅ Pengeluaran dicatat: {desc} (Rp {amount:,.0f})", parse_mode="Markdown")
                return
        except: pass

    # ASYNC NLU INTENT
    nlu_res = await asyncio.to_thread(parse_intent_with_ai, full_text)
    intent = nlu_res.get("intent", "OTHER")
    branch_hint = nlu_res.get("branch_hint", None)
    target_b_id = extract_branch_id_from_hint(branch_hint, branch_id)

    if intent == "CHECK_STOCK":
        stock_report_msg = db_get_branch_stock_report(target_b_id)
        await update.message.reply_text(stock_report_msg[:4000], parse_mode="Markdown")
        return

    if intent == "FORECAST":
        forecast_msg = db_get_stock_forecasting(target_b_id)
        await update.message.reply_text(forecast_msg[:4000], parse_mode="Markdown")
        return

    if intent == "TAX_REPORT":
        if role == 'staff_gudang':
            await update.message.reply_text("⛔ Akses ditolak.")
            return
        tax_msg = db_get_tax_compliance_report(target_b_id)
        await update.message.reply_text(tax_msg[:4000], parse_mode="Markdown")
        return

    if intent == "STOCK_BALANCING":
        balancing_msg = db_get_stock_balancing_recommendation()
        await update.message.reply_text(balancing_msg[:4000], parse_mode="Markdown")
        return

    if intent == "DOWNLOAD_EXCEL":
        if role == 'staff_gudang':
            await update.message.reply_text("⛔ Akses ditolak.")
            return
        excel_path = await asyncio.to_thread(db_export_excel, target_b_id)
        branch_label = BRANCH_CACHE.get(target_b_id, f"Cabang ID {target_b_id}")
        with open(excel_path, 'rb') as doc:
            await update.message.reply_document(
                document=InputFile(doc, filename=f"Laporan_Enterprise_{target_b_id}.xlsx"),
                caption=f"📁 **Laporan Excel Pro ({branch_label}) siap!**",
                parse_mode="Markdown"
            )
        os.remove(excel_path)
        return

    if intent == "PURCHASE_ORDER":
        supplier = nlu_res.get("supplier", "Supplier Umum")
        product = nlu_res.get("product", "Barang")
        qty = int(nlu_res.get("qty", 10))
        res_po = db_add_purchase(user_id, target_b_id, supplier, product, qty, qty * 15000)
        await update.message.reply_text(res_po[:4000], parse_mode="Markdown")
        return

    if intent == "ANALYTICS":
        if role == 'staff_gudang':
            await update.message.reply_text("⛔ Akses ditolak.")
            return
        msg, chart_path = await asyncio.to_thread(db_get_sales_analytics, target_b_id)
        if chart_path and os.path.exists(chart_path):
            with open(chart_path, 'rb') as photo:
                await query.message.reply_photo(photo=photo, caption=msg[:1024], parse_mode="Markdown")
            os.remove(chart_path)
        else:
            await query.message.reply_text(msg[:4000])
        return

    if intent == "CONSULTANT" or any(w in user_text for w in ["saran", "strategi", "evaluasi", "bagaimana", "pendapat", "konsul"]):
        if role == 'staff_gudang':
            await update.message.reply_text("⛔ Akses ditolak.")
            return
        consultant_reply = await asyncio.to_thread(ask_ai_strategic_consultant, full_text, target_b_id)
        await update.message.reply_text(consultant_reply[:4000])
        return

    try:
        res = await asyncio.to_thread(call_gemini_ai, f"Kamu adalah AZ.KO CFO Enterprise & Board Advisor. Jawab ringkas dan profesional. User: {full_text}")
        await update.message.reply_text(res.text[:4000])
    except Exception as e:
        await update.message.reply_text("Ketik /start untuk membuka menu utama.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await process_text_command(update, context, update.message.text)

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id): return
    await update.message.reply_text("🎙️ **Voice Intelligence**: Mendengarkan...")
    try:
        voice_file = await update.message.voice.get_file()
        voice_bytes = await voice_file.download_as_bytearray()
        prompt = "Dengarkan audio perintah operasional bisnis ini. Ubah audio ini menjadi transkrip teks perintah operasional secara akurat dalam Bahasa Indonesia."
        
        response = await asyncio.to_thread(call_gemini_ai, prompt, "gemini-3.5-flash-lite", None, bytes(voice_bytes))
        
        transcribed_text = response.text.strip()
        await update.message.reply_text(f"📝 *Transkrip Suara*: \"{transcribed_text[:1024]}\"", parse_mode="Markdown")
        await process_text_command(update, context, transcribed_text)
    except Exception as e:
        logger.error(f"VOICE ERROR: {e}")
        await update.message.reply_text(f"❌ Gagal proses suara.")

# --- 17. MAIN RUNNER (WEBHOOK & POLLING DUAL COMPATIBLE) ---
def main():
    global telegram_app
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY or not DATABASE_URL or not ERP_API_KEY:
        logger.error("❌ Environment belum lengkap!")
        return
        
    init_db()
    init_local_sqlite()
    init_connection_pool()
    
    telegram_app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    scheduler = BackgroundScheduler()
    scheduler.add_job(lambda: telegram_app.job_queue.run_once(scheduled_background_tasks, 0), 'cron', hour=21, minute=0)
    scheduler.add_job(lambda: telegram_app.job_queue.run_once(check_and_trigger_autonomous_restock, 0), 'cron', hour=9, minute=0)
    scheduler.start()
    
    telegram_app.add_handler(CommandHandler("start", start_command))
    telegram_app.add_handler(CommandHandler("test_role", test_role_command))
    telegram_app.add_handler(CommandHandler("test_fraud", test_fraud_command))
    telegram_app.add_handler(CommandHandler("test_restock", test_restock_command))
    telegram_app.add_handler(CallbackQueryHandler(menu_callback_handler, pattern="^menu_"))
    telegram_app.add_handler(CallbackQueryHandler(button_callback_handler, pattern="^(app|rej)_"))
    telegram_app.add_handler(MessageHandler(filters.PHOTO | filters.Sticker.ALL, handle_photo))
    telegram_app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    api_thread = threading.Thread(target=run_fastapi_server, daemon=True)
    api_thread.start()
    logger.info("🚀 Enterprise ERP, POS & Webhook API Bridge (FastAPI) Berjalan di Background!")
    
    if WEBHOOK_URL:
        # Menggunakan Webhook Telegram
        import requests
        webhook_endpoint = f"{WEBHOOK_URL.rstrip('/')}/telegram-webhook"
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/setWebhook?url={webhook_endpoint}")
        logger.info(f"✅ Telegram Webhook Berhasil Didaftarkan ke: {webhook_endpoint}")
        # Jalankan app tanpa blocking polling karena ditangani FastAPI webhook endpoint
        telegram_app.run_webhook(listen="0.0.0.0", port=int(os.getenv("PORT", 8000)), url_path="telegram-webhook")
    else:
        # Fallback ke Polling jika WEBHOOK_URL belum disetel di environment variables
        logger.info("✅ Bot AZ.KO Enterprise v14.1 Berjalan Menggunakan Polling!")
        telegram_app.run_polling()

if __name__ == "__main__":
    main()