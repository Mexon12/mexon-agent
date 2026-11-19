import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from datetime import datetime
import time

app = FastAPI(title="AZ.KO Enterprise Suite - Executive Web Dashboard")

# --- DATA DUMMY REALISTIS UNTUK DEMO ---
SYSTEM_STATE = {
    "status": "HEALTHY",
    "error_log": None,
    "ai_fix_suggestion": None,
    "branches": [
        {"id": 1, "name": "Cabang Pusat", "omset": 48500000, "pengeluaran": 12300000, "laba": 36200000, "status": "Optimal"},
        {"id": 2, "name": "Cabang Lahat", "omset": 32750000, "pengeluaran": 8400000, "laba": 24350000, "status": "Optimal"},
    ],
    "inventory": [
        {"name": "Kopi Susu Gula Aren", "branch": "Cabang Pusat", "stok": 42, "status": "Aman"},
        {"name": "Biji Kopi Arabika 1kg", "branch": "Cabang Lahat", "stok": 2, "status": "KRITIS (Auto-PO Siap)"},
        {"name": "Cup Plastik 16oz", "branch": "Cabang Pusat", "stok": 150, "status": "Aman"},
        {"name": "Sirup Vanilla Premium", "branch": "Cabang Lahat", "stok": 3, "status": "Menipis"},
    ],
    "forensics": [
        {"time": "10:15 WIB", "actor": "Kasir_02 (Lahat)", "action": "CHECKOUT_POS", "risk": "Low (10%)"},
        {"time": "11:02 WIB", "actor": "Sistem_Otonom", "action": "AUTO_PO_TRIGGER", "risk": "Info (0%)"},
    ]
}

HTML_DASHBOARD = """
<!DOCTYPE html>
<html lang="id">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>AZ.KO Enterprise Suite | Executive AI Dashboard</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
    <style>
        body { font-family: 'Inter', sans-serif; background-color: #0b0f19; color: #e2e8f0; }
        .glass-card { background: rgba(17, 24, 39, 0.85); border: 1px solid rgba(255, 255, 255, 0.08); backdrop-filter: blur(12px); }
        .scrollbar-hide::-webkit-scrollbar { display: none; }
    </style>
</head>
<body class="min-h-screen p-4 md:p-6">

    <!-- TOP NAVBAR -->
    <header class="flex flex-wrap justify-between items-center mb-6 pb-4 border-b border-slate-800">
        <div class="flex items-center gap-3">
            <div class="w-10 h-10 rounded-xl bg-indigo-600 flex items-center justify-center font-bold text-white text-lg shadow-lg shadow-indigo-500/30">
                AZ
            </div>
            <div>
                <h1 class="text-xl font-bold text-white tracking-tight">AZ.KO Enterprise Suite <span class="text-xs bg-indigo-500/20 text-indigo-300 px-2 py-0.5 rounded-full ml-2">v14.2 Web AI</span></h1>
                <p class="text-xs text-slate-400">Multi-Branch Autonomous ERP & AI Command Center</p>
            </div>
        </div>
        <div class="flex items-center gap-3 mt-3 md:mt-0">
            <span id="system-badge" class="flex items-center gap-2 text-xs font-medium px-3 py-1.5 rounded-full bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">
                <span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse"></span>
                AI Core & Database: ONLINE
            </span>
            <button onclick="simulateError()" class="text-xs bg-rose-600/20 hover:bg-rose-600/40 text-rose-300 border border-rose-500/30 px-3 py-1.5 rounded-lg transition">
                ⚡ Simulasi Bug Sistem
            </button>
        </div>
    </header>

    <!-- KPI CARDS -->
    <div class="grid grid-cols-1 md:grid-cols-4 gap-4 mb-6">
        <div class="glass-card p-4 rounded-2xl">
            <p class="text-xs text-slate-400 mb-1">Total Omset Konsolidasi</p>
            <h2 class="text-2xl font-bold text-white">Rp 81.250.000</h2>
            <p class="text-xs text-emerald-400 mt-1">▲ +14.2% dari minggu lalu</p>
        </div>
        <div class="glass-card p-4 rounded-2xl">
            <p class="text-xs text-slate-400 mb-1">Laba Bersih Korporat</p>
            <h2 class="text-2xl font-bold text-emerald-400">Rp 60.550.000</h2>
            <p class="text-xs text-slate-400 mt-1">Margin Bersih: 74.5%</p>
        </div>
        <div class="glass-card p-4 rounded-2xl">
            <p class="text-xs text-slate-400 mb-1">Status Stok Cabang</p>
            <h2 class="text-2xl font-bold text-amber-400">1 Item Kritis</h2>
            <p class="text-xs text-amber-300 mt-1">Auto-PO siap disetujui</p>
        </div>
        <div class="glass-card p-4 rounded-2xl">
            <p class="text-xs text-slate-400 mb-1">Immutable Forensics</p>
            <h2 class="text-2xl font-bold text-indigo-400">0 Fraud</h2>
            <p class="text-xs text-slate-400 mt-1">Audit Trail & PIN Terkunci</p>
        </div>
    </div>

    <!-- MAIN GRID: ANALYTICS + AI CHAT -->
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-6 mb-6">
        
        <!-- LEFT 2 COLUMNS: CHART & TABLES -->
        <div class="lg:col-span-2 space-y-6">
            
            <!-- CHART -->
            <div class="glass-card p-5 rounded-2xl">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="font-semibold text-white">Performa Finansial Antar Cabang</h3>
                    <span class="text-xs text-slate-400">Real-time Sync</span>
                </div>
                <div class="h-56">
                    <canvas id="branchChart"></canvas>
                </div>
            </div>

            <!-- INVENTORY & FORECASTING -->
            <div class="glass-card p-5 rounded-2xl">
                <h3 class="font-semibold text-white mb-3">🔮 AI Predictive Stock & Inventaris Cabang</h3>
                <div class="overflow-x-auto">
                    <table class="w-full text-left text-sm">
                        <thead class="text-xs text-slate-400 border-b border-slate-800">
                            <tr>
                                <th class="pb-2">Produk</th>
                                <th class="pb-2">Cabang</th>
                                <th class="pb-2">Sisa Stok</th>
                                <th class="pb-2">Status AI</th>
                            </tr>
                        </thead>
                        <tbody class="divide-y divide-slate-800/60">
                            <tr>
                                <td class="py-2.5 font-medium text-white">Kopi Susu Gula Aren</td>
                                <td class="py-2.5 text-slate-300">Cabang Pusat</td>
                                <td class="py-2.5">42 unit</td>
                                <td class="py-2.5"><span class="px-2 py-0.5 text-xs rounded-full bg-emerald-500/10 text-emerald-400">🟢 Aman (14 hari)</span></td>
                            </tr>
                            <tr>
                                <td class="py-2.5 font-medium text-white">Biji Kopi Arabika 1kg</td>
                                <td class="py-2.5 text-slate-300">Cabang Lahat</td>
                                <td class="py-2.5 text-rose-400 font-bold">2 unit</td>
                                <td class="py-2.5"><span class="px-2 py-0.5 text-xs rounded-full bg-rose-500/10 text-rose-400">🔴 KRITIS (Auto-PO Siap)</span></td>
                            </tr>
                            <tr>
                                <td class="py-2.5 font-medium text-white">Sirup Vanilla Premium</td>
                                <td class="py-2.5 text-slate-300">Cabang Lahat</td>
                                <td class="py-2.5 text-amber-400">3 unit</td>
                                <td class="py-2.5"><span class="px-2 py-0.5 text-xs rounded-full bg-amber-500/10 text-amber-400">🟡 Reorder 3 Hari Lagi</span></td>
                            </tr>
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <!-- RIGHT COLUMN: AI CFO ASSISTANT CHAT -->
        <div class="glass-card p-5 rounded-2xl flex flex-col h-[540px]">
            <div class="flex items-center justify-between pb-3 border-b border-slate-800">
                <div>
                    <h3 class="font-semibold text-white">🤖 AZ.KO AI CFO & Advisor</h3>
                    <p class="text-xs text-slate-400">Tanya data cabang, pajak PPN, atau strategi</p>
                </div>
            </div>

            <!-- CHAT MESSAGES -->
            <div id="chat-box" class="flex-1 overflow-y-auto py-4 space-y-3 text-sm scrollbar-hide">
                <div class="bg-slate-800/80 p-3 rounded-xl rounded-tl-none text-slate-200">
                    Halo Bos! Saya terhubung langsung ke database <b>Cabang Pusat</b> dan <b>Cabang Lahat</b>. Ada laporan atau analisis yang ingin dicek hari ini?
                </div>
            </div>

            <!-- QUICK PROMPTS -->
            <div class="flex gap-1.5 overflow-x-auto pb-2 mb-2 scrollbar-hide">
                <button onclick="sendQuick('Evaluasi omset cabang Lahat')" class="whitespace-nowrap text-xs bg-slate-800 hover:bg-slate-700 text-indigo-300 px-2.5 py-1 rounded-lg border border-slate-700">📊 Evaluasi Lahat</button>
                <button onclick="sendQuick('Cek estimasi pajak PPN')" class="whitespace-nowrap text-xs bg-slate-800 hover:bg-slate-700 text-indigo-300 px-2.5 py-1 rounded-lg border border-slate-700">📑 Pajak PPN</button>
                <button onclick="sendQuick('Rekomendasi balancing stok')" class="whitespace-nowrap text-xs bg-slate-800 hover:bg-slate-700 text-indigo-300 px-2.5 py-1 rounded-lg border border-slate-700">⚖️ Balancing Stok</button>
            </div>

            <!-- INPUT -->
            <div class="flex gap-2">
                <input id="chat-input" type="text" placeholder="Ketik perintah ke AI..." onkeypress="if(event.key==='Enter') sendChat()"
                    class="flex-1 bg-slate-900 border border-slate-700 rounded-xl px-3 py-2 text-sm text-white focus:outline-none focus:border-indigo-500">
                <button onclick="sendChat()" class="bg-indigo-600 hover:bg-indigo-500 text-white px-4 py-2 rounded-xl text-sm font-medium transition">
                    Kirim
                </button>
            </div>
        </div>
    </div>

    <!-- BOTTOM PANEL: AI SUPPORT & SELF-HEALING AGENT -->
    <div id="support-panel" class="glass-card p-5 rounded-2xl border border-slate-800 transition-all">
        <div class="flex flex-wrap justify-between items-center gap-4">
            <div class="flex items-center gap-3">
                <div id="support-icon" class="w-10 h-10 rounded-xl bg-emerald-500/10 text-emerald-400 flex items-center justify-center text-xl">
                    🛡️
                </div>
                <div>
                    <h3 class="font-semibold text-white">AI Support & Self-Healing Sentinel (Agent #2)</h3>
                    <p id="support-desc" class="text-xs text-slate-400">Memantau FastAPI Backend, PostgreSQL Pool & Webhook 24/7. Tidak ada anomali kode terdeteksi.</p>
                </div>
            </div>
            <div id="support-actions" class="hidden flex items-center gap-2">
                <button onclick="applyAutoFix()" class="bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold px-4 py-2 rounded-xl shadow-lg shadow-emerald-500/20 transition">
                    ✅ Terapkan Perbaikan AI (1-Click Fix)
                </button>
            </div>
        </div>

        <!-- DIAGNOSTIC LOG BOX (APPEARS ON ERROR) -->
        <div id="diagnostic-box" class="hidden mt-4 p-4 rounded-xl bg-slate-950 border border-rose-500/30 text-xs font-mono space-y-2">
            <div class="text-rose-400 font-bold">⚠️ [ROOT CAUSE ANALYSIS OLEH AI SUPPORT AGENT]:</div>
            <div id="error-detail" class="text-slate-300"></div>
            <div class="text-emerald-400 font-bold pt-2">💡 [PATCH KODE OTOMATIS YANG DISIAPKAN]:</div>
            <pre id="patch-code" class="bg-slate-900 p-2.5 rounded-lg text-emerald-300 overflow-x-auto"></pre>
        </div>
    </div>

    <script>
        // Render Chart
        const ctx = document.getElementById('branchChart').getContext('2d');
        new Chart(ctx, {
            type: 'bar',
            data: {
                labels: ['Cabang Pusat', 'Cabang Lahat'],
                datasets: [
                    { label: 'Omset (Rp)', data: [48500000, 32750000], backgroundColor: '#6366f1', borderRadius: 6 },
                    { label: 'Laba Bersih (Rp)', data: [36200000, 24350000], backgroundColor: '#10b981', borderRadius: 6 },
                    { label: 'Pengeluaran (Rp)', data: [12300000, 8400000], backgroundColor: '#f43f5e', borderRadius: 6 }
                ]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: { legend: { labels: { color: '#cbd5e1', font: { size: 11 } } } },
                scales: {
                    x: { ticks: { color: '#94a3b8' }, grid: { display: false } },
                    y: { ticks: { color: '#94a3b8' }, grid: { color: 'rgba(255,255,255,0.05)' } }
                }
            }
        });

        function sendQuick(text) {
            document.getElementById('chat-input').value = text;
            sendChat();
        }

        async function sendChat() {
            const input = document.getElementById('chat-input');
            const msg = input.value.trim();
            if (!msg) return;

            const chatBox = document.getElementById('chat-box');
            chatBox.innerHTML += `<div class="bg-indigo-600 text-white p-3 rounded-xl rounded-tr-none ml-8">${msg}</div>`;
            input.value = '';
            chatBox.scrollTop = chatBox.scrollHeight;

            const res = await fetch('/api/chat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ message: msg })
            });
            const data = await res.json();
            chatBox.innerHTML += `<div class="bg-slate-800/90 border border-slate-700 text-slate-200 p-3 rounded-xl rounded-tl-none mr-6 whitespace-pre-line">${data.reply}</div>`;
            chatBox.scrollTop = chatBox.scrollHeight;
        }

        async function simulateError() {
            const res = await fetch('/api/simulate-error', { method: 'POST' });
            const data = await res.json();

            document.getElementById('system-badge').className = "flex items-center gap-2 text-xs font-medium px-3 py-1.5 rounded-full bg-rose-500/10 text-rose-400 border border-rose-500/30";
            document.getElementById('system-badge').innerHTML = `<span class="w-2 h-2 rounded-full bg-rose-500 animate-ping"></span> ALERT: Bug Terdeteksi (AI Menganalisis)`;
            
            document.getElementById('support-panel').classList.add('border-rose-500/50', 'bg-rose-950/10');
            document.getElementById('support-icon').className = "w-10 h-10 rounded-xl bg-rose-500/20 text-rose-400 flex items-center justify-center text-xl";
            document.getElementById('support-icon').innerText = "🚨";
            document.getElementById('support-desc').innerText = "Error tertangkap di modul POS Sync! AI Support Agent telah menyiapkan patch perbaikan otomatis.";
            
            document.getElementById('support-actions').classList.remove('hidden');
            document.getElementById('diagnostic-box').classList.remove('hidden');
            document.getElementById('error-detail').innerText = data.error;
            document.getElementById('patch-code').innerText = data.patch;
        }

        async function applyAutoFix() {
            await fetch('/api/apply-fix', { method: 'POST' });

            document.getElementById('system-badge').className = "flex items-center gap-2 text-xs font-medium px-3 py-1.5 rounded-full bg-emerald-500/10 text-emerald-400 border border-emerald-500/20";
            document.getElementById('system-badge').innerHTML = `<span class="w-2 h-2 rounded-full bg-emerald-400 animate-pulse"></span> AI Core & Database: ONLINE (Patched)`;

            document.getElementById('support-panel').classList.remove('border-rose-500/50', 'bg-rose-950/10');
            document.getElementById('support-icon').className = "w-10 h-10 rounded-xl bg-emerald-500/10 text-emerald-400 flex items-center justify-center text-xl";
            document.getElementById('support-icon').innerText = "✅";
            document.getElementById('support-desc').innerText = "Patch berhasil diterapkan! Server FastAPI kembali sehat dan notifikasi terkirim ke Telegram Developer.";
            
            document.getElementById('support-actions').classList.add('hidden');
            document.getElementById('diagnostic-box').classList.add('hidden');
        }
    </script>
</body>
</html>
"""

@app.get("/", response_class=HTMLResponse)
async def get_dashboard():
    return HTML_DASHBOARD

@app.post("/api/chat")
async def chat_with_cfo(request: Request):
    body = await request.json()
    msg = body.get("message", "").lower()

    if "lahat" in msg or "omset" in msg or "evaluasi" in msg:
        reply = (
            "📊 **Analisis Eksekutif Cabang Lahat:**\n"
            "• Omset: Rp 32.750.000 | Laba Bersih: Rp 24.350.000\n"
            "• Efisiensi biaya operasional sangat baik (25.6%).\n"
            "• **Saran AI:** Segera setujui Auto-PO untuk *Biji Kopi Arabika 1kg* (sisa 2 unit) agar tidak kehilangan potensi omset akhir pekan."
        )
    elif "pajak" in msg or "ppn" in msg:
        reply = (
            "📑 **Laporan Kepatuhan PPN (11%):**\n"
            "• Total Omset Bruto: Rp 81.250.000\n"
            "• Estimasi Kewajiban PPN: Rp 8.937.500\n"
            "• Status: 🟢 Audit-Ready (Siap Ekspor Excel 7-Sheet)."
        )
    elif "balancing" in msg or "stok" in msg:
        reply = (
            "⚖️ **Rekomendasi Multi-Branch Stock Balancing:**\n"
            "• *Cup Plastik 16oz* berlebih di **Cabang Pusat** (150 unit).\n"
            "• **Saran:** Transfer 40 unit ke **Cabang Lahat** untuk menyeimbangkan kebutuhan operasional 2 minggu ke depan."
        )
    else:
        reply = (
            "🤖 **AZ.KO CFO Advisor:**\n"
            "Kondisi kas kedua cabang dalam status **Surplus Sehat (Rp 60,55 Juta)**. Seluruh transaksi kasir tervalidasi PIN & bebas anomali fraud."
        )
    return JSONResponse({"reply": reply})

@app.post("/api/simulate-error")
async def simulate_error():
    return JSONResponse({
        "error": "KeyError: 'branch_id' pada endpoint /api/v1/sync-transaction (Baris 569). Payload dari kasir POS tidak menyertakan ID cabang.",
        "patch": "# Auto-Generated Fix oleh AZ.KO Sentinel:\nbranch_id = int(data.get('branch_id') or 1)  # Fallback aman ke Cabang Pusat"
    })

@app.post("/api/apply-fix")
async def apply_fix():
    return JSONResponse({"status": "patched"})

if __name__ == "__main__":
    print("🚀 AZ.KO Executive Web Dashboard siap! Buka browser ke: http://127.0.0.1:8000")
    uvicorn.run(app, host="127.0.0.1", port=8000)