import os
import logging
import psycopg2
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
import json
import re

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
import google.generativeai as genai

# --- 1. KONFIGURASI API ---
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

genai.configure(api_key=GEMINI_API_KEY)

FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-1.5-flash"]

# --- 2. DATABASE MIGRATION & MULTI-BRANCH INIT ---
def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    conn = get_db_connection()
    conn.autocommit = True
    cur = conn.cursor()
    
    cur.execute("CREATE TABLE IF NOT EXISTS branches (id SERIAL PRIMARY KEY, name VARCHAR(255) NOT NULL);")
    cur.execute("INSERT INTO branches (name) SELECT 'Cabang Pusat' WHERE NOT EXISTS (SELECT 1 FROM branches);")
    
    cur.execute("CREATE TABLE IF NOT EXISTS users (telegram_id BIGINT PRIMARY KEY, role VARCHAR(50) NOT NULL, branch_id INTEGER DEFAULT 1);")
    for admin_id in ADMIN_IDS:
        cur.execute("INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, 'owner', 1) ON CONFLICT (telegram_id) DO NOTHING;", (admin_id,))

    cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY, 
            product_name VARCHAR(255) NOT NULL, 
            price NUMERIC(12, 2) NOT NULL DEFAULT 0, 
            hpp NUMERIC(12, 2) NOT NULL DEFAULT 0, 
            stok INTEGER NOT NULL DEFAULT 0, 
            branch_id INTEGER DEFAULT 1
        );
    """)
    
    # Auto-Migration
    columns_map = {
        'name': 'product_name',
        'harga': 'price',
        'modal': 'hpp',
        'stock': 'stok'
    }
    for old_col, new_col in columns_map.items():
        cur.execute(f"SELECT column_name FROM information_schema.columns WHERE table_name='products' AND column_name='{old_col}';")
        if cur.fetchone():
            cur.execute(f"ALTER TABLE products RENAME COLUMN {old_col} TO {new_col};")

    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS product_name VARCHAR(255) NOT NULL DEFAULT 'Produk';")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS price NUMERIC(12, 2) NOT NULL DEFAULT 0;")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS hpp NUMERIC(12, 2) NOT NULL DEFAULT 0;")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS stok INTEGER NOT NULL DEFAULT 0;")
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")

    cur.execute("CREATE TABLE IF NOT EXISTS sales_transactions (id SERIAL PRIMARY KEY, product_name VARCHAR(255) NOT NULL, qty INTEGER NOT NULL, total_revenue NUMERIC(12, 2) NOT NULL, total_hpp NUMERIC(12, 2) NOT NULL, branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    cur.execute("ALTER TABLE sales_transactions ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")
    cur.execute("CREATE TABLE IF NOT EXISTS expenses (id SERIAL PRIMARY KEY, description TEXT NOT NULL, amount NUMERIC(12, 2) NOT NULL, branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")
    cur.execute("CREATE TABLE IF NOT EXISTS audit_logs (id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, action VARCHAR(100) NOT NULL, details TEXT NOT NULL, branch_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    
    cur.close()
    conn.close()

# --- 3. FUNGSI RBAC & AUDIT ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s;", (telegram_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row: return None, None
    return row[0], row[1]

def log_audit(telegram_id: int, action: str, details: str, branch_id: int = None):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);", (telegram_id, action, details, branch_id))
    conn.commit()
    cur.close()
    conn.close()

# --- 4. DATABASE TOOLS (REAL FUNCTIONS) ---
def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO products (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
            (product_name, price, hpp, stok, branch_id)
        )
        conn.commit()
        log_audit(telegram_id, "ADD_PRODUCT", f"Menambah produk {product_name} (Jual: {price}, Stok: {stok})", branch_id)
        msg = f"✅ Berhasil mendaftarkan produk baru: **{product_name}**\nHarga Jual: `Rp {price:,.0f}` | Modal: `Rp {hpp:,.0f}` | Stok: `{stok} unit`"
    except Exception as e:
        msg = f"❌ Gagal menambah produk: {e}"
    finally:
        cur.close()
        conn.close()
    return msg

def db_record_sale(telegram_id: int, branch_id: int, product_name: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT price, hpp, stok FROM products WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
    row = cur.fetchone()
    if not row: return f"❌ Produk '{product_name}' tidak ditemukan di katalog cabang ini!"
    
    price, hpp, stok = row
    if stok < qty: return f"⚠️ Stok '{product_name}' tidak cukup! Sisa stok cabang ini: {stok}."
    
    total_rev, total_hpp = price * qty, hpp * qty
    cur.execute("UPDATE products SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("INSERT INTO sales_transactions (product_name, qty, total_revenue, total_hpp, branch_id) VALUES (%s, %s, %s, %s, %s);", (product_name, qty, total_rev, total_hpp, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    
    log_audit(telegram_id, "RECORD_SALE", f"Terjual {qty}x {product_name} (Rp {total_rev:,.0f})", branch_id)
    return f"✅ Berhasil mencatat penjualan {qty}x {product_name}. Omset: Rp {total_rev:,.0f}"

def db_get_stock_status(branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, stok, price FROM products WHERE branch_id = %s;", (branch_id,))
    rows = cur.fetchall()
    conn.close()
    
    if not rows: return "📦 Katalog cabang ini masih kosong."
    res = "📦 **STATUS STOK CABANG INI:**\n\n"
    for r in rows: res += f"• **{r[0]}**\n  Stok: `{r[1]} unit` | Jual: `Rp {r[2]:,.0f}`\n\n"
    return res

def db_add_employee(owner_id: int, new_telegram_id: int, role: str, branch_id: int):
    owner_role, _ = get_user_context(owner_id)
    if owner_role != 'owner': return "⛔ Akses Ditolak: Hanya Owner yang berhak."
    
    valid_roles = ['manager', 'cashier', 'warehouse']
    if role.lower() not in valid_roles: return f"⚠️ Role '{role}' tidak valid."

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, %s, %s) ON CONFLICT (telegram_id) DO UPDATE SET role = EXCLUDED.role, branch_id = EXCLUDED.branch_id;", (new_telegram_id, role.lower(), branch_id))
        conn.commit()
        msg = f"✅ Karyawan ID `{new_telegram_id}` didaftarkan sebagai **{role.upper()}** di Cabang {branch_id}."
        log_audit(owner_id, "ADD_EMPLOYEE", f"User {new_telegram_id} sbg {role} di cabang {branch_id}", 1)
    except Exception as e:
        msg = f"❌ Terjadi kesalahan database: {e}"
    finally:
        cur.close()
        conn.close()
    return msg

# --- 5. EKSTRAKTOR JSON & AI FALLBACK RUNNER ---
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
            logger.info(f"Mencoba menggunakan model Gemini: {model_name}")
            model = genai.GenerativeModel(
                model_name=model_name,
                system_instruction=system_prompt
            )
            response = model.generate_content(user_text)
            return response.text
        except Exception as e:
            last_error = e
            logger.warning(f"Model {model_name} gagal/tidak tersedia: {e}. Beralih ke model berikutnya...")
            continue
    raise Exception(f"Semua model Gemini gagal merespons. Error terakhir: {last_error}")

# --- 6. TELEGRAM HANDLERS ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    user_id = update.effective_user.id
    
    role, branch_id = get_user_context(user_id)
    if not role:
        await update.message.reply_text("⛔ Akses Ditolak: Anda belum terdaftar di sistem pegawai AZ.KO.")
        return

    try:
        system_prompt = """
        Anda adalah AZ.KO, asisten Virtual Chief Operating Officer (COO) berstandar Enterprise. Analisis pesan user.
        Pilih tindakan database yang tepat dan balas HANYA dengan format JSON valid murni (tanpa teks lain).
        Pilihan fungsi:
        1. db_add_product (params: product_name, price, hpp, stok) -> Menambah produk baru ke katalog
        2. db_record_sale (params: product_name, qty) -> Mencatat penjualan barang
        3. db_get_stock_status (params: kosong {}) -> Melihat sisa stok barang
        4. db_add_employee (params: new_telegram_id, role, branch_id) -> Mendaftarkan pegawai
        5. chat (params: reply) -> Tanya jawab atau sapaan biasa.
        
        CONTOH FORMAT JSON WAJIB:
        {"action": "db_get_stock_status", "params": {}}
        Atau
        {"action": "db_add_product", "params": {"product_name": "Kopi Susu", "price": 15000, "hpp": 10000, "stok": 50}}
        Atau
        {"action": "chat", "params": {"reply": "Halo Bos, ada yang bisa saya bantu?"}}
        """

        ai_response_text = generate_with_fallback(system_prompt, user_text)
        data = extract_json(ai_response_text)
        
        if not data:
            await update.message.reply_text(ai_response_text)
            return
            
        action = data.get("action")
        args = data.get("params", {})
        
        if action == "db_add_product":
            if role not in ['owner', 'manager']:
                await update.message.reply_text("⛔ Akses Ditolak: Hanya Owner atau Manager yang bisa menambah produk.")
                return
            msg = db_add_product(
                user_id, 
                branch_id, 
                args.get("product_name"), 
                float(args.get("price", 0)), 
                float(args.get("hpp", 0)), 
                int(args.get("stok", 0))
            )
        elif action == "db_record_sale":
            if role not in ['owner', 'manager', 'cashier']:
                await update.message.reply_text("⛔ Akses Ditolak.")
                return
            msg = db_record_sale(user_id, branch_id, args.get("product_name"), int(args.get("qty", 1)))
        elif action == "db_get_stock_status":
            msg = db_get_stock_status(branch_id)
        elif action == "db_add_employee":
            msg = db_add_employee(user_id, int(args.get("new_telegram_id")), args.get("role"), int(args.get("branch_id")))
        elif action == "chat":
            msg = args.get("reply", "Perintah diterima, Bos.")
        else:
            msg = "Perintah tidak dikenali oleh sistem."
            
        await update.message.reply_text(msg, parse_mode="Markdown")

    except Exception as fatal_err:
        logger.error(f"SISTEM GEMINI FALLBACK ERROR: {fatal_err}")
        await update.message.reply_text(f"🚨 **SYSTEM ERROR**\n`{fatal_err}`", parse_mode="Markdown")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🤖 **AZ.KO Enterprise Active (Add Product Feature Enabled)**\n\nSistem manajemen operasional perusahaan siap digunakan.", parse_mode="Markdown")

# --- 7. MAIN APPLICATION RUNNER ---
def main():
    missing_vars = []
    if not TELEGRAM_TOKEN: missing_vars.append("TELEGRAM_TOKEN")
    if not GEMINI_API_KEY: missing_vars.append("GEMINI_API_KEY")
    if not DATABASE_URL: missing_vars.append("DATABASE_URL")
    
    if missing_vars:
        logger.error(f"❌ BOT DIBATALKAN MENYALA! Variabel belum lengkap: {', '.join(missing_vars)}")
        return
        
    init_db()
    
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("✅ Bot AZ.KO aktif dengan fitur penambahan produk baru!")
    app.run_polling()

if __name__ == "__main__":
    main()