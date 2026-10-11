import os
import logging
import io
import psycopg2
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)
import google.generativeai as genai

# --- 1. KONFIGURASI LOGGING & API ---
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO
)
logger = logging.getLogger(__name__)

# Ambil token dari Environment Variables (Railway)
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DATABASE_URL = os.getenv("DATABASE_URL")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

# Konfigurasi Gemini AI
genai.configure(api_key=GEMINI_API_KEY)

# --- 2. KONEKSI DATABASE POSTGRESQL & INISIALISASI TABEL ---
def get_db_connection():
    return psycopg2.connect(DATABASE_URL)

def init_db():
    conn = get_db_connection()
    cur = conn.cursor()
    # Tabel Produk / Katalog
    cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id SERIAL PRIMARY KEY,
            product_name VARCHAR(255) UNIQUE NOT NULL,
            price NUMERIC(12, 2) NOT NULL,
            hpp NUMERIC(12, 2) NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0
        );
    """)
    # Tabel Transaksi Penjualan
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sales_transactions (
            id SERIAL PRIMARY KEY,
            product_name VARCHAR(255) NOT NULL,
            qty INTEGER NOT NULL,
            total_revenue NUMERIC(12, 2) NOT NULL,
            total_hpp NUMERIC(12, 2) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    # Tabel Pengeluaran Operasional (OPEX)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id SERIAL PRIMARY KEY,
            description TEXT NOT NULL,
            amount NUMERIC(12, 2) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    cur.close()
    conn.close()

# Panggil inisialisasi database saat bot dinyalakan
init_db()

# --- 3. FUNGSI DATABASE (TOOLS) ---
def db_record_sale(product_name: str, qty: int):
    conn = get_db_connection()
    cur = conn.cursor()
    
    # Ambil harga dan hpp produk
    cur.execute("SELECT price, hpp, stock FROM products WHERE LOWER(product_name) = LOWER(%s);", (product_name,))
    row = cur.fetchone()
    if not row:
        cur.close()
        conn.close()
        return f"Produk '{product_name}' tidak ditemukan di katalog!"
    
    price, hpp, stock = row
    if stock < qty:
        cur.close()
        conn.close()
        return f"Stok '{product_name}' tidak cukup! Sisa stok: {stock}."
    
    total_revenue = price * qty
    total_hpp = hpp * qty
    
    # Kurangi stok & catat transaksi
    cur.execute("UPDATE products SET stock = stock - %s WHERE LOWER(product_name) = LOWER(%s);", (qty, product_name))
    cur.execute(
        "INSERT INTO sales_transactions (product_name, qty, total_revenue, total_hpp) VALUES (%s, %s, %s, %s);",
        (product_name, qty, total_revenue, total_hpp)
    )
    conn.commit()
    cur.close()
    conn.close()
    return f"Berhasil mencatat penjualan {qty}x {product_name}. Omset: Rp {total_revenue:,.0f}"

def db_restock_product(product_name: str, qty: int, buy_price: float = None):
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute("SELECT id, stock FROM products WHERE LOWER(product_name) = LOWER(%s);", (product_name,))
    row = cur.fetchone()
    
    if row:
        cur.execute("UPDATE products SET stock = stock + %s WHERE LOWER(product_name) = LOWER(%s);", (qty, product_name))
        if buy_price:
            cur.execute("UPDATE products SET hpp = %s WHERE LOWER(product_name) = LOWER(%s);", (buy_price, product_name))
    else:
        # Jika produk baru, set default harga jual dan hpp jika belum ada
        default_price = buy_price * 1.5 if buy_price else 10000
        cur.execute(
            "INSERT INTO products (product_name, price, hpp, stock) VALUES (%s, %s, %s, %s);",
            (product_name, default_price, buy_price if buy_price else 5000, qty)
        )
        
    conn.commit()
    cur.close()
    conn.close()
    return f"Berhasil restock '{product_name}' sebanyak {qty} unit."

def db_record_expense(description: str, amount: float):
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("INSERT INTO expenses (description, amount) VALUES (%s, %s);", (description, amount))
    conn.commit()
    cur.close()
    conn.close()
    return f"Berhasil mencatat pengeluaran: {description} sebesar Rp {amount:,.0f}"

def db_get_stock_status():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("SELECT product_name, stock, price, hpp FROM products;")
    rows = cur.fetchall()
    cur.close()
    conn.close()
    
    if not rows:
        return []
    
    products = []
    for r in rows:
        products.append({
            "product_name": r[0],
            "stock": r[1],
            "price": float(r[2]),
            "hpp": float(r[3])
        })
    return products

# --- 4. COMMAND HANDLERS (TELEGRAM) ---
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    welcome_text = (
        "🤖 **Halo! Saya AZ.KO Enterprise v3 (vCOO)**\n\n"
        "Asisten AI otonom untuk manajemen inventaris, operasional, dan keuangan bisnis Anda.\n\n"
        "**Perintah Tersedia:**\n"
        "• `/catalog` - Melihat daftar produk dan sisa stok\n"
        "• `/pnl` - Melihat laporan laba rugi ringkas (Admin)\n"
        "• `/chart` - Grafik visualisasi kinerja finansial (Admin)\n"
        "• `/export` - Unduh riwayat transaksi CSV (Admin)\n\n"
        "Atau cukup ketik instruksi secara bebas, misal:\n"
        "_“Tolong catat Kopi Susu laku 2 gelas dan restock Roti Bakar 10 buah.”_"
    )
    await update.message.reply_text(welcome_text, parse_mode="Markdown")

async def catalog_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    products = db_get_stock_status()
    if not products:
        await update.message.reply_text("📦 Katalog kosong. Belum ada produk terdaftar di database.")
        return
        
    text = "📦 **KATALOG & SISA STOK TERKINI:**\n\n"
    for p in products:
        text += f"• **{p['product_name']}**\n  Stok: `{p['stock']} unit` | Jual: `Rp {p['price']:,.0f}`\n\n"
    await update.message.reply_text(text, parse_mode="Markdown")

async def pnl_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if ADMIN_IDS and user_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Maaf, perintah ini khusus untuk Admin.")
        return
        
    conn = get_db_connection()
    cur = conn.cursor()
    
    cur.execute("SELECT SUM(total_revenue), SUM(total_hpp) FROM sales_transactions;")
    rev_row = cur.fetchone()
    total_revenue = float(rev_row[0] or 0)
    total_hpp = float(rev_row[1] or 0)
    gross_profit = total_revenue - total_hpp
    
    cur.execute("SELECT SUM(amount) FROM expenses;")
    exp_row = cur.fetchone()
    total_expense = float(exp_row[0] or 0)
    
    net_profit = gross_profit - total_expense
    margin = (net_profit / total_revenue * 100) if total_revenue > 0 else 0
    
    cur.close()
    conn.close()
    
    pnl_text = (
        "📊 **LAPORAN KEUANGAN (PROFIT & LOSS)**\n\n"
        f"• Total Omset: `Rp {total_revenue:,.0f}`\n"
        f"• Total HPP: `Rp {total_hpp:,.0f}`\n"
        f"• **Laba Kotor**: `Rp {gross_profit:,.0f}`\n"
        f"• Total Pengeluaran OPEX: `Rp {total_expense:,.0f}`\n"
        f"• **Laba Bersih**: `Rp {net_profit:,.0f}`\n"
        f"• Margin Keuntungan: `{margin:.1f}%`"
    )
    await update.message.reply_text(pnl_text, parse_mode="Markdown")

async def chart_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if ADMIN_IDS and user_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Maaf, perintah ini khusus untuk Admin.")
        return

    conn = get_db_connection()
    df = pd.read_sql("SELECT created_at::date as date, SUM(total_revenue) as revenue FROM sales_transactions GROUP BY date ORDER BY date;", conn)
    conn.close()
    
    if df.empty:
        await update.message.reply_text("📉 Belum ada data transaksi yang cukup untuk dibuat grafik.")
        return
        
    plt.figure(figsize=(8, 4))
    plt.plot(df['date'], df['revenue'], marker='o', color='#2b5c8f', linewidth=2)
    plt.title("Grafik Omset Penjualan Harian")
    plt.xlabel("Tanggal")
    plt.ylabel("Omset (Rp)")
    plt.grid(True, linestyle='--', alpha=0.6)
    plt.tight_layout()
    
    buf = io.BytesIO()
    plt.savefig(buf, format='png')
    buf.seek(0)
    plt.close()
    
    await update.message.reply_photo(photo=buf, caption="📈 **Visualisasi Kinerja Penjualan**", parse_mode="Markdown")

async def export_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if ADMIN_IDS and user_id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Maaf, perintah ini khusus untuk Admin.")
        return
        
    conn = get_db_connection()
    df = pd.read_sql("SELECT * FROM sales_transactions;", conn)
    conn.close()
    
    if df.empty:
        await update.message.reply_text("📁 Tidak ada data transaksi untuk diekspor.")
        return
        
    csv_bytes = df.to_csv(index=False).encode('utf-8')
    bio = io.BytesIO(csv_bytes)
    bio.name = 'Laporan_Enterprise_AZKO.csv'
    
    await update.message.reply_document(document=bio, caption="📁 **Data Ekspor PostgreSQL (CSV)**", parse_mode="Markdown")

# --- 5. GEMINI AI FUNCTION CALLING & FALLBACK ---
tools_declaration = [
    {
        "name": "db_record_sale",
        "description": "Mencatat penjualan produk, memotong stok di database, dan menghitung omset.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "product_name": {"type": "STRING", "description": "Nama produk yang terjual"},
                "qty": {"type": "INTEGER", "description": "Jumlah barang yang terjual"}
            },
            "required": ["product_name", "qty"]
        }
    },
    {
        "name": "db_restock_product",
        "description": "Menambah stok produk atau mendaftarkan produk baru ke gudang.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "product_name": {"type": "STRING", "description": "Nama produk"},
                "qty": {"type": "INTEGER", "description": "Jumlah stok yang ditambah"},
                "buy_price": {"type": "NUMBER", "description": "Harga beli / HPP satuan (opsional)"}
            },
            "required": ["product_name", "qty"]
        }
    },
    {
        "name": "db_record_expense",
        "description": "Mencatat biaya pengeluaran operasional toko (OPEX) seperti listrik, air, dll.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "description": {"type": "STRING", "description": "Keterangan pengeluaran"},
                "amount": {"type": "NUMBER", "description": "Nominal biaya pengeluaran"}
            },
            "required": ["description", "amount"]
        }
    },
    {
        "name": "db_get_stock_status",
        "description": "Menampilkan daftar seluruh produk beserta sisa stok dan harga dari database.",
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    }
]

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    if not user_text:
        return
        
    # Mekanisme Fallback Model AI (Primary: gemini-2.5-flash / Secondary: gemini-1.5-flash)
    models_to_try = ["gemini-2.5-flash", "gemini-1.5-flash"]
    response = None
    
    system_instruction = (
        "Anda adalah AZ.KO, Virtual Chief Operating Officer (vCOO) yang profesional. "
        "Analisis maksud pesan user, lalu panggil fungsi database yang sesuai jika ada instruksi "
        "pencatatan penjualan, restock, pengeluaran, atau pengecekan stok. "
        "Jika hanya berupa pertanyaan biasa, jawablah dengan ramah dan ringkas."
    )
    
    for model_name in models_to_try:
        try:
            client_ai = genai.GenerativeModel(
                model_name=model_name,
                tools=tools_declaration,
                system_instruction=system_instruction
            )
            response = client_ai.generate_content(user_text)
            break
        except Exception as e:
            logger.warning(f"Model {model_name} gagal, mencoba fallback... Error: {e}")
            continue
            
    if not response:
        await update.message.reply_text("⚠️ Maaf, sistem AI sedang mengalami gangguan padat koneksi. Silakan coba beberapa saat lagi.")
        return
        
    # Cek apakah AI memanggil function calling
    if response.candidates and response.candidates[0].content.parts:
        part = response.candidates[0].content.parts[0]
        if hasattr(part, 'function_call') and part.function_call:
            fc = part.function_call
            func_name = fc.name
            func_args = dict(fc.args)
            
            # Eksekusi fungsi sesuai instruksi AI
            result_msg = ""
            if func_name == "db_record_sale":
                result_msg = db_record_sale(func_args.get("product_name"), int(func_args.get("qty")))
            elif func_name == "db_restock_product":
                buy_p = float(func_args.get("buy_price")) if func_args.get("buy_price") else None
                result_msg = db_restock_product(func_args.get("product_name"), int(func_args.get("qty")), buy_p)
            elif func_name == "db_record_expense":
                result_msg = db_record_expense(func_args.get("description"), float(func_args.get("amount")))
            elif func_name == "db_get_stock_status":
                products = db_get_stock_status()
                if not products:
                    result_msg = "📦 Katalog kosong. Belum ada produk terdaftar."
                else:
                    result_msg = "📦 **STATUS STOK GUDANG TERKINI:**\n\n"
                    for p in products:
                        result_msg += f"• **{p['product_name']}**\n  Stok: `{p['stock']} unit` | Jual: `Rp {p['price']:,.0f}`\n\n"
            else:
                result_msg = "Fungsi tidak dikenali oleh sistem."
                
            await update.message.reply_text(result_msg, parse_mode="Markdown")
            return
            
    # Jika tidak ada function call, balas dengan teks biasa dari AI
    await update.message.reply_text(response.text)

# --- 6. MAIN APPLICATION RUNNER ---
def main():
    if not TELEGRAM_TOKEN or not GEMINI_API_KEY or not DATABASE_URL:
        logger.error("Variabel lingkungan (TELEGRAM_TOKEN, GEMINI_API_KEY, DATABASE_URL) belum lengkap!")
        return
        
    application = Application.builder().token(TELEGRAM_TOKEN).build()
    
    # Daftarkan Handlers
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("catalog", catalog_command))
    application.add_handler(CommandHandler("pnl", pnl_command))
    application.add_handler(CommandHandler("chart", chart_command))
    application.add_handler(CommandHandler("export", export_command))
    
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    logger.info("Bot AZ.KO Enterprise v3 berhasil dijalankan...")
    application.run_polling()

if __name__ == "__main__":
    main()