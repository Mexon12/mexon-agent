import os
import json
import csv
import io
import psycopg2
import matplotlib.pyplot as plt
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, MessageHandler, filters, ContextTypes
from google import genai
from google.genai import types

# -------------------------------------------------------------------------
# LOAD ENVIRONMENT VARIABLES
# -------------------------------------------------------------------------
load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "123456789").split(",") if x.strip().isdigit()]
DATABASE_URL = os.getenv("DATABASE_URL")

client = genai.Client(api_key=GEMINI_API_KEY)

# -------------------------------------------------------------------------
# DATABASE & P&L ENGINE SETUP (POSTGRESQL ENTERPRISE)
# -------------------------------------------------------------------------
def get_db_connection():
    if not DATABASE_URL:
        raise ValueError("DATABASE_URL belum diatur di Environment Variables!")
    return psycopg2.connect(DATABASE_URL)

def init_enterprise_tables():
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS products (
                id SERIAL PRIMARY KEY,
                nama VARCHAR(255) NOT NULL,
                stok INTEGER NOT NULL,
                harga_jual NUMERIC NOT NULL,
                harga_modal NUMERIC NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sales_transactions (
                id SERIAL PRIMARY KEY,
                product_id INTEGER,
                nama_produk VARCHAR(255) NOT NULL,
                jumlah INTEGER NOT NULL,
                harga_jual_satuan NUMERIC NOT NULL,
                harga_modal_satuan NUMERIC NOT NULL,
                total_omset NUMERIC NOT NULL,
                total_hpp NUMERIC NOT NULL,
                laba_kotor NUMERIC NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS expenses (
                id SERIAL PRIMARY KEY,
                keterangan TEXT NOT NULL,
                nominal NUMERIC NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        cursor.execute("SELECT COUNT(*) FROM products")
        if cursor.fetchone()[0] == 0:
            sample_products = [
                ("Kopi Susu", 50, 18000, 10000),
                ("Roti Bakar", 30, 15000, 8000),
                ("Es Teh Manis", 100, 5000, 2000)
            ]
            cursor.executemany('''
                INSERT INTO products (nama, stok, harga_jual, harga_modal)
                VALUES (%s, %s, %s, %s)
            ''', sample_products)

        conn.commit()
        cursor.close()
        conn.close()
        print("✅ Database PostgreSQL Enterprise berhasil diinisialisasi.")
    except Exception as e:
        print(f"❌ ERROR INIT DATABASE: {str(e)}")

def db_record_sale(nama_produk: str, jumlah: int) -> dict:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, nama, stok, harga_jual, harga_modal FROM products WHERE LOWER(nama) = LOWER(%s)", (nama_produk,))
        product = cursor.fetchone()
        
        if not product:
            conn.close()
            return {"success": False, "message": f"Produk '{nama_produk}' tidak ditemukan di database."}
        
        prod_id, prod_nama, stok_sekarang = product[0], product[1], product[2]
        harga_jual, harga_modal = float(product[3]), float(product[4])
        
        if stok_sekarang < jumlah:
            conn.close()
            return {"success": False, "message": f"Stok tidak cukup! Sisa {prod_nama}: {stok_sekarang} unit."}
        
        total_omset, total_hpp = harga_jual * jumlah, harga_modal * jumlah
        laba_kotor, sisa_stok = total_omset - total_hpp, stok_sekarang - jumlah
        
        cursor.execute("UPDATE products SET stok = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (sisa_stok, prod_id))
        cursor.execute('''
            INSERT INTO sales_transactions (product_id, nama_produk, jumlah, harga_jual_satuan, harga_modal_satuan, total_omset, total_hpp, laba_kotor)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ''', (prod_id, prod_nama, jumlah, harga_jual, harga_modal, total_omset, total_hpp, laba_kotor))
        
        conn.commit()
        cursor.close()
        conn.close()
        return {"success": True, "action": "sale", "nama_produk": prod_nama, "jumlah": jumlah, "total_omset": total_omset, "laba_kotor": laba_kotor, "sisa_stok": sisa_stok}
    except Exception as e:
        return {"success": False, "message": str(e)}

def db_restock_product(nama_produk: str, jumlah: int) -> dict:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, nama, stok FROM products WHERE LOWER(nama) = LOWER(%s)", (nama_produk,))
        product = cursor.fetchone()
        
        if not product:
            conn.close()
            return {"success": False, "message": f"Produk '{nama_produk}' tidak ditemukan."}
        
        prod_id, prod_nama, stok_sekarang = product[0], product[1], product[2]
        stok_baru = stok_sekarang + jumlah
        
        cursor.execute("UPDATE products SET stok = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (stok_baru, prod_id))
        conn.commit()
        cursor.close()
        conn.close()
        return {"success": True, "action": "restock", "nama_produk": prod_nama, "tambahan": jumlah, "stok_baru": stok_baru}
    except Exception as e:
        return {"success": False, "message": str(e)}

def db_record_expense(keterangan: str, nominal: float) -> dict:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("INSERT INTO expenses (keterangan, nominal) VALUES (%s, %s)", (keterangan, nominal))
        conn.commit()
        cursor.close()
        conn.close()
        return {"success": True, "action": "expense", "keterangan": keterangan, "nominal": nominal}
    except Exception as e:
        return {"success": False, "message": str(e)}

def get_pnl_report(days: int = 30) -> dict:
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT COALESCE(SUM(total_omset), 0), COALESCE(SUM(total_hpp), 0), COALESCE(SUM(laba_kotor), 0)
            FROM sales_transactions WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '1 day' * %s
        ''', (days,))
        sales_row = cursor.fetchone()
        
        cursor.execute('''
            SELECT COALESCE(SUM(nominal), 0) FROM expenses WHERE created_at >= CURRENT_TIMESTAMP - INTERVAL '1 day' * %s
        ''', (days,))
        expense_row = cursor.fetchone()
        cursor.close()
        conn.close()
        
        total_omset, total_hpp, total_laba_kotor = float(sales_row[0]), float(sales_row[1]), float(sales_row[2])
        total_pengeluaran = float(expense_row[0])
        laba_bersih = total_laba_kotor - total_pengeluaran
        profit_margin = (laba_bersih / total_omset * 100) if total_omset > 0 else 0.0
        
        return {
            "periode_hari": days, "total_omset": total_omset, "total_hpp": total_hpp,
            "total_laba_kotor": total_laba_kotor, "total_pengeluaran": total_pengeluaran,
            "laba_bersih": laba_bersih, "profit_margin": round(profit_margin, 2)
        }
    except Exception as e:
        return {"periode_hari": days, "total_omset": 0, "total_hpp": 0, "total_laba_kotor": 0, "total_pengeluaran": 0, "laba_bersih": 0, "profit_margin": 0.0}

# -------------------------------------------------------------------------
# GEMINI TOOLS & INSTRUCTION
# -------------------------------------------------------------------------
sale_tool = types.FunctionDeclaration(
    name="record_sale", description="Mencatat penjualan produk, kurangi stok, hitung omset.",
    parameters=types.Schema(type=types.Type.OBJECT, properties={
        "nama_produk": types.Schema(type=types.Type.STRING), "jumlah": types.Schema(type=types.Type.INTEGER)
    }, required=["nama_produk", "jumlah"])
)

restock_tool = types.FunctionDeclaration(
    name="restock_product", description="Mencatat barang masuk atau tambahan stok gudang.",
    parameters=types.Schema(type=types.Type.OBJECT, properties={
        "nama_produk": types.Schema(type=types.Type.STRING), "jumlah": types.Schema(type=types.Type.INTEGER)
    }, required=["nama_produk", "jumlah"])
)

expense_tool = types.FunctionDeclaration(
    name="record_expense", description="Mencatat pengeluaran operasional toko (listrik, gaji, bahan baku luar, dll).",
    parameters=types.Schema(type=types.Type.OBJECT, properties={
        "keterangan": types.Schema(type=types.Type.STRING), "nominal": types.Schema(type=types.Type.NUMBER)
    }, required=["keterangan", "nominal"])
)

SYSTEM_INSTRUCTION = """
Anda adalah AZ.KO, Virtual Chief Operating Officer (vCOO). 
Gunakan tool 'record_sale' untuk penjualan. Gunakan 'restock_product' untuk barang masuk/tambahan stok. Gunakan 'record_expense' untuk biaya operasional/pengeluaran toko.
Jalankan beberapa tool sekaligus jika user meminta banyak tindakan dalam satu pesan.
"""

def execute_tool(func_name: str, args: dict) -> str:
    if func_name == "record_sale":
        return json.dumps(db_record_sale(args.get("nama_produk"), int(args.get("jumlah", 1))), ensure_ascii=False)
    elif func_name == "restock_product":
        return json.dumps(db_restock_product(args.get("nama_produk"), int(args.get("jumlah", 1))), ensure_ascii=False)
    elif func_name == "record_expense":
        return json.dumps(db_record_expense(args.get("keterangan"), float(args.get("nominal", 0))), ensure_ascii=False)
    return json.dumps({"error": "Function not found"})

# -------------------------------------------------------------------------
# TELEGRAM HANDLERS
# -------------------------------------------------------------------------
async def pnl_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    data = get_pnl_report()
    msg = (
        f"📊 *LAPORAN P&L (OMSET & OPEX)*\n🗓 Periode: {data['periode_hari']} Hari\n"
        f"---------------------------------\n"
        f"💵 Omset Kotor: Rp {data['total_omset']:,.0f}\n"
        f"🏷 Total HPP: Rp {data['total_hpp']:,.0f}\n"
        f"💰 Laba Kotor: Rp {data['total_laba_kotor']:,.0f}\n"
        f"---------------------------------\n"
        f"📉 Pengeluaran Operasional: Rp {data['total_pengeluaran']:,.0f}\n"
        f"---------------------------------\n"
        f"👑 *LABA BERSIH:* Rp {data['laba_bersih']:,.0f}\n"
        f"📈 *Net Margin:* `{data['profit_margin']}%`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown")

async def catalog_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT nama, stok, harga_jual FROM products")
    products = cursor.fetchall()
    conn.close()
    msg = "📋 *KATALOG PRODUK & STOK*\n------------------------\n"
    for p in products:
        msg += f"• *{p[0]}* | Stok: {p[1]} | Harga: Rp {float(p[2]):,.0f}\n"
    await update.message.reply_text(msg, parse_mode="Markdown")

async def export_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    await update.message.reply_text("⏳ Sedang mengekstrak database Postgres Enterprise...")
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT id, created_at, nama_produk, jumlah, total_omset, laba_kotor FROM sales_transactions ORDER BY id DESC")
        sales = cursor.fetchall()
        conn.close()

        filename = "Laporan_Enterprise_AZKO.csv"
        with open(filename, mode='w', newline='', encoding='utf-8') as file:
            writer = csv.writer(file)
            writer.writerow(["ID", "Tanggal", "Nama Produk", "Jumlah", "Omset", "Laba Kotor"])
            writer.writerows(sales)

        with open(filename, 'rb') as file:
            await update.message.reply_document(document=file, caption="📁 *Data Ekspor PostgreSQL (CSV)*", parse_mode="Markdown")
        if os.path.exists(filename):
            os.remove(filename)
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error Ekspor: {str(e)}")

async def chart_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        return
    await update.message.reply_text("📊 Mengambil data *real-time* dari PostgreSQL...")
    try:
        data = get_pnl_report(30)
        kategori = ['Omset', 'HPP', 'Pengeluaran', 'Laba Bersih']
        nilai = [data['total_omset'], data['total_hpp'], data['total_pengeluaran'], data['laba_bersih']]
        warna = ['#4CAF50', '#FF9800', '#F44336', '#2196F3']

        plt.figure(figsize=(8, 5))
        bars = plt.bar(kategori, nilai, color=warna)
        for bar in bars:
            yval = bar.get_height()
            plt.text(bar.get_x() + bar.get_width()/2, yval, f"Rp {int(yval):,}", ha='center', va='bottom', fontweight='bold')

        plt.title("Grafik Kinerja Enterprise AZ.KO (30 Hari)", fontweight='bold')
        plt.ylabel("Nominal Rupiah (Rp)")
        plt.grid(axis='y', linestyle='--', alpha=0.6)

        buf = io.BytesIO()
        plt.savefig(buf, format='png', bbox_inches='tight')
        buf.seek(0)
        plt.close()

        await update.message.reply_photo(photo=buf, caption="📈 *Visualisasi Kinerja Finansial (PostgreSQL)*", parse_mode="Markdown")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error Grafik: {str(e)}")

async def handle_ai_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_text = update.message.text
    response = None
    
    # ----------------OGROK / FALLBACK SYSTEM ENTERPRISE ----------------
    # Percobaan 1: Menggunakan model cerdas terbaru (3.8-Flash)
    try:
        response = client.models.generate_content(
            model='gemini-3.8-flash', contents=user_text,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                tools=[types.Tool(function_declarations=[sale_tool, restock_tool, expense_tool])],
                temperature=0.2
            )
        )
    except Exception as primary_error:
        print(f"⚠️ Model utama (3.8-flash) sibuk/error, mengalihkan ke cadangan (1.5-flash)... Error: {str(primary_error)}")
        # Percobaan 2 (Fallback): Jika gagal karena error 503 / high demand, alihkan otomatis ke 1.5-flash
        try:
            response = client.models.generate_content(
                model='gemini-1.5-flash', contents=user_text,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    tools=[types.Tool(function_declarations=[sale_tool, restock_tool, expense_tool])],
                    temperature=0.2
                )
            )
        except Exception as fallback_error:
            await update.message.reply_text(f"⚠️ Sistem AI sibuk secara total. Silakan coba beberapa saat lagi.")
            return

    try:
        if response and response.function_calls:
            balasan = "✅ *PROSES DATABASE ENTERPRISE SELESAI:*\n"
            for call in response.function_calls:
                res = json.loads(execute_tool(call.name, call.args))
                if res.get("success"):
                    if res["action"] == "sale":
                        balasan += f"🛒 Jual: {res['nama_produk']} ({res['jumlah']}x)\n"
                    elif res["action"] == "expense":
                        balasan += f"💸 Keluar: {res['keterangan']} (Rp {res['nominal']:,.0f})\n"
                    elif res["action"] == "restock":
                        balasan += f"📦 Restock: {res['nama_produk']} (+{res['tambahan']})\n"
                else:
                    balasan += f"⚠️ Gagal: {res.get('message')}\n"
            
            await update.message.reply_text(balasan, parse_mode="Markdown")
            return

        await update.message.reply_text(response.text if response else "Respon kosong.")
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error Eksekusi: {str(e)}")

def main():
    if DATABASE_URL:
        init_enterprise_tables()
    else:
        print("⚠️ DATABASE_URL tidak ditemukan. Cek tab Variables di Railway!")
        return

    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", lambda u, c: u.message.reply_text("🏢 AZ.KO Enterprise v3 Aktif (PostgreSQL + Fallback).")))
    app.add_handler(CommandHandler("catalog", catalog_handler))
    app.add_handler(CommandHandler("stock", catalog_handler))
    app.add_handler(CommandHandler("pnl", pnl_handler))
    app.add_handler(CommandHandler("export", export_handler))
    app.add_handler(CommandHandler("chart", chart_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ai_chat))
    
    print("🚀 AZ.KO Enterprise v3 (Postgres + Fallback) Menunggu Deploy Railway...")
    app.run_polling(drop_pending_updates=True)

if __name__ == '__main__':
    main()