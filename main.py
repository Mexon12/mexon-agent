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

# Database Setup (Enterprise Schema dengan Kolom Stok, Modal, & Kategori)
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

# --- LAPORAN OTOMATIS ENTERPRISE (PROACTIVE BRIEFING & LOW STOCK AUDIT) ---
def send_daily_briefing(application: Application):
    """Fungsi otomatis jam 08:00 pagi dengan Audit Stok Kritis & Valuasi"""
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
        total_aset = sum(r[4] * r[3] for r in rows) # Stok * Modal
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
            "Buatkan Daily Executive Briefing tingkat korporat yang profesional, menyoroti efisiensi modal, "
            "status stok kritis, dan arahan operasional hari ini secara ringkas dan padat."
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
        logging.info("Enterprise daily briefing berhasil dikirim ke Admin.")

    except Exception as e:
        logging.error(f"Gagal mengirim enterprise briefing: {str(e)}")

# --- COMMAND HANDLERS ENTERPRISE ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(f"🚫 Akses ditolak. Telegram User ID Anda ({user.id}) belum terdaftar sebagai Admin.")
        return

    pesan = (
        f"🏢 **AZ.KO Enterprise Intelligence Agent (Back Office)**\n"
        f"Halo, {user.first_name}! Sistem ERP & Manajemen Gudang Aktif.\n\n"
        f"🔐 **Daftar Perintah Operasional Enterprise:**\n"
        f"• `/catalog` - Lihat ringkasan inventaris & total valuasi\n"
        f"• `/stock` - Audit stok gudang & peringatan barang menipis\n"
        f"• `/addproduct Nama | Kategori | HargaJual | HargaModal | Stok | MinStok` - Tambah produk\n"
        f"• `/restock Nama | Jumlah` - Tambah stok barang masuk\n"
        f"• `/outbound Nama | Jumlah` - Kurangi stok barang keluar\n"
        f"• `/updateprice Nama | HargaBaru` - Ubah harga jual\n"
        f"• `/deleteproduct Nama` - Hapus produk\n"
        f"• `/market <nama>` - Analisis intelijen pasar & margin\n"
        f"• `/export` - Unduh laporan audit database lengkap (.csv)\n\n"
        f"💬 *Tips:* Gunakan perintah terstruktur dengan awalan garis miring (`/`) untuk mengeksekusi perubahan ke database."
    )
    await update.message.reply_text(pesan, parse_mode="Markdown")

async def catalog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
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
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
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

async def add_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    text = " ".join(context.args)
    parts = [p.strip() for p in text.split("|")]
    
    if len(parts) < 6:
        await update.message.reply_text(
            "⚠️ **Format Salah!** Gunakan format enterprise berikut:\n"
            "`/addproduct Nama | Kategori | HargaJual | HargaModal | StokAwal | MinStok`\n\n"
            "Contoh: `/addproduct Kemeja Flanel | Pakaian | 150000 | 90000 | 50 | 10`",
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
            f"✅ **Berhasil Mendaftarkan Produk Enterprise!**\n\n"
            f"🏷️ Produk: **{nama}**\n"
            f"📂 Kategori: {kategori}\n"
            f"💰 Harga Jual: Rp {harga:,}\n"
            f"📉 Harga Modal: Rp {modal:,}\n"
            f"📦 Stok Awal: {stok} unit (Min: {min_stok})",
            parse_mode="Markdown"
        )
    except sqlite3.IntegrityError:
        await update.message.reply_text(f"⚠️ Produk **{parts[0]}** sudah terdaftar di database.")
    except ValueError:
        await update.message.reply_text("⚠️ Harga, Modal, Stok, dan MinStok harus berupa angka valid.")

async def restock_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    text = " ".join(context.args)
    if "|" not in text:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/restock Nama Produk | Jumlah Tambahan`", parse_mode="Markdown")
        return

    try:
        parts = text.split("|")
        nama = parts[0].strip().title()
        jumlah = int(parts[1].strip())

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("UPDATE products SET stok = stok + ? WHERE nama = ?", (jumlah, nama))
        updated = cursor.rowcount
        cursor.execute("SELECT stok FROM products WHERE nama = ?", (nama,))
        row = cursor.fetchone()
        conn.commit()
        conn.close()

        if updated > 0:
            await update.message.reply_text(f"📥 **Restock Berhasil!**\n📦 Produk: **{nama}** bertambah `{jumlah}` unit.\n📊 Stok Saat Ini: **{row[0]}** unit.", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan di database.")
    except ValueError:
        await update.message.reply_text("⚠️ Jumlah penambahan stok harus berupa angka valid.")

async def outbound_product(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
        return

    text = " ".join(context.args)
    if "|" not in text:
        await update.message.reply_text("⚠️ Format salah! Gunakan: `/outbound Nama Produk | Jumlah Keluar`", parse_mode="Markdown")
        return

    try:
        parts = text.split("|")
        nama = parts[0].strip().title()
        jumlah = int(parts[1].strip())

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT stok FROM products WHERE nama = ?", (nama,))
        row = cursor.fetchone()
        
        if not row:
            conn.close()
            await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan.")
            return

        stok_sekarang = row[0]
        if stok_sekarang < jumlah:
            conn.close()
            await update.message.reply_text(f"⚠️ **Stok Tidak Cukup!** Stok **{nama}** saat ini hanya tersisa `{stok_sekarang}` unit.")
            return

        cursor.execute("UPDATE products SET stok = stok - ? WHERE nama = ?", (jumlah, nama))
        conn.commit()
        conn.close()

        await update.message.reply_text(f"📤 **Barang Keluar (Outbound) Dicatat!**\n📦 Produk: **{nama}** keluar `{jumlah}` unit.\n📊 Sisa Stok: **{stok_sekarang - jumlah}** unit.", parse_mode="Markdown")
    except ValueError:
        await update.message.reply_text("⚠️ Jumlah keluar harus berupa angka valid.")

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
            await update.message.reply_text(f"✏️ Harga jual produk **{nama}** diperbarui menjadi **Rp {harga:,}**!", parse_mode="Markdown")
        else:
            await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan.")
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
        await update.message.reply_text(f"🗑️ Produk **{nama}** berhasil dihapus.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"❌ Produk **{nama}** tidak ditemukan.")

async def market_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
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
                model='gemini-3.8-flash',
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
    except asyncio.TimeoutError:
        await update.message.reply_text("⚠️ Waktu habis: Server AI sedang sibuk.")
    except Exception as e:
        logging.error(f"Error Market Report: {str(e)}")
        await update.message.reply_text(f"⚠️ Gagal mendapatkan analisis: {str(e)}")

async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("🚫 Akses ditolak.")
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
    writer.writerow(['ID', 'Nama Produk', 'Kategori', 'Harga Jual (IDR)', 'Harga Modal (IDR)', 'Stok', 'Minimum Stok'])
    for row in rows:
        writer.writerow(row)

    output.seek(0)
    byte_output = io.BytesIO(output.getvalue().encode('utf-8'))
    byte_output.name = "enterprise_audit_azko.csv"

    await update.message.reply_document(
        document=byte_output,
        caption="📥 **Export Audit Database Enterprise Berhasil!**",
        parse_mode="Markdown"
    )

async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text(f"🚫 Akses ditolak. User ID Anda: {user.id}")
        return

    user_text = update.message.text
    if not client:
        await update.message.reply_text("⚠️ Klien Gemini belum dikonfigurasi.")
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
            "Kamu adalah Asisten AI Enterprise Back Office sistem AZ.KO. "
            f"Katalog Gudang & Finansial:\n{catalog_str}\n\n"
            f"Pesan Admin: {user_text}\n\n"
            "Catatan Penting: Jika Admin meminta menambah, mengubah, atau memperbarui produk secara langsung lewat pesan percakapan, ingatkan Admin untuk menggunakan format perintah resmi berikut agar data tersimpan permanen ke database SQLite:\n"
            "• Tambah Produk: `/addproduct Nama | Kategori | HargaJual | HargaModal | Stok | MinStok`\n"
            "• Restock: `/restock Nama | Jumlah`\n"
            "• Barang Keluar: `/outbound Nama | Jumlah`"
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
        await update.message.reply_text("⚠️ Waktu habis: Server AI sibuk.")
    except Exception as e:
        logging.error(f"Error AI Chat: {str(e)}")
        await update.message.reply_text(f"⚠️ Error: {str(e)}")

def main():
    if not TELEGRAM_BOT_TOKEN:
        print("❌ TELEGRAM_BOT_TOKEN tidak ditemukan di .env")
        return

    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # Scheduler Background untuk Briefing Enterprise Jam 08:00 WIB
    scheduler = BackgroundScheduler(timezone="Asia/Jakarta")
    scheduler.add_job(send_daily_briefing, 'cron', hour=8, minute=0, args=[app])
    scheduler.start()

    # Command Handlers Enterprise
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("catalog", catalog))
    app.add_handler(CommandHandler("stock", stock_audit))
    app.add_handler(CommandHandler("addproduct", add_product))
    app.add_handler(CommandHandler("restock", restock_product))
    app.add_handler(CommandHandler("outbound", outbound_product))
    app.add_handler(CommandHandler("updateprice", update_price))
    app.add_handler(CommandHandler("deleteproduct", delete_product))
    app.add_handler(CommandHandler("market", market_report))
    app.add_handler(CommandHandler("export", export_csv))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))

    print("🏢 AZ.KO Enterprise Back Office Agent Running...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()