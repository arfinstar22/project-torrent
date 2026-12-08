"""Bot Telegram: unduh link Google Drive publik dan torrent, lalu kirim filenya.

Cara pakai: kirim link Drive publik atau link magnet / file .torrent ke bot.
"""
import asyncio
import html
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import threading
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pyrogram import Client, enums, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import config
import downloaders

MENU_TEXT = (
    "🤖 <b>Bot Unduh &amp; Unggah Super</b>\n\n"
    "Kirim ke chat ini:\n"
    "• <b>Google Drive</b> (file / folder publik)\n"
    "• <b>TeraBox, MediaFire, Pixeldrain, GoFile</b>\n"
    "• <b>Link Langsung HTTP/HTTPS</b> (video, zip, file apapun)\n"
    "• <b>YouTube, TikTok (no watermark), Reels, Twitter/X, FB</b>\n"
    "• <b>Torrent</b> (link magnet / file <code>.torrent</code>)\n\n"
    "⚡ <b>Kecepatan:</b> aria2 multi-koneksi (dapat disetel sesuai VPS).\n"
    "🎬 <b>Cover:</b> Poster landscape resmi (TMDB) + watermark otomatis.\n"
    "✂️ <b>Ukuran:</b> Video &gt; 2 GB otomatis dipotong rapi per part."
)

HELP_TEXT = (
    "📥 <b>Cara pakai</b>\n\n"
    "1. Kirim link apapun ke bot ini:\n"
    "   • Google Drive publik (file atau folder)\n"
    "   • TeraBox, MediaFire, Pixeldrain, GoFile\n"
    "   • Link langsung unduhan (URL file .mp4, .mkv, .zip, dll.)\n"
    "   • Link video sosial media (YouTube, TikTok, Instagram, dll.)\n"
    "   • Link magnet atau file <code>.torrent</code>\n"
    "2. Bot otomatis mengunduh dengan multi-koneksi kecepatan tinggi.\n"
    "3. Film/video otomatis diberi cover landscape resmi TMDB ber-watermark.\n"
    "4. Video &gt; 2 GB otomatis dipecah menjadi beberapa bagian (Part 1, Part 2).\n"
    "5. File diterima di chat ini, unduhan sementara langsung dihapus dari disk."
)

LIMITS_TEXT = (
    "📦 <b>Batas &amp; format</b>\n\n"
    "• Ukuran unggah: maksimal 2 GB per file (batas MTProto).\n"
    "• Thumbnail: JPEG maksimal 320 px, dengan watermark.\n"
    "• Drive: hanya link publik; folder tanpa progress per file.\n"
    "• Torrent: butuh peer/tracker, port default 6881.\n"
    "• Media: mp4/mkv/webm/mov/avi, mp3/flac/m4a/wav, jpg/png/webp, gif.\n"
    "• Format lain tetap dikirim sebagai dokumen.\n"
    "• Satu tugas per chat; kiriman berikutnya masuk antrian FIFO."
)

_queues: dict = {}
_queue_workers: dict = {}
_running: dict = {}
_active_cancel: dict = {}
_pending_watermark: set = set()


def _is_link(text: str) -> bool:
    lowered = text.lower()
    return (
        lowered.startswith(("http://", "https://", "magnet:"))
        or "drive.google.com" in lowered
    )


def _menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📥 Cara pakai", callback_data="menu:help"),
                InlineKeyboardButton("🖌 Watermark", callback_data="menu:wm"),
            ],
            [
                InlineKeyboardButton("📊 Status", callback_data="menu:status"),
                InlineKeyboardButton("📦 Batas & format", callback_data="menu:limits"),
            ],
        ]
    )


def _back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Menu", callback_data="menu:main")]]
    )


def _watermark_panel() -> str:
    current = config.watermark() or "(nonaktif)"
    return (
        "🖌 <b>Watermark thumbnail</b>\n\n"
        f"Sekarang: <code>{html.escape(current)}</code>\n\n"
        "Watermark hanya di cover video/GIF, bukan di dalam video.\n"
        "Tekan <b>Ganti</b>, lalu kirim teks baru (1-40 karakter)."
    )


def _watermark_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✏️ Ganti", callback_data="wm:edit"),
                InlineKeyboardButton("♻️ Reset", callback_data="wm:reset"),
            ],
            [InlineKeyboardButton("⬅️ Menu", callback_data="menu:main")],
        ]
    )


def _status_panel(chat_id: int) -> str:
    running = bool(_running.get(chat_id))
    waiting = _queues[chat_id].qsize() if chat_id in _queues else 0
    if running:
        state = "⏳ Sedang mengunduh/mengunggah"
    else:
        state = "✅ Tidak ada tugas"
    queue_line = f"\n🕒 Menunggu: {waiting} tugas" if waiting else ""
    return (
        "📊 <b>Status chat ini</b>\n\n"
        f"{state}{queue_line}\n"
        f"🖌 Watermark: <code>{html.escape(config.watermark() or '(nonaktif)')}</code>\n\n"
        "Tugas baru masuk antrian dan diproses berurutan."
    )


def _status_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔄 Segarkan", callback_data="menu:status")],
            [InlineKeyboardButton("⬅️ Menu", callback_data="menu:main")],
        ]
    )


def _queue_for(chat_id: int) -> asyncio.Queue:
    if chat_id not in _queues:
        _queues[chat_id] = asyncio.Queue()
        _queue_workers[chat_id] = asyncio.create_task(_queue_worker(chat_id))
    return _queues[chat_id]


async def _enqueue(chat_id: int, message: Message, label: str, job) -> None:
    """Masukkan tugas ke antrian chat; kirim satu pesan status per tugas."""
    queue = _queue_for(chat_id)
    if queue.qsize() >= config.MAX_QUEUE_SIZE:
        await message.reply_text(f"❌ Antrean penuh (maks. {config.MAX_QUEUE_SIZE} tugas menunggu). Coba lagi setelah ada tugas selesai.")
        return
    ahead = queue.qsize() + (1 if _running.get(chat_id) else 0)
    if ahead:
        status = await message.reply(f"🕒 Antrian #{ahead + 1}: {label}")
    else:
        status = await message.reply(f"⏳ Menyiapkan: {label}")
    await queue.put((status, job))


async def _queue_worker(chat_id: int) -> None:
    queue = _queues[chat_id]
    while True:
        status, job = await queue.get()
        _running[chat_id] = True
        cancel_event = threading.Event()
        _active_cancel[chat_id] = cancel_event
        try:
            try:
                await job(status, cancel_event)
            except TypeError as exc:
                # Backward-compatible for older in-process queue clients/tests.
                if "positional argument" not in str(exc):
                    raise
                await job(status)
        except InterruptedError:
            await _safe_edit(status, "⛔ Tugas dibatalkan.")
        except Exception as exc:
            await _safe_edit(status, f"❌ Gagal: {html.escape(str(exc))}")
        finally:
            _active_cancel.pop(chat_id, None)
            _running[chat_id] = False
            queue.task_done()


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _human_time(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return f"{total} dtk"
    if total < 3600:
        return f"{total // 60} mnt {total % 60} dtk"
    return f"{total // 3600} j {(total % 3600) // 60} mnt"


MEDIA_TYPES = {
    ".mp4": "video", ".m4v": "video", ".mkv": "video", ".webm": "video",
    ".mov": "video", ".avi": "video", ".mpg": "video", ".mpeg": "video",
    ".ts": "video", ".flv": "video", ".wmv": "video", ".3gp": "video",
    ".mp3": "audio", ".flac": "audio", ".m4a": "audio", ".aac": "audio",
    ".ogg": "audio", ".oga": "audio", ".opus": "audio", ".wav": "audio",
    ".wma": "audio",
    ".jpg": "photo", ".jpeg": "photo", ".png": "photo", ".webp": "photo",
    ".gif": "animation",
}


def _probe(path: Path):
    """Durasi/dimensi/judul lewat ffprobe. None kalau gagal."""
    if shutil.which("ffprobe") is None:
        return None
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        streams = json.loads(result.stdout).get("streams", [])
    except Exception:
        return None

    meta = {}
    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "video" and stream.get("width"):
            meta["width"] = int(stream["width"])
            meta["height"] = int(stream["height"])
        if kind in ("video", "audio") and stream.get("duration"):
            meta["duration"] = int(float(stream["duration"]))
        if kind == "audio":
            tags = stream.get("tags") or {}
            meta.setdefault("title", tags.get("title"))
            meta.setdefault("performer", tags.get("artist"))
    return meta or None


THUMB_MAX_SIDE = 320
THUMB_MAX_BYTES = 200 * 1024
POSTER_SOURCE_SIZE = "w780"
WATERMARK_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)


def _watermark_font(size: int):
    for name in WATERMARK_FONTS:
        if Path(name).exists():
            try:
                return ImageFont.truetype(name, size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def _watermark(path: Path) -> None:
    """Badge @handle di pojok kiri bawah thumbnail: rounded, semi-transparan."""
    text = config.watermark().strip()
    if not text:
        return
    try:
        with Image.open(path) as source:
            image = source.convert("RGB")
    except Exception:
        return

    width, height = image.size
    font = _watermark_font(max(11, round(width * 0.045)))
    probe = ImageDraw.Draw(image)
    box = probe.textbbox((0, 0), text, font=font)
    text_w, text_h = box[2] - box[0], box[3] - box[1]

    pad_x = round(font.size * 0.65)
    pad_y = round(font.size * 0.34)
    left = max(4, round(width * 0.025))
    bottom = height - max(4, round(height * 0.045))
    right = left + text_w + pad_x * 2
    top = bottom - text_h - pad_y * 2

    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rounded_rectangle(
        [left, top, right, bottom], radius=(bottom - top) // 2, fill=(0, 0, 0, 150)
    )
    draw.text(
        (left + pad_x - box[0], top + pad_y - box[1]),
        text,
        font=font,
        fill=(255, 255, 255, 255),
    )

    result = Image.alpha_composite(image.convert("RGBA"), overlay).convert("RGB")
    for quality in (92, 85, 78, 70):
        result.save(path, "JPEG", quality=quality, optimize=True, progressive=True)
        if path.stat().st_size <= THUMB_MAX_BYTES:
            return


def _thumb_time(meta) -> float:
    """Titik ambil cover: lewati intro, tapi jangan terlalu dalam.

    Pecahan 25% durasi, dibatasi 15 menit, supaya film panjang tidak
    mengambil frame dari tengah cerita. Video pendek pakai setengah durasi.
    """
    duration = (meta or {}).get("duration") or 0
    if duration <= 0:
        return 60.0
    if duration < 120:
        return duration / 2
    return min(duration * 0.25, 15 * 60)


_SERIES_TAG_RE = re.compile(
    r"\b(s\d{1,2}e\d{1,2}|s\d{1,2}|season\s*\d+|episode\s*\d+)\b",
    re.IGNORECASE,
)
_RELEASE_TAG_RE = re.compile(
    r"\b(s\d{1,2}e\d{1,2}|s\d{1,2}|season\s*\d+|episode\s*\d+|"
    r"2160p|1080p|720p|480p|360p|4k|uhd|hdr\d*|bluray|blu-ray|bdrip|brrip|"
    r"web-?dl|web-?rip|webrip|hdrip|dvdrip|hdtc|hdcam|cam|telesync|remux|"
    r"x264|x265|h\.?264|h\.?265|hevc|avc|10bit|8bit|aac[\d.]*|ac3|eac3|ddp?[\d.]*|dts|atmos|truehd|"
    r"sub\s*indo|indo\s*sub|nf|amzn|dsnp|hmax|atvp|uncut|extended|remastered|proper|repack|"
    r"yts(\.mx)?|pahe|rarbg|psa)\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"(?:^|[\s(\[{])((?:19|20)\d{2})(?=$|[\s)\]}])")


def _parse_media_query(filename: str) -> tuple[str, str | None, bool]:
    """Ekstrak (judul_bersih, tahun_rilis, is_series) dari nama file."""
    stem = re.sub(r"\.[a-zA-Z0-9]{2,4}$", "", filename)
    stem = re.sub(r"\.part\d+$", "", stem, flags=re.IGNORECASE)
    name = re.sub(r"[._]", " ", stem)
    is_series = bool(_SERIES_TAG_RE.search(name))

    max_year = time.localtime().tm_year + 2
    year_match = None
    for m in _YEAR_RE.finditer(name):
        val = int(m.group(1))
        # Tahun rilis selalu berada setelah judul (start > 0), bukan judul film seperti "1917".
        if m.start(1) > 0 and 1920 <= val <= max_year:
            year_match = m

    year = year_match.group(1) if year_match else None
    if year_match:
        name = name[:year_match.start(1)]

    tag_match = _RELEASE_TAG_RE.search(name)
    if tag_match and tag_match.start() > 0:
        name = name[:tag_match.start()]

    name = re.sub(r"[\[\(\{].*?[\]\)\}]", "", name)
    name = _RELEASE_TAG_RE.sub("", name)
    name = re.sub(r"[^\w\s'-]", " ", name)
    name = re.sub(r"\s+", " ", name).strip(" -'")
    return name, year, is_series


def _clean_movie_title(filename: str) -> tuple[str, str | None]:
    title, year, _ = _parse_media_query(filename)
    return title, year


def _norm_title(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    norm = norm.lower().replace("&", " and ")
    norm = re.sub(r"[^a-z0-9\s]", " ", norm)
    return re.sub(r"\s+", " ", norm).strip()


def _extract_year(text: str | None) -> int | None:
    if not text:
        return None
    m = re.search(r"\b(19\d{2}|20\d{2})\b", str(text))
    return int(m.group(1)) if m else None


def _score_candidate(
    titles: list[str],
    rel_year: int | None,
    popularity: float,
    query_title: str,
    target_year: int | None,
    max_year_diff: int | None,
) -> float | None:
    """Skor kandidat hanya jika judul cocok kuat dan tahun terverifikasi.

    Popularitas hanya pemutus seri setelah judul+tahun lolos, bukan kompensasi
    untuk perbedaan nama atau tanggal rilis yang tidak diketahui.
    """
    if target_year is not None:
        if rel_year is None or abs(rel_year - target_year) > (max_year_diff or 0):
            return None

    q_norm = _norm_title(query_title)
    q_stripped = re.sub(r"^(the|a|an)\s+", "", q_norm)
    if not q_norm:
        return None

    best_title_score = 0.0
    for raw in titles:
        c_norm = _norm_title(raw or "")
        if not c_norm:
            continue
        c_stripped = re.sub(r"^(the|a|an)\s+", "", c_norm)
        if c_norm == q_norm:
            best_title_score = max(best_title_score, 1000.0)
        elif c_stripped == q_stripped:
            best_title_score = max(best_title_score, 900.0)
        else:
            # Kesamaan sebagian hanya diterima pada judul panjang dan dengan
            # mayoritas token sama; tidak cocok hanya karena kata generik bersama.
            q_tokens, c_tokens = set(q_norm.split()), set(c_norm.split())
            if min(len(q_tokens), len(c_tokens)) >= 2:
                overlap = len(q_tokens & c_tokens)
                containment = overlap / min(len(q_tokens), len(c_tokens))
                if containment >= 0.8:
                    best_title_score = max(best_title_score, 500.0 + 300.0 * containment)

    if best_title_score < 800.0:
        return None
    year_score = 0.0
    if target_year is not None:
        year_score = 500.0 if rel_year == target_year else 150.0
    return best_title_score + year_score + min(max(popularity, 0.0), 50.0)

def _fetch_json(url: str, timeout: int = 5) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _pick_tmdb_backdrop(
    results: list[dict],
    query_title: str,
    target_year: int | None,
    max_year_diff: int | None,
) -> str | None:
    best_score = -1.0
    best_path = None
    for item in results:
        backdrop = item.get("backdrop_path")
        if not backdrop:
            continue
        titles = [
            item.get("title") or "",
            item.get("original_title") or "",
            item.get("name") or "",
            item.get("original_name") or "",
        ]
        rel_year = _extract_year(item.get("release_date") or item.get("first_air_date"))
        score = _score_candidate(
            titles,
            rel_year,
            float(item.get("popularity") or 0),
            query_title,
            target_year,
            max_year_diff,
        )
        if score is not None and score > best_score:
            best_score = score
            best_path = backdrop
    return f"https://image.tmdb.org/t/p/{POSTER_SOURCE_SIZE}{best_path}" if best_path else None


def _get_backdrop_url(
    title: str, year: str | None = None, is_series: bool = False
) -> str | None:
    if not title:
        return None
    target_year = int(year) if year else None

    # 1. Coba TMDB dengan API key resmi (pakai primary_release_year agar film lama re-release tidak nyasar)
    tmdb_key = getattr(config, "TMDB_API_KEY", "") or os.getenv("TMDB_API_KEY", "")
    if tmdb_key:
        q = urllib.parse.quote(title)
        searches: list[tuple[str, str, int | None]] = []
        if is_series:
            if target_year:
                searches.append(("tv", f"&first_air_date_year={target_year}", 0))
            searches.append(("tv", "", None))
            searches.append(
                ("movie", f"&primary_release_year={target_year}" if target_year else "", 0 if target_year else None)
            )
        else:
            if target_year:
                searches.append(("movie", f"&primary_release_year={target_year}", 0))
                # Tahun file harus cocok persis; pencarian tanpa tahun tetap
                # boleh, tetapi hasilnya difilter ketat di _score_candidate.
                searches.append(("movie", "", 0))
                searches.append(("tv", f"&first_air_date_year={target_year}", 0))
                searches.append(("tv", "", 0))
            else:
                searches.append(("movie", "", None))
                searches.append(("tv", "", None))

        for endpoint, extra, max_diff in searches:
            try:
                url = f"https://api.themoviedb.org/3/search/{endpoint}?api_key={tmdb_key}&query={q}{extra}"
                data = _fetch_json(url)
                hit = _pick_tmdb_backdrop(
                    data.get("results", []), title, target_year, max_diff
                )
                if hit:
                    return hit
            except Exception:
                pass

    # 2. Coba Cinemeta (fallback gratis, tanpa API key) dengan scoring judul & tahun
    cats = ("series", "movie") if is_series else ("movie", "series")
    max_diff = 0 if target_year else None
    for cat in cats:
        query = urllib.parse.quote(f"{title} {year}" if year else title)
        url = f"https://v3-cinemeta.strem.io/catalog/{cat}/top/search={query}.json"
        try:
            metas = _fetch_json(url).get("metas", [])
            best_score = -1.0
            best_bg = None
            for idx, meta in enumerate(metas):
                bg = meta.get("background")
                if not bg:
                    continue
                rel_year = _extract_year(meta.get("releaseInfo") or meta.get("year"))
                score = _score_candidate(
                    [meta.get("name") or ""],
                    rel_year,
                    max(0.0, 10.0 - idx),
                    title,
                    target_year,
                    max_diff,
                )
                if score is not None and score > best_score:
                    best_score = score
                    best_bg = bg
            if best_bg:
                return best_bg
        except Exception:
            pass
    return None


_GENERIC_TITLE_RE = re.compile(
    r"^(video|film|movie|real|gray|test|sample|clip|download|downloaded file|screen recording|vid|img|output|untitled)(\s*\d+)?$",
    re.IGNORECASE,
)


def _movie_backdrop_thumb(path: Path) -> Path | None:
    """Ambil artwork film/seri beresolusi tinggi lalu siapkan JPEG thumb Telegram.

    Sumber poster diambil dari TMDB ukuran w780; Telegram MTProto mensyaratkan
    thumbnail JPEG <=200 KB dengan sisi terpanjang <=320 px.
    """
    title, year, is_series = _parse_media_query(path.name)
    if not title or len(title) < 2:
        return None
    if year is None and not is_series and _GENERIC_TITLE_RE.match(title):
        return None

    backdrop_url = _get_backdrop_url(title, year, is_series=is_series)
    if not backdrop_url:
        return None

    target = path.with_suffix(".thumb.jpg")
    try:
        req = urllib.request.Request(backdrop_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read()

        with Image.open(io.BytesIO(content)) as img:
            img = img.convert("RGB")
            orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0:
                return None
            factor = min(1.0, THUMB_MAX_SIDE / max(orig_w, orig_h))
            target_w = max(1, round(orig_w * factor))
            target_h = max(1, round(orig_h * factor))
            resized = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
            # Poster full-size disimpan sementara saja. Output harus memenuhi
            # batas Telegram, dengan penurunan kualitas bertahap untuk file besar.
            for quality in (92, 86, 78, 70, 62):
                resized.save(target, "JPEG", quality=quality, optimize=True, progressive=True)
                if 0 < target.stat().st_size <= THUMB_MAX_BYTES:
                    break

        _watermark(target)
        if target.exists() and 0 < target.stat().st_size <= THUMB_MAX_BYTES:
            with Image.open(target) as thumb:
                if max(thumb.size) <= THUMB_MAX_SIDE:
                    return target
    except Exception:
        target.unlink(missing_ok=True)
    return None


def _thumb(path: Path, meta):
    """Ambil satu frame video sebagai cover JPEG. None kalau gagal.

    Telegram hanya menerima JPEG <=200 KB, sisi terpanjang <=320 px, jadi
    resolusi mengikuti batas itu dan tidak pernah di-upscale dari video kecil.
    """
    if meta is not None or shutil.which("ffprobe") is None:
        backdrop = _movie_backdrop_thumb(path)
        if backdrop:
            return backdrop

    if shutil.which("ffmpeg") is None:
        return None

    source = path.with_suffix(".thumb.png")
    target = path.with_suffix(".thumb.jpg")
    at = _thumb_time(meta)

    # Sesuaikan skala dengan resolusi asli video; jangan upscale.
    width = (meta or {}).get("width") or 0
    height = (meta or {}).get("height") or 0
    if width and height:
        factor = min(1.0, THUMB_MAX_SIDE / max(width, height))
        scale = f"scale={max(1, round(width * factor))}:{max(1, round(height * factor))}:flags=lanczos"
    else:
        scale = f"scale={THUMB_MAX_SIDE}:{THUMB_MAX_SIDE}:force_original_aspect_ratio=decrease:flags=lanczos"

    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-ss", f"{at:.2f}",
                "-i", str(path),
                # thumbnail memilih frame paling representatif dari 100 frame,
                # supaya cover tidak jatuh di frame hitam.
                "-vf", f"thumbnail=100,{scale}",
                "-frames:v", "1",
                str(source),
            ],
            capture_output=True,
            timeout=60,
        )
        if not source.exists() or source.stat().st_size == 0:
            return None
        _watermark(source)
        with Image.open(source) as image:
            image.convert("RGB").save(
                target, "JPEG", quality=92, optimize=True, progressive=True
            )
    except Exception:
        return None
    finally:
        source.unlink(missing_ok=True)

    if not target.exists() or not 0 < target.stat().st_size <= THUMB_MAX_BYTES:
        target.unlink(missing_ok=True)
        return None
    return target


async def _safe_edit(message: Message, text: str) -> None:
    try:
        await message.edit_text(text)
    except Exception:
        pass


class _Progress:
    """Pesan status berisi progress bar, kecepatan, dan ETA.

    update() dipanggil berkala dan membatasi edit Telegram tiap INTERVAL detik.
    """

    BAR_WIDTH = 20
    INTERVAL = 3.0

    def __init__(self, message: Message, label: str):
        self.message = message
        self.label = label
        self.last_edit = 0.0
        self.last_value = 0
        self.last_tick = time.monotonic()
        self.last_text = None

    def set_label(self, label: str) -> None:
        if label == self.label:
            return
        self.label = label
        # Fase baru: mulai hitung ulang dari nol supaya kecepatan tidak negatif.
        self.last_edit = 0.0
        self.last_value = 0
        self.last_tick = time.monotonic()

    def bind_cancel(self, event) -> None:
        self.cancel_event = event

    async def update(self, current: int, total: int, detail: str = "") -> None:
        if getattr(self, "cancel_event", None) and self.cancel_event.is_set():
            raise InterruptedError("Tugas dibatalkan")
        now = time.monotonic()
        if now - self.last_edit < self.INTERVAL:
            return
        elapsed = now - self.last_tick
        speed = (current - self.last_value) / elapsed if elapsed > 0 else 0
        self.last_edit = now
        self.last_value = current
        self.last_tick = now

        text = self._render(current, total, speed, detail)
        if text == self.last_text:
            return
        self.last_text = text
        await _safe_edit(self.message, text)

    async def finish(self, text: str) -> None:
        if text == self.last_text:
            return
        self.last_text = text
        await _safe_edit(self.message, text)

    def _render(self, current: int, total: int, speed: float, detail: str) -> str:
        if not total:
            return f"{self.label}\n{detail or 'memproses...'}"

        percent = min(100, int(current * 100 / total))
        filled = int(self.BAR_WIDTH * min(current, total) / total)
        bar = "█" * filled + "░" * (self.BAR_WIDTH - filled)
        eta = (total - current) / speed if speed > 0 else 0
        return (
            f"{self.label}\n"
            f"<code>[{bar}]</code> {percent}%\n"
            f"{_human(current)} / {_human(total)}\n"
            f"⚡ {_human(int(speed))}/s • ⏱ {_human_time(eta)}"
        )


async def _send_media(
    client: Client, message: Message, path: Path, kind: str, meta, thumb, base: dict
) -> None:
    if kind == "video":
        await client.send_video(
            video=str(path),
            file_name=path.name,
            supports_streaming=True,
            duration=meta and meta.get("duration"),
            width=meta and meta.get("width"),
            height=meta and meta.get("height"),
            thumb=str(thumb) if thumb else None,
            **base,
        )
    elif kind == "audio":
        await client.send_audio(
            audio=str(path),
            file_name=path.name,
            duration=meta and meta.get("duration"),
            performer=meta and meta.get("performer"),
            title=meta and meta.get("title"),
            **base,
        )
    elif kind == "photo":
        await client.send_photo(photo=str(path), **base)
    elif kind == "animation":
        await client.send_animation(
            animation=str(path),
            file_name=path.name,
            duration=meta and meta.get("duration"),
            width=meta and meta.get("width"),
            height=meta and meta.get("height"),
            thumb=str(thumb) if thumb else None,
            **base,
        )
    else:
        await client.send_document(
            document=str(path), file_name=path.name, force_document=True, **base
        )


def _split_video_sync(path: Path, max_bytes: int) -> list[Path]:
    """Bagi video menjadi beberapa part jika melebihi max_bytes via ffmpeg -c copy."""
    if shutil.which("ffmpeg") is None:
        return []

    size = path.stat().st_size
    chunk_limit = min(max_bytes, 1950 * 1024 * 1024)
    num_parts = math.ceil(size / chunk_limit)
    if num_parts <= 1:
        return [path]

    meta = _probe(path)
    duration = (meta or {}).get("duration", 0)
    if duration <= 0:
        return []

    segment_time = int(duration / num_parts) + 1
    split_dir = path.parent / f"_split_{path.stem}"
    split_dir.mkdir(parents=True, exist_ok=True)
    out_pattern = str(split_dir / f"{path.stem}.part%02d{path.suffix}")

    try:
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-i", str(path),
                "-c", "copy",
                "-map", "0",
                "-segment_time", str(segment_time),
                "-f", "segment",
                "-reset_timestamps", "1",
                out_pattern,
            ],
            capture_output=True,
            timeout=600,
            check=True,
        )
        parts = sorted(split_dir.glob(f"{path.stem}.part*{path.suffix}"))
        if parts:
            return parts
    except Exception:
        shutil.rmtree(split_dir, ignore_errors=True)
    return []


async def _send_single(
    client: Client, message: Message, path: Path, progress: _Progress, label: str = ""
) -> None:
    size = path.stat().st_size
    disp_name = f"{label} {path.name}".strip() if label else path.name
    caption = f"<code>{html.escape(disp_name)}</code>\n{_human(size)}"
    kind = MEDIA_TYPES.get(path.suffix.lower(), "document")
    meta = _probe(path) if kind in ("video", "audio", "animation") else None
    thumb = _thumb(path, meta) if kind in ("video", "animation") else None
    base = {"chat_id": message.chat.id, "caption": caption, "progress": progress.update}
    if getattr(progress, "cancel_event", None) and progress.cancel_event.is_set():
        raise InterruptedError("Tugas dibatalkan")

    try:
        await _send_media(client, message, path, kind, meta, thumb, base)
    except InterruptedError:
        raise
    except Exception:
        if kind == "document":
            raise
        if thumb and kind in ("video", "animation"):
            # Cover ditolak Telegram: ulangi tanpa cover, jangan turun ke dokumen.
            try:
                await _send_media(client, message, path, kind, meta, None, base)
                return
            except Exception:
                pass
        # Codec/container ditolak Telegram: kirim ulang sebagai dokumen.
        await client.send_document(
            chat_id=message.chat.id,
            document=str(path),
            caption=caption,
            file_name=path.name,
            force_document=True,
            progress=progress.update,
        )
    finally:
        if thumb:
            thumb.unlink(missing_ok=True)


async def _send_file(client: Client, message: Message, path: Path, progress: _Progress) -> None:
    if getattr(progress, "cancel_event", None) and progress.cancel_event.is_set():
        raise InterruptedError("Tugas dibatalkan")
    size = path.stat().st_size
    max_bytes = config.MAX_UPLOAD_MB * 1024 * 1024
    kind = MEDIA_TYPES.get(path.suffix.lower(), "document")

    if size > max_bytes:
        if kind == "video":
            await progress.finish(f"✂️ File ({_human(size)}) > 2 GB. Memotong video...")
            loop = asyncio.get_running_loop()
            parts = await loop.run_in_executor(None, _split_video_sync, path, max_bytes)
            if parts and len(parts) > 1:
                try:
                    for idx, part in enumerate(parts, 1):
                        progress.set_label(f"📤 Mengunggah Bagian {idx}/{len(parts)}")
                        await _send_single(
                            client, message, part, progress, label=f"[Part {idx}/{len(parts)}]"
                        )
                    return
                finally:
                    split_dir = parts[0].parent
                    shutil.rmtree(split_dir, ignore_errors=True)
        await message.reply(f"❌ {html.escape(path.name)} terlalu besar ({_human(size)}).")
        return

    await _send_single(client, message, path, progress)


async def _deliver(
    client: Client, message: Message, paths: list, progress: _Progress, root: Path
) -> None:
    if len(paths) == 1:
        targets = paths
    else:
        # Banyak file: jadikan satu arsip supaya chat tidak dibanjiri pesan.
        if getattr(progress, "cancel_event", None) and progress.cancel_event.is_set():
            raise InterruptedError("Tugas dibatalkan")
        await progress.finish(f"📦 Membuat arsip dari {len(paths)} file...")
        # Arsip dibuat di luar root, kalau tidak zip akan memuat dirinya sendiri.
        archive = root.parent / root.name
        shutil.make_archive(str(archive), "zip", root_dir=str(root), base_dir=".")
        targets = [Path(f"{archive}.zip")]

    for index, path in enumerate(targets, 1):
        if getattr(progress, "cancel_event", None) and progress.cancel_event.is_set():
            raise InterruptedError("Tugas dibatalkan")
        progress.set_label(f"📤 Mengunggah {index}/{len(targets)}")
        await _send_file(client, message, path, progress)


async def _handle_gdrive(client: Client, message: Message, url: str) -> None:
    async def job(status, cancel_event):
        progress = _Progress(status, "⬇️ Mengunduh dari Google Drive")
        progress.bind_cancel(cancel_event)
        workdir = Path(tempfile.mkdtemp(prefix="gdrive_", dir=config.DOWNLOAD_DIR))
        try:
            kind = downloaders.parse_gdrive_url(url)
            state = {
                "current": 0,
                "total": 0,
                "detail": "mengunduh folder..." if kind and kind[0] == "folder"
                else "menghubungi Drive...",
            }

            def on_progress(current, total):
                state["current"] = current or 0
                state["total"] = total or 0

            loop = asyncio.get_running_loop()
            task = loop.run_in_executor(
                None, downloaders.download_gdrive, url, workdir, on_progress, cancel_event
            )
            while not task.done():
                if cancel_event.is_set():
                    raise InterruptedError("Tugas dibatalkan")
                await asyncio.sleep(1)
                await progress.update(state["current"], state["total"], state["detail"])

            paths = task.result()
            if cancel_event.is_set():
                raise InterruptedError("Tugas dibatalkan")
            progress.set_label(f"📤 Mengunggah {len(paths)} file")
            await _deliver(client, message, paths, progress, workdir)
            await progress.finish(f"✅ Selesai: {len(paths)} file terkirim")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    await _enqueue(message.chat.id, message, "Google Drive", job)


async def _handle_torrent(client: Client, message: Message, source: str) -> None:
    async def job(status, cancel_event):
        progress = _Progress(status, "⬇️ Mengunduh torrent")
        progress.bind_cancel(cancel_event)
        workdir = Path(tempfile.mkdtemp(prefix="torrent_", dir=config.DOWNLOAD_DIR))
        try:
            state = {"done": 0, "total": 0, "detail": "mencari metadata..."}

            def on_progress(done, total, detail):
                state.update(done=done, total=total, detail=detail)

            loop = asyncio.get_running_loop()
            task = loop.run_in_executor(
                None, downloaders.download_torrent, source, workdir, on_progress, cancel_event
            )
            while not task.done():
                if cancel_event.is_set():
                    raise InterruptedError("Tugas dibatalkan")
                await asyncio.sleep(1)
                await progress.update(state["done"], state["total"], state["detail"])

            paths = task.result()
            if cancel_event.is_set():
                raise InterruptedError("Tugas dibatalkan")
            progress.set_label(f"📤 Mengunggah {len(paths)} file")
            await _deliver(client, message, paths, progress, workdir)
            await progress.finish(f"✅ Selesai: {len(paths)} file terkirim")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    await _enqueue(message.chat.id, message, "torrent", job)


async def _handle_direct_download(
    client: Client, message: Message, name: str, download_fn
) -> None:
    async def job(status, cancel_event):
        progress = _Progress(status, f"⬇️ Mengunduh dari {name}")
        progress.bind_cancel(cancel_event)
        prefix = f"{name.lower().replace(' ', '_')}_"
        workdir = Path(tempfile.mkdtemp(prefix=prefix, dir=config.DOWNLOAD_DIR))
        try:
            state = {"current": 0, "total": 0, "detail": "menghubungi server..."}

            def on_progress(current, total, detail="mengunduh..."):
                state.update(current=current or 0, total=total or 0, detail=detail)

            loop = asyncio.get_running_loop()
            task = loop.run_in_executor(None, download_fn, workdir, on_progress, cancel_event)
            while not task.done():
                if cancel_event.is_set():
                    raise InterruptedError("Tugas dibatalkan")
                await asyncio.sleep(1)
                await progress.update(state["current"], state["total"], state["detail"])

            result = task.result()
            if cancel_event.is_set():
                raise InterruptedError("Tugas dibatalkan")
            paths = result if isinstance(result, list) else [result]
            progress.set_label(f"📤 Mengunggah {len(paths)} file")
            await _deliver(client, message, paths, progress, workdir)
            await progress.finish(f"✅ Selesai: {len(paths)} file terkirim")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    await _enqueue(message.chat.id, message, name, job)


app = Client(
    "projectTorrent",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
    parse_mode=enums.ParseMode.HTML,
)


async def _reupload_media(client: Client, message: Message, raw_name: str) -> None:
    """Dokumen media (video dikirim sebagai file) diunggah ulang sebagai media."""
    async def job(status, cancel_event):
        progress = _Progress(status, "⬇️ Mengunduh file")
        progress.bind_cancel(cancel_event)
        workdir = Path(tempfile.mkdtemp(prefix="media_", dir=config.DOWNLOAD_DIR))
        try:
            safe_name = Path(raw_name).name or f"{message.id}{Path(raw_name).suffix}"
            download_task = asyncio.create_task(message.download(
                file_name=str(workdir / safe_name), progress=progress.update
            ))
            while not download_task.done():
                if cancel_event.is_set():
                    download_task.cancel()
                    raise InterruptedError("Tugas dibatalkan")
                await asyncio.sleep(0.5)
            path = Path(await download_task)
            progress.set_label("📤 Mengunggah sebagai media")
            await _send_file(client, message, path, progress)
            await progress.finish("✅ Terkirim sebagai media")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    await _enqueue(message.chat.id, message, "unggah ulang media", job)


@app.on_message(filters.command(["start", "menu", "help"]))
async def _start(client: Client, message: Message) -> None:
    await message.reply_text(
        MENU_TEXT, reply_markup=_menu_keyboard(), disable_web_page_preview=True
    )


@app.on_message(filters.command(["status"]))
async def _status(client: Client, message: Message) -> None:
    await message.reply_text(
        _status_panel(message.chat.id),
        reply_markup=_status_keyboard(),
        disable_web_page_preview=True,
    )


@app.on_message(filters.command(["watermark"]))
async def _watermark_cmd(client: Client, message: Message) -> None:
    parts = message.text.split(maxsplit=1)
    if len(parts) == 1:
        await message.reply_text(
            _watermark_panel(),
            reply_markup=_watermark_keyboard(),
            disable_web_page_preview=True,
        )
        return

    value = parts[1].strip()
    if value.lower() in {"reset", "default", "hapus"}:
        config.set_watermark(config.WATERMARK_TEXT)
        await message.reply_text(
            f"♻️ Watermark kembali ke <code>{html.escape(config.WATERMARK_TEXT)}</code>."
        )
    elif not 1 <= len(value) <= 40:
        await message.reply_text("❌ Watermark harus 1-40 karakter.")
    else:
        config.set_watermark(value)
        await message.reply_text(
            f"✅ Watermark diganti: <code>{html.escape(value)}</code>\n"
            "Berlaku untuk thumbnail berikutnya."
        )


@app.on_message(filters.command(["batal", "cancel"]))
async def _cancel(client: Client, message: Message) -> None:
    chat_id = message.chat.id
    was_waiting = chat_id in _pending_watermark
    _pending_watermark.discard(chat_id)
    cancelled = False
    event = _active_cancel.get(chat_id)
    if event and not event.is_set():
        event.set()
        cancelled = True
    queue = _queues.get(chat_id)
    removed = 0
    if queue and not queue.empty():
        while not queue.empty():
            item = queue.get_nowait()
            removed += 1
            await _safe_edit(item[0], "⛔ Tugas antrean dibatalkan.")
            queue.task_done()
    if cancelled:
        reply = "⛔ Permintaan pembatalan diterima. Unduhan aktif berhenti saat checkpoint; unggahan Telegram dibatalkan saat transfer/progres berikutnya terdeteksi. Pesan yang sudah terkirim tidak dapat ditarik kembali."
        if removed:
            reply += f" {removed} tugas antrean juga dibatalkan."
    elif removed:
        reply = f"⛔ {removed} tugas antrean dibatalkan."
    elif was_waiting:
        reply = "Mode watermark dibatalkan."
    else:
        reply = "Tidak ada tugas aktif yang dapat dibatalkan."
    await message.reply_text(reply)


@app.on_callback_query(filters.regex(r"^(menu|wm):"))
async def _on_callback(client: Client, query: CallbackQuery) -> None:
    chat_id = query.message.chat.id
    panels = {
        "menu:main": (MENU_TEXT, _menu_keyboard()),
        "menu:help": (HELP_TEXT, _back_keyboard()),
        "menu:limits": (LIMITS_TEXT, _back_keyboard()),
        "menu:wm": (_watermark_panel(), _watermark_keyboard()),
        "menu:status": (_status_panel(chat_id), _status_keyboard()),
    }

    try:
        if query.data in panels:
            text, keyboard = panels[query.data]
            await query.message.edit_text(
                text, reply_markup=keyboard, disable_web_page_preview=True
            )
        elif query.data == "wm:edit":
            _pending_watermark.add(chat_id)
            await query.message.reply_text(
                "✏️ Kirim teks watermark baru (1-40 karakter), "
                "misalnya <code>@film_indonesia1</code>.\n"
                "Kirim /batal untuk membatalkan."
            )
        elif query.data == "wm:reset":
            config.set_watermark(config.WATERMARK_TEXT)
            _pending_watermark.discard(chat_id)
            await query.message.edit_text(
                _watermark_panel(),
                reply_markup=_watermark_keyboard(),
                disable_web_page_preview=True,
            )
    except MessageNotModified:
        pass
    finally:
        await query.answer()


@app.on_message(filters.document)
async def _on_document(client: Client, message: Message) -> None:
    raw_name = message.document.file_name or ""
    name = raw_name.lower()

    if name.endswith(".torrent"):
        meta_dir = config.DOWNLOAD_DIR / "meta"
        path = Path(await message.download(file_name=str(meta_dir / f"{message.id}.torrent")))
        await _handle_torrent(client, message, str(path))
        # Source descriptor lives under downloads/meta; cleanup handled by periodic stale cleanup.
        return

    if Path(name).suffix not in MEDIA_TYPES:
        await message.reply(
            "Kirim link Google Drive publik, link magnet, file .torrent, "
            "atau file media (video/audio/gambar/GIF).\n"
            "File media dikirim ulang sebagai media ber-watermark.\n"
            "Ketik /menu untuk daftar fitur."
        )
        return

    size = message.document.file_size or 0
    max_input = 4000 * 1024 * 1024 if Path(name).suffix in (".mp4", ".mkv", ".avi", ".mov", ".webm", ".ts") else config.MAX_UPLOAD_MB * 1024 * 1024
    if size > max_input:
        await message.reply(f"❌ {html.escape(raw_name)} terlalu besar ({_human(size)}). Maksimal 4 GB.")
        return

    await _reupload_media(client, message, raw_name)


@app.on_message(filters.video)
async def _on_video(client: Client, message: Message) -> None:
    raw_name = message.video.file_name or ""
    if not raw_name and message.caption:
        raw_name = message.caption.splitlines()[0].strip()
    if not raw_name:
        raw_name = f"video_{message.id}.mp4"
    if not Path(raw_name).suffix:
        raw_name += ".mp4"

    size = message.video.file_size or 0
    if size > 4000 * 1024 * 1024:
        await message.reply(f"❌ {html.escape(raw_name)} terlalu besar ({_human(size)}). Maksimal 4 GB.")
        return

    await _reupload_media(client, message, raw_name)


@app.on_message(filters.text & ~filters.regex(r"^/"))
async def _on_text(client: Client, message: Message) -> None:
    text = message.text.strip()
    chat_id = message.chat.id

    # Menunggu teks watermark, kecuali user malah mengirim link.
    if chat_id in _pending_watermark and not _is_link(text):
        _pending_watermark.discard(chat_id)
        if not 1 <= len(text) <= 40:
            await message.reply_text(
                "❌ Watermark harus 1-40 karakter. Coba lagi lewat /watermark."
            )
            return
        config.set_watermark(text)
        await message.reply_text(
            f"✅ Watermark diganti: <code>{html.escape(text)}</code>\n"
            "Berlaku untuk thumbnail berikutnya."
        )
        return

    lower = text.lower()
    if "drive.google.com" in lower:
        await _handle_gdrive(client, message, text)
    elif text.startswith("magnet:"):
        await _handle_torrent(client, message, text)
    elif "mediafire.com" in lower:
        await _handle_direct_download(
            client,
            message,
            "MediaFire",
            lambda w, cb: downloaders.download_url(
                *downloaders.resolve_mediafire(text), dest_dir=w, progress_cb=cb
            ),
        )
    elif "pixeldrain.com" in lower:
        await _handle_direct_download(
            client,
            message,
            "Pixeldrain",
            lambda w, cb: downloaders.download_url(
                *downloaders.resolve_pixeldrain(text), dest_dir=w, progress_cb=cb
            ),
        )
    elif "gofile.io" in lower:
        await _handle_direct_download(
            client,
            message,
            "GoFile",
            lambda w, cb: [
                downloaders.download_url(
                    u, w, filename=n, headers=h, progress_cb=cb
                )
                for u, n, h in downloaders.resolve_gofile(text)
            ],
        )
    elif any(
        d in lower
        for d in (
            "terabox",
            "1024tera",
            "teraboxapp",
            "mirrobox",
            "4funbox",
            "nephobox",
        )
    ):
        await _handle_direct_download(
            client,
            message,
            "TeraBox",
            lambda w, cb: downloaders.download_url(
                *downloaders.resolve_terabox(text), dest_dir=w, progress_cb=cb
            ),
        )
    elif any(
        d in lower
        for d in (
            "youtube.com",
            "youtu.be",
            "tiktok.com",
            "instagram.com",
            "twitter.com",
            "x.com",
            "facebook.com",
            "fb.watch",
        )
    ):
        await _handle_direct_download(
            client,
            message,
            "Video",
            lambda w, cb: downloaders.download_ytdlp(text, w, progress_cb=cb),
        )
    elif text.startswith(("http://", "https://")):
        await _handle_direct_download(
            client,
            message,
            "Direct Link",
            lambda w, cb: downloaders.download_url(text, w, progress_cb=cb),
        )
    else:
        await message.reply_text(
            MENU_TEXT, reply_markup=_menu_keyboard(), disable_web_page_preview=True
        )


def _check_config() -> None:
    missing = [
        name
        for name, value in (
            ("API_ID", config.API_ID),
            ("API_HASH", config.API_HASH),
            ("BOT_TOKEN", config.BOT_TOKEN),
        )
        if not value
    ]
    if missing:
        raise SystemExit(f"Env belum diisi: {', '.join(missing)}. Lihat .env.example")


def _clean_stale_downloads() -> None:
    """Bersihkan file sisa unduhan lama jika bot sempat terhenti mendadak."""
    if config.DOWNLOAD_DIR.exists():
        for item in config.DOWNLOAD_DIR.iterdir():
            try:
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
            except Exception:
                pass


if __name__ == "__main__":
    _check_config()
    _clean_stale_downloads()
    app.run()
