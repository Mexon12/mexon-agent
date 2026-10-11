import os
import logging
import io
import psycopg2
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd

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

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

genai.configure(api_key=GEMINI_API_KEY)

# --- 2. DATABASE MIGRATION & MULTI-BRANCH INIT ---
def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    conn = get_db_connection()
    cur = conn.cursor()
    
    # 1. Tabel Cabang (Branches)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS branches (
            id SERIAL PRIMARY KEY,
            name VARCHAR(255) NOT NULL
        );
    """)
    # Masukkan cabang default (Pusat) jika kosong
    cur.execute("INSERT INTO branches (name) SELECT 'Cabang Pusat' WHERE NOT EXISTS (SELECT 1 FROM branches);")
    
    # 2. Tabel Pengguna & Hak Akses (RBAC)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY,
            role VARCHAR(50) NOT NULL,
            branch_id INTEGER DEFAULT 1
        );
    """)
    # Otomatis daftarkan Admin (Owner) ke database
    for admin_id in ADMIN_IDS:
        cur.execute("""
            INSERT INTO users (telegram_id, role, branch_id) 
            VALUES (%s, 'owner', 1) ON CONFLICT (telegram_id) DO NOTHING;
        """, (admin_id,))

    # 3. Buat/Update Tabel Inti (Suntik branch_id ke tabel lama agar tidak error)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            product_name VARCHAR(255) NOT NULL,
            price NUMERIC(12, 2) NOT NULL,
            hpp NUMERIC(12, 2) NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0,
            branch_id INTEGER DEFAULT 1
        );
    """)
    # Eksekusi penambahan kolom jika tabel lama belum punya branch_id
    cur.execute("ALTER TABLE products ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")
    
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sales_transactions (
            id SERIAL PRIMARY KEY,
            product_name VARCHAR(255) NOT NULL,
            qty INTEGER NOT NULL,
            total_revenue NUMERIC(12, 2) NOT NULL,
            total_hpp NUMERIC(12, 2) NOT NULL,
            branch_id INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("ALTER TABLE sales_transactions ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id SERIAL PRIMARY KEY,
            description TEXT NOT NULL,
            amount NUMERIC(12, 2) NOT NULL,
            branch_id INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("ALTER TABLE expenses ADD COLUMN IF NOT EXISTS branch_id INTEGER DEFAULT 1;")
    
    conn.commit()
    cur.close()
    conn.close()

init_db()

# --- 3. FUNGSI RBAC (CEK AKSES & CABANG) ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s;", (telegram_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    
    if not row:
        return None, None # User tidak terdaftar
    return row[0], row[1] # Return: role, branch_id

# --- 4. DATABASE TOOLS (DENGAN FILTER CABANG) ---
def db_record_sale(branch_id: int, product_name: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    
    # Hanya cari produk di cabang kasir tersebut
    cur.execute("SELECT price, hpp, stock FROM products WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
    row = cur.fetchone()
    if not row:
        return f"❌ Produk '{product_name}' tidak ditemukan di katalog cabang ini!"
    
    price, hpp, stock = row
    if stock < qty:
        return f"⚠️ Stok '{product_name}' tidak cukup! Sisa stok cabang ini: {stock}."
    
    total_rev, total_hpp = price * qty, hpp * qty
    
    cur.execute("UPDATE products SET stock = stock - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("INSERT INTO sales_transactions (product_name, qty, total_revenue, total_hpp, branch_id) VALUES (%s, %s, %s, %s, %s);",
                (product_name, qty, total_rev, total_hpp, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    return f"✅ Berhasil mencatat penjualan {qty}x {product_name}. Omset: Rp {total_rev:,.0f}"

def db_get_stock_status(branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, stock, price FROM products WHERE branch_id = %s;", (branch_id,))
    rows = cur.fetchall()
    conn.close()
    
    if not rows:
        return "📦 Katalog cabang ini masih kosong."
    
    res = "📦 **STATUS STOK CABANG INI:**\n\n"
    for r in rows:
        res += f"• **{r[0]}**\n  Stok: `{r[1]} unit` | Jual: `Rp {r[2]:,.0f}`\n\n"
    return res

# --- 5. AI FUNCTION DECLARATION ---
tools_declaration = [
    {
        "name": "db_record_sale",
        "description": "Mencatat penjualan produk dan memotong stok gudang cabang pengirim.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "product_name": {"type": "STRING"},
                "qty": {"type": "INTEGER"}
            },
            "required": ["product_name", "qty"]
        }
    },
    {
        "name": "db_get_stock_status",
        "description": "Melihat sisa stok barang di cabang pengirim.",
        "parameters": {"type": "OBJECT", "properties": {}}
    }
]

# --- 6. TELEGRAM HANDLERS DENGAN RBAC ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    user_id = update.effective_user.id
    
    # 1. Cek Hak Akses Pengguna
    role, branch_id = get_user_context(user_id)
    if not role:
        await update.message.reply_text("⛔ Anda belum terdaftar di sistem pegawai AZ.KO.")
        return

    # 2. Proses Instruksi AI
    try:
        client_ai = genai.GenerativeModel(
            model_name="gemini-2.5-flash",
            tools=tools_declaration,
            system_instruction="Anda adalah AZ.KO, asisten bisnis. Analisis pesan user dan panggil fungsi database yang sesuai."
        )
        response = client_ai.generate_content(user_text)
    except Exception as e:
        await update.message.reply_text("⚠️ Koneksi AI terganggu.")
        return
        
    if response.candidates and response.candidates[0].content.parts:
        part = response.candidates[0].content.parts[0]
        if hasattr(part, 'function_call') and part.function_call:
            fc = part.function_call
            func_name = fc.name
            args = dict(fc.args)
            
            # --- FILTER OTORISASI BERDASARKAN ROLE ---
            if func_name == "db_record_sale":
                if role not in ['owner', 'manager', 'cashier']:
                    await update.message.reply_text("⛔ Akses Ditolak: Hanya Kasir/Manajer yang bisa mencatat penjualan.")
                    return
                msg = db_record_sale(branch_id, args.get("product_name"), int(args.get("qty")))
                
            elif func_name == "db_get_stock_status":
                msg = db_get_stock_status(branch_id)
            
            await update.message.reply_text(msg, parse_mode="Markdown")
            return
            
    await update.message.reply_text(response.text)

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🤖 **AZ.KO Enterprise Multi-Branch Active**\n\nSistem otorisasi pegawai telah diaktifkan.", parse_mode="Markdown")

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("Bot Enterprise berjalan...")
    app.run_polling()

if __name__ == "__main__":
    main()