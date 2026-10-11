import os
import logging
import sqlite3
import psycopg2
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
import json
import re
from datetime import datetime, timedelta
from gtts import gTTS
import time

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
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

genai.configure(api_key=GEMINI_API_KEY)
FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-1.5-flash"]
telegram_app = None

# Sesi Keranjang Belanja Sementera (Cart Session per user_id)
USER_CARTS = {}

# --- 2. RATE LIMITING & ANTI-SPAM ---
USER_LAST_ACTION = {}
SPAM_COOLDOWN_SECONDS = 2.0

def check_rate_limit(user_id: int) -> bool:
    now = time.time()
    last_time = USER_LAST_ACTION.get(user_id, 0)
    if now - last_time < SPAM_COOLDOWN_SECONDS:
        return False
    USER_LAST_ACTION[user_id] = now
    return True

# --- 3. LOCAL SQLITE FALLBACK (OFFLINE CACHE) ---
LOCAL_DB_FILE = "azko_local_offline.db"

def init_local_sqlite():
    conn = sqlite3.connect(LOCAL_DB_FILE)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS local_offline_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_type TEXT,
            payload TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    conn.close()

def save_to_local_queue(action_type: str, payload: dict):
    try:
        conn = sqlite3.connect(LOCAL_DB_FILE)
        cur = conn.cursor()
        cur.execute("INSERT INTO local_offline_queue (action_type, payload) VALUES (?, ?);", (action_type, json.dumps(payload)))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Gagal simpan ke antrean lokal: {e}")

# --- 4. KONEKSI & INISIALISASI DATABASE POSTGRESQL ---
def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    
    cur.execute("CREATE TABLE IF NOT EXISTS branches (id SERIAL PRIMARY KEY, name VARCHAR(255) NOT NULL);")
    cur.execute("INSERT INTO branches (id, name) VALUES (1, 'Cabang Pusat') ON CONFLICT (id) DO NOTHING;")
    cur.execute("INSERT INTO branches (id, name) VALUES (2, 'Cabang Lahat') ON CONFLICT (id) DO NOTHING;")
    
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY, 
            role VARCHAR(50) NOT NULL DEFAULT 'cashier', 
            branch_id INTEGER DEFAULT 1
        );
    """)
    for admin_id in ADMIN_IDS:
        cur.execute("INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, 'owner', 1) ON CONFLICT (telegram_id) DO NOTHING;", (admin_id,))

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
    try:
        cur.execute("ALTER TABLE sales_transactions ADD COLUMN IF NOT EXISTS status VARCHAR(20) DEFAULT 'ACTIVE';")
        cur.execute("ALTER TABLE sales_transactions ADD COLUMN IF NOT EXISTS telegram_id BIGINT;")
    except:
        pass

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
    try:
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS telegram_id BIGINT;")
        cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS invoice_no VARCHAR(100) DEFAULT '-';")
    except:
        pass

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
            branch_id INTEGER DEFAULT 1,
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
    cur.close()
    conn.close()

# --- 5. KONTROL AKSES & RBAC DINAMIS ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s;", (telegram_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        return 'cashier', 1
    return row[0].lower(), row[1]

def db_set_user_role_branch(admin_id: int, target_id: int, new_role: str, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, %s, %s) ON CONFLICT (telegram_id) DO UPDATE SET role = %s, branch_id = %s;", 
                    (target_id, new_role.lower(), branch_id, new_role.lower(), branch_id))
        conn.commit()
        log_audit(admin_id, "SET_USER_RBAC", f"Mengubah user {target_id} jadi {new_role} di Cabang {branch_id}", branch_id)
        return f"✅ **RBAC DINAMIS BERHASIL**\n• User ID: `{target_id}`\n• Peran Baru: `{new_role.upper()}`\n• Cabang: ID `{branch_id}`"
    except Exception as e:
        return f"❌ Gagal update RBAC: {e}"
    finally:
        cur.close()
        conn.close()

def log_audit(telegram_id: int, action: str, details: str, branch_id: int = None):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);", (telegram_id, action, details, branch_id))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        logger.error(f"Gagal mencatat audit log: {e}")

# --- 6. CORE LOGIC & FITUR KORPORAT v11.3 ---
def db_get_master_consolidation():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM branches;")
    branches = cur.fetchall()
    
    df_sales_all = pd.read_sql_query("SELECT total_revenue, total_hpp, tax, branch_id FROM sales_transactions WHERE status = 'ACTIVE';", conn)
    df_exp_all = pd.read_sql_query("SELECT amount, branch_id FROM expenses;", conn)
    conn.close()

    res = "👑 **MASTER CONSOLIDATED DASHBOARD (v11.3 Enterprise)**\n\n"
    grand_omset = 0
    grand_expense = 0
    grand_net = 0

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

        res += f"🏢 **{b_name} (ID: {b_id})**\n"
        res += f"  • Omset: `Rp {omset:,.0f}`\n  • Pengeluaran: `Rp {exp:,.0f}`\n  • Laba Cabang: `Rp {net:,.0f}`\n\n"

    res += f"📈 **KONSOLIDASI KORPORAT TOTAL:**\n"
    res += f"• Total Omset Gabungan: `Rp {grand_omset:,.0f}`\n"
    res += f"• Total Pengeluaran Gabungan: `Rp {grand_expense:,.0f}`\n"
    res += f"• **Total Laba Bersih Korporat: Rp {grand_net:,.0f}**"
    return res

def db_void_last_sale_direct(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return "⚠️ Tidak ada riwayat transaksi aktif yang bisa di-void."
    
    sale_id, product_name, qty = row
    cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("UPDATE sales_transactions SET status = 'VOIDED' WHERE id = %s;", (sale_id,))
    conn.commit()
    cur.close()
    conn.close()
    log_audit(telegram_id, "VOID_SALE", f"Void langsung transaksi {qty}x {product_name}", branch_id)
    return f"✅ **TRANSAKSI BERHASIL DI-VOID**\n• Produk: {qty}x {product_name}\n• Status Audit: **VOIDED**"

def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    if price < hpp:
        return f"❌ **MARGIN SAFETY ERROR**: Harga jual (Rp {price:,.0f}) tidak boleh lebih rendah dari modal/HPP (Rp {hpp:,.0f})!"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
            (product_name.strip().title(), price, hpp, stok, branch_id)
        )
        conn.commit()
        log_audit(telegram_id, "ADD_PRODUCT", f"Menambah produk {product_name} (Jual: {price})", branch_id)
        return f"✅ Berhasil mendaftarkan produk baru di Cabang {branch_id}:\n• Nama: {product_name.strip().title()}\n• Harga Jual: Rp {price:,.0f}\n• HPP: Rp {hpp:,.0f}\n• Stok: {stok} unit"
    except Exception as e:
        return f"❌ Gagal menambah produk: {e}"
    finally:
        cur.close()
        conn.close()

# --- FITUR CART / KERANJANG BELANJA MULTI-ITEM ---
def cart_add_item(user_id: int, branch_id: int, product_name: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    # Pencarian fleksibel tanpa sensitif huruf besar/kecil
    cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name.strip(), branch_id))
    row = cur.fetchone()
    
    if not row:
        # Coba cari secara parsial jika nama tidak persis
        cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) LIKE LOWER(%s) AND branch_id = %s LIMIT 1;", (f"%{product_name.strip()}%", branch_id))
        row = cur.fetchone()

    cur.close()
    conn.close()

    if not row:
        return f"❌ Produk '{product_name.strip()}' tidak ditemukan di cabang ini!"
    
    db_prod_name, price, hpp, stok = row
    if stok < qty:
        return f"⚠️ Stok '{db_prod_name}' tidak cukup! Sisa stok: {stok} unit."

    if user_id not in USER_CARTS:
        USER_CARTS[user_id] = []
    
    USER_CARTS[user_id].append({
        "product_name": db_prod_name,
        "qty": qty,
        "price": float(price),
        "hpp": float(hpp)
    })
    return f"🛒 **Ditambahkan ke Keranjang**: {qty}x {db_prod_name} (Rp {float(price)*qty:,.0f})"

def cart_checkout(telegram_id: int, branch_id: int, use_tax: bool = False, discount_pct: float = 0):
    if telegram_id not in USER_CARTS or not USER_CARTS[telegram_id]:
        return "🛒 Keranjang belanja Anda kosong."
    
    conn = get_db_connection()
    cur = conn.cursor()
    
    cart_items = USER_CARTS[telegram_id]
    summary_msg = "🧾 **STRUK TRANSAKSI MULTI-ITEM v11.3**\n\n"
    grand_total_rev = 0
    low_stock_alerts = []

    try:
        for item in cart_items:
            p_name = item["product_name"]
            qty = item["qty"]
            price = item["price"]
            hpp = item["hpp"]

            base_rev = price * qty
            disc_amount = base_rev * (discount_pct / 100.0)
            rev_after_disc = base_rev - disc_amount
            tax_amount = rev_after_disc * 0.11 if use_tax else 0.0
            total_rev = rev_after_disc + tax_amount
            total_hpp = hpp * qty

            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING stok;", (qty, p_name, branch_id))
            stok_row = cur.fetchone()
            sisa_stok = stok_row[0] if stok_row else 0

            if sisa_stok <= 5:
                low_stock_alerts.append(f"⚠️ *PERINGATAN STOK MENIPIS*: Produk `{p_name}` sisa {sisa_stok} unit!")

            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'ACTIVE');", 
                        (telegram_id, p_name, qty, total_rev, total_hpp, tax_amount, disc_amount, branch_id))
            
            grand_total_rev += total_rev
            summary_msg += f"• {qty}x {p_name} = Rp {total_rev:,.0f}\n"

        conn.commit()
        cur.close()
        conn.close()

        USER_CARTS[telegram_id] = []
        log_audit(telegram_id, "CART_CHECKOUT", f"Checkout multi-item total Rp {grand_total_rev:,.0f}", branch_id)

        summary_msg += f"\n💰 **Total Omset Bersih: Rp {grand_total_rev:,.0f}**"
        if low_stock_alerts:
            summary_msg += "\n\n" + "\n".join(low_stock_alerts)
        return summary_msg
    except Exception as e:
        return f"❌ Gagal Checkout Keranjang: {e}"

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
        log_audit(telegram_id, "ADD_PURCHASE", f"Kulakan {qty}x {product_name} dari {supplier_name}", branch_id)
        return f"✅ **PEMBELIAN STOK (PO) BERHASIL**\n• Supplier: {supplier_name}\n• Produk: {product_name} ({qty} unit)"
    except Exception as e:
        return f"❌ Gagal mencatat pembelian: {e}"
    finally:
        cur.close()
        conn.close()

def db_manage_shift(telegram_id: int, branch_id: int, action: str, cash_amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        if action.upper() == "OPEN":
            cur.execute("SELECT id FROM shifts WHERE branch_id = %s AND status = 'OPEN';", (branch_id,))
            if cur.fetchone():
                cur.close()
                conn.close()
                return "⚠️ Masih ada shift yang aktif/open di cabang ini."
            
            cur.execute("INSERT INTO shifts (telegram_id, status, start_cash, branch_id) VALUES (%s, 'OPEN', %s, %s);", (telegram_id, cash_amount, branch_id))
            conn.commit()
            cur.close()
            conn.close()
            return f"🟢 **SHIFT DIBUKA** (Kas awal: Rp {cash_amount:,.0f})"
            
        elif action.upper() == "CLOSE":
            cur.execute("SELECT id FROM shifts WHERE branch_id = %s AND status = 'OPEN' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
            row = cur.fetchone()
            if not row:
                cur.close()
                conn.close()
                return "⚠️ Tidak ada shift yang sedang OPEN."
            
            shift_id = row[0]
            cur.execute("UPDATE shifts SET status = 'CLOSED', end_cash = %s WHERE id = %s;", (cash_amount, shift_id))
            conn.commit()
            cur.close()
            conn.close()
            return f"🔴 **SHIFT DITUTUP** (Kas akhir: Rp {cash_amount:,.0f})"
            
        return "⚠️ Perintah shift tidak valid."
    except Exception as e:
        return f"❌ Gagal kelola shift: {e}"

def request_approval_for_expense(telegram_id: int, branch_id: int, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    action_data = json.dumps({"description": description, "amount": amount, "telegram_id": telegram_id})
    cur.execute("INSERT INTO pending_approvals (requester_id, branch_id, action_type, action_data) VALUES (%s, %s, 'ADD_EXPENSE', %s) RETURNING id;", 
                (telegram_id, branch_id, action_data))
    approval_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return approval_id

def execute_approved_expense(approval_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT action_data, branch_id FROM pending_approvals WHERE id = %s AND status = 'PENDING';", (approval_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return False, "Permintaan tidak ditemukan."
    data = json.loads(row[0])
    branch_id = row[1]
    desc = data["description"]
    amount = data["amount"]
    tg_id = data.get("telegram_id")
    
    cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (tg_id, desc, amount, branch_id))
    cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
    conn.commit()
    cur.close()
    conn.close()
    return True, f"Pengeluaran '{desc}' sebesar Rp {amount:,.0f} disetujui & dicatat."

def db_get_predictive_cashflow(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()
    if df_sales.empty:
        return f"🔮 **AI PREDICTIVE CASH FLOW (Cabang {branch_id})**: Belum cukup data."
    total_omset = df_sales['total_revenue'].sum()
    total_hpp = df_sales['total_hpp'].sum()
    total_tax = df_sales['tax'].sum() if 'tax' in df_sales.columns else 0
    net_inflow = total_omset - total_hpp - total_tax
    total_expense = df_exp['amount'].sum() if not df_exp.empty else 0
    projected_net = net_inflow - total_expense
    status = "🟢 Sehat & Surplus" if projected_net >= 0 else "🔴 Defisit / Perlu Perhatian"
    return f"🔮 **AI PREDICTIVE CASH FLOW (Cabang {branch_id})**:\n• Omset Bersih: `Rp {total_omset:,.0f}`\n• Pengeluaran: `Rp {total_expense:,.0f}`\n• Proyeksi Net: `Rp {projected_net:,.0f}`\n• Status: **{status}**"

def db_generate_gtts_audio(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset, SUM(qty) as qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT SUM(amount) as exp FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()
    omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
    qty = int(df_sales['qty'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['qty'].iloc[0]) else 0
    exp = float(df_exp['exp'].iloc[0]) if not df_exp.empty and pd.notna(df_exp['exp'].iloc[0]) else 0
    script_text = f"Halo Bos. Laporan Cabang {branch_id}. Penjualan {qty} unit, omset {int(omset):,} rupiah, pengeluaran {int(exp):,} rupiah. Keuangan aman."
    audio_filename = f"gtts_briefing_c{branch_id}.mp3"
    tts = gTTS(text=script_text, lang='id', slow=False)
    tts.save(audio_filename)
    return audio_filename, script_text

def db_process_ocr_expense(telegram_id: int, branch_id: int, invoice_no: str, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, %s, %s, %s, %s);", 
                (telegram_id, invoice_no, description, amount, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    log_audit(telegram_id, "OCR_EXPENSE", f"Scan nota [No: {invoice_no}]: {description} (Rp {amount:,.0f})", branch_id)
    return f"✅ **OCR NOTA TERCATAT!**\n• No. Nota: `{invoice_no}`\n• Keterangan: {description}\n• Nominal: Rp {amount:,.0f}"

def db_get_staff_scorecard(branch_id: int):
    conn = get_db_connection()
    df_score = pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' GROUP BY telegram_id;", conn, params=(branch_id,))
    conn.close()
    if df_score.empty:
        return "👤 Belum ada data transaksi staf."
    res = f"🏆 **RAPOR KINERJA KASIR (Cabang {branch_id}):**\n\n"
    for _, row in df_score.iterrows():
        tg_id = row['telegram_id']
        res += f"• Kasir ID `{int(tg_id) if pd.notna(tg_id) else 'Sistem'}`:\n  - {int(row['total_transaksi'])} nota | Rp {float(row['total_omset']):,.0f}\n\n"
    return res

def db_get_sales_analytics(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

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

    categories = ['Omset', 'HPP Modal', 'Pajak', 'Pengeluaran', 'Laba Bersih']
    values = [float(total_omset), float(total_hpp), float(total_tax), float(total_expense), float(laba_bersih)]
    ax2.bar(categories, values, color=['green', 'orange', 'purple', 'red', 'blue'], edgecolor='black')
    ax2.set_title('Komparasi v11.3')
    plt.tight_layout()
    chart_path = 'sales_analytics_prov113.png'
    plt.savefig(chart_path)
    plt.close()

    summary_text = (
        f"📊 **LAPORAN KEUANGAN PRO v11.3**\n\n"
        f"• Total Terjual: `{total_terjual} unit`\n"
        f"• Total Omset: `Rp {total_omset:,.0f}`\n"
        f"• Total Pengeluaran: `Rp {total_expense:,.0f}`\n"
        f"• **Laba Bersih Akhir: Rp {laba_bersih:,.0f}**\n\n"
        f"👑 *Enterprise Suite v11.3 (Flexible Cart Matcher)*."
    )
    return summary_text, chart_path

def db_export_excel(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT * FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT * FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    df_prod = pd.read_sql_query("SELECT * FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    df_pur = pd.read_sql_query("SELECT * FROM purchases WHERE branch_id = %s;", conn, params=(branch_id,))
    df_shift = pd.read_sql_query("SELECT * FROM shifts WHERE branch_id = %s;", conn, params=(branch_id,))
    df_app = pd.read_sql_query("SELECT * FROM pending_approvals WHERE branch_id = %s;", conn, params=(branch_id,))
    df_score = pd.read_sql_query("SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset FROM sales_transactions WHERE branch_id = %s GROUP BY telegram_id;", conn, params=(branch_id,))
    conn.close()

    excel_path = 'laporan_enterprise_v113.xlsx'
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
                if any(k in col_name for k in ['price', 'hpp', 'revenue', 'amount', 'omset', 'cost', 'cash']):
                    if isinstance(cell.value, (int, float)):
                        cell.number_format = '"Rp"#,##0'
        for col in ws.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            ws.column_dimensions[get_column_letter(col[0].column)].width = max(max_len + 4, 15)

    wb.save(excel_path)
    return excel_path

# --- 7. TELEGRAM HANDLERS & INTERCEPTORS ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    
    keyboard = [
        [InlineKeyboardButton("📊 Laporan Keuangan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Cek Stok", callback_data="menu_stock")],
        [InlineKeyboardButton("📁 Unduh Excel Pro", callback_data="menu_excel"), InlineKeyboardButton("🔮 Prediksi Cash Flow", callback_data="menu_cashflow")],
        [InlineKeyboardButton("🎙️ Voice Briefing", callback_data="menu_voice"), InlineKeyboardButton("🏆 Rapor Kasir", callback_data="menu_scorecard")],
    ]
    if role == 'owner':
        keyboard.append([InlineKeyboardButton("👑 Master Konsolidasi 250+ Cabang", callback_data="menu_master")])
        
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(
        f"🤖 **AZ.KO Enterprise Suite v11.3 (Flexible Cart Matcher)**\n"
        f"• Peran: `{role.upper()}` | Cabang Aktif: ID `{branch_id}`\n\n"
        f"Silakan pilih menu operasional korporat:",
        reply_markup=reply_markup,
        parse_mode="Markdown"
    )

async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    data = query.data

    if data == "menu_analytics":
        msg, chart_path = db_get_sales_analytics(branch_id)
        if chart_path and os.path.exists(chart_path):
            with open(chart_path, 'rb') as photo:
                await query.message.reply_photo(photo=photo, caption=msg, parse_mode="Markdown")
        else:
            await query.message.reply_text(msg)
    elif data == "menu_stock":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
        rows = cur.fetchall()
        conn.close()
        res = f"📦 **STOK PRODUK (Cabang {branch_id}):**\n\n" + "".join([f"• {r[0]}: {r[1]} unit (Rp {float(r[2]):,.0f})\n" for r in rows]) if rows else "Stok kosong."
        await query.message.reply_text(res, parse_mode="Markdown")
    elif data == "menu_excel":
        excel_path = db_export_excel(branch_id)
        with open(excel_path, 'rb') as doc:
            await query.message.reply_document(document=InputFile(doc, filename="Laporan_Enterprise_v113.xlsx"), caption="📁 Laporan Excel v11.3 Korporat siap!")
    elif data == "menu_cashflow":
        await query.message.reply_text(db_get_predictive_cashflow(branch_id), parse_mode="Markdown")
    elif data == "menu_voice":
        audio_file, script_text = db_generate_gtts_audio(branch_id)
        if os.path.exists(audio_file):
            with open(audio_file, 'rb') as voice:
                await query.message.reply_voice(voice=voice, caption=f"🎙️ **Voice Briefing**: \"{script_text}\"")
            os.remove(audio_file)
    elif data == "menu_scorecard":
        await query.message.reply_text(db_get_staff_scorecard(branch_id), parse_mode="Markdown")
    elif data == "menu_master":
        if role != 'owner':
            await query.message.reply_text("⛔ Hanya Owner.")
            return
        await query.message.reply_text(db_get_master_consolidation(), parse_mode="Markdown")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id):
        await update.message.reply_text("⚠️ **ANTI-SPAM PROTECTOR**: Harap tunggu beberapa detik.")
        return

    message = update.message
    if message.sticker:
        return

    role, branch_id = get_user_context(user_id)
    await update.message.reply_text("📸 **OCR Vision Scanner v11.3**: Membaca nomor nota & total nominal...")

    try:
        photo_file = await message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        vision_model = genai.GenerativeModel("gemini-3.5-flash-lite")
        prompt = (
            "Analisis gambar nota ini. Ekstrak: "
            "1. 'invoice_no': Nomor nota (jika tidak ada tulis '-'). "
            "2. 'description': Nama Toko / Keterangan. "
            "3. 'amount': Total angka rupiah. "
            "Balas HANYA JSON: {\"invoice_no\": \"0310/KSR\", \"description\": \"Toko\", \"amount\": 43000}"
        )
        response = vision_model.generate_content([prompt, {"mime_type": "image/jpeg", "data": bytes(photo_bytes)}])
        match = re.search(r'```(?:json)?(.*?)```', response.text, re.DOTALL)
        data = json.loads(match.group(1).strip() if match else response.text.strip())

        msg = db_process_ocr_expense(user_id, branch_id, str(data.get("invoice_no", "-")), data.get("description", "Nota"), float(data.get("amount", 0)))
        await update.message.reply_text(msg, parse_mode="Markdown")
    except Exception as e:
        logger.error(f"OCR ERROR: {e}")
        await update.message.reply_text(f"❌ Gagal memproses gambar nota: {e}")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id):
        await update.message.reply_text("⚠️ **ANTI-SPAM PROTECTOR**: Terlalu cepat mengirim pesan.")
        return

    full_user_text = update.message.text
    user_text = full_user_text.lower()
    role, branch_id = get_user_context(user_id)

    # --- KEYWORD INTERCEPTOR: VOID ---
    if "batalkan" in user_text or "void" in user_text:
        msg = db_void_last_sale_direct(user_id, branch_id)
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    # --- KEYWORD INTERCEPTOR: SHIFT ---
    if "buka shift" in user_text:
        numbers = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
        cash_val = float(numbers[0]) if numbers else 0
        msg = db_manage_shift(user_id, branch_id, "OPEN", cash_val)
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    if "tutup shift" in user_text:
        numbers = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
        cash_val = float(numbers[0]) if numbers else 0
        msg = db_manage_shift(user_id, branch_id, "CLOSE", cash_val)
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    # --- KEYWORD INTERCEPTOR: TAMBAH PRODUK BARU ---
    if "tambah produk" in user_text or "buat produk" in user_text or "produk baru" in user_text:
        try:
            numbers = [float(n.replace('.', '').replace(',', '')) for n in re.findall(r'\d+(?:[.,]\d+)?', user_text)]
            price = numbers[-3] if len(numbers) >= 3 else 0
            hpp = numbers[-2] if len(numbers) >= 3 else 0
            stok = int(numbers[-1]) if len(numbers) >= 3 else 0
            
            prod_match = re.search(r'(?:tambah|buat)\s+produk\s+([a-zA-Z0-9\s]+?)(?=\s+dengan|\s+harga|$)', user_text)
            prod_name = prod_match.group(1).strip().title() if prod_match else "Produk Umum"
            
            msg = db_add_product(user_id, branch_id, prod_name, price, hpp, stok)
            await update.message.reply_text(msg, parse_mode="Markdown")
            return
        except Exception as e:
            logger.error(f"Interceptor Add Product Error: {e}")

    # --- KEYWORD INTERCEPTOR: SET ROLE (RBAC DINAMIS) ---
    if "set role" in user_text or "ubah role" in user_text:
        if role != 'owner':
            await update.message.reply_text("⛔ Hanya Owner yang dapat mengubah RBAC staf.")
            return
        try:
            parts = user_text.split()
            target_id = int(parts[-3])
            new_role = parts[-2]
            b_id = int(parts[-1])
            msg = db_set_user_role_branch(user_id, target_id, new_role, b_id)
            await update.message.reply_text(msg, parse_mode="Markdown")
            return
        except:
            await update.message.reply_text("⚠️ Format salah. Contoh: `set role 12345678 cashier 2`", parse_mode="Markdown")
            return

    # --- KEYWORD INTERCEPTOR: CART ADD (Mendukung Multi-Line & Pemisahan Akurat) ---
    if "tambah keranjang" in user_text or "masuk keranjang" in user_text:
        try:
            lines = full_user_text.split("\n")
            response_msgs = []
            for line in lines:
                l_lower = line.lower()
                if "tambah keranjang" in l_lower or "masuk keranjang" in l_lower:
                    numbers = re.findall(r'\d+', line.replace('.', '').replace(',', ''))
                    qty = int(numbers[0]) if numbers else 1
                    # Hapus kata kunci dan angka pertama untuk mendapatkan nama produk murni
                    prod_part = re.sub(r'tambah keranjang|masuk keranjang|\b\d+\b', '', line, flags=re.IGNORECASE).strip()
                    if prod_part:
                        res_msg = cart_add_item(user_id, branch_id, prod_part, qty)
                        response_msgs.append(res_msg)
            
            if response_msgs:
                await update.message.reply_text("\n".join(response_msgs), parse_mode="Markdown")
                return
        except Exception as e:
            await update.message.reply_text(f"❌ Gagal tambah ke keranjang: {e}")
            return

    # --- KEYWORD INTERCEPTOR: CART CHECKOUT ---
    if "checkout" in user_text or "bayar keranjang" in user_text:
        use_tax = "pajak" in user_text or "ppn" in user_text
        msg = cart_checkout(user_id, branch_id, use_tax=use_tax)
        await update.message.reply_text(msg, parse_mode="Markdown")
        return

    # --- KEYWORD INTERCEPTOR: PEMBELIAN (PO) ---
    if "pembelian" in user_text or "supplier" in user_text or "kulakan" in user_text:
        try:
            numbers = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            total_cost = float(numbers[-1]) if numbers else 0
            qty = float(numbers[-2]) if len(numbers) >= 2 else 1
            
            supp_match = re.search(r'supplier\s+([a-zA-Z0-9\s]+?)(?=\s+untuk|\s+produk|\s+sebanyak|\s+dengan|$)', user_text)
            supplier_name = supp_match.group(1).strip().title() if supp_match else "Toko Umum"
            
            prod_match = re.search(r'produk\s+([a-zA-Z0-9\s]+?)(?=\s+sebanyak|\s+dengan|$)', user_text)
            product_name = prod_match.group(1).strip().title() if prod_match else "Barang Umum"
            
            msg = db_add_purchase(user_id, branch_id, supplier_name, product_name, int(qty), total_cost)
            await update.message.reply_text(msg, parse_mode="Markdown")
            return
        except Exception as e:
            logger.error(f"Interceptor Purchase Error: {e}")

    # --- KEYWORD INTERCEPTOR: PENGELUARAN ---
    if "pengeluaran" in user_text or "beli" in user_text or "bayar" in user_text or "biaya" in user_text:
        try:
            numbers = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            amount = float(numbers[0]) if numbers else 0
            desc = user_text.replace("catat", "").replace("pengeluaran", "").replace("beli", "").strip().title()
            
            if amount > 100000 and role == 'cashier':
                approval_id = request_approval_for_expense(user_id, branch_id, desc, amount)
                keyboard = [[InlineKeyboardButton("✅ Setujui", callback_data=f"app_exp_{approval_id}"), InlineKeyboardButton("❌ Tolak", callback_data=f"rej_exp_{approval_id}")]]
                for admin_id in ADMIN_IDS:
                    await context.bot.send_message(chat_id=admin_id, text=f"⚠️ **Persetujuan Pengeluaran**\nCabang {branch_id}: {desc} (Rp {amount:,.0f})", reply_markup=InlineKeyboardMarkup(keyboard))
                await update.message.reply_text("⏳ Pengeluaran > Rp 100rb memerlukan persetujuan Owner.")
                return
            
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (user_id, desc, amount, branch_id))
            conn.commit()
            cur.close()
            conn.close()
            await update.message.reply_text(f"✅ Pengeluaran dicatat: {desc} (Rp {amount:,.0f})", parse_mode="Markdown")
            return
        except Exception as e:
            logger.error(f"Interceptor Expense Error: {e}")

    try:
        system_prompt = f"""
        Anda adalah AZ.KO CFO v11.3. Role: {role}, Cabang: {branch_id}. Balas HANYA JSON valid.
        Fungsi yang tersedia:
        1. db_add_product (params: product_name, price, hpp, stok)
        2. db_record_sale (params: product_name, qty, discount_pct, use_tax)
        3. db_add_expense (params: description, amount)
        4. db_add_purchase (params: supplier_name, product_name, qty, total_cost)
        5. db_manage_shift (params: action, cash_amount)
        6. db_get_sales_analytics (params: {{}})
        7. chat (params: reply)
        """
        model = genai.GenerativeModel(model_name="gemini-3.5-flash-lite", system_instruction=system_prompt)
        res = model.generate_content(user_text)
        
        match = re.search(r'```(?:json)?(.*?)```', res.text, re.DOTALL)
        data = json.loads(match.group(1).strip() if match else res.text.strip())
        
        action = data.get("action")
        args = data.get("params", {})

        if action == "db_add_product":
            msg = db_add_product(user_id, branch_id, args.get("product_name"), float(args.get("price", 0)), float(args.get("hpp", 0)), int(args.get("stok", 0)))
            await update.message.reply_text(msg)
        elif action == "db_record_sale":
            msg = cart_add_item(user_id, branch_id, args.get("product_name"), int(args.get("qty", 1)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_add_purchase":
            msg = db_add_purchase(user_id, branch_id, args.get("supplier_name"), args.get("product_name"), int(args.get("qty", 0)), float(args.get("total_cost", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_manage_shift":
            msg = db_manage_shift(user_id, branch_id, args.get("action", "OPEN"), float(args.get("cash_amount", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_get_sales_analytics":
            msg, chart_path = db_get_sales_analytics(branch_id)
            if chart_path and os.path.exists(chart_path):
                with open(chart_path, 'rb') as photo:
                    await update.message.reply_photo(photo=photo, caption=msg, parse_mode="Markdown")
            else:
                await update.message.reply_text(msg)
        else:
            await update.message.reply_text(args.get("reply", "Perintah diterima."))
    except Exception as e:
        await update.message.reply_text(f"Ketik /start untuk membuka menu utama interaktif.")

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    parts = data.split("_")
    if parts[0] == "app":
        approval_id = int(parts[2])
        success, msg = execute_approved_expense(approval_id)
        await query.edit_message_text(text=f"✅ **DISETUJUI**\n{msg}")

# --- 8. MAIN RUNNER ---
def main():
    global telegram_app
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY or not DATABASE_URL:
        logger.error("❌ Environment belum lengkap!")
        return
        
    init_db()
    init_local_sqlite()
    
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    telegram_app = app
    
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(menu_callback_handler, pattern="^menu_"))
    app.add_handler(CallbackQueryHandler(button_callback_handler, pattern="^(app|rej)_"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Sticker.ALL, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("✅ Bot AZ.KO Enterprise Ultimate v11.3 Berjalan Stabil!")
    app.run_polling()

if __name__ == "__main__":
    main()