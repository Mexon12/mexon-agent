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

# Database Setup (Menggunakan folder volume permanen /data di Railway)
DB_NAME = "/data/azko_intelligence.db"

def init_db():
    os.makedirs(os.path.dirname(DB_NAME), exist_ok=True)
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT UNIQUE NOT NULL,
            harga INTEGER NOT NULL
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

# --- FUNGSI KIRIM LAPORAN OTOMATIS (PROACTIVE BRIEFING) ---
def send_daily_briefing(application: Application):
    """Fungsi yang dipanggil otomatis setiap jam 08:00 pagi"""
    if not ADMIN_ID or not ADMIN_ID.isdigit():
        logging.warning("ADMIN_ID belum diatur atau bukan angka valid, laporan otomatis dilewati.")
        return

    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT nama, harga FROM products ORDER BY nama ASC")
        rows = cursor.fetchall()
        conn.close()

        total_produk = len(rows)
        catalog_str = "Katalog produk kosong."
        if rows:
            catalog_str = "\n".join([f"- {nama}: Rp {harga:,}" for nama, harga in rows])

        prompt = (
            "Bertindaklah sebagai Head of AI untuk sistem AZ.KO. "
            f"Berikut adalah inventaris saat ini ({total_produk} produk):\n{catalog_str}\n\n"
            "Buatkan Daily Executive Briefing (Ringkasan Eksekutif Harian) yang profesional, "
            "memberikan evaluasi operasional singkat, dan menyemangati hari kerja. Buat padat dan ringkas."
        )

        response = client.models.generate_content(
            model='gemini-3.8-flash',
            contents=prompt
        )

        pesan_briefing = (
            f"🌅 **AZ.KO DAILY EXECUTIVE BRIEFING**\n"
            f"📅 Tanggal: {datetime.now().strftime('%d %B %Y')}\n\n"
            f"{response.text}"
        )

        # Menjalankan pengiriman pesan asinkron di latar belakang scheduler
        asyncio.run_coroutine_threadsafe(
            application.bot.send_message(chat_id=int(ADMIN_ID), text=pesan_briefing, parse_mode="Markdown"),
            application.loop
        )
        logging.info("Daily briefing berhasil dikirim ke Admin.")

    except Exception as e:
        logging.error(f"Gagal mengirim daily briefing: {str(e)}")

# --- COMMAND HANDLERS ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(f"🚫 Akses ditolak. Telegram User ID Anda ({user.id}) belum terdaftar sebagai Admin.")
        return

    pesan = (
        f"🤖 **AZ.KO Back Office Intelligence Agent**\n"
        f"Halo, {user.first_name}! Sesi Back Office aktif.\n\n"
        f"🔐 **Daftar Perintah Operasional:**\n"
        f"• `/catalog` - Lihat daftar inventaris produk\n"
        f"• `/market <nama>` - Analisis intelijen pasar & perbandingan harga\n"
        f"• `/addproduct Nama | Harga` - Tambah produk baru\n"
        f"• `/updateprice Nama | Harga` - Ubah harga produk\n"
        f"• `/deleteproduct Nama` - Hapus produk\n"
        f"• `/export` - Unduh laporan database produk (.csv)\n\n"
        f"💬 *Tips:* Kirim pesan teks bebas untuk berdiskusi operasional dengan Asisten AI."
    )
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, harga FROM products ORDER BY nama ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Katalog produk internal masih kosong.")
        return

    pesan = "📊 **KATALOG INVENTARIS AZ.KO (BACK OFFICE)**\n\n"
    for idx, (nama, harga) in enumerate(rows, start=1):
        pesan += f"{idx}. **{nama}** — Rp {harga:,}\n"

    await update.message.reply_text(pesan, parse_mode="Markdown")

async def add_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    text = " ".join(context.args)
    if "|" not in text:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/addproduct Nama Produk | Harga`", parse_mode="Markdown")
        return

    try:
        parts = text.split("|")
        nama = parts[0].strip().title()
        harga = int(parts[1].strip())

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO products (nama, harga) VALUES (?, ?)", (nama, harga))
        conn.commit()
        conn.close()

        await update.message.reply_text(f"✅ **Berhasil menambahkan produk!**\n\n🏷️ Produk: **{nama}**\n💰 Harga: **Rp {harga:,}**", parse_mode="Markdown")
    except sqlite3.IntegrityError:
        await update.message.reply_text(f"⚠️ Produk tersebut sudah terdaftar di database.", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ Harga harus berupa angka valid.")

async def update_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    text = " ".join(context.args)
    if "|" not in text:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/updateprice Nama Produk | Harga Baru`", parse_mode="Markdown")
        return

    try:
        parts = text.split("|")
        nama = parts[0].strip().title()
        harga = int(parts[1].strip())

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("UPDATE products SET harga = ? WHERE nama = ?", (harga, nama))
        updated = cursor.rowcount
        conn.commit()
        conn.close()

        if updated > 0:
            await update.message.reply_text(f"✏️ Harga produk **{nama}** berhasil diperbarui menjadi **Rp {harga:,}**!", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan di database.")
    except ValueError:
        await update.message.reply_text("⚠️ Harga harus berupa angka valid.")

async def delete_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    nama = " ".join(context.args).strip().title()
    if not nama:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/deleteproduct Nama Produk`", parse_mode="Markdown")
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM products WHERE nama = ?", (nama,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()

    if deleted > 0:
        await update.message.reply_text(f"🗑️ Produk **{nama}** berhasil dihapus dari database.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan.")

async def market_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    raw_query = " ".join(context.args).strip()
    if not raw_query:
        await update.message.reply_text("⚠️ Harap sertakan nama produk. Contoh: `/market Kipas Angin`", parse_mode="Markdown")
        return

    clean_query = f"%{raw_query.replace(' ', '')}%"

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, harga FROM products WHERE REPLACE(LOWER(nama), ' ', '') LIKE LOWER(?)", (clean_query,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        await update.message.reply_text(f"❌ Produk dengan kata kunci **'{raw_query}'** tidak ditemukan di katalog internal.", parse_mode="Markdown")
        return

    nama_produk, harga_perusahaan = row
    
    await update.message.reply_text(f"🔍 *Menganalisis pasar dan komparasi harga untuk {nama_produk}...*", parse_mode="Markdown")

    prompt = (
        f"Berikan analisis pasar ringkas untuk produk '{nama_produk}' (Harga internal: Rp {harga_perusahaan:,}). "
        f"Format jawaban padat dan to the point dalam 3 poin singkat: "
        f"1. Estimasi Harga Pasaran, "
        f"2. Posisioning Daya Saing, "
        f"3. Rekomendasi Strategis Singkat. "
        f"Jangan terlalu panjang."
    )

    try:
        response = await asyncio.wait_for(
            asyncio.to_thread(
                client.models.generate_content,
                model='gemini-3.8-flash',
                contents=prompt
            ),
            timeout=45.0
        )
        pesan_laporan = (
            f"📊 **PRODUCT INTELLIGENCE REPORT**\n"
            f"🏷️ Produk: **{nama_produk}**\n"
            f"💰 Harga Perusahaan: **Rp {harga_perusahaan:,}**\n\n"
            f"🧠 **Analisis AI:**\n{response.text}"
        )
        await update.message.reply_text(pesan_laporan)
    except asyncio.TimeoutError:
        await update.message.reply_text("⚠️ Waktu habis: Server Gemini sedang sibuk. Coba ketik ulang perintah `/market` beberapa saat lagi.")
    except Exception as e:
        error_msg = str(e)
        logging.error(f"Error Market Report: {error_msg}")
        await update.message.reply_text(f"⚠️ Gagal mendapatkan analisis: {error_msg}")

async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT id, nama, harga FROM products ORDER BY id ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Tidak ada data di database untuk diexport.")
        return

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['ID', 'Nama Produk', 'Harga (IDR)'])
    for row in rows:
        writer.writerow(row)

    output.seek(0)
    byte_output = io.BytesIO(output.getvalue().encode('utf-8'))
    byte_output.name = "katalog_azko_products.csv"

    await update.message.reply_document(
        document=byte_output,
        caption="📥 **Export Database Inventaris AZ.KO Berhasil!**",
        parse_mode="Markdown"
    )

async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(f"🚫 Akses ditolak. User ID Anda: {user.id}")
        return

    user_text = update.message.text
    if not client:
        await update.message.reply_text("⚠️ Klien Gemini belum dikonfigurasi di variabel GEMINI_API_KEY.")
        return

    try:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT nama, harga FROM products ORDER BY nama ASC")
        rows = cursor.fetchall()
        conn.close()

        catalog_str = "Katalog produk masih kosong."
        if rows:
            catalog_str = "\n".join([f"- {nama}: Rp {harga:,}" for nama, harga in rows])

        prompt = (
            "Kamu adalah Asisten AI Back Office internal sistem AZ.KO. "
            f"Katalog produk:\n{catalog_str}\n\n"
            f"Pesan Admin: {user_text}"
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
    except asyncio.TimeoutError:
        await update.message.reply_text("⚠️ Waktu habis: Server AI sedang sibuk merespons.")
    except Exception as e:
        error_msg = str(e)
        logging.error(f"Error AI Chat: {error_msg}")
        await update.message.reply_text(f"⚠️ Error Sistem: {error_msg}")

def main():
    if not TELEGRAM_BOT_TOKEN:
        print("❌ TELEGRAM_BOT_TOKEN tidak ditemukan di .env")
        return

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # Inisialisasi BackgroundScheduler agar berjalan mulus tanpa error event loop
    scheduler = BackgroundScheduler(timezone="Asia/Jakarta")
    scheduler.add_job(send_daily_briefing, 'cron', hour=8, minute=0, args=[app])
    scheduler.start()

    # Daftarkan Command Handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("catalog", catalog))
    app.add_handler(CommandHandler("addproduct", add_product))
    app.add_handler(CommandHandler("updateprice", update_price))
    app.add_handler(CommandHandler("deleteproduct", delete_product))
    app.add_handler(CommandHandler("market", market_report))
    app.add_handler(CommandHandler("export", export_csv))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🤖 AZ.KO Back Office Intelligence Agent Running with Background Scheduler...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()