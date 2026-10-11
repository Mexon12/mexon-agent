import os
import sqlite3
import csv
import io
import asyncio
import logging
from datetime import datetime
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from google import genai
from google.genai import types
from apscheduler.schedulers.background import BackgroundScheduler
import openpyxl

# Setup Logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

# Load Environment Variables
load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID = os.getenv("ADMIN_ID", "").strip()

# Setup Gemini AI Client
if GEMINI_API_KEY:
    client = genai.Client(api_key=GEMINI_API_KEY)
else:
    client = None

# Database Setup dengan Skema Enterprise Lengkap
DB_NAME = "/data/azko_intelligence.db"

def init_db():
    os.makedirs(os.path.dirname(DB_NAME), exist_ok=True)
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT UNIQUE NOT NULL,
            kategori TEXT DEFAULT 'Umum',
            harga INTEGER NOT NULL,
            modal INTEGER DEFAULT 0,
            stok INTEGER DEFAULT 0,
            min_stok INTEGER DEFAULT 5
        )
    ''')
    conn.commit()

    columns_to_add = {
        "kategori": "TEXT DEFAULT 'Umum'",
        "modal": "INTEGER DEFAULT 0",
        "stok": "INTEGER DEFAULT 0",
        "min_stok": "INTEGER DEFAULT 5"
    }

    cursor.execute("PRAGMA table_info(products)")
    existing_columns = [col[1] for col in cursor.fetchall()]

    for col_name, col_type in columns_to_add.items():
        if col_name not in existing_columns:
            try:
                cursor.execute(f"ALTER TABLE products ADD COLUMN {col_name} {col_type}")
                conn.commit()
            except Exception as e:
                logging.error(f"Gagal tambah kolom {col_name}: {e}")
    conn.close()

init_db()

def is_admin(user_id: int) -> bool:
    if not ADMIN_ID:
        return True
    return str(user_id).strip() == str(ADMIN_ID).strip()

async def check_admin_access(update: Update) -> bool:
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(
            f"🚫 **Akses Ditolak.** Telegram User ID Anda: `{user.id}` belum terdaftar.",
            parse_mode="Markdown"
        )
        return False
    return True

# --- PYTHON FUNCTIONS UNTUK TOOL CALLING ---
def db_add_product(nama: str, kategori: str, harga: int, modal: int, stok: int, min_stok: int) -> str:
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO products (nama, kategori, harga, modal, stok, min_stok) VALUES (?, ?, ?, ?, ?, ?)",
            (nama.title(), kategori.title(), harga, modal, stok, min_stok)
        )
        conn.commit()
        conn.close()
        return f"Berhasil mendaftarkan produk {nama} ({kategori}) dengan harga Rp {harga:,} dan stok {stok} unit."
    except sqlite3.IntegrityError:
        return f"Gagal: Produk {nama} sudah terdaftar di database."
    except Exception as e:
        return f"Error database: {str(e)}"

def db_restock_product(nama: str, jumlah: int) -> str:
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("UPDATE products SET stok = stok + ? WHERE nama = ?", (jumlah, nama.title()))
        updated = cursor.rowcount
        cursor.execute("SELECT stok FROM products WHERE nama = ?", (nama.title(),))
        row = cursor.fetchone()
        conn.commit()
        conn.close()
        if updated > 0:
            return f"Berhasil restock {nama} sebanyak {jumlah} unit. Total stok saat ini: {row[0]} unit."
        return f"Produk {nama} tidak ditemukan di database."
    except Exception as e:
        return f"Error: {str(e)}"

def db_outbound_product(nama: str, jumlah: int) -> str:
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT stok FROM products WHERE nama = ?", (nama.title(),))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return f"Produk {nama} tidak ditemukan."
        stok_sekarang = row[0]
        if stok_sekarang < jumlah:
            conn.close()
            return f"Stok tidak cukup! Stok {nama} hanya tersisa {stok_sekarang} unit."
        cursor.execute("UPDATE products SET stok = stok - ? WHERE nama = ?", (jumlah, nama.title()))
        conn.commit()
        conn.close()
        return f"Berhasil mencatat barang keluar {nama} sebanyak {jumlah} unit. Sisa stok: {stok_sekarang - jumlah} unit."
    except Exception as e:
        return f"Error: {str(e)}"

# --- LAPORAN OTOMATIS ENTERPRISE ---
def send_daily_briefing(application: Application):
    if not ADMIN_ID or not ADMIN_ID.isdigit():
        return
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT nama, kategori, harga, modal, stok, min_stok FROM products ORDER BY nama ASC")
        rows = cursor.fetchall()
        conn.close()

        total_sku = len(rows)
        total_aset = sum(r[4] * r[3] for r in rows)
        low_stock_items = [r[0] for r in rows if r[4] <= r[5]]
        catalog_summary = "\n".join([f"- {r[0]} ({r[1]}): Stok {r[4]} | Jual: Rp {r[2]:,}" for r in rows]) if rows else "Kosong"
        alert_text = f"⚠️ **Stok Kritis:** {', '.join(low_stock_items)}" if low_stock_items else "✅ Aman"

        prompt = f"Buatkan Daily Briefing korporat singkat berdasarkan gudang ini:\nSKU: {total_sku}\nAset: Rp {total_aset:,}\n{catalog_summary}\n{alert_text}"
        response = client.models.generate_content(model='gemini-2.5-flash', contents=prompt)

        asyncio.run_coroutine_threadsafe(
            application.bot.send_message(chat_id=int(ADMIN_ID), text=f"🏢 **ENTERPRISE DAILY BRIEFING**\n\n{response.text}", parse_mode="Markdown"),
            application.loop
        )
    except Exception as e:
        logging.error(f"Briefing error: {e}")

# --- COMMAND HANDLERS ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return
    await update.message.reply_text(
        "🏢 **AZ.KO Enterprise Intelligence Agent Aktif**\n\n"
        "💬 *Silakan mengobrol santai untuk mengelola gudang atau gunakan perintah:* `/catalog`, `/stock`, `/export`",
        parse_mode="Markdown"
    )

async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, kategori, harga, modal, stok FROM products ORDER BY nama ASC")
    rows = cursor.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("📁 Katalog kosong.")
        return
    total_aset = sum(r[4] * r[3] for r in rows)
    pesan = f"📊 **KATALOG & VALUASI ASET**\n💰 **Total Modal:** Rp {total_aset:,}\n\n"
    for idx, (nama, kat, jual, modal, stok) in enumerate(rows, start=1):
        margin = ((jual - modal) / jual * 100) if jual > 0 else 0
        pesan += f"{idx}. **{nama}** *({kat})*\n   📦 Stok: `{stok}` | Jual: Rp {jual:,} | Modal: Rp {modal:,} `({margin:.1f}%)`\n"
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def stock_audit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, stok, min_stok FROM products ORDER BY stok ASC")
    rows = cursor.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("📁 Stok kosong.")
        return
    pesan = "🔍 **AUDIT STOK GUDANG**\n\n"
    for nama, stok, min_stok in rows:
        if stok <= min_stok:
            pesan += f"🚨 **{nama}**: Stok `{stok}` (Min: {min_stok}) - **KRITIS!**\n"
        else:
            pesan += f"✅ **{nama}**: Stok `{stok}` (Aman)\n"
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def export_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT id, nama, kategori, harga, modal, stok, min_stok FROM products ORDER BY id ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Database kosong, belum ada data untuk diexport.")
        return

    # Membuat file Excel (.xlsx) menggunakan openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Katalog AZ.KO"

    # Header Kolom
    headers = ['ID', 'Nama Produk', 'Kategori', 'Harga Jual (IDR)', 'Harga Modal (IDR)', 'Stok', 'Minimum Stok']
    ws.append(headers)

    # Masukkan Data Baris
    for row in rows:
        ws.append(row)

    # Simpan ke buffer memori bytes
    excel_buffer = io.BytesIO()
    wb.save(excel_buffer)
    excel_buffer.seek(0)
    excel_buffer.name = "enterprise_audit_azko.xlsx"

    await update.message.reply_document(
        document=excel_buffer,
        caption="📥 **Export Database ke Excel (.xlsx) Berhasil!**",
        parse_mode="Markdown"
    )

# --- SMART NLP CHAT HANDLER DENGAN FUNCTION CALLING ---
async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    user_text = update.message.text
    if not client:
        await update.message.reply_text("⚠️ Gemini API belum dikonfigurasi.")
        return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT nama, kategori, harga, modal, stok FROM products ORDER BY nama ASC")
        rows = cursor.fetchall()
        conn.close()

        catalog_str = "Katalog kosong."
        if rows:
            catalog_str = "\n".join([f"- {r[0]} ({r[1]}): Stok {r[4]} | Jual: Rp {r[2]:,} | Modal: Rp {r[3]:,}" for r in rows])

        my_tools = [db_add_product, db_restock_product, db_outbound_product]

        prompt = (
            "Kamu adalah Asisten AI Enterprise Back Office sistem AZ.KO yang bertindak cerdas seperti karyawan profesional. "
            f"Katalog Gudang Saat Ini:\n{catalog_str}\n\n"
            f"Pesan Admin: {user_text}"
        )

        response = await asyncio.wait_for(
            asyncio.to_thread(
                client.models.generate_content,
                model='gemini-2.5-flash',
                contents=prompt,
                config=types.GenerateContentConfig(
                    tools=my_tools,
                    temperature=0.3
                )
            ),
            timeout=60.0
        )

        if response.function_calls:
            for function_call in response.function_calls:
                name = function_call.name
                args = function_call.args
                
                result_msg = ""
                if name == "db_add_product":
                    result_msg = db_add_product(**args)
                elif name == "db_restock_product":
                    result_msg = db_restock_product(**args)
                elif name == "db_outbound_product":
                    result_msg = db_outbound_product(**args)

                await update.message.reply_text(f"⚡ **Aksi Eksekusi Otomatis ERP:**\n{result_msg}", parse_mode="Markdown")
                return

        if response.text:
            await update.message.reply_text(response.text)
        else:
            await update.message.reply_text("Perintah diterima, namun tidak ada tindakan database yang dipicu.")

    except asyncio.TimeoutError:
        await update.message.reply_text("⚠️ Waktu habis: Server AI sibuk merespons. Silakan coba kirim ulang pesan Anda.")
    except Exception as e:
        logging.error(f"Error AI Chat: {str(e)}")
        await update.message.reply_text(f"⚠️ Error Sistem: {str(e)}")

def main():
    if not TELEGRAM_BOT_TOKEN:
        print("❌ TELEGRAM_BOT_TOKEN tidak ditemukan")
        return

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    scheduler = BackgroundScheduler(timezone="Asia/Jakarta")
    scheduler.add_job(send_daily_briefing, 'cron', hour=8, minute=0, args=[app])
    scheduler.start()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("catalog", catalog))
    app.add_handler(CommandHandler("stock", stock_audit))
    app.add_handler(CommandHandler("export", export_excel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🏢 AZ.KO Enterprise Agent with Excel Export Running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()