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

FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-1.5-flash"]

# --- 2. KONEKSI & INISIALISASI TABEL BERSIH ---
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
            product_name VARCHAR(255) NOT NULL, 
            qty INTEGER NOT NULL, 
            total_revenue NUMERIC(12, 2) NOT NULL, 
            total_hpp NUMERIC(12, 2) NOT NULL, 
            branch_id INTEGER DEFAULT 1, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    cur.execute("CREATE TABLE IF NOT EXISTS expenses (id SERIAL PRIMARY KEY, description TEXT NOT NULL, amount NUMERIC(12, 2) NOT NULL, branch_id INTEGER DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    cur.execute("CREATE TABLE IF NOT EXISTS audit_logs (id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, action VARCHAR(100) NOT NULL, details TEXT NOT NULL, branch_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    
    cur.close()
    conn.close()

# --- 3. FUNGSI KONTROL AKSES & AUDIT ---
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

# --- 4. TOOL DATABASE & AUDIT LOG VIEWER ---
def db_add_product(telegram_id: int, branch_id: int, product_name: str, price: float, hpp: float, stok: int):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO products_enterprise (product_name, price, hpp, stok, branch_id) VALUES (%s, %s, %s, %s, %s);",
            (product_name, price, hpp, stok, branch_id)
        )
        conn.commit()
        log_audit(telegram_id, "ADD_PRODUCT", f"Menambah produk {product_name} (Jual: {price}, Stok: {stok})", branch_id)
        return f"Berhasil mendaftarkan produk baru:\n- Nama: {product_name}\n- Harga Jual: Rp {price:,.0f}\n- Modal (HPP): Rp {hpp:,.0f}\n- Stok Awal: {stok} unit"
    except Exception as e:
        return f"Gagal menambah produk ke database: {e}"
    finally:
        cur.close()
        conn.close()

def db_record_sale(telegram_id: int, branch_id: int, product_name: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT price, hpp, stok FROM products_enterprise WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (product_name, branch_id))
    row = cur.fetchone()
    if not row: 
        cur.close()
        conn.close()
        return f"Produk '{product_name}' tidak ditemukan di katalog cabang ini!"
    
    price, hpp, stok = row
    if stok < qty: 
        cur.close()
        conn.close()
        return f"Stok '{product_name}' tidak cukup! Sisa stok cabang ini: {stok} unit."
    
    total_rev, total_hpp = float(price) * qty, float(hpp) * qty
    cur.execute("UPDATE products_enterprise SET stok = stok - %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("INSERT INTO sales_transactions (product_name, qty, total_revenue, total_hpp, branch_id) VALUES (%s, %s, %s, %s, %s);", (product_name, qty, total_rev, total_hpp, branch_id))
    conn.commit()
    cur.close()
    conn.close()
    
    log_audit(telegram_id, "RECORD_SALE", f"Terjual {qty}x {product_name} (Rp {total_rev:,.0f})", branch_id)
    return f"Berhasil mencatat penjualan {qty}x {product_name}.\nTotal Omset: Rp {total_rev:,.0f}"

def db_get_stock_status(branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, stok, price FROM products_enterprise WHERE branch_id = %s;", (branch_id,))
    rows = cur.fetchall()
    conn.close()
    
    if not rows: return "Katalog stok produk di cabang ini masih kosong."
    res = "STATUS STOK GUDANG CABANG INI:\n\n"
    for r in rows: 
        res += f"- {r[0]}\n  Stok: {r[1]} unit | Harga Jual: Rp {float(r[2]):,.0f}\n\n"
    return res

def db_get_sales_analytics(branch_id: int):
    conn = get_db_connection()
    df = pd.read_sql_query("SELECT product_name, qty, total_revenue, total_hpp, created_at FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    if df.empty:
        return "Belum ada data transaksi penjualan yang bisa dianalisis untuk cabang ini.", None

    total_omset = df['total_revenue'].sum()
    total_laba = (df['total_revenue'] - df['total_hpp']).sum()
    total_terjual = df['qty'].sum()

    plt.figure(figsize=(8, 4))
    product_summary = df.groupby('product_name')['qty'].sum()
    product_summary.plot(kind='bar', color='skyblue', edgecolor='black')
    plt.title('Grafik Penjualan Produk (Qty)')
    plt.xlabel('Produk')
    plt.ylabel('Jumlah Terjual')
    plt.xticks(rotation=45, ha='right')
    plt.tight_layout()
    
    chart_path = 'sales_analytics.png'
    plt.savefig(chart_path)
    plt.close()

    summary_text = (
        f"📊 **LAPORAN ANALISIS KEUANGAN & PENJUALAN**\n\n"
        f"• Total Produk Terjual: `{total_terjual} unit`\n"
        f"• Total Omset Pendapatan: `Rp {total_omset:,.0f}`\n"
        f"• Total Perkiraan Laba Bersih: `Rp {total_laba:,.0f}`\n\n"
        f"Grafik performa produk di atas telah diringkas untuk Anda, Bos!"
    )
    return summary_text, chart_path

def db_get_audit_logs():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT telegram_id, action, details, created_at FROM audit_logs ORDER BY created_at DESC LIMIT 10;")
    rows = cur.fetchall()
    cur.close()
    conn.close()

    if not rows:
        return "📜 Belum ada catatan audit log aktivitas yang terekam di sistem."
    
    res = "📜 **RIWAYAT AUDIT LOG AKTIVITAS (10 Terakhir):**\n\n"
    for r in rows:
        res += f"• **[{r[1]}]**\n  User ID: `{r[0]}`\n  Detail: {r[2]}\n  Waktu: `{r[3]}`\n\n"
    return res

def db_add_employee(owner_id: int, new_telegram_id: int, role: str, branch_id: int):
    owner_role, _ = get_user_context(owner_id)
    if owner_role != 'owner': return "Akses Ditolak: Hanya Owner yang berhak mendaftarkan pegawai."
    
    valid_roles = ['manager', 'cashier', 'warehouse']
    if role.lower() not in valid_roles: return f"Role '{role}' tidak valid. Pilih: manager, cashier, atau warehouse."

    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, %s, %s) ON CONFLICT (telegram_id) DO UPDATE SET role = EXCLUDED.role, branch_id = EXCLUDED.branch_id;", 
            (new_telegram_id, role.lower(), branch_id)
        )
        conn.commit()
        msg = f"Karyawan ID {new_telegram_id} berhasil didaftarkan sebagai {role.upper()} di Cabang {branch_id}."
        log_audit(owner_id, "ADD_EMPLOYEE", f"User {new_telegram_id} sbg {role} di cabang {branch_id}", 1)
    except Exception as e:
        msg = f"Gagal mendaftarkan karyawan: {e}"
    finally:
        cur.close()
        conn.close()
    return msg

# --- 5. EKSTRAKTOR JSON & PEMANGGIL AI DENGAN FALLBACK ---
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
            logger.warning(f"Model {model_name} gagal: {e}. Beralih ke model cadangan berikutnya...")
            continue
    raise Exception(f"Semua model Gemini gagal merespons. Error terakhir: {last_error}")

# --- 6. TELEGRAM MESSAGE HANDLERS ---
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    user_id = update.effective_user.id
    
    role, branch_id = get_user_context(user_id)
    if not role:
        await update.message.reply_text("Akses Ditolak: Anda belum terdaftar di sistem pegawai Enterprise AZ.KO.")
        return

    try:
        system_prompt = """
        Anda adalah AZ.KO, asisten Virtual Chief Operating Officer (COO) berstandar Enterprise. Analisis pesan user dengan cermat.
        Pilih tindakan database yang tepat dan balas HANYA dengan format JSON valid murni tanpa teks pengantar lain.
        Pilihan fungsi yang tersedia:
        1. db_add_product (params: product_name, price, hpp, stok) -> Menambah produk baru ke katalog
        2. db_record_sale (params: product_name, qty) -> Mencatat transaksi penjualan barang
        3. db_get_stock_status (params: kosong {}) -> Melihat sisa stok barang di cabang
        4. db_get_sales_analytics (params: kosong {}) -> Menganalisis laporan penjualan dan membuat grafik
        5. db_get_audit_logs (params: kosong {}) -> Melihat riwayat audit log aktivitas sistem
        6. db_add_employee (params: new_telegram_id, role, branch_id) -> Mendaftarkan pegawai baru
        7. chat (params: reply) -> Tanya jawab umum atau sapaan ramah.
        
        CONTOH FORMAT JSON WAJIB:
        {"action": "db_get_audit_logs", "params": {}}
        Atau
        {"action": "db_get_stock_status", "params": {}}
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
                await update.message.reply_text("Akses Ditolak: Hanya Owner atau Manager yang berhak menambah produk.")
                return
            msg = db_add_product(user_id, branch_id, args.get("product_name"), float(args.get("price", 0)), float(args.get("hpp", 0)), int(args.get("stok", 0)))
            await update.message.reply_text(msg)
            
        elif action == "db_record_sale":
            if role not in ['owner', 'manager', 'cashier']:
                await update.message.reply_text("Akses Ditolak.")
                return
            msg = db_record_sale(user_id, branch_id, args.get("product_name"), int(args.get("qty", 1)))
            await update.message.reply_text(msg)
            
        elif action == "db_get_stock_status":
            msg = db_get_stock_status(branch_id)
            await update.message.reply_text(msg)
            
        elif action == "db_get_sales_analytics":
            if role not in ['owner', 'manager']:
                await update.message.reply_text("Akses Ditolak: Hanya Owner atau Manager yang berhak melihat laporan analisis.")
                return
            msg, chart_path = db_get_sales_analytics(branch_id)
            if chart_path and os.path.exists(chart_path):
                with open(chart_path, 'rb') as photo:
                    await update.message.reply_photo(photo=photo, caption=msg, parse_mode="Markdown")
            else:
                await update.message.reply_text(msg)

        elif action == "db_get_audit_logs":
            if role not in ['owner', 'manager']:
                await update.message.reply_text("Akses Ditolak: Hanya Owner atau Manager yang berhak melihat audit log.")
                return
            msg = db_get_audit_logs()
            await update.message.reply_text(msg, parse_mode="Markdown")
                
        elif action == "db_add_employee":
            msg = db_add_employee(user_id, int(args.get("new_telegram_id")), args.get("role"), int(args.get("branch_id")))
            await update.message.reply_text(msg)
            
        elif action == "chat":
            msg = args.get("reply", "Perintah operasional diterima, Bos.")
            await update.message.reply_text(msg)
        else:
            await update.message.reply_text("Perintah tidak dikenali oleh sistem enterprise AZ.KO.")

    except Exception as fatal_err:
        logger.error(f"SISTEM CRITICAL ERROR: {fatal_err}")
        await update.message.reply_text(f"SYSTEM ERROR:\n{fatal_err}")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("AZ.KO Enterprise Active (Audit Log Viewer Enabled)\n\nSistem manajemen, analitik, grafik, dan audit log aktivitas siap digunakan.")

# --- 7. MAIN RUNNER ---
def main():
    missing_vars = []
    if not TELEGRAM_TOKEN: missing_vars.append("TELEGRAM_TOKEN")
    if not GEMINI_API_KEY: missing_vars.append("GEMINI_API_KEY")
    if not DATABASE_URL: missing_vars.append("DATABASE_URL")
    
    if missing_vars:
        logger.error(f"Bot gagal menyala! Variabel environment kurang: {', '.join(missing_vars)}")
        return
        
    init_db()
    
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("Bot AZ.KO dengan fitur Audit Log Viewer berhasil berjalan!")
    app.run_polling()

if __name__ == "__main__":
    main()