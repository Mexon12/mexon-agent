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

# Setup Gemini AI (Menggunakan gemini-3.8-flash)
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel('gemini-3.8-flash')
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

# Helper Access Control
def is_admin(user_id: int) -> bool:
    if not ADMIN_ID:
        return True
    return str(user_id) == str(ADMIN_ID)

# --- COMMAND HANDLERS ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    admin_status = "👑 **Admin (Akses Penuh)**" if is_admin(user.id) else "👤 **Pengguna Umum (Mode Baca)**"
    
    pesan = (
        f"🤖 **AZ.KO Product Intelligence Agent**\n"
        f"Halo, {user.first_name}!\n"
        f"Status Akses: {admin_status}\n\n"
        f"📌 **Perintah Publik:**\n"
        f"• `/catalog` - Lihat daftar inventaris produk\n"
        f"• `/market <nama>` - Analisis intelijen pasar AI\n\n"
        f"🔐 **Perintah Admin:**\n"
        f"• `/addproduct Nama | Harga` - Tambah produk baru\n"
        f"• `/updateprice Nama | Harga` - Ubah harga produk\n"
        f"• `/deleteproduct Nama` - Hapus produk\n"
        f"• `/export` - Unduh laporan database produk (.csv)\n\n"
        f"💬 *Tips:* Kamu bisa langsung kirim pesan teks bebas untuk berdiskusi dengan Asisten Back Office AI!"
    )
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, harga FROM products ORDER BY nama ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        await update.message.reply_text("📁 Katalog produk masih kosong.")
        return

    pesan = "📊 **KATALOG PRODUK AZ.KO**\n\n"
    for idx, (nama, harga) in enumerate(rows, start=1):
        pesan += f"{idx}. **{nama}** — Rp {harga:,}\n"

    await update.message.reply_text(pesan, parse_mode="Markdown")

async def add_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Perintah ini hanya untuk Admin.")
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
        await update.message.reply_text(f"⚠️ Produk **{nama}** sudah ada di database.", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ Harga harus berupa angka valid.")

async def update_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Perintah ini hanya untuk Admin.")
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
        await update.message.reply_text("🚫 Perintah ini hanya untuk Admin.")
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
    nama_produk = " ".join(context.args).strip().title()
    if not nama_produk:
        await update.message.reply_text("⚠️ Harap sertakan nama produk. Contoh: `/market Bulbasaur`", parse_mode="Markdown")
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT harga FROM products WHERE nama = ?", (nama_produk,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        await update.message.reply_text(f"❌ Produk **{nama_produk}** tidak ditemukan di katalog.", parse_mode="Markdown")
        return

    harga = row[0]
    prompt = f"Berikan analisis ringkas intelijen pasar untuk produk '{nama_produk}' seharga Rp {harga:,}. Sertakan: 1. Daya Saing, 2. Potensi Pasar, 3. Strategi Ringkas."

    await update.message.reply_text(f"🔍 *Menganalisis pasar untuk {nama_produk}...*", parse_mode="Markdown")

    try:
        response = model.generate_content(prompt)
        analisis = response.text
    except Exception as e:
        analisis = f"Gagal mendapatkan analisis AI: {e}"

    pesan_laporan = (
        f"📊 **PRODUCT INTELLIGENCE REPORT**\n"
        f"🏷️ Produk: **{nama_produk}**\n"
        f"💰 Harga: **Rp {harga:,}**\n\n"
        f"🧠 **Analisis AI Gemini:**\n{analisis}"
    )
    await update.message.reply_text(pesan_laporan, parse_mode="Markdown")

async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Perintah ini hanya untuk Admin.")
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

# --- HANDLER CHAT BEBAS (ASISTEN BACK OFFICE / ADMIN INTERNAL) ---
async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    if not model:
        await update.message.reply_text("⚠️ Model Gemini belum dikonfigurasi.")
        return

    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")

    # Ambil data produk dari database agar AI tahu isi katalog operasional
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("SELECT nama, harga FROM products ORDER BY nama ASC")
    rows = cursor.fetchall()
    conn.close()

    catalog_str = "Katalog produk masih kosong."
    if rows:
        catalog_str = "\n".join([f"- {nama}: Rp {harga:,}" for nama, harga in rows])

    # Prompt khusus persona Back Office / Admin internal
    prompt = (
        "Kamu adalah Asisten AI Back Office internal untuk sistem AZ.KO Product Intelligence. "
        "User yang sedang mengobrol denganmu adalah Admin / Back Office (operator internal sistem), BUKAN customer atau pembeli umum. "
        "Gunakan nada bicara profesional, internal, dan operasional (seperti rekan kerja atau asisten manajemen). "
        "Berikut adalah data inventaris produk saat ini di database:\n"
        f"{catalog_str}\n\n"
        "Bantu Admin memantau data, memberikan analisis, atau mengelola informasi inventaris. "
        "PENTING: Jangan gunakan format Markdown yang rumit.\n\n"
        f"Pesan Admin: {user_text}"
    )

    try:
        response = model.generate_content(prompt)
        # Mengirim sebagai teks biasa agar aman dari error parsing entitas Telegram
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

    # Register Message Handler untuk chat teks bebas tanpa perintah slash
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🤖 AZ.KO Product Intelligence Agent Running with Back Office AI Assistant & Admin Security...")
    app.run_polling()

if __name__ == '__main__':
    main()