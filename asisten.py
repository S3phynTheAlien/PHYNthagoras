"""
Asisten Belajar PHYNthagoras (backend).

Alur:  browser siswa  ->  /api/asisten (Flask, file ini)  ->  layanan AI
Layanan AI dipilih lewat AI_PENYEDIA di .env: deepseek, groq, atau openrouter.
API Key HANYA disimpan di sini (dibaca dari file .env atau Environment
Variables di hosting), tidak pernah dikirim ke browser.

Aturan cara asisten membimbing siswa (Mathematical Literacy, RMT,
Cognitive Load) ada di file asisten_aturan.md supaya mudah diedit.
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

from flask import Blueprint, jsonify, request

FOLDER = Path(__file__).parent
asisten = Blueprint("asisten", __name__)


# ---------------------------------------------------------------
# 1. Baca file .env (format: NAMA=nilai). Tanpa library tambahan.
#    Nilai yang sudah ada di Environment Variables hosting tidak ditimpa.
# ---------------------------------------------------------------
def baca_env():
    file_env = FOLDER / ".env"
    if not file_env.exists():
        return
    for baris in file_env.read_text(encoding="utf-8").splitlines():
        baris = baris.strip()
        if not baris or baris.startswith("#") or "=" not in baris:
            continue
        nama, nilai = baris.split("=", 1)
        os.environ.setdefault(nama.strip(), nilai.strip().strip('"').strip("'"))


baca_env()

# Layanan AI yang bisa dipakai. Semuanya memakai format "OpenAI-compatible",
# jadi cara memanggilnya sama; yang beda hanya alamat, model, dan API Key.
PENYEDIA = {
    "deepseek": {"nama": "DeepSeek", "alamat": "https://api.deepseek.com/chat/completions",
                 "kunci": "DEEPSEEK_API_KEY", "model": "deepseek-chat",
                 "saldo": "platform.deepseek.com"},
    "groq": {"nama": "Groq", "alamat": "https://api.groq.com/openai/v1/chat/completions",
             "kunci": "GROQ_API_KEY", "model": "qwen/qwen3.8-27b",
             "saldo": "console.groq.com"},
    "openrouter": {"nama": "OpenRouter", "alamat": "https://openrouter.ai/api/v1/chat/completions",
                   "kunci": "OPENROUTER_API_KEY", "model": "deepseek/deepseek-chat",
                   "saldo": "openrouter.ai"},
}
PILIHAN = os.environ.get("AI_PENYEDIA", "groq").strip().lower()
AI = PENYEDIA.get(PILIHAN, PENYEDIA["groq"])
MODEL = (os.environ.get("AI_MODEL") or os.environ.get("DEEPSEEK_MODEL" if AI is PENYEDIA["deepseek"] else "", "")
         or AI["model"]).strip()

# Web yang boleh memanggil backend ini (CORS).
# Laptop selalu boleh; alamat web GitHub Pages ditulis di IZIN_ASAL pada .env
# (atau Environment Variables di hosting), dipisah koma.
IZIN_ASAL = ["http://127.0.0.1:5000", "http://localhost:5000"] + [
    a.strip().rstrip("/") for a in os.environ.get("IZIN_ASAL", "").split(",") if a.strip()]

# Batas supaya biaya API tetap kecil
MAKS_RIWAYAT = 12       # jumlah pesan terakhir yang dikirim ke AI
MAKS_HURUF = 800        # panjang maksimal satu pesan siswa
MAKS_TOKEN_JAWABAN = 400


# ---------------------------------------------------------------
# 2. Aturan untuk AI (system prompt) dari asisten_aturan.md
#    Komentar <!-- ... --> di file itu tidak ikut dikirim ke AI.
# ---------------------------------------------------------------
def aturan_asisten():
    teks = (FOLDER / "asisten_aturan.md").read_text(encoding="utf-8")
    while "<!--" in teks and "-->" in teks:
        awal = teks.index("<!--")
        akhir = teks.index("-->", awal) + 3
        teks = teks[:awal] + teks[akhir:]
    return teks.strip()


def tanpa_latex(teks):
    r"""Ubah tulisan LaTeX sederhana ($c^2$, \sqrt{225}) menjadi simbol biasa (c², √225)."""
    ganti = [(r"\sqrt{", "√{"), (r"\times", "×"), (r"\cdot", "·"), (r"\div", ":"),
             (r"\neq", "≠"), (r"\approx", "≈"), (r"\leq", "≤"), (r"\geq", "≥"),
             (r"\le", "≤"), (r"\ge", "≥"),
             (r"\(", ""), (r"\)", ""), (r"\[", ""), (r"\]", ""), ("$", "")]
    for lama, baru in ganti:
        teks = teks.replace(lama, baru)
    teks = re.sub(r"√\{([^{}]*)\}", r"√\1", teks)
    teks = re.sub(r"\^\{?2\}?", "²", teks)
    teks = re.sub(r"\^\{?3\}?", "³", teks)
    return teks


def konteks_halaman(konteks):
    """Informasi tambahan: siswa sedang di halaman apa / mengerjakan soal apa."""
    if not isinstance(konteks, dict):
        return ""
    bagian = []
    if konteks.get("halaman"):
        bagian.append(f"Siswa sedang membuka halaman: {str(konteks['halaman'])[:120]}.")
    if konteks.get("soal"):
        bagian.append("Siswa sedang mengerjakan soal latihan berikut (JANGAN beri jawaban akhirnya):\n"
                      + str(konteks["soal"])[:600])
    return "\n".join(bagian)


# ---------------------------------------------------------------
# 3. Rute /api/asisten
#    Masukan (JSON): { "pesan": [{"peran": "siswa"|"asisten", "teks": "..."}],
#                      "konteks": {"halaman": "...", "soal": "..."} }
#    Keluaran (JSON): { "balasan": "..." }  atau  { "galat": "..." }
# ---------------------------------------------------------------
@asisten.route("/api/asisten", methods=["POST", "OPTIONS"])
def tanya_asisten():
    if request.method == "OPTIONS":
        return "", 204

    kunci = os.environ.get(AI["kunci"], "").strip()
    if not kunci:
        return jsonify(galat=f"Asisten belum aktif: {AI['kunci']} belum diisi di file .env."), 503

    data = request.get_json(silent=True) or {}
    riwayat = data.get("pesan")
    if not isinstance(riwayat, list) or not riwayat:
        return jsonify(galat="Pesan kosong."), 400

    pesan_ai = [{"role": "system", "content": aturan_asisten()}]
    tambahan = konteks_halaman(data.get("konteks"))
    if tambahan:
        pesan_ai.append({"role": "system", "content": tambahan})

    for p in riwayat[-MAKS_RIWAYAT:]:
        if not isinstance(p, dict):
            continue
        teks = str(p.get("teks", "")).strip()[:MAKS_HURUF]
        if teks:
            peran = "assistant" if p.get("peran") == "asisten" else "user"
            pesan_ai.append({"role": peran, "content": teks})

    if pesan_ai[-1]["role"] != "user":
        return jsonify(galat="Pesan terakhir harus dari siswa."), 400

    isi = json.dumps({
        "model": MODEL,
        "messages": pesan_ai,
        "temperature": 0.4,
        "max_tokens": MAKS_TOKEN_JAWABAN,
        "stream": False,
    }).encode("utf-8")
    permintaan = urllib.request.Request(AI["alamat"], data=isi, method="POST", headers={
        "User-Agent": "PHYNthagoras-Asisten/1.0",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {kunci}",
    })

    try:
        with urllib.request.urlopen(permintaan, timeout=60) as r:
            hasil = json.loads(r.read().decode("utf-8"))
        balasan = hasil["choices"][0]["message"]["content"] or ""
        # beberapa model menulis proses berpikirnya di <think>...</think>; buang
        if "</think>" in balasan:
            balasan = balasan.split("</think>", 1)[1]
        balasan = tanpa_latex(balasan).strip()
        if not balasan:
            return jsonify(galat="Asisten belum bisa menjawab. Coba ulangi pertanyaanmu."), 502
    except urllib.error.HTTPError as e:
        pesan = {401: f"API Key {AI['nama']} salah atau tidak berlaku.",
                 402: f"Saldo {AI['nama']} habis. Isi ulang saldo di {AI['saldo']}.",
                 429: "Terlalu banyak pertanyaan sekaligus. Tunggu sebentar, lalu coba lagi."}
        return jsonify(galat=pesan.get(e.code, f"{AI['nama']} sedang bermasalah (kode {e.code}).")), 502
    except Exception:
        return jsonify(galat=f"Tidak bisa terhubung ke {AI['nama']}. Coba lagi sebentar lagi."), 502

    return jsonify(balasan=balasan)


# Cek cepat apakah backend menyala (buka /api/status di browser)
@asisten.route("/api/status")
def status_asisten():
    return jsonify(status="menyala", layanan=AI["nama"], model=MODEL,
                   api_key_terisi=bool(os.environ.get(AI["kunci"], "").strip()))


# CORS: izinkan web di GitHub Pages memanggil backend ini
@asisten.after_app_request
def izinkan_asal(respons):
    asal = request.headers.get("Origin", "").rstrip("/")
    if request.path.startswith("/api/") and asal in IZIN_ASAL:
        respons.headers["Access-Control-Allow-Origin"] = asal
        respons.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        respons.headers["Access-Control-Allow-Headers"] = "Content-Type"
        respons.headers["Vary"] = "Origin"
    return respons
