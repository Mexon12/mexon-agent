import os
import sqlite3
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

def db_update_product(nama: str, harga_baru: int = None, modal_baru: int = None, kategori_baru: str = None) -> str:
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM products WHERE nama = ?", (nama.title(),))
        if not cursor.fetchone():
            conn.close()
            return f"Produk '{nama}' tidak ditemukan di database."

        updates = []
        params = []
        if harga_baru is not None:
            updates.append("harga = ?")
            params.append(harga_baru)
        if modal_baru is not None:
            updates.append("modal = ?")
            params.append(modal_baru)
        if kategori_baru is not None:
            updates.append("kategori = ?")
            params.append(kategori_baru.title())

        if not updates:
            conn.close()
            return "Tidak ada data yang diubah."

        query = f"UPDATE products SET {', '.join(updates)} WHERE nama = ?"
        params.append(nama.title())
        cursor.execute(query, tuple(params))
        conn.commit()
        conn.close()
        return f"Berhasil memperbarui data produk '{nama}'!"
    except Exception as e:
        return f"Error update: {str(e)}"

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
        "🔐 **Daftar Perintah Operasional:**\n"
        "• `/catalog` - Lihat ringkasan inventaris & total valuasi\n"
        "• `/stock` - Audit stok gudang & peringatan barang menipis\n"
        "• `/updateprice Nama | HargaBaru` - Ubah harga jual produk\n"
        "• `/market <nama>` - Analisis intelijen pasar & margin produk\n"
        "• `/export` - Unduh laporan audit database lengkap (.xlsx)\n\n"
        "💬 *Atau ngobrol santai untuk mengubah harga, kategori, atau stok secara otomatis!*",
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

async def update_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    text = " ".join(context.args)
    if "|" not in text:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/updateprice Nama Produk | Harga Baru`", parse_mode="Markdown")
        return

    try:
        parts = text.split("|")
        nama = parts[0].strip()
        harga_baru = int(parts[1].strip())
        res = db_update_product(nama=nama, harga_baru=harga_baru)
        await update.message.reply_text(f"✏️ {res}", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ Harga harus berupa angka valid.")

async def market_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    raw_query = " ".join(context.args).strip()
    if not raw_query:
        await update.message.reply_text("⚠️ Sertakan nama produk. Contoh: `/market Kemeja Flanel`", parse_mode="Markdown")
        return

    clean_query = f"%{raw_query.replace(' ', '')}%"
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, kategori, harga, modal, stok FROM products WHERE REPLACE(LOWER(nama), ' ', '') LIKE LOWER(?)", (clean_query,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        await update.message.reply_text(f"❌ Produk **'{raw_query}'** tidak ditemukan di database.")
        return

    nama_produk, kategori, harga_jual, harga_modal, stok = row
    margin = ((harga_jual - harga_modal) / harga_jual * 100) if harga_jual > 0 else 0

    await update.message.reply_text(f"🔍 *Menganalisis intelijen pasar & margin untuk {nama_produk}...*", parse_mode="Markdown")

    prompt = (
        f"Berikan analisis pasar dan strategi bisnis ringkas untuk produk '{nama_produk}' "
        f"(Kategori: {kategori}, Harga Jual: Rp {harga_jual:,}, Harga Modal: Rp {harga_modal:,}, Margin: {margin:.1f}%, Stok Gudang: {stok}). "
        "Format 3 poin to the point: 1. Estimasi Daya Saing Pasar, 2. Evaluasi Margin Keuntungan, 3. Rekomendasi Strategis."
    )

    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client.models.generate_content,
                model='gemini-2.5-flash',
                contents=prompt
            ),
            timeout=45.0
        )
        pesan_laporan = (
            f"📊 **ENTERPRISE INTELLIGENCE REPORT**\n"
            f"🏷️ Produk: **{nama_produk}** *({kategori})*\n"
            f"💰 Jual: Rp {harga_jual:,} | Modal: Rp {harga_modal:,} `({margin:.1f}% Margin)`\n"
            f"📦 Stok Tersedia: {stok} unit\n\n"
            f"🧠 **Analisis AI:**\n{response.text}"
        )
        await update.message.reply_text(pesan_laporan)
    except Exception as e:
        await update.message.reply_text(f"⚠️ Gagal mendapatkan analisis: {str(e)}")

async def export_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT id, nama, kategori, harga, modal, stok, min_stok FROM products ORDER BY id ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Database kosong.")
        return

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Katalog AZ.KO"
    ws.append(['ID', 'Nama Produk', 'Kategori', 'Harga Jual (IDR)', 'Harga Modal (IDR)', 'Stok', 'Minimum Stok'])
    for row in rows:
        ws.append(row)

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

        my_tools = [db_add_product, db_restock_product, db_outbound_product, db_update_product]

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
                elif name == "db_update_product":
                    result_msg = db_update_product(**args)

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
    app.add_handler(CommandHandler("updateprice", update_price))
    app.add_handler(CommandHandler("market", market_report))
    app.add_handler(CommandHandler("export", export_excel))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🏢 AZ.KO Enterprise Agent with Update Functionality Running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()