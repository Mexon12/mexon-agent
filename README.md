# AZ.KO - AI Virtual Chief Operating Officer (vCOO) 🤖💼

AZ.KO adalah agen cerdas berbasis Telegram yang dirancang untuk mengotomatisasi operasional bisnis retail dan manajemen rantai pasok. Ditenagai oleh **Google Gemini 3.8-Flash**, bot ini memproses bahasa natural (NLP) untuk mencatat transaksi, mengelola inventaris, dan menyajikan laporan keuangan secara *real-time*.

## 🚀 Fitur Utama
* **Smart Function Calling:** Mengubah instruksi chat natural menjadi perintah database terstruktur (mencatat penjualan, restok barang, dan pengeluaran operasional).
* **Automated P&L Dashboard:** Menghitung Laba Kotor, Laba Bersih (Net Profit), HPP, dan Margin Profit secara otomatis.
* **Real-time Inventory Management:** Melacak dan memperbarui stok gudang secara presisi dengan SQLite.
* **Role-Based Access Control:** Keamanan *dashboard* finansial eksklusif hanya untuk ID Telegram Level Executive/Admin.

## 🛠️ Tech Stack
* **Language:** Python 3
* **AI Engine:** Google GenAI SDK (Gemini 3.8-Flash)
* **Database:** SQLite3
* **Interface:** Python-Telegram-Bot
* **Deployment:** Railway (Cloud 24/7)

## 💡 Arsitektur Sistem
Sistem ini mendemonstrasikan implementasi *AI Automation* praktis di mana LLM tidak sekadar menjawab teks, melainkan bertindak sebagai *decision engine* yang mengeksekusi *tools* eksternal (Database CRUD) melalui skema `FunctionDeclaration` yang terisolasi dan aman.