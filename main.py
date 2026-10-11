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
from apscheduler.schedulers.background import BackgroundScheduler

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

# Database Setup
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
    conn.close()

init_db()

# Helper Access Control
def is_admin(user_id: int) -> bool:
    if not ADMIN_ID:
        return True
    return str(user_id).strip() == str(ADMIN_ID).strip()

async def check_admin_access(update: Update) -> bool:
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(
            f"🚫 **Akses Ditolak.**\n\nTelegram User ID Anda: `{user.id}` belum terdaftar di variabel Railway (`ADMIN_ID`).",
            parse_mode="Markdown"
        )
        return False
    return True

# --- LAPORAN OTOMATIS ENTERPRISE ---
def send_daily_briefing(application: Application):
    if not ADMIN_ID or not ADMIN_ID.isdigit():
        logging.warning("ADMIN_ID belum diatur atau bukan angka valid, laporan otomatis dilewati.")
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

        catalog_summary = "Belum ada data inventaris."
        if rows:
            catalog_summary = "\n".join([f"- {r[0]} ({r[1]}): Stok {r[4]} unit | Jual: Rp {r[2]:,} | Modal: Rp {r[3]:,}" for r in rows])

        alert_text = f"⚠️ **PERINGATAN STOK MENIPIS:** {', '.join(low_stock_items)}" if low_stock_items else "✅ Seluruh stok dalam batas aman."

        prompt = (
            "Bertindaklah sebagai Head of AI Enterprise untuk sistem AZ.KO. "
            f"Ringkasan Gudang:\n- Total SKU: {total_sku}\n- Total Valuasi Aset Modal: Rp {total_aset:,}\n"
            f"Detail Produk:\n{catalog_summary}\n\n"
            f"Status Stok: {alert_text}\n\n"
            "Buatkan Daily Executive Briefing tingkat korporat yang profesional."
        )

        response = client.models.generate_content(
            model='gemini-3.8-flash',
            contents=prompt
        )

        pesan_briefing = (
            f"🏢 **AZ.KO ENTERPRISE DAILY BRIEFING**\n"
            f"📅 Tanggal: {datetime.now().strftime('%d %B %Y')}\n\n"
            f"{response.text}"
        )

        asyncio.run_coroutine_threadsafe(
            application.bot.send_message(chat_id=int(ADMIN_ID), text=pesan_briefing, parse_mode="Markdown"),
            application.loop
        )
    except Exception as e:
        logging.error(f"Gagal mengirim enterprise briefing: {str(e)}")

# --- COMMAND HANDLERS ENTERPRISE ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    user = update.effective_user
    pesan = (
        f"🏢 **AZ.KO Enterprise Intelligence Agent (Back Office)**\n"
        f"Halo, {user.first_name}! Sistem ERP & Manajemen Gudang Aktif.\n\n"
        f"💡 **Cara Mudah Berinteraksi:**\n"
        f"Kamu bisa mengetik langsung dengan bahasa sehari-hari untuk mengelola gudang!\n"
        f"Contoh:\n"
        f"• *'Tambah produk Sepatu Running A1 kategori Footwear harga 350000 modal 200000 stok 15 min 5'*\n"
        f"• *'Lihat katalog gudang'* atau ketik `/catalog`\n"
        f"• *'Cek stok kritis'* atau ketik `/stock`\n"
        f"• *'Analisis pasar Sepatu Running A1'* atau ketik `/market Sepatu Running A1`"
    )
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, kategori, harga, modal, stok FROM products ORDER BY nama ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Katalog gudang enterprise masih kosong.")
        return

    total_aset = sum(r[4] * r[3] for r in rows)
    pesan = f"📊 **KATALOG ENTERPRISE & VALUASI ASET**\n💰 **Total Nilai Modal Gudang:** Rp {total_aset:,}\n\n"
    for idx, (nama, kategori, harga, modal, stok) in enumerate(rows, start=1):
        margin = ((harga - modal) / harga * 100) if harga > 0 else 0
        pesan += f"{idx}. **{nama}** *({kategori})*\n   📦 Stok: `{stok}` | 🏷️ Jual: Rp {harga:,} | 📉 Modal: Rp {modal:,} `({margin:.1f}% Margin)`\n"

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
        await update.message.reply_text("📁 Data stok kosong.")
        return

    pesan = "🔍 **AUDIT STATUS STOK GUDANG**\n\n"
    kritis_count = 0
    for nama, stok, min_stok in rows:
        if stok <= min_stok:
            kritis_count += 1
            pesan += f"🚨 **{nama}**: Stok `{stok}` (Minimum: {min_stok}) - **KRITIS!**\n"
        else:
            pesan += f"✅ **{nama}**: Stok `{stok}` (Aman)\n"

    pesan += f"\n📌 **Ringkasan:** {kritis_count} produk memerlukan restock segera."
    await update.message.reply_text(pesan, parse_mode="Markdown")

# Fungsi Tambah Produk via Command Lama (/addproduct)
async def add_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    text = " ".join(context.args)
    parts = [p.strip() for p in text.split("|")]
    
    if len(parts) < 6:
        await update.message.reply_text(
            "⚠️ **Format Salah!** Gunakan format:\n"
            "`/addproduct Nama | Kategori | HargaJual | HargaModal | StokAwal | MinStok`",
            parse_mode="Markdown"
        )
        return

    try:
        nama = parts[0].title()
        kategori = parts[1].title()
        harga = int(parts[2])
        modal = int(parts[3])
        stok = int(parts[4])
        min_stok = int(parts[5])

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO products (nama, kategori, harga, modal, stok, min_stok) VALUES (?, ?, ?, ?, ?, ?)",
            (nama, kategori, harga, modal, stok, min_stok)
        )
        conn.commit()
        conn.close()

        await update.message.reply_text(
            f"✅ **Berhasil Mendaftarkan Produk Enterprise!**\n\n🏷️ Produk: **{nama}**\n📂 Kategori: {kategori}\n💰 Jual: Rp {harga:,}\n📉 Modal: Rp {modal:,}\n📦 Stok: {stok}",
            parse_mode="Markdown"
        )
    except sqlite3.IntegrityError:
        await update.message.reply_text(f"⚠️ Produk **{parts[0]}** sudah terdaftar.")
    except ValueError:
        await update.message.reply_text("⚠️ Angka harga/stok harus valid.")

async def market_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await check_admin_access(update):
        return

    raw_query = " ".join(context.args).strip()
    if not raw_query:
        await update.message.reply_text("⚠️ Sertakan nama produk. Contoh: `/market Sepatu Running A1`", parse_mode="Markdown")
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

    await update.message.reply_text(f"🔍 *Menganalisis intelijen pasar untuk {nama_produk}...*", parse_mode="Markdown")

    prompt = (
        f"Berikan analisis pasar dan strategi bisnis ringkas untuk produk '{nama_produk}' "
        f"(Kategori: {kategori}, Harga Jual: Rp {harga_jual:,}, Harga Modal: Rp {harga_modal:,}, Margin: {margin:.1f}%, Stok Gudang: {stok}). "
        "Format 3 poin to the point."
    )

    try:
        response = client.models.generate_content(model='gemini-3.8-flash', contents=prompt)
        await update.message.reply_text(f"📊 **INTELLIGENCE REPORT**\n🏷️ **{nama_produk}**\n\n{response.text}")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error: {str(e)}")

async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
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

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['ID', 'Nama Produk', 'Kategori', 'Harga Jual', 'Harga Modal', 'Stok', 'Min Stok'])
    for row in rows:
        writer.writerow(row)

    output.seek(0)
    byte_output = io.BytesIO(output.getvalue().encode('utf-8'))
    byte_output.name = "enterprise_audit_azko.csv"

    await update.message.reply_document(document=byte_output, caption="📥 **Export Audit Selesai!**", parse_mode="Markdown")

# --- SMART NLP CHAT HANDLER (Mendukung Perintah Bahasa Sehari-hari) ---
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

        prompt = (
            "Kamu adalah Head of AI Enterprise untuk sistem gudang AZ.KO. "
            f"Katalog Gudang Saat Ini:\n{catalog_str}\n\n"
            f"Pesan Admin: {user_text}\n\n"
            "Tugasmu: Jawablah dengan profesional dan cerdas. Jika Admin ingin melihat katalog atau stok, arahkan untuk mengetik /catalog atau /stock. "
            "Jika Admin meminta menambah produk lewat kalimat bebas, berikan format SQL/perintah yang jelas atau bantu catat informasinya."
        )

        response = await asyncio.wait_for(
            asyncio.to_thread(
                client.models.generate_content,
                model='gemini-3.8-flash',
                contents=prompt
            ),
            timeout=45.0
        )
        await update.message.reply_text(response.text)
    except Exception as e:
        logging.error(f"Error AI Chat: {str(e)}")
        await update.message.reply_text(f"⚠️ Error: {str(e)}")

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
    app.add_handler(CommandHandler("addproduct", add_product))
    app.add_handler(CommandHandler("market", market_report))
    app.add_handler(CommandHandler("export", export_csv))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🏢 AZ.KO Enterprise Agent Running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()