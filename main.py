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
telegram_app = None

USER_CARTS = {}
USER_LAST_ACTION = {}
SPAM_COOLDOWN_SECONDS = 2.0

def check_rate_limit(user_id: int) -> bool:
    now = time.time()
    last_time = USER_LAST_ACTION.get(user_id, 0)
    if now - last_time < SPAM_COOLDOWN_SECONDS:
        return False
    USER_LAST_ACTION[user_id] = now
    return True

# --- 2. LOCAL SQLITE FALLBACK ---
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

# --- 3. DATABASE POSTGRESQL ---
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

# --- 4. KONTROL AKSES & RBAC ---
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
        return f"✅ **RBAC BERHASIL**\n• User ID: `{target_id}`\n• Peran: `{new_role.upper()}`\n• Cabang: ID `{branch_id}`"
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

# --- 5. CORE LOGIC (TERMASUK APPROVAL) ---
def db_get_master_consolidation():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM branches;")
    branches = cur.fetchall()
    
    df_sales_all = pd.read_sql_query("SELECT total_revenue, total_hpp, tax, branch_id FROM sales_transactions WHERE status = 'ACTIVE';", conn)
    df_exp_all = pd.read_sql_query("SELECT amount, branch_id FROM expenses;", conn)
    conn.close()

    res = "👑 **MASTER CONSOLIDATED DASHBOARD (v11.8)**\n\n"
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

        res += f"🏢 **{b_name} (ID: {b_id})**\n  • Omset: `Rp {omset:,.0f}`\n  • Pengeluaran: `Rp {exp:,.0f}`\n  • Laba: `Rp {net:,.0f}`\n\n"

    res += f"📈 **TOTAL KORPORAT:**\n• Omset: `Rp {grand_omset:,.0f}`\n• **Laba Bersih: Rp {grand_net:,.0f}**"
    return res

def db_void_last_sale_direct(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return "⚠️ Tidak ada transaksi aktif untuk di-void."
    
    sale_id, product_name, qty = row
    cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("UPDATE sales_transactions SET status = 'VOIDED' WHERE id = %s;", (sale_id,))
    conn.commit()
    cur.close()
    conn.close()
    log_audit(telegram_id, "VOID_SALE", f"Void {qty}x {product_name}", branch_id)
    return f"✅ **TRANSAKSI DI-VOID**\n• Produk: {qty}x {product_name}"

def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    if price < hpp:
        return f"❌ **ERROR**: Harga jual tidak boleh lebih rendah dari HPP!"
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
                    (product_name.strip().title(), price, hpp, stok, branch_id))
        conn.commit()
        return f"✅ **PRODUK DITAMBAHKAN**\n• Nama: {product_name.strip().title()}\n• Jual: Rp {price:,.0f}\n• Stok: {stok} unit"
    except Exception as e:
        return f"❌ Gagal: {e}"
    finally:
        cur.close()
        conn.close()

# SMART ILIKE CART MATCHER + DIAGNOSTIC (Dari v11.7)
def cart_add_item(user_id: int, branch_id: int, product_query: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, price, hpp, stok FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
    all_products = cur.fetchall()
    cur.close()
    conn.close()

    query_clean = product_query.strip().lower()
    matched_prod = None
    
    for prod in all_products:
        if prod[0].strip().lower() == query_clean:
            matched_prod = prod
            break
            
    if not matched_prod:
        words = query_clean.split()
        for prod in all_products:
            db_name_lower = prod[0].strip().lower()
            if all(w in db_name_lower for w in words):
                matched_prod = prod
                break
    
    if not matched_prod:
        avail = [p[0] for p in all_products]
        avail_str = ", ".join(avail) if avail else "Kosong/Belum ada produk"
        return f"❌ Produk '{product_query.strip()}' tidak ditemukan.\n📋 **Produk Tersedia di Cabang Ini:**\n{avail_str}"
        
    db_prod_name, price, hpp, stok = matched_prod
    if stok < qty:
        return f"⚠️ Stok '{db_prod_name}' kurang! Sisa: {stok} unit."

    if user_id not in USER_CARTS:
        USER_CARTS[user_id] = []
    
    USER_CARTS[user_id].append({
        "product_name": db_prod_name,
        "qty": qty,
        "price": float(price),
        "hpp": float(hpp)
    })
    return f"🛒 **Ditambahkan**: {qty}x {db_prod_name} (Rp {float(price)*qty:,.0f})"

def cart_checkout(telegram_id: int, branch_id: int, use_tax: bool = False):
    if telegram_id not in USER_CARTS or not USER_CARTS[telegram_id]:
        return "🛒 Keranjang kosong."
    
    conn = get_db_connection()
    cur = conn.cursor()
    
    cart_items = USER_CARTS[telegram_id]
    summary_msg = "🧾 **STRUK TRANSAKSI v11.8**\n\n"
    grand_total_rev = 0
    low_stock_alerts = []

    try:
        for item in cart_items:
            p_name = item["product_name"]
            qty = item["qty"]
            price = item["price"]
            hpp = item["hpp"]

            base_rev = price * qty
            tax_amount = base_rev * 0.11 if use_tax else 0.0
            total_rev = base_rev + tax_amount
            total_hpp = hpp * qty

            cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s RETURNING stok;", (qty, p_name, branch_id))
            stok_row = cur.fetchone()
            sisa_stok = stok_row[0] if stok_row else 0

            if sisa_stok <= 5:
                low_stock_alerts.append(f"⚠️ *STOK MENIPIS*: `{p_name}` sisa {sisa_stok} unit!")

            cur.execute("INSERT INTO sales_transactions (telegram_id, product_name, qty, total_revenue, total_hpp, tax, discount, branch_id, status) VALUES (%s, %s, %s, %s, %s, %s, 0, %s, 'ACTIVE');", 
                        (telegram_id, p_name, qty, total_rev, total_hpp, tax_amount, branch_id))
            
            grand_total_rev += total_rev
            summary_msg += f"• {qty}x {p_name} = Rp {total_rev:,.0f}\n"

        conn.commit()
        cur.close()
        conn.close()

        USER_CARTS[telegram_id] = []
        summary_msg += f"\n💰 **Total: Rp {grand_total_rev:,.0f}**"
        if low_stock_alerts:
            summary_msg += "\n\n" + "\n".join(low_stock_alerts)
        return summary_msg
    except Exception as e:
        return f"❌ Gagal Checkout: {e}"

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
        return f"✅ **PEMBELIAN STOK BERHASIL**\n• Supplier: {supplier_name}\n• Produk: {product_name} ({qty} unit)"
    except Exception as e:
        return f"❌ Gagal: {e}"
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
                return "⚠️ Masih ada shift aktif."
            cur.execute("INSERT INTO shifts (telegram_id, status, start_cash, branch_id) VALUES (%s, 'OPEN', %s, %s);", (telegram_id, cash_amount, branch_id))
            conn.commit()
            return f"🟢 **SHIFT DIBUKA** (Kas awal: Rp {cash_amount:,.0f})"
        elif action.upper() == "CLOSE":
            cur.execute("SELECT id FROM shifts WHERE branch_id = %s AND status = 'OPEN' ORDER BY created_at DESC LIMIT 1;", (branch_id,))
            row = cur.fetchone()
            if not row:
                return "⚠️ Tidak ada shift yang OPEN."
            cur.execute("UPDATE shifts SET status = 'CLOSED', end_cash = %s WHERE id = %s;", (cash_amount, row[0]))
            conn.commit()
            return f"🔴 **SHIFT DITUTUP** (Kas akhir: Rp {cash_amount:,.0f})"
        return "⚠️ Perintah shift tidak valid."
    except Exception as e:
        return f"❌ Gagal: {e}"
    finally:
        cur.close()
        conn.close()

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

def db_generate_gtts_audio(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT SUM(total_revenue) as omset, SUM(qty) as qty FROM sales_transactions WHERE branch_id = %s AND status = 'ACTIVE';", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT SUM(amount) as exp FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()
    omset = float(df_sales['omset'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['omset'].iloc[0]) else 0
    qty = int(df_sales['qty'].iloc[0]) if not df_sales.empty and pd.notna(df_sales['qty'].iloc[0]) else 0
    exp = float(df_exp['exp'].iloc[0]) if not df_exp.empty and pd.notna(df_exp['exp'].iloc[0]) else 0
    script_text = f"Laporan Cabang {branch_id}. Terjual {qty} unit, omset {int(omset):,} rupiah, pengeluaran {int(exp):,} rupiah."
    audio_filename = f"gtts_briefing_c{branch_id}.mp3"
    tts = gTTS(text=script_text, lang='id', slow=False)
    tts.save(audio_filename)
    return audio_filename, script_text

def db_export_excel(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT * FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT * FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    df_prod = pd.read_sql_query("SELECT * FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    df_pur = pd.read_sql_query("SELECT * FROM purchases WHERE branch_id = %s;", conn, params=(branch_id,))
    df_shift = pd.read_sql_query("SELECT * FROM shifts WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    excel_path = 'laporan_enterprise_v118.xlsx'
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    sheets = {'Penjualan': df_sales, 'Pengeluaran': df_exp, 'Stok': df_prod, 'Pembelian': df_pur, 'Shift': df_shift}
    for name, df in sheets.items():
        ws = wb.create_sheet(title=name)
        if df.empty:
            ws.append(["Belum ada data."])
            continue
        ws.append(list(df.columns))
        for row in df.itertuples(index=False, name=None):
            ws.append(row)
    wb.save(excel_path)
    return excel_path

def db_process_ocr_expense(telegram_id: int, branch_id: int, invoice_no: str, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO expenses (telegram_id, invoice_no, description, amount, branch_id) VALUES (%s, %s, %s, %s, %s);", 
                (telegram_id, invoice_no, description, amount, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    return f"✅ **OCR NOTA TERCATAT!**\n• No. Nota: `{invoice_no}`\n• Keterangan: {description}\n• Nominal: Rp {amount:,.0f}"

# --- 6. HANDLERS TELEGRAM ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    
    keyboard = [
        [InlineKeyboardButton("📊 Laporan", callback_data="menu_analytics"), InlineKeyboardButton("📦 Stok", callback_data="menu_stock")],
        [InlineKeyboardButton("📁 Unduh Excel", callback_data="menu_excel"), InlineKeyboardButton("🎙️ Voice Briefing", callback_data="menu_voice")],
    ]
    if role == 'owner':
        keyboard.append([InlineKeyboardButton("👑 Master Konsolidasi", callback_data="menu_master")])
        
    await update.message.reply_text(f"🤖 **AZ.KO Enterprise Suite v11.8 (ULTIMATE)**\n• Peran: `{role.upper()}` | Cabang: ID `{branch_id}`", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

async def menu_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    data = query.data

    if data == "menu_stock":
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
        rows = cur.fetchall()
        conn.close()
        res = f"📦 **STOK (Cabang {branch_id}):**\n\n" + "".join([f"• {r[0]}: {r[1]} unit (Rp {float(r[2]):,.0f})\n" for r in rows]) if rows else "Stok kosong."
        await query.message.reply_text(res, parse_mode="Markdown")
    elif data == "menu_excel":
        path = db_export_excel(branch_id)
        with open(path, 'rb') as doc:
            await query.message.reply_document(document=InputFile(doc, filename="Laporan_Ultimate.xlsx"), caption="📁 Excel siap!")
    elif data == "menu_voice":
        audio, text = db_generate_gtts_audio(branch_id)
        if os.path.exists(audio):
            with open(audio, 'rb') as voice:
                await query.message.reply_voice(voice=voice, caption=f"🎙️ {text}")
            os.remove(audio)
    elif data == "menu_master":
        if role == 'owner':
            await query.message.reply_text(db_get_master_consolidation(), parse_mode="Markdown")

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    parts = data.split("_")
    if parts[0] == "app":
        approval_id = int(parts[2])
        success, msg = execute_approved_expense(approval_id)
        await query.edit_message_text(text=f"✅ **DISETUJUI**\n{msg}")
    elif parts[0] == "rej":
        await query.edit_message_text(text="❌ Pengeluaran Ditolak.")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not check_rate_limit(user_id):
        return

    if update.message.sticker:
        return

    role, branch_id = get_user_context(user_id)
    await update.message.reply_text("📸 **OCR Vision Scanner**: Menganalisa struk/nota...")

    try:
        photo_file = await update.message.photo[-1].get_file()
        photo_bytes = await photo_file.download_as_bytearray()

        vision_model = genai.GenerativeModel("gemini-1.5-flash")
        prompt = (
            "Analisis gambar nota ini. Balas HANYA JSON: "
            "{\"invoice_no\": \"nomor\", \"description\": \"keterangan barang/toko\", \"amount\": angka_total_tanpa_titik}"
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
        return

    full_text = update.message.text
    user_text = full_text.lower()
    role, branch_id = get_user_context(user_id)

    # 1. VOID TRANSAKSI
    if "batalkan" in user_text or "void" in user_text:
        await update.message.reply_text(db_void_last_sale_direct(user_id, branch_id), parse_mode="Markdown")
        return

    # 2. SHIFT (BUKA / TUTUP)
    if "buka shift" in user_text:
        nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
        await update.message.reply_text(db_manage_shift(user_id, branch_id, "OPEN", float(nums[0]) if nums else 0), parse_mode="Markdown")
        return

    if "tutup shift" in user_text:
        nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
        await update.message.reply_text(db_manage_shift(user_id, branch_id, "CLOSE", float(nums[0]) if nums else 0), parse_mode="Markdown")
        return

    # 3. TAMBAH PRODUK BARU
    if "tambah produk" in user_text or "buat produk" in user_text:
        try:
            nums = [float(n.replace('.', '').replace(',', '')) for n in re.findall(r'\d+(?:[.,]\d+)?', user_text)]
            price, hpp, stok = nums[-3], nums[-2], int(nums[-1])
            match = re.search(r'(?:tambah|buat)\s+produk\s+(.*?)(?=\s+dengan|\s+harga|$)', full_text, flags=re.IGNORECASE)
            name = match.group(1).strip().title() if match else "Produk"
            await update.message.reply_text(db_add_product(user_id, branch_id, name, price, hpp, stok), parse_mode="Markdown")
            return
        except:
            pass

    # 4. RBAC (GANTI ROLE)
    if "set role" in user_text:
        if role == 'owner':
            parts = user_text.split()
            await update.message.reply_text(db_set_user_role_branch(user_id, int(parts[-3]), parts[-2], int(parts[-1])), parse_mode="Markdown")
            return

    # 5. CART ENGINE (KERANJANG MULTI-ITEM)
    if "tambah keranjang" in user_text or "masuk keranjang" in user_text:
        try:
            msgs = []
            for line in full_text.split("\n"):
                if "keranjang" in line.lower():
                    nums = re.findall(r'\d+', line.replace('.', '').replace(',', ''))
                    qty = int(nums[0]) if nums else 1
                    
                    prod_raw = re.sub(r'tambah|masuk|keranjang', '', line, flags=re.IGNORECASE)
                    prod_clean = re.sub(r'^\s*\d+\s*', '', prod_raw.strip()).strip()
                    
                    if prod_clean:
                        msgs.append(cart_add_item(user_id, branch_id, prod_clean, qty))
            if msgs:
                await update.message.reply_text("\n".join(msgs), parse_mode="Markdown")
                return
        except Exception as e:
            await update.message.reply_text(f"❌ Error keranjang: {e}")
            return

    # 6. CHECKOUT KERANJANG
    if "checkout" in user_text or "bayar" in user_text:
        use_tax = "pajak" in user_text or "ppn" in user_text
        await update.message.reply_text(cart_checkout(user_id, branch_id, use_tax=use_tax), parse_mode="Markdown")
        return

    # 7. PEMBELIAN PO DARI SUPPLIER
    if "pembelian" in user_text or "supplier" in user_text:
        try:
            nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            cost, qty = float(nums[-1]), (float(nums[-2]) if len(nums) >= 2 else 1)
            supp = re.search(r'supplier\s+([a-zA-Z0-9\s]+?)(?=\s+untuk|\s+produk|$)', user_text)
            prod = re.search(r'produk\s+([a-zA-Z0-9\s]+?)(?=\s+sebanyak|$)', user_text)
            await update.message.reply_text(db_add_purchase(user_id, branch_id, supp.group(1).strip().title() if supp else "Umum", prod.group(1).strip().title() if prod else "Barang", int(qty), cost), parse_mode="Markdown")
            return
        except:
            pass

    # 8. PENGELUARAN & APPROVAL (Lebih dari 100k)
    if "pengeluaran" in user_text or "beli" in user_text:
        try:
            nums = re.findall(r'\d+', user_text.replace('.', '').replace(',', ''))
            amount = float(nums[0]) if nums else 0
            desc = user_text.replace("catat", "").replace("pengeluaran", "").replace("beli", "").strip().title()
            
            # TRIGGER APPROVAL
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
        except:
            pass

    # 9. AI CHAT FALLBACK (MENGGUNAKAN GEMINI 1.5 FLASH)
    try:
        model = genai.GenerativeModel("gemini-1.5-flash")
        res = model.generate_content(f"Kamu adalah AZ.KO CFO v11.8. Jawab profesional dan ringkas. User bilang: {full_text}")
        await update.message.reply_text(res.text)
    except Exception as e:
        await update.message.reply_text("Ketik /start untuk membuka menu utama interaktif.")

# --- 8. MAIN RUNNER ---
def main():
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY or not DATABASE_URL:
        logger.error("❌ Environment belum lengkap!")
        return
        
    init_db()
    init_local_sqlite()
    
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CallbackQueryHandler(menu_callback_handler, pattern="^menu_"))
    app.add_handler(CallbackQueryHandler(button_callback_handler, pattern="^(app|rej)_"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Sticker.ALL, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("✅ Bot AZ.KO Enterprise ULTIMATE v11.8 Berjalan 100% Lengkap!")
    app.run_polling()

if __name__ == "__main__":
    main()