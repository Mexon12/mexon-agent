import os
import sqlite3
import csv
import io
import asyncio
import logging
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
import google.generativeai as genai

# Setup Logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)

# Load Environment Variables
load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_ID = os.getenv("ADMIN_ID")

# Setup Gemini AI dengan Google Search Grounding (Otonom mereset web secara live)
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    # Mengaktifkan tools google_search agar AI bisa mencari harga kompetitor secara mandiri
    model = genai.GenerativeModel(
        model_name='gemini-3.8-flash',
        tools='google_search'
    )
else:
    model = None

# Database Setup
DB_NAME = "azko_intelligence.db"

def init_db():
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

# Helper Access Control (Strict Admin Only)
def is_admin(user_id: int) -> bool:
    if not ADMIN_ID:
        return True
    return str(user_id) == str(ADMIN_ID)

# --- COMMAND HANDLERS (EXCLUSIVELY BACK OFFICE / ADMIN) ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("🚫 Akses ditolak. Bot ini khusus untuk Back Office internal AZ.KO.")
        return

    pesan = (
        f"🤖 **AZ.KO Autonomous Intelligence Agent**\n"
        f"Halo, {user.first_name}! Sistem otonom siap beroperasi.\n\n"
        f"🔐 **Daftar Perintah Operasional:**\n"
        f"• `/catalog` - Lihat daftar inventaris produk\n"
        f"• `/market <nama>` - Analisis intelijen pasar & kompetitor otomatis\n"
        f"• `/addproduct Nama | Harga` - Tambah produk baru\n"
        f"• `/updateprice Nama | Harga` - Ubah harga produk\n"
        f"• `/deleteproduct Nama` - Hapus produk\n"
        f"• `/export` - Unduh laporan database produk (.csv)\n\n"
        f"💬 *Tips:* Ketik pesan bebas (misal: 'Tolong analisis harga Kipas Angin dibanding kompetitor online'). AI akan meriset web secara mandiri."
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
        nama, harga_str = text.split("|")
        nama = nama.strip().title()
        harga = int(harga_str.strip())

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("INSERT INTO products (nama, harga) VALUES (?, ?)", (nama, harga))
        conn.commit()
        conn.close()

        await update.message.reply_text(f"✅ **Berhasil menambahkan produk!**\n\n🏷️ Produk: **{nama}**\n💰 Harga: **Rp {harga:,}**", parse_mode="Markdown")
    except sqlite3.IntegrityError:
        await update.message.reply_text(f"⚠️ Produk **{nama}** sudah terdaftar di database.", parse_mode="Markdown")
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
        nama, harga_str = text.split("|")
        nama = nama.strip().title()
        harga = int(harga_str.strip())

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

    nama_produk = " ".join(context.args).strip().title()
    if not nama_produk:
        await update.message.reply_text("⚠️ Harap sertakan nama produk. Contoh: `/market Kipas Angin`", parse_mode="Markdown")
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT harga FROM products WHERE nama = ?", (nama_produk,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        await update.message.reply_text(f"❌ Produk **{nama_produk}** tidak ditemukan di katalog internal.", parse_mode="Markdown")
        return

    harga_perusahaan = row[0]
    
    await update.message.reply_text(f"🔍 *Agent sedang meriset harga kompetitor secara otonom di internet untuk {nama_produk}...*", parse_mode="Markdown")

    # Prompt instruksi otonom dengan pencarian live web
    prompt = (
        f"Bertindaklah sebagai Autonomous Product Intelligence Agent untuk AZ.KO. "
        f"Lakukan pencarian web secara live untuk mengetahui kisaran harga pasaran/kompetitor terkini untuk produk '{nama_produk}'. "
        f"Harga internal perusahaan saat ini adalah Rp {harga_perusahaan:,}. "
        f"Bandingkan harga perusahaan dengan harga kompetitor di pasaran secara obyektif, lalu berikan laporan mendalam mencakup: "
        f"1. Rata-rata Harga Kompetitor di Pasaran, "
        f"2. Analisis Daya Saing & Margin, "
        f"3. Rekomendasi Keputusan Strategis (apakah harga internal perlu disesuaikan atau dipertahankan). "
        f"PENTING: Jangan gunakan format Markdown yang rumit."
    )

    try:
        response = model.generate_content(prompt)
        pesan_laporan = (
            f"📊 **AUTONOMOUS COMPETITOR INTELLIGENCE REPORT**\n"
            f"🏷️ Produk: **{nama_produk}**\n"
            f"💰 Harga Perusahaan: **Rp {harga_perusahaan:,}**\n\n"
            f"🧠 **Analisis Otonom AI & Riset Pasar Live:**\n{response.text}"
        )
        await update.message.reply_text(pesan_laporan)
    except Exception as e:
        error_msg = str(e)
        logging.error(f"Error Market Report: {error_msg}")
        await update.message.reply_text(f"⚠️ Gagal melakukan analisis otonom: {error_msg}")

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

# --- HANDLER CHAT BEBAS OTONOM ---
async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    user_text = update.message.text
    if not model:
        await update.message.reply_text("⚠️ Model Gemini belum dikonfigurasi.")
        return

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
        "Kamu adalah Autonomous Back Office Intelligence Agent untuk sistem AZ.KO. "
        "User adalah Admin internal. Gunakan kapabilitas pencarian web secara otonom jika diperlukan untuk meriset tren pasar atau kompetitor. "
        f"Berikut data inventaris internal saat ini:\n{catalog_str}\n\n"
        "Bantu Admin menganalisis, meriset, atau mengelola inventaris secara profesional dan mandiri. "
        "PENTING: Jangan gunakan format Markdown yang rumit.\n\n"
        f"Pesan Admin: {user_text}"
    )

    try:
        response = model.generate_content(prompt)
        await update.message.reply_text(response.text)
    except Exception as e:
        error_msg = str(e)
        logging.error(f"Error AI Chat: {error_msg}")
        await update.message.reply_text(f"⚠️ Terkendala AI: {error_msg}")

def main():
    if not TELEGRAM_BOT_TOKEN:
        print("❌ TELEGRAM_BOT_TOKEN tidak ditemukan di .env")
        return

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # Register Command Handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("catalog", catalog))
    app.add_handler(CommandHandler("addproduct", add_product))
    app.add_handler(CommandHandler("updateprice", update_price))
    app.add_handler(CommandHandler("deleteproduct", delete_product))
    app.add_handler(CommandHandler("market", market_report))
    app.add_handler(CommandHandler("export", export_csv))

    # Register Message Handler
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🤖 AZ.KO Autonomous Back Office Intelligence Agent Running...")
    app.run_polling()

if __name__ == '__main__':
    main()