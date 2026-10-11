import os
import logging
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
from apscheduler.schedulers.asyncio import AsyncIOScheduler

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

# --- 2. KONEKSI & INISIALISASI DATABASE ---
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
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    try:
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

# --- 3. KONTROL AKSES & MANAJEMEN ROLE REGIONAL ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s;", (telegram_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row:
        # Default user baru sebagai cashier di cabang 1
        return 'cashier', 1
    return row[0].lower(), row[1]

def db_set_user_role(admin_telegram_id: int, target_telegram_id: int, new_role: str, branch_id: int):
    role_clean = new_role.lower()
    if role_clean not in ['owner', 'manager', 'cashier']:
        return "⚠️ Role tidak valid. Pilih: 'owner', 'manager', atau 'cashier'."
    
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, %s, %s)
        ON CONFLICT (telegram_id) DO UPDATE SET role = EXCLUDED.role, branch_id = EXCLUDED.branch_id;
    """, (target_telegram_id, role_clean, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    log_audit(admin_telegram_id, "SET_USER_ROLE", f"Mengatur user {target_telegram_id} menjadi {role_clean} di Cabang {branch_id}", branch_id)
    return f"✅ Berhasil memperbarui user `{target_telegram_id}` menjadi **{role_clean.upper()}** untuk Cabang ID: {branch_id}."

def log_audit(telegram_id: int, action: str, details: str, branch_id: int = None):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);", (telegram_id, action, details, branch_id))
    conn.commit()
    cur.close()
    conn.close()

# --- 4. MASTER CONSOLIDATED DASHBOARD & BRANCH TOOLS ---
def db_get_master_consolidation():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM branches;")
    branches = cur.fetchall()
    
    df_sales_all = pd.read_sql_query("SELECT total_revenue, total_hpp, tax, branch_id FROM sales_transactions;", conn)
    df_exp_all = pd.read_sql_query("SELECT amount, branch_id FROM expenses;", conn)
    conn.close()

    res = "👑 **MASTER CONSOLIDATED DASHBOARD (All Branches / Enterprise 250+)**\n\n"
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
        res + f"  • Omset: `Rp {omset:,.0f}`\n  • Pengeluaran: `Rp {exp:,.0f}`\n  • Laba Cabang: `Rp {net:,.0f}`\n\n"

    res += f"📈 **KONSOLIDASI KORPORAT TOTAL:**\n"
    res += f"• Total Omset Gabungan: `Rp {grand_omset:,.0f}`\n"
    res += f"• Total Pengeluaran Gabungan: `Rp {grand_expense:,.0f}`\n"
    res += f"• **Total Laba Bersih Korporat: Rp {grand_net:,.0f}**"
    return res

def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    if price < hpp:
        return f"❌ **MARGIN SAFETY ERROR**: Harga jual (Rp {price:,.0f}) tidak boleh lebih rendah dari modal/HPP (Rp {hpp:,.0f})!"

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
            (product_name, price, hpp, stok, branch_id)
        )
        conn.commit()
        log_audit(telegram_id, "ADD_PRODUCT", f"Menambah produk {product_name} (Jual: {price}, Stok: {stok})", branch_id)
        return f"✅ Berhasil mendaftarkan produk baru di Cabang {branch_id}:\n• Nama: {product_name}\n• Harga Jual: Rp {price:,.0f}\n• Modal: Rp {hpp:,.0f}\n• Stok: {stok} unit"
    except Exception as e:
        return f"❌ Gagal menambah produk: {e}"
    finally:
        cur.close()
        conn.close()

def db_record_sale(telegram_id: int, branch_id: int, product_name: str, qty: int, discount_pct: float = 0, use_tax: bool = False):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
    row = cur.fetchone()
    if not row: 
        cur.close()
        conn.close()
        return f"❌ Produk '{product_name}' tidak ditemukan di cabang ini!"
    
    price, hpp, stok = row
    if stok < qty: 
        cur.close()
        conn.close()
        return f"⚠️ Stok '{product_name}' tidak cukup! Sisa stok: {stok} unit."
    
    base_rev = float(price) * qty
    disc_amount = base_rev * (discount_pct / 100.0)
    rev_after_disc = base_rev - disc_amount
    tax_amount = rev_after_disc * 0.11 if use_tax else 0.0
    total_rev = rev_after_disc + tax_amount
    total_hpp = float(hpp) * qty

    cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s);", 
                (telegram_id, product_name, qty, total_rev, total_hpp, tax_amount, disc_amount, branch_id))
    conn.commit()
    
    sisa_stok = stok - qty
    alert_msg = f"\n\n🚨 **PERINGATAN STOK MENIPIS!** Sisa '{product_name}' tinggal {sisa_stok} unit." if sisa_stok <= 5 else ""

    cur.close()
    conn.close()
    
    log_audit(telegram_id, "RECORD_SALE", f"Terjual {qty}x {product_name} (Omset: Rp {total_rev:,.0f})", branch_id)
    return f"✅ Berhasil mencatat penjualan {qty}x {product_name}.\n• Kasir ID: `{telegram_id}`\n• Subtotal: Rp {base_rev:,.0f}\n• Diskon ({discount_pct}%): -Rp {disc_amount:,.0f}\n• Pajak PPN (11%): Rp {tax_amount:,.0f}\n• **Total Omset Bersih: Rp {total_rev:,.0f}**{alert_msg}"

def request_approval_for_void(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s ORDER BY created_at DESC LIMIT 1;", (branch_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return "⚠️ Tidak ada riwayat transaksi penjualan terakhir yang bisa diajukan untuk dibatalkan."
    
    sale_id, product_name, qty = row
    action_data = json.dumps({"sale_id": sale_id, "product_name": product_name, "qty": qty})
    
    cur.execute("INSERT INTO pending_approvals (requester_id, branch_id, action_type, action_data) VALUES (%s, %s, 'VOID_SALE', %s) RETURNING id;", 
                (telegram_id, branch_id, action_data))
    approval_id = cur.fetchone()[0]
    conn.commit()
    cur.close()
    conn.close()
    return approval_id, product_name, qty

def execute_approved_void(approval_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT action_data, branch_id FROM pending_approvals WHERE id = %s AND status = 'PENDING';", (approval_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return False, "Permintaan persetujuan tidak ditemukan atau sudah diproses."
    
    data = json.loads(row[0])
    branch_id = row[1]
    sale_id = data["sale_id"]
    product_name = data["product_name"]
    qty = data["qty"]
    
    cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("DELETE FROM sales_transactions WHERE id = %s;", (sale_id,))
    cur.execute("UPDATE pending_approvals SET status = 'APPROVED' WHERE id = %s;", (approval_id,))
    conn.commit()
    cur.close()
    conn.close()
    return True, f"Transaksi {qty}x {product_name} berhasil di-void setelah mendapat persetujuan."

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
        return False, "Permintaan persetujuan tidak ditemukan atau sudah diproses."
    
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
    return True, f"Pengeluaran '{desc}' sebesar Rp {amount:,.0f} berhasil disetujui & dicatat."

def db_add_purchase(telegram_id: int, branch_id: int, supplier_name: str, product_name: str, qty: int, total_cost: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
        if not cur.fetchone():
            unit_cost = total_cost / qty if qty > 0 else 0
            cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, 0, %s);", 
                        (product_name, unit_cost * 1.3, unit_cost, branch_id))
        
        cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
        cur.execute("INSERT INTO purchases (supplier_name, product_name, qty, total_cost, branch_id) VALUES (%s, %s, %s, %s, %s);", 
                    (supplier_name, product_name, qty, total_cost, branch_id))
        conn.commit()
        log_audit(telegram_id, "ADD_PURCHASE", f"Kulakan {qty}x {product_name} dari {supplier_name} (Rp {total_cost:,.0f})", branch_id)
        return f"✅ **PEMBELIAN STOK (PO) BERHASIL**\n• Supplier: {supplier_name}\n• Produk: {product_name}\n• Qty Masuk: {qty} unit\n• Total Biaya: Rp {total_cost:,.0f}"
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
            cur.execute("INSERT INTO shifts (telegram_id, status, start_cash, branch_id) VALUES (%s, 'OPEN', %s, %s);", (telegram_id, cash_amount, branch_id))
            conn.commit()
            return f"🟢 **SHIFT DIBUKA**\n• Kas awal di laci: Rp {cash_amount:,.0f}"
        elif action.upper() == "CLOSE":
            cur.execute("UPDATE shifts SET status = 'CLOSED', end_cash = %s WHERE telegram_id = %s AND branch_id = %s AND status = 'OPEN';", (cash_amount, telegram_id, branch_id))
            conn.commit()
            return f"🔴 **SHIFT DITUTUP**\n• Kas akhir dilaporkan: Rp {cash_amount:,.0f}\n• Rekonsiliasi kasir selesai."
        return "⚠️ Perintah shift tidak valid."
    except Exception as e:
        return f"❌ Gagal kelola shift: {e}"
    finally:
        cur.close()
        conn.close()

def db_get_predictive_cashflow(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    if df_sales.empty:
        return f"🔮 **AI PREDICTIVE CASH FLOW (Cabang ID: {branch_id})**\n\nBelum cukup data historis untuk melakukan proyeksi arus kas."

    total_omset = df_sales['total_revenue'].sum()
    total_hpp = df_sales['total_hpp'].sum()
    total_tax = df_sales['tax'].sum() if 'tax' in df_sales.columns else 0
    net_inflow = total_omset - total_hpp - total_tax
    total_expense = df_exp['amount'].sum() if not df_exp.empty else 0
    projected_runway_net = net_inflow - total_expense

    status_runway = "🟢 Sehat & Surplus" if projected_runway_net >= 0 else "🔴 Defisit / Perlu Perhatian"

    res = (
        f"🔮 **AI PREDICTIVE CASH FLOW & RUNWAY (Cabang {branch_id}):**\n\n"
        f"• Akumulasi Omset Bersih: `Rp {total_omset:,.0f}`\n"
        f"• Akumulasi Pengeluaran: `Rp {total_expense:,.0f}`\n"
        f"• Proyeksi Net Runway (30 Hari): `Rp {projected_runway_net:,.0f}`\n"
        f"• Status Arus Kas AI: **{status_runway}**\n\n"
        f"💡 *Rekomendasi AI CFO*: Awasi pengeluaran operasional non-esensial untuk menjaga stabilitas kas perusahaan."
    )
    return res

def db_generate_gtts_audio(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset, SUM(qty) as qty FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT SUM(amount) as exp FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
    qty = int(df_sales['qty'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['qty'].iloc[0]) else 0
    exp = float(df_exp['exp'].iloc[0]) if not df_exp.empty and pd.notna(df_exp['exp'].iloc[0]) else 0

    script_text = (
        f"Halo Bos... Laporan ringkas untuk performa Cabang {branch_id} nih. "
        f"Hari ini, kita berhasil menjual sekitar {qty} unit produk, dengan total omset bersih terkumpul di angka {int(omset):,} rupiah. "
        f"Sedangkan untuk pengeluaran operasional, tercatat sebesar {int(exp):,} rupiah. "
        f"Secara keseluruhan, kondisi keuangan aman terkendali. Semangat terus buat hari ini ya, Bos!"
    )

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
    log_audit(telegram_id, "OCR_EXPENSE", f"Scan nota otomatis [No: {invoice_no}]: {description} (Rp {amount:,.0f})", branch_id)
    return f"✅ **OCR SCAN NOTA & NOMOR INVOICE DICATAT!**\n• No. Nota / Invoice: `{invoice_no}`\n• Keterangan: {description}\n• Total Nominal: Rp {amount:,.0f}\n• Dicatat di Cabang: {branch_id}"

def db_get_staff_scorecard(branch_id: int):
    conn = get_db_connection()
    df_score = pd.read_sql_query("""
        SELECT telegram_id, COUNT(id) as total_transaksi, SUM(total_revenue) as total_omset 
        FROM sales_transactions WHERE branch_id = %s GROUP BY telegram_id;
    """, conn, params=(branch_id,))
    conn.close()

    if df_score.empty:
        return "👤 Belum ada data catatan transaksi staf/kasir di cabang ini."
    
    res = f"🏆 **RAPOR KINERJA KASIR (Staff Scorecard - Cabang {branch_id}):**\n\n"
    for _, row in df_score.iterrows():
        tg_id = row['telegram_id']
        tg_id_str = "Sistem / Tanpa ID" if pd.isna(tg_id) or not tg_id else str(int(tg_id))
        res += f"• **Kasir ID**: `{tg_id_str}`\n  - Total Transaksi: `{int(row['total_transaksi'])} nota`\n  - Kontribusi Omset: `Rp {float(row['total_omset']):,.0f}`\n\n"
    return res

def db_backup_database(telegram_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    backup_filename = f"backup_database_azko_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"
    tables = ["branches", "users", "products_enterprise", "sales_transactions", "expenses", "purchases", "shifts", "pending_approvals", "audit_logs"]
    
    with open(backup_filename, "w", encoding="utf-8") as f:
        f.write(f"-- BACKUP DATABASE AZ.KO ENTERPRISE v9.4 (Master Dashboard Suite) --\n\n")
        for table in tables:
            try:
                cur.execute(f"SELECT * FROM {table};")
                rows = cur.fetchall()
                colnames = [desc[0] for desc in cur.description]
                for row in rows:
                    f.write(f"INSERT INTO {table} ({', '.join(colnames)}) VALUES {tuple(row)};\n")
                f.write("\n")
            except Exception as table_err:
                f.write(f"-- Error table {table}: {table_err} --\n\n")
    cur.close()
    conn.close()
    log_audit(telegram_id, "BACKUP_DB", "Membuat backup database SQL", None)
    return backup_filename

def db_switch_branch(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT name FROM branches WHERE id = %s;", (branch_id,))
    b_name = cur.fetchone()
    if not b_name:
        cur.close()
        conn.close()
        return f"⚠️ Cabang dengan ID {branch_id} tidak ditemukan."
    
    cur.execute("UPDATE users SET branch_id = %s WHERE telegram_id = %s;", (branch_id, telegram_id))
    conn.commit()
    cur.close()
    conn.close()
    return f"✅ Berhasil memindahkan operasional aktif ke **{b_name[0]}** (ID: {branch_id})."

def db_get_stock_status(branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
    rows = cur.fetchall()
    conn.close()
    
    if not rows: return "📦 Katalog stok produk di cabang ini masih kosong."
    res = f"📦 **STATUS STOK & FORECASTING AI (Cabang ID: {branch_id}):**\n\n"
    for r in rows: 
        status_stok = f"⚠️ {r[1]} unit (Menipis!)" if r[1] <= 5 else f"{r[1]} unit"
        forecast = "Stok stabil & optimal." if r[1] > 5 else "🔥 REKOMENDASI AI: Segera restock ke supplier!"
        res += f"• **{r[0]}**\n  Stok: {status_stok} | Jual: Rp {float(r[2]):,.0f}\n  AI Insight: {forecast}\n\n"
    return res

def db_get_sales_analytics(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, tax FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT amount FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    if df_sales.empty:
        return "Belum ada data transaksi penjualan yang bisa dianalisis.", None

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
    ax1.set_title(f'Qty Terjual per Produk (Cabang {branch_id})')
    ax1.set_xlabel('Produk')
    ax1.set_ylabel('Qty')
    ax1.tick_params(axis='x', rotation=45)

    categories = ['Omset', 'HPP Modal', 'Pajak PPN', 'Pengeluaran', 'Laba Bersih']
    values = [float(total_omset), float(total_hpp), float(total_tax), float(total_expense), float(laba_bersih)]
    ax2.bar(categories, values, color=['green', 'orange', 'purple', 'red', 'blue'], edgecolor='black')
    ax2.set_title('Komparasi Keuangan Pro v9.4')
    ax2.set_ylabel('Rupiah (Rp)')
    ax2.tick_params(axis='x', rotation=25)

    plt.tight_layout()
    chart_path = 'sales_analytics_prov94.png'
    plt.savefig(chart_path)
    plt.close()

    summary_text = (
        f"📊 **LAPORAN KEUANGAN PRO ULTIMATE v9.4**\n\n"
        f"• Total Terjual: `{total_terjual} unit`\n"
        f"• Total Omset: `Rp {total_omset:,.0f}`\n"
        f"• Total PPN (11%): `Rp {total_tax:,.0f}`\n"
        f"• Total HPP Modal: `Rp {total_hpp:,.0f}`\n"
        f"• Total Pengeluaran (OCR Nota): `Rp {total_expense:,.0f}`\n"
        f"• **Laba Bersih Akhir: Rp {laba_bersih:,.0f}**\n\n"
        f"👑 *AI CFO Suite Active*: Dilengkapi Master Consolidated Dashboard & Regional Role Management."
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

    excel_path = 'laporan_enterprise_v94.xlsx'
    wb = openpyxl.Workbook()
    default_sheet = wb.active
    wb.remove(default_sheet)

    sheets_data = {
        'Penjualan': df_sales,
        'Pengeluaran': df_exp,
        'Stok Produk': df_prod,
        'Pembelian PO': df_pur,
        'Shift Kasir': df_shift,
        'Approval Log': df_app,
        'Rapor Kasir': df_score
    }

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    zebra_fill = PatternFill(start_color="F9FBFD", end_color="F9FBFD", fill_type="solid")
    border_thin = Border(
        left=Side(style='thin', color='D9D9D9'),
        right=Side(style='thin', color='D9D9D9'),
        top=Side(style='thin', color='D9D9D9'),
        bottom=Side(style='thin', color='D9D9D9')
    )

    for sheet_name, df in sheets_data.items():
        ws = wb.create_sheet(title=sheet_name)
        ws.views.sheetView[0].showGridLines = True
        
        if df.empty:
            ws.append(["Belum ada data tercatat."])
            continue

        headers = list(df.columns)
        ws.append(headers)
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = border_thin

        for row_idx, row in enumerate(dataframe_to_rows(df, index=False, header=False), start=2):
            ws.append(row)
            is_even = (row_idx % 2 == 0)
            for col_num in range(1, len(row) + 1):
                cell = ws.cell(row=row_idx, column=col_num)
                cell.font = Font(name="Calibri", size=11)
                cell.border = border_thin
                if is_even:
                    cell.fill = zebra_fill
                
                col_name = str(headers[col_num - 1]).lower()
                if any(k in col_name for k in ['price', 'hpp', 'revenue', 'tax', 'discount', 'amount', 'cost', 'cash', 'omset']):
                    if isinstance(cell.value, (int, float)):
                        cell.number_format = '"Rp"#,##0'
                        cell.alignment = Alignment(horizontal="right")

        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                if cell.value is not None:
                    val_str = str(cell.value)
                    if len(val_str) > max_len:
                        max_len = len(val_str)
            ws.column_dimensions[col_letter].width = max(max_len + 4, 15)

    wb.save(excel_path)
    return excel_path

def dataframe_to_rows(df, index, header):
    for row in df.itertuples(index=index, name=None):
        yield row

def db_get_audit_logs():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT telegram_id, action, details, created_at FROM audit_logs ORDER BY created_at DESC LIMIT 10;")
    rows = cur.fetchall()
    cur.close()
    conn.close()

    if not rows: return "📜 Belum ada audit log aktivitas."
    res = "📜 **RIWAYAT AUDIT LOG (10 Terakhir):**\n\n"
    for r in rows:
        res += f"• **[{r[1]}]** (User: `{r[0]}`)\n  {r[2]}\n  Waktu: `{r[3]}`\n\n"
    return res

# --- 5. EKSTRAKTOR JSON & AI FALLBACK ---
def extract_json(text):
    try:
        match = re.search(r'```(?:json)?(.*?)```', text, re.DOTALL)
        if match: return json.loads(match.group(1).strip())
        return json.loads(text.strip())
    except:
        return None

def generate_with_fallback(system_prompt, user_text):
    last_error = None
    for model_name in FALLBACK_MODELS:
        try:
            model = genai.GenerativeModel(model_name=model_name, system_instruction=system_prompt)
            response = model.generate_content(user_text)
            return response.text
        except Exception as e:
            last_error = e
            continue
    raise Exception(f"Semua model Gemini gagal: {last_error}")

# --- 6. SCHEDULED BROADCAST & POST-INIT SCHEDULER ---
async def daily_financial_broadcast():
    if not telegram_app or not ADMIN_IDS:
        return
    for admin_id in ADMIN_IDS:
        try:
            msg, chart_path = db_get_sales_analytics(1)
            audio_file, script_text = db_generate_gtts_audio(1)
            
            if chart_path and os.path.exists(chart_path):
                with open(chart_path, 'rb') as photo:
                    await telegram_app.bot.send_photo(chat_id=admin_id, photo=photo, caption="🔔 **BROADCAST OTOMATIS AI CFO v9.4**\n\n" + msg, parse_mode="Markdown")
            else:
                await telegram_app.bot.send_message(chat_id=admin_id, text="🔔 **BROADCAST OTOMATIS AI CFO v9.4**\n\n" + msg, parse_mode="Markdown")
            
            if os.path.exists(audio_file):
                with open(audio_file, 'rb') as voice:
                    await telegram_app.bot.send_voice(chat_id=admin_id, voice=voice, caption="🎙️ *Executive Audio Briefing Harian*")
                os.remove(audio_file)
        except Exception as e:
            logger.error(f"Gagal broadcast: {e}")

async def post_init(application: Application):
    scheduler = AsyncIOScheduler()
    scheduler.add_job(daily_financial_broadcast, 'cron', hour=21, minute=0)
    scheduler.start()
    logger.info("✅ APScheduler v9.4 AI CFO berhasil dimulai!")

# --- 7. TELEGRAM HANDLERS (TEXT & PHOTO OCR INVOICE) ---
async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)

    await update.message.reply_text("📸 **OCR Invoice & Receipt Scanner Aktif**: Mengekstrak nomor nota dan total nominal...")

    try:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        vision_model = genai.GenerativeModel("gemini-3.5-flash-lite")
        prompt = (
            "Anda adalah AI OCR Vision untuk ERP perusahaan korporat. Analisis gambar nota/struk belanja ini. "
            "Ekstrak 3 informasi penting: "
            "1. 'invoice_no': Nomor nota / invoice yang tertera (jika tidak ada tulis '-'). "
            "2. 'description': Nama Toko / Vendor / Keterangan barang. "
            "3. 'amount': Total nominal angka rupiah. "
            "Balas HANYA dengan format JSON murni tanpa teks lain seperti ini: "
            "{\"invoice_no\": \"0310/KSR/02/0221\", \"description\": \"Toko Bangunan Artomoro\", \"amount\": 43000}"
        )

        response = vision_model.generate_content([
            prompt,
            {"mime_type": "image/jpeg", "data": bytes(photo_bytes)}
        ])

        data = extract_json(response.text)
        if not data or "amount" not in data:
            await update.message.reply_text("⚠️ Gagal membaca total nominal atau nomor nota pada gambar. Pastikan foto struk jelas.")
            return

        invoice_no = str(data.get("invoice_no", "-"))
        desc = data.get("description", "Pengeluaran Nota")
        amount = float(data.get("amount", 0))

        msg = db_process_ocr_expense(user_id, branch_id, invoice_no, desc, amount)
        await update.message.reply_text(msg, parse_mode="Markdown")

    except Exception as e:
        logger.error(f"OCR ERROR: {e}")
        await update.message.reply_text(f"❌ Gagal memproses gambar nota: {e}")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    user_id = update.effective_user.id
    
    role, branch_id = get_user_context(user_id)

    try:
        system_prompt = f"""
        Anda adalah AZ.KO, Virtual Chief Financial Officer (CFO) Autonomous Enterprise v9.4. Role user aktif: '{role}', Cabang aktif: {branch_id}.
        Analisis pesan user dan balas HANYA dengan format JSON valid murni tanpa teks lain.
        Fungsi yang tersedia:
        1. db_add_product (params: product_name, price, hpp, stok) -> Tambah produk
        2. db_record_sale (params: product_name, qty, discount_pct, use_tax) -> Catat penjualan
        3. db_void_last_sale (params: kosong {{}}) -> Ajukan void transaksi terakhir
        4. db_add_expense (params: description, amount) -> Catat pengeluaran
        5. db_add_purchase (params: supplier_name, product_name, qty, total_cost) -> Kulakan stok
        6. db_manage_shift (params: action, cash_amount) -> Buka/tutup shift kasir
        7. db_get_predictive_cashflow (params: kosong {{}}) -> Analisis AI Predictive Cash Flow & Runway
        8. db_generate_gtts_audio (params: kosong {{}}) -> Kirim Executive Voice Briefing (.mp3) gratis via gTTS
        9. db_get_staff_scorecard (params: kosong {{}}) -> Lihat rapor kinerja kasir / staf
        10. db_backup_database (params: kosong {{}}) -> Buat file backup database SQL
        11. db_switch_branch (params: branch_id) -> Pindah cabang (1 atau 2)
        12. db_get_stock_status (params: kosong {{}}) -> Cek stok & AI Forecasting
        13. db_get_sales_analytics (params: kosong {{}}) -> Analisis keuangan & grafik pro v9.4
        14. db_export_excel (params: kosong {{}}) -> Ekspor laporan lengkap Excel pro v9.4
        15. db_get_audit_logs (params: kosong {{}}) -> Lihat audit log
        16. db_get_master_consolidation (params: kosong {{}}) -> [Khusus Owner] Lihat Dashboard Konsolidasi Master Seluruh Cabang
        17. db_set_user_role (params: target_telegram_id, new_role, branch_id) -> [Khusus Owner] Atur role user (owner/manager/cashier)
        18. chat (params: reply) -> Tanya jawab umum
        
        CONTOH FORMAT JSON:
        {{"action": "db_get_master_consolidation", "params": {{}}}}
        Atau
        {{"action": "db_get_predictive_cashflow", "params": {{}}}}
        """

        ai_response_text = generate_with_fallback(system_prompt, user_text)
        data = extract_json(ai_response_text)
        
        if not data:
            await update.message.reply_text(ai_response_text)
            return
            
        action = data.get("action")
        args = data.get("params", {})

        # Pengecekan Keamanan Role Berjenjang (Authorization)
        if action in ["db_get_master_consolidation", "db_set_user_role"] and role != 'owner':
            await update.message.reply_text("⛔ **Akses Ditolak**: Fitur Master Konsolidasi dan Manajemen Role hanya dapat diakses oleh **Owner Korporat**.")
            return

        if action in ["db_add_product", "db_get_sales_analytics", "db_export_excel", "db_backup_database", "db_get_audit_logs", "db_get_staff_scorecard", "db_get_predictive_cashflow", "db_generate_gtts_audio"] and role not in ['owner', 'manager']:
            await update.message.reply_text("⛔ **Akses Ditolak**: Perintah ini memerlukan hak akses minimal **Branch Manager** atau Owner.")
            return

        if action == "db_void_last_sale":
            if role not in ['owner', 'manager']:
                await update.message.reply_text("⛔ Kasir biasa tidak berhak mengajukan void tanpa otorisasi Manager/Owner.")
                return
            approval_id, prod_name, qty = request_approval_for_void(user_id, branch_id)
            if isinstance(approval_id, str):
                await update.message.reply_text(approval_id)
                return
            
            keyboard = [
                [
                    InlineKeyboardButton("✅ Setujui Void", callback_data=f"app_void_{approval_id}"),
                    InlineKeyboardButton("❌ Tolak", callback_data=f"rej_void_{approval_id}")
                ]
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            for admin_id in ADMIN_IDS:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=f"⚠️ **PERMINTAAN PERSETUJUAN VOID**\n• Cabang: {branch_id}\n• Requester ID: `{user_id}`\n• Produk: {prod_name} ({qty} unit)\n\nMohon otorisasi:",
                    reply_markup=reply_markup,
                    parse_mode="Markdown"
                )
            await update.message.reply_text("⏳ Permintaan pembatalan transaksi (*void*) telah dikirim ke Owner.")
            return

        elif action == "db_add_expense":
            desc = args.get("description")
            amount = float(args.get("amount", 0))
            if amount > 100000 and role == 'cashier':
                approval_id = request_approval_for_expense(user_id, branch_id, desc, amount)
                keyboard = [
                    [
                        InlineKeyboardButton("✅ Setujui Pengeluaran", callback_data=f"app_exp_{approval_id}"),
                        InlineKeyboardButton("❌ Tolak", callback_data=f"rej_exp_{approval_id}")
                    ]
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                for admin_id in ADMIN_IDS:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=f"⚠️ **PERSETUJUAN PENGELUARAN BESAR**\n• Cabang: {branch_id}\n• Kasir ID: `{user_id}`\n• Keterangan: {desc}\n• Jumlah: Rp {amount:,.0f}\n\nMohon otorisasi:",
                        reply_markup=reply_markup,
                        parse_mode="Markdown"
                    )
                await update.message.reply_text(f"⏳ Pengeluaran di atas Rp 100.000 oleh kasir memerlukan persetujuan Owner.")
                return
            else:
                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, '-', %s, %s, %s);", (user_id, desc, amount, branch_id))
                conn.commit()
                cur.close()
                conn.close()
                await update.message.reply_text(f"✅ Berhasil mencatat pengeluaran di Cabang {branch_id}:\n• Keterangan: {desc}\n• Jumlah: Rp {amount:,.0f}")
                return

        # Eksekusi Fungsi Utama
        if action == "db_add_product":
            msg = db_add_product(user_id, branch_id, args.get("product_name"), float(args.get("price", 0)), float(args.get("hpp", 0)), int(args.get("stok", 0)))
            await update.message.reply_text(msg)
        elif action == "db_record_sale":
            msg = db_record_sale(user_id, branch_id, args.get("product_name"), int(args.get("qty", 1)), float(args.get("discount_pct", 0)), bool(args.get("use_tax", False)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_add_purchase":
            msg = db_add_purchase(user_id, branch_id, args.get("supplier_name"), args.get("product_name"), int(args.get("qty", 0)), float(args.get("total_cost", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_manage_shift":
            msg = db_manage_shift(user_id, branch_id, args.get("action", "OPEN"), float(args.get("cash_amount", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_get_predictive_cashflow":
            msg = db_get_predictive_cashflow(branch_id)
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_generate_gtts_audio":
            audio_file, script_text = db_generate_gtts_audio(branch_id)
            if os.path.exists(audio_file):
                with open(audio_file, 'rb') as voice:
                    await update.message.reply_voice(voice=voice, caption=f"🎙️ **gTTS VOICE BRIEFING v9.4**\n\n\"{script_text}\"", parse_mode="Markdown")
                os.remove(audio_file)
            else:
                await update.message.reply_text("❌ Gagal merender file audio gTTS.")
        elif action == "db_get_staff_scorecard":
            msg = db_get_staff_scorecard(branch_id)
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_backup_database":
            backup_file = db_backup_database(user_id)
            if os.path.exists(backup_file):
                with open(backup_file, 'rb') as doc:
                    await update.message.reply_document(document=InputFile(doc, filename=backup_file), caption="🛡️ **AI CFO DATABASE BACKUP BERHASIL**\nFile cadangan SQL siap diarsipkan, Bos!")
                os.remove(backup_file)
            else:
                await update.message.reply_text("❌ Gagal membuat cadangan database.")
        elif action == "db_switch_branch":
            msg = db_switch_branch(user_id, int(args.get("branch_id", 1)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_get_stock_status":
            msg = db_get_stock_status(branch_id)
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_get_sales_analytics":
            msg, chart_path = db_get_sales_analytics(branch_id)
            if chart_path and os.path.exists(chart_path):
                with open(chart_path, 'rb') as photo:
                    await update.message.reply_photo(photo=photo, caption=msg, parse_mode="Markdown")
            else:
                await update.message.reply_text(msg)
        elif action == "db_export_excel":
            excel_path = db_export_excel(branch_id)
            if os.path.exists(excel_path):
                with open(excel_path, 'rb') as doc:
                    await update.message.reply_document(document=InputFile(doc, filename="Laporan_Enterprise_v94.xlsx"), caption="📁 Laporan Enterprise v9.4 Master Styled Excel siap diarsipkan, Bos!")
            else:
                await update.message.reply_text("❌ Gagal menghasilkan file Excel.")
        elif action == "db_get_audit_logs":
            msg = db_get_audit_logs()
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_get_master_consolidation":
            msg = db_get_master_consolidation()
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_set_user_role":
            msg = db_set_user_role(user_id, int(args.get("target_telegram_id", 0)), args.get("new_role", "cashier"), int(args.get("branch_id", 1)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "chat":
            msg = args.get("reply", "Perintah diterima, Bos.")
            await update.message.reply_text(msg)
        else:
            await update.message.reply_text("Perintah tidak dikenali oleh sistem AI CFO v9.4.")

    except Exception as fatal_err:
        logger.error(f"SISTEM ERROR: {fatal_err}")
        await update.message.reply_text(f"SYSTEM ERROR:\n{fatal_err}")

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    
    parts = data.split("_")
    action_status = parts[0]
    target_type = parts[1]
    approval_id = int(parts[2])
    
    if action_status == "app":
        if target_type == "void":
            success, msg = execute_approved_void(approval_id)
            await query.edit_message_text(text=f"✅ **DISETUJUI OLEH OWNER**\n{msg}", parse_mode="Markdown")
        elif target_type == "exp":
            success, msg = execute_approved_expense(approval_id)
            await query.edit_message_text(text=f"✅ **DISETUJUI OLEH OWNER**\n{msg}", parse_mode="Markdown")
    else:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE pending_approvals SET status = 'REJECTED' WHERE id = %s;", (approval_id,))
        conn.commit()
        cur.close()
        conn.close()
        await query.edit_message_text(text="❌ **DITOLAK OLEH OWNER**\nPermintaan telah dibatalkan.", parse_mode="Markdown")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🤖 **AZ.KO Enterprise Pro Ultimate v9.4 (Master Dashboard & Regional Roles)**\n\nFitur aktif: Master Consolidated Dashboard, Regional Role Permission, Pro Styled Excel, & Invoice OCR Tracking.")

# --- 8. MAIN RUNNER ---
def main():
    global telegram_app
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY or not DATABASE_URL:
        logger.error("❌ Variabel environment belum lengkap!")
        return
        
    init_db()
    
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    telegram_app = app
    
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(button_callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("✅ Bot AZ.KO Enterprise Ultimate v9.4 Berjalan Stabil!")
    app.run_polling()

if __name__ == "__main__":
    main()