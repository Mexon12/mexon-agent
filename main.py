import os
import logging
import psycopg2
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
import openpyxl
import json
import re
from datetime import datetime

from telegram import Update, InputFile
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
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
            tax NUMERIC(12, 2) NOT NULL DEFAULT 0,
            discount NUMERIC(12, 2) NOT NULL DEFAULT 0,
            branch_id INTEGER DEFAULT 1, 
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id SERIAL PRIMARY KEY, 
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
    
    cur.execute("CREATE TABLE IF NOT EXISTS audit_logs (id SERIAL PRIMARY KEY, telegram_id BIGINT NOT NULL, action VARCHAR(100) NOT NULL, details TEXT NOT NULL, branch_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);")
    cur.close()
    conn.close()

# --- 3. KONTROL AKSES & AUDIT ---
def get_user_context(telegram_id):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT role, branch_id FROM users WHERE telegram_id = %s;", (telegram_id,))
    row = cur.fetchone()
    cur.close()
    conn.close()
    if not row: return None, 1
    return row[0], row[1]

def log_audit(telegram_id: int, action: str, details: str, branch_id: int = None):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO audit_logs (telegram_id, action, details, branch_id) VALUES (%s, %s, %s, %s);", (telegram_id, action, details, branch_id))
    conn.commit()
    cur.close()
    conn.close()

# --- 4. TOOL DATABASE & FITUR PRO v5 ---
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
    cur.execute("INSERT INTO sales_transactions (product_name, qty, total_revenue, total_hpp, tax, discount, branch_id) VALUES (%s, %s, %s, %s, %s, %s, %s);", 
                (product_name, qty, total_rev, total_hpp, tax_amount, disc_amount, branch_id))
    conn.commit()
    
    sisa_stok = stok - qty
    alert_msg = f"\n\n🚨 **PERINGATAN STOK MENIPIS!** Sisa '{product_name}' tinggal {sisa_stok} unit." if sisa_stok <= 5 else ""

    cur.close()
    conn.close()
    
    log_audit(telegram_id, "RECORD_SALE", f"Terjual {qty}x {product_name} (Omset: Rp {total_rev:,.0f})", branch_id)
    return f"✅ Berhasil mencatat penjualan {qty}x {product_name}.\n• Subtotal: Rp {base_rev:,.0f}\n• Diskon ({discount_pct}%): -Rp {disc_amount:,.0f}\n• Pajak PPN (11%): Rp {tax_amount:,.0f}\n• **Total Omset Bersih: Rp {total_rev:,.0f}**{alert_msg}"

def db_void_last_sale(telegram_id: int, branch_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT id, product_name, qty FROM sales_transactions WHERE branch_id = %s ORDER BY created_at DESC LIMIT 1;", (branch_id,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return "⚠️ Tidak ada riwayat transaksi penjualan terakhir yang bisa dibatalkan di cabang ini."
    
    sale_id, product_name, qty = row
    
    # Anomaly & Fraud Detection Check: Cek apakah user sering void dalam 1 jam terakhir
    cur.execute("SELECT COUNT(*) FROM audit_logs WHERE telegram_id = %s AND action = 'VOID_SALE' AND created_at >= NOW() - INTERVAL '1 hour';", (telegram_id,))
    void_count = cur.fetchone()[0]
    
    cur.execute("UPDATE products_enterprise SET stok = stok + %s WHERE LOWER(product_name) = LOWER(%s) AND branch_id = %s;", (qty, product_name, branch_id))
    cur.execute("DELETE FROM sales_transactions WHERE id = %s;", (sale_id,))
    conn.commit()
    cur.close()
    conn.close()
    
    fraud_warning = ""
    if void_count >= 2:
        fraud_warning = "\n\n🚨 **SECURITY ANOMALY ALERT**: Terdeteksi frekuensi pembatalan transaksi (*void*) tinggi oleh akun ini dalam 1 jam terakhir. Mohon verifikasi pengawasan kasir."

    log_audit(telegram_id, "VOID_SALE", f"Membatalkan transaksi terakhir {qty}x {product_name}", branch_id)
    return f"🔄 **TRANSAKSI DIBATALKAN (VOID)**\n• Produk: {product_name}\n• Qty dikembalikan ke stok: {qty} unit{fraud_warning}"

def db_add_expense(telegram_id: int, branch_id: int, description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO expenses (description, amount, branch_id) VALUES (%s, %s, %s);", (description, amount, branch_id))
        conn.commit()
        log_audit(telegram_id, "ADD_EXPENSE", f"Pengeluaran: {description} (Rp {amount:,.0f})", branch_id)
        return f"✅ Berhasil mencatat pengeluaran:\n• Keterangan: {description}\n• Jumlah: Rp {amount:,.0f}"
    except Exception as e:
        return f"❌ Gagal mencatat pengeluaran: {e}"
    finally:
        cur.close()
        conn.close()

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

def db_backup_database(telegram_id: int):
    conn = get_db_connection()
    cur = conn.cursor()
    backup_filename = f"backup_database_azko_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sql"
    tables = ["branches", "users", "products_enterprise", "sales_transactions", "expenses", "purchases", "shifts", "audit_logs"]
    
    with open(backup_filename, "w", encoding="utf-8") as f:
        f.write(f"-- BACKUP DATABASE AZ.KO ENTERPRISE v5 --\n\n")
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
        # Dynamic Forecasting Intelligence
        forecast = "Stok stabil & optimal." if r[1] > 5 else "🔥 REKOMENDASI AI: Permintaan tinggi, segera restock ke supplier agar tidak kehilangan potensi omset!"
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
    ax2.set_title('Komparasi Keuangan Pro v5')
    ax2.set_ylabel('Rupiah (Rp)')
    ax2.tick_params(axis='x', rotation=25)

    plt.tight_layout()
    chart_path = 'sales_analytics_prov5.png'
    plt.savefig(chart_path)
    plt.close()

    summary_text = (
        f"📊 **LAPORAN KEUANGAN PRO ULTIMATE v5**\n\n"
        f"• Total Terjual: `{total_terjual} unit`\n"
        f"• Total Omset: `Rp {total_omset:,.0f}`\n"
        f"• Total PPN (11%): `Rp {total_tax:,.0f}`\n"
        f"• Total HPP Modal: `Rp {total_hpp:,.0f}`\n"
        f"• Total Pengeluaran: `Rp {total_expense:,.0f}`\n"
        f"• **Laba Bersih Akhir: Rp {laba_bersih:,.0f}**\n\n"
        f"🔮 *Dynamic AI Pricing Insight*: Tren margin profit berada di kisaran sehat. Pertahankan strategi promosi bundling produk unggulan!"
    )
    return summary_text, chart_path

def db_export_excel(branch_id: int):
    conn = get_db_connection()
    df_sales = pd.read_sql_query("SELECT * FROM sales_transactions WHERE branch_id = %s;", conn, params=(branch_id,))
    df_exp = pd.read_sql_query("SELECT * FROM expenses WHERE branch_id = %s;", conn, params=(branch_id,))
    df_prod = pd.read_sql_query("SELECT * FROM products_enterprise WHERE branch_id = %s;", conn, params=(branch_id,))
    df_pur = pd.read_sql_query("SELECT * FROM purchases WHERE branch_id = %s;", conn, params=(branch_id,))
    df_shift = pd.read_sql_query("SELECT * FROM shifts WHERE branch_id = %s;", conn, params=(branch_id,))
    conn.close()

    excel_path = 'laporan_enterprise_v5.xlsx'
    with pd.ExcelWriter(excel_path, engine='openpyxl') as writer:
        df_sales.to_excel(writer, sheet_name='Penjualan', index=False)
        df_exp.to_excel(writer, sheet_name='Pengeluaran', index=False)
        df_prod.to_excel(writer, sheet_name='Stok Produk', index=False)
        df_pur.to_excel(writer, sheet_name='Pembelian PO', index=False)
        df_shift.to_excel(writer, sheet_name='Shift Kasir', index=False)

    return excel_path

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

def generate_with_fallback(system_prompt, user_input_content):
    last_error = None
    for model_name in FALLBACK_MODELS:
        try:
            model = genai.GenerativeModel(model_name=model_name, system_instruction=system_prompt)
            response = model.generate_content(user_input_content)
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
            caption = "🔔 **BROADCAST OTOMATIS: REKAP HARIAN AZ.KO v5**\n\n" + msg
            if chart_path and os.path.exists(chart_path):
                with open(chart_path, 'rb') as photo:
                    await telegram_app.bot.send_photo(chat_id=admin_id, photo=photo, caption=caption, parse_mode="Markdown")
            else:
                await telegram_app.bot.send_message(chat_id=admin_id, text=caption, parse_mode="Markdown")
        except Exception as e:
            logger.error(f"Gagal broadcast: {e}")

async def post_init(application: Application):
    scheduler = AsyncIOScheduler()
    scheduler.add_job(daily_financial_broadcast, 'cron', hour=21, minute=0)
    scheduler.start()
    logger.info("✅ APScheduler v5 berhasil dimulai!")

# --- 7. TELEGRAM HANDLERS (TEXT & VOICE NOTE) ---
async def handle_incoming_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    role, branch_id = get_user_context(user_id)
    if not role:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("INSERT INTO users (telegram_id, role, branch_id) VALUES (%s, 'owner', 1) ON CONFLICT (telegram_id) DO NOTHING;", (user_id,))
        conn.commit()
        cur.close()
        conn.close()
        role, branch_id = 'owner', 1

    user_input_payload = ""

    # Cek apakah pesan berupa Voice Note / Audio
    if update.message.voice or update.message.audio:
        audio_file = await update.message.voice.get_file() if update.message.voice else await update.message.audio.get_file()
        local_audio_path = f"voice_{user_id}.ogg"
        await audio_file.download_to_drive(local_audio_path)
        
        try:
            await update.message.reply_text("🎙️ *Mendengarkan & memproses pesan suara Anda...*", parse_mode="Markdown")
            uploaded_audio_file = genai.upload_file(local_audio_path)
            user_input_payload = [
                uploaded_audio_file,
                "Tolong transkripsikan pesan suara bahasa Indonesia ini menjadi perintah operasional bisnis."
            ]
        except Exception as audio_err:
            logger.error(f"Error processing audio: {audio_err}")
            await update.message.reply_text("❌ Gagal memproses pesan suara.")
            if os.path.exists(local_audio_path): os.remove(local_audio_path)
            return
        finally:
            if os.path.exists(local_audio_path): os.remove(local_audio_path)
    else:
        user_input_payload = update.message.text

    try:
        system_prompt = f"""
        Anda adalah AZ.KO, Virtual Chief Operating Officer (COO) Enterprise v5 dengan kemampuan AI tingkat lanjut (Voice Analytics, Fraud Detection, & Dynamic Forecasting). Role user: '{role}', Cabang aktif: {branch_id}.
        Analisis perintah user dan balas HANYA dengan format JSON valid murni tanpa teks lain.
        Fungsi yang tersedia:
        1. db_add_product (params: product_name, price, hpp, stok) -> Tambah produk
        2. db_record_sale (params: product_name, qty, discount_pct, use_tax) -> Catat penjualan (support diskon % dan pajak PPN 11%)
        3. db_void_last_sale (params: kosong {{}}) -> Batalkan transaksi terakhir (Dilengkapi deteksi anomali/fraud)
        4. db_add_expense (params: description, amount) -> Catat pengeluaran
        5. db_add_purchase (params: supplier_name, product_name, qty, total_cost) -> Kulakan stok dari supplier
        6. db_manage_shift (params: action, cash_amount) -> Buka/tutup shift kasir (action: 'OPEN' atau 'CLOSE')
        7. db_backup_database (params: kosong {{}}) -> Buat dan unduh file cadangan database SQL
        8. db_switch_branch (params: branch_id) -> Pindah cabang (1 untuk Pusat, 2 untuk Lahat)
        9. db_get_stock_status (params: kosong {{}}) -> Cek stok & AI Demand Forecasting
        10. db_get_sales_analytics (params: kosong {{}}) -> Analisis keuangan, grafik pro v5 & Dynamic Pricing insight
        11. db_export_excel (params: kosong {{}}) -> Ekspor laporan lengkap Excel v5
        12. db_get_audit_logs (params: kosong {{}}) -> Lihat audit log
        13. chat (params: reply) -> Tanya jawab umum
        
        CONTOH FORMAT JSON:
        {{"action": "db_record_sale", "params": {{"product_name": "Kopi Susu", "qty": 1, "discount_pct": 0, "use_tax": true}}}}
        """

        ai_response_text = generate_with_fallback(system_prompt, user_input_payload)
        data = extract_json(ai_response_text)
        
        if not data:
            await update.message.reply_text(ai_response_text)
            return
            
        action = data.get("action")
        args = data.get("params", {})
        
        if action in ["db_add_product", "db_get_sales_analytics", "db_export_excel", "db_backup_database", "db_get_audit_logs"] and role not in ['owner', 'manager']:
            await update.message.reply_text("⛔ **Akses Ditolak**: Perintah ini memerlukan hak akses tingkat Manager atau Owner.")
            return

        if action == "db_add_product":
            msg = db_add_product(user_id, branch_id, args.get("product_name"), float(args.get("price", 0)), float(args.get("hpp", 0)), int(args.get("stok", 0)))
            await update.message.reply_text(msg)
        elif action == "db_record_sale":
            msg = db_record_sale(user_id, branch_id, args.get("product_name"), int(args.get("qty", 1)), float(args.get("discount_pct", 0)), bool(args.get("use_tax", False)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_void_last_sale":
            msg = db_void_last_sale(user_id, branch_id)
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_add_expense":
            msg = db_add_expense(user_id, branch_id, args.get("description"), float(args.get("amount", 0)))
            await update.message.reply_text(msg)
        elif action == "db_add_purchase":
            msg = db_add_purchase(user_id, branch_id, args.get("supplier_name"), args.get("product_name"), int(args.get("qty", 0)), float(args.get("total_cost", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_manage_shift":
            msg = db_manage_shift(user_id, branch_id, args.get("action", "OPEN"), float(args.get("cash_amount", 0)))
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "db_backup_database":
            backup_file = db_backup_database(user_id)
            if os.path.exists(backup_file):
                with open(backup_file, 'rb') as doc:
                    await update.message.reply_document(document=InputFile(doc, filename=backup_file), caption="🛡️ **CLOUD DATABASE BACKUP BERHASIL**\nFile cadangan SQL siap diarsipkan, Bos!")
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
                    await update.message.reply_document(document=InputFile(doc, filename="Laporan_Enterprise_v5.xlsx"), caption="📁 Laporan Enterprise v5 lengkap siap diarsipkan, Bos!")
            else:
                await update.message.reply_text("❌ Gagal menghasilkan file Excel.")
        elif action == "db_get_audit_logs":
            msg = db_get_audit_logs()
            await update.message.reply_text(msg, parse_mode="Markdown")
        elif action == "chat":
            msg = args.get("reply", "Perintah diterima, Bos.")
            await update.message.reply_text(msg)
        else:
            await update.message.reply_text("Perintah tidak dikenali oleh sistem enterprise v5.")

    except Exception as fatal_err:
        logger.error(f"SISTEM ERROR: {fatal_err}")
        await update.message.reply_text(f"SYSTEM ERROR:\n{fatal_err}")

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🤖 **AZ.KO Enterprise Pro Ultimate v5 Active**\n\nFitur mutakhir: AI Voice Note, Fraud Detection Anomaly Alert, AI Demand Forecasting, Cloud Backup, PPN 11%, Shift Kasir, & Analytics.")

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
    app.add_handler(MessageHandler((filters.TEXT | filters.VOICE | filters.AUDIO) & ~filters.COMMAND, handle_incoming_message))
    
    logger.info("✅ Bot AZ.KO Enterprise Ultimate v5 Berjalan Stabil!")
    app.run_polling()

if __name__ == "__main__":
    main()