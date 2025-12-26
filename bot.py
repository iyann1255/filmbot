import os
import sqlite3
import logging
from dataclasses import dataclass
from typing import Optional, Tuple, List

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
log = logging.getLogger("playlist-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("ENV BOT_TOKEN belum diisi")

# Admin IDs: "123,456"
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()}

DB_PATH = os.getenv("DB_PATH", "playlist.db")
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "8"))

# ---------- DB ----------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("""
        CREATE TABLE IF NOT EXISTS playlists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)
        con.execute("""
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            playlist_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            file_id TEXT NOT NULL,
            file_unique_id TEXT,
            mime_type TEXT,
            duration INTEGER,
            added_by INTEGER,
            added_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(playlist_id) REFERENCES playlists(id) ON DELETE CASCADE
        )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_items_playlist ON items(playlist_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_items_title ON items(title)")

def is_admin(user_id: int) -> bool:
    return (user_id in ADMIN_IDS) if ADMIN_IDS else False  # kalau kosong, tidak ada admin (lebih aman)

def mention_html(u) -> str:
    name = (u.first_name or "user").replace("<", "").replace(">", "")
    return f'<a href="tg://user?id={u.id}">{name}</a>'

# ---------- Helpers ----------
def parse_name_arg(text: str) -> str:
    # takes everything after command
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""

def get_playlist_id(name: str) -> Optional[int]:
    with db() as con:
        r = con.execute("SELECT id FROM playlists WHERE lower(name)=lower(?)", (name,)).fetchone()
        return int(r["id"]) if r else None

def ensure_playlist(name: str) -> int:
    with db() as con:
        con.execute("INSERT INTO playlists(name) VALUES(?)", (name,))
        r = con.execute("SELECT id FROM playlists WHERE lower(name)=lower(?)", (name,)).fetchone()
        return int(r["id"])

def list_playlists() -> List[Tuple[int, str]]:
    with db() as con:
        rows = con.execute("SELECT id, name FROM playlists ORDER BY lower(name) ASC").fetchall()
        return [(int(r["id"]), r["name"]) for r in rows]

def add_item(playlist_id: int, title: str, file_id: str, file_unique_id: str = "", mime_type: str = "", duration: int = 0, added_by: int = 0) -> int:
    with db() as con:
        cur = con.execute("""
            INSERT INTO items(playlist_id, title, file_id, file_unique_id, mime_type, duration, added_by)
            VALUES(?,?,?,?,?,?,?)
        """, (playlist_id, title, file_id, file_unique_id, mime_type, duration, added_by))
        return int(cur.lastrowid)

def fetch_items(playlist_id: int, offset: int, limit: int) -> List[sqlite3.Row]:
    with db() as con:
        return con.execute("""
            SELECT id, title, added_at FROM items
            WHERE playlist_id=?
            ORDER BY id DESC
            LIMIT ? OFFSET ?
        """, (playlist_id, limit, offset)).fetchall()

def count_items(playlist_id: int) -> int:
    with db() as con:
        r = con.execute("SELECT COUNT(*) AS n FROM items WHERE playlist_id=?", (playlist_id,)).fetchone()
        return int(r["n"]) if r else 0

def search_items(keyword: str, limit: int = 20) -> List[sqlite3.Row]:
    kw = f"%{keyword}%"
    with db() as con:
        return con.execute("""
            SELECT items.id, items.title, playlists.name AS playlist
            FROM items JOIN playlists ON items.playlist_id = playlists.id
            WHERE lower(items.title) LIKE lower(?)
            ORDER BY items.id DESC
            LIMIT ?
        """, (kw, limit)).fetchall()

def get_item(item_id: int) -> Optional[sqlite3.Row]:
    with db() as con:
        return con.execute("""
            SELECT items.*, playlists.name AS playlist
            FROM items JOIN playlists ON items.playlist_id = playlists.id
            WHERE items.id=?
        """, (item_id,)).fetchone()

# ---------- UI ----------
def build_items_text(pl_name: str, items: List[sqlite3.Row], page: int, total: int) -> str:
    if not items:
        return f"<b>📁 Playlist:</b> <code>{pl_name}</code>\n\nBelum ada video di sini."
    lines = [f"<b>📁 Playlist:</b> <code>{pl_name}</code>", f"<b>📦 Total:</b> {total}", ""]
    for r in items:
        lines.append(f"• <b>#{r['id']}</b> — {r['title']}")
    lines.append("")
    lines.append("Ambil video: <code>/pl_get &lt;id&gt;</code>")
    return "\n".join(lines)

def build_pagination_kb(pl_name: str, page: int, total: int) -> InlineKeyboardMarkup:
    max_page = max(0, (total - 1) // PAGE_SIZE)
    btns = []
    prev_page = page - 1
    next_page = page + 1
    if page > 0:
        btns.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"plv|{pl_name}|{prev_page}"))
    btns.append(InlineKeyboardButton(f"Page {page+1}/{max_page+1}", callback_data="noop"))
    if page < max_page:
        btns.append(InlineKeyboardButton("Next ➡️", callback_data=f"plv|{pl_name}|{next_page}"))
    return InlineKeyboardMarkup([btns]) if btns else InlineKeyboardMarkup([])

# ---------- Handlers ----------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    text = (
        f"Halo {mention_html(u)}.\n\n"
        "<b>📚 Playlist Video Bot</b>\n"
        "User:\n"
        "• <code>/pl</code> — list playlist\n"
        "• <code>/pl_view &lt;nama&gt;</code> — lihat isi\n"
        "• <code>/pl_search &lt;keyword&gt;</code> — cari judul\n"
        "• <code>/pl_get &lt;id&gt;</code> — ambil video\n\n"
        "Admin:\n"
        "• <code>/pl_create &lt;nama&gt;</code>\n"
        "• <code>/pl_add &lt;nama&gt; &lt;judul&gt;</code> (reply video/forward)\n"
        "• <code>/pl_del &lt;nama&gt;</code>\n"
        "• <code>/pl_remove &lt;id&gt;</code>\n"
        "• <code>/pl_rename &lt;lama&gt; | &lt;baru&gt;</code>\n"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

async def pl_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    pls = list_playlists()
    if not pls:
        return await update.message.reply_text("Belum ada playlist. Admin bisa bikin: /pl_create <nama>")
    lines = ["<b>📁 Daftar Playlist</b>", ""]
    for _, name in pls:
        lines.append(f"• <code>{name}</code>  —  <code>/pl_view {name}</code>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

async def pl_view_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /pl_view <nama>")
    pid = get_playlist_id(name)
    if not pid:
        return await update.message.reply_text("Playlist tidak ditemukan.")
    total = count_items(pid)
    page = 0
    items = fetch_items(pid, offset=page * PAGE_SIZE, limit=PAGE_SIZE)
    text = build_items_text(name, items, page, total)
    kb = build_pagination_kb(name, page, total)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

async def pl_search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kw = parse_name_arg(update.message.text)
    if not kw:
        return await update.message.reply_text("Format: /pl_search <keyword>")
    rows = search_items(kw, limit=25)
    if not rows:
        return await update.message.reply_text("Tidak ketemu. Coba keyword lain.")
    lines = [f"<b>🔎 Hasil search:</b> <code>{kw}</code>", ""]
    for r in rows:
        lines.append(f"• <b>#{r['id']}</b> — {r['title']}  <i>({r['playlist']})</i>")
    lines.append("")
    lines.append("Ambil: <code>/pl_get &lt;id&gt;</code>")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

async def pl_get_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = parse_name_arg(update.message.text)
    if not arg.isdigit():
        return await update.message.reply_text("Format: /pl_get <id>")
    item_id = int(arg)
    row = get_item(item_id)
    if not row:
        return await update.message.reply_text("Item tidak ditemukan.")
    caption = f"<b>{row['title']}</b>\n<code>{row['playlist']}</code> • #{row['id']}"
    # send as video by file_id
    try:
        await update.message.reply_video(video=row["file_id"], caption=caption, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.exception("Send video failed: %s", e)
        await update.message.reply_text("Gagal kirim video. Bisa jadi file_id invalid / bot kehilangan akses.")

# ----- Admin commands -----
async def pl_create_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /pl_create <nama>")
    try:
        pid = ensure_playlist(name)
        await update.message.reply_text(f"✅ Playlist dibuat: {name} (id={pid})")
    except sqlite3.IntegrityError:
        await update.message.reply_text("Playlist sudah ada.")

async def pl_del_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /pl_del <nama>")
    with db() as con:
        cur = con.execute("DELETE FROM playlists WHERE lower(name)=lower(?)", (name,))
        if cur.rowcount:
            await update.message.reply_text(f"🗑️ Playlist dihapus: {name}")
        else:
            await update.message.reply_text("Playlist tidak ditemukan.")

async def pl_rename_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    raw = parse_name_arg(update.message.text)
    if "|" not in raw:
        return await update.message.reply_text("Format: /pl_rename <lama> | <baru>")
    old, new = [x.strip() for x in raw.split("|", 1)]
    if not old or not new:
        return await update.message.reply_text("Format: /pl_rename <lama> | <baru>")
    with db() as con:
        try:
            cur = con.execute("UPDATE playlists SET name=? WHERE lower(name)=lower(?)", (new, old))
            if cur.rowcount:
                await update.message.reply_text(f"✅ Rename: {old} → {new}")
            else:
                await update.message.reply_text("Playlist lama tidak ditemukan.")
        except sqlite3.IntegrityError:
            await update.message.reply_text("Nama playlist baru sudah dipakai.")

async def pl_add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    raw = parse_name_arg(update.message.text)
    if not raw:
        return await update.message.reply_text("Format: /pl_add <nama_playlist> <judul>\nNote: jalankan sambil reply video/forward.")
    # split first token as playlist name, rest as title
    parts = raw.split(maxsplit=1)
    if len(parts) < 2:
        return await update.message.reply_text("Format: /pl_add <nama_playlist> <judul>")
    pl_name, title = parts[0].strip(), parts[1].strip()

    # take video from replied message OR current
    src = update.message.reply_to_message or update.message
    vid = src.video
    if not vid:
        return await update.message.reply_text("Reply/forward sebuah VIDEO dulu, baru jalankan /pl_add ...")

    pid = get_playlist_id(pl_name)
    if not pid:
        pid = ensure_playlist(pl_name)

    item_id = add_item(
        playlist_id=pid,
        title=title,
        file_id=vid.file_id,
        file_unique_id=getattr(vid, "file_unique_id", "") or "",
        mime_type=getattr(vid, "mime_type", "") or "",
        duration=int(getattr(vid, "duration", 0) or 0),
        added_by=u.id,
    )
    await update.message.reply_text(f"✅ Disimpan ke <code>{pl_name}</code>\n• ID: <b>#{item_id}</b>\n• Judul: {title}", parse_mode=ParseMode.HTML)

async def pl_remove_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    arg = parse_name_arg(update.message.text)
    if not arg.isdigit():
        return await update.message.reply_text("Format: /pl_remove <id>")
    item_id = int(arg)
    with db() as con:
        cur = con.execute("DELETE FROM items WHERE id=?", (item_id,))
        if cur.rowcount:
            await update.message.reply_text(f"🗑️ Item #{item_id} dihapus.")
        else:
            await update.message.reply_text("Item tidak ditemukan.")

async def cbq_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    data = q.data or ""
    if data == "noop":
        return await q.answer()
    if data.startswith("plv|"):
        # plv|<name>|<page>
        try:
            _, name, page_str = data.split("|", 2)
            page = max(0, int(page_str))
        except Exception:
            return await q.answer("Bad data", show_alert=False)

        pid = get_playlist_id(name)
        if not pid:
            return await q.answer("Playlist tidak ada", show_alert=True)
        total = count_items(pid)
        max_page = max(0, (total - 1) // PAGE_SIZE)
        page = min(page, max_page)

        items = fetch_items(pid, offset=page * PAGE_SIZE, limit=PAGE_SIZE)
        text = build_items_text(name, items, page, total)
        kb = build_pagination_kb(name, page, total)
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        await q.answer()

def main():
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("pl", pl_list_cmd))
    app.add_handler(CommandHandler("pl_view", pl_view_cmd))
    app.add_handler(CommandHandler("pl_search", pl_search_cmd))
    app.add_handler(CommandHandler("pl_get", pl_get_cmd))

    app.add_handler(CommandHandler("pl_create", pl_create_cmd))
    app.add_handler(CommandHandler("pl_del", pl_del_cmd))
    app.add_handler(CommandHandler("pl_rename", pl_rename_cmd))
    app.add_handler(CommandHandler("pl_add", pl_add_cmd))
    app.add_handler(CommandHandler("pl_remove", pl_remove_cmd))

    app.add_handler(CallbackQueryHandler(cbq_handler))

    log.info("Bot running...")
    app.run_polling(close_loop=False)

if __name__ == "__main__":
    main()
