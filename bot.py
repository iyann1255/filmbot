import os
import sqlite3
import logging
from typing import Optional, Tuple, List, Dict, Any

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# =========================
# CONFIG
# =========================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
log = logging.getLogger("playlist-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("ENV BOT_TOKEN belum diisi")

# ADMIN_IDS="123,456"
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
    if x.strip().isdigit()
}

DB_PATH = os.getenv("DB_PATH", "playlist.db")
PAGE_SIZE = int(os.getenv("PAGE_SIZE", "8"))

# Pending add session (admin reply video -> /add -> pilih playlist)
PENDING_ADD: Dict[int, Dict[str, Any]] = {}

# =========================
# DB
# =========================
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as con:
        con.execute("PRAGMA foreign_keys = ON;")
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
        con.execute("CREATE INDEX IF NOT EXISTS idx_playlists_name ON playlists(name)")

def is_admin(user_id: int) -> bool:
    # kalau ADMIN_IDS kosong: mode aman (tidak ada admin)
    return bool(ADMIN_IDS) and (user_id in ADMIN_IDS)

# =========================
# Helpers
# =========================
def mention_html(u) -> str:
    name = (u.first_name or "user").replace("<", "").replace(">", "")
    return f'<a href="tg://user?id={u.id}">{name}</a>'

def parse_name_arg(text: str) -> str:
    parts = (text or "").split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""

def get_playlist_id(name: str) -> Optional[int]:
    with db() as con:
        r = con.execute(
            "SELECT id FROM playlists WHERE lower(name)=lower(?)",
            (name,)
        ).fetchone()
        return int(r["id"]) if r else None

def ensure_playlist(name: str) -> int:
    with db() as con:
        con.execute("INSERT INTO playlists(name) VALUES(?)", (name,))
        r = con.execute(
            "SELECT id FROM playlists WHERE lower(name)=lower(?)",
            (name,)
        ).fetchone()
        return int(r["id"])

def list_playlists() -> List[Tuple[int, str]]:
    with db() as con:
        rows = con.execute("SELECT id, name FROM playlists ORDER BY lower(name) ASC").fetchall()
        return [(int(r["id"]), r["name"]) for r in rows]

def add_item(
    playlist_id: int,
    title: str,
    file_id: str,
    file_unique_id: str = "",
    mime_type: str = "",
    duration: int = 0,
    added_by: int = 0
) -> int:
    with db() as con:
        cur = con.execute("""
            INSERT INTO items(playlist_id, title, file_id, file_unique_id, mime_type, duration, added_by)
            VALUES(?,?,?,?,?,?,?)
        """, (playlist_id, title, file_id, file_unique_id, mime_type, duration, added_by))
        return int(cur.lastrowid)

def fetch_items(playlist_id: int, offset: int, limit: int) -> List[sqlite3.Row]:
    with db() as con:
        return con.execute("""
            SELECT id, title, added_at
            FROM items
            WHERE playlist_id=?
            ORDER BY id DESC
            LIMIT ? OFFSET ?
        """, (playlist_id, limit, offset)).fetchall()

def count_items(playlist_id: int) -> int:
    with db() as con:
        r = con.execute("SELECT COUNT(*) AS n FROM items WHERE playlist_id=?", (playlist_id,)).fetchone()
        return int(r["n"]) if r else 0

def search_items(keyword: str, limit: int = 25) -> List[sqlite3.Row]:
    kw = f"%{keyword}%"
    with db() as con:
        return con.execute("""
            SELECT items.id, items.title, playlists.name AS playlist
            FROM items
            JOIN playlists ON items.playlist_id = playlists.id
            WHERE lower(items.title) LIKE lower(?)
            ORDER BY items.id DESC
            LIMIT ?
        """, (kw, limit)).fetchall()

def get_item(item_id: int) -> Optional[sqlite3.Row]:
    with db() as con:
        return con.execute("""
            SELECT items.*, playlists.name AS playlist
            FROM items
            JOIN playlists ON items.playlist_id = playlists.id
            WHERE items.id=?
        """, (item_id,)).fetchone()

# =========================
# UI builders
# =========================
def build_items_text(pl_name: str, items: List[sqlite3.Row], page: int, total: int) -> str:
    if not items:
        return f"<b>📁 Playlist:</b> <code>{pl_name}</code>\n\nBelum ada video di sini."
    lines = [
        f"<b>📁 Playlist:</b> <code>{pl_name}</code>",
        f"<b>📦 Total:</b> {total}",
        ""
    ]
    for r in items:
        lines.append(f"• <b>#{r['id']}</b> — {r['title']}")
    lines += ["", "Ambil video: <code>/get &lt;id&gt;</code>  (alias: /pl_get)"]
    return "\n".join(lines)

def build_pagination_kb(pl_name: str, page: int, total: int) -> InlineKeyboardMarkup:
    max_page = max(0, (total - 1) // PAGE_SIZE)
    row = []
    if page > 0:
        row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"plv|{pl_name}|{page-1}"))
    row.append(InlineKeyboardButton(f"Page {page+1}/{max_page+1}", callback_data="noop"))
    if page < max_page:
        row.append(InlineKeyboardButton("Next ➡️", callback_data=f"plv|{pl_name}|{page+1}"))
    return InlineKeyboardMarkup([row]) if row else InlineKeyboardMarkup([])

def build_playlist_menu_kb() -> InlineKeyboardMarkup:
    pls = list_playlists()
    rows = []
    for _, name in pls:
        rows.append([InlineKeyboardButton(f"📁 {name}", callback_data=f"pl_open|{name}|0")])
    return InlineKeyboardMarkup(rows) if rows else InlineKeyboardMarkup([])

def build_pick_playlist_kb() -> InlineKeyboardMarkup:
    pls = list_playlists()
    rows = []
    for _, name in pls:
        rows.append([InlineKeyboardButton(f"➕ {name}", callback_data=f"add_pick|{name}")])
    return InlineKeyboardMarkup(rows) if rows else InlineKeyboardMarkup([])

# =========================
# Commands - User
# =========================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    text = (
        f"Halo {mention_html(u)}.\n\n"
        "<b>📚 Playlist / Kategori Video</b>\n\n"
        "<b>User</b>\n"
        "• <code>/pl</code> — menu playlist (klik)\n"
        "• <code>/pl &lt;nama&gt;</code> — buka playlist\n"
        "• <code>/find &lt;keyword&gt;</code> — cari judul\n"
        "• <code>/get &lt;id&gt;</code> — ambil video\n\n"
        "<b>Admin</b>\n"
        "• <code>/newpl &lt;nama&gt;</code> — bikin playlist\n"
        "• <code>/delpl &lt;nama&gt;</code> — hapus playlist\n"
        "• Reply VIDEO lalu <code>/add</code> — pilih playlist via tombol\n"
        "• Reply VIDEO lalu <code>/add &lt;playlist&gt; &lt;judul&gt;</code>\n"
        "• <code>/rm &lt;id&gt;</code> — hapus item\n"
        "• <code>/renamepl &lt;lama&gt; | &lt;baru&gt;</code>\n"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)

async def pl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /pl (menu) atau /pl <nama> (langsung open)
    arg = parse_name_arg(update.message.text)

    if arg:
        # redirect to view
        update.message.text = f"/pl_view {arg}"
        return await pl_view_cmd(update, context)

    kb = build_playlist_menu_kb()
    if not kb.inline_keyboard:
        return await update.message.reply_text("Belum ada playlist.")
    await update.message.reply_text("<b>Pilih playlist:</b>", parse_mode=ParseMode.HTML, reply_markup=kb)

async def pl_view_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /pl_view <nama>  (atau cukup: /pl <nama>)")

    pid = get_playlist_id(name)
    if not pid:
        return await update.message.reply_text("Playlist tidak ditemukan.")

    total = count_items(pid)
    page = 0
    items = fetch_items(pid, offset=page * PAGE_SIZE, limit=PAGE_SIZE)
    text = build_items_text(name, items, page, total)
    kb = build_pagination_kb(name, page, total)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

async def find_short_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /find <keyword> alias /pl_search
    kw = parse_name_arg(update.message.text)
    if not kw:
        return await update.message.reply_text("Format: /find <keyword>")

    rows = search_items(kw, limit=25)
    if not rows:
        return await update.message.reply_text("Tidak ketemu. Coba keyword lain.")

    lines = [f"<b>🔎 Hasil:</b> <code>{kw}</code>", ""]
    for r in rows:
        lines.append(f"• <b>#{r['id']}</b> — {r['title']}  <i>({r['playlist']})</i>")
    lines += ["", "Ambil: <code>/get &lt;id&gt;</code>"]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)

async def get_short_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # /get <id> alias /pl_get
    arg = parse_name_arg(update.message.text)
    if not arg.isdigit():
        return await update.message.reply_text("Format: /get <id>")

    item_id = int(arg)
    row = get_item(item_id)
    if not row:
        return await update.message.reply_text("Item tidak ditemukan.")

    caption = f"<b>{row['title']}</b>\n<code>{row['playlist']}</code> • #{row['id']}"
    try:
        await update.message.reply_video(video=row["file_id"], caption=caption, parse_mode=ParseMode.HTML)
    except Exception as e:
        log.exception("Send video failed: %s", e)
        await update.message.reply_text("Gagal kirim video. Bisa jadi file_id invalid / bot kehilangan akses.")

# =========================
# Commands - Admin (singkat)
# =========================
async def newpl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /newpl <nama>")
    try:
        pid = ensure_playlist(name)
        await update.message.reply_text(f"✅ Playlist dibuat: {name} (id={pid})")
    except sqlite3.IntegrityError:
        await update.message.reply_text("Playlist sudah ada.")

async def delpl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    name = parse_name_arg(update.message.text)
    if not name:
        return await update.message.reply_text("Format: /delpl <nama>")
    with db() as con:
        cur = con.execute("DELETE FROM playlists WHERE lower(name)=lower(?)", (name,))
        if cur.rowcount:
            await update.message.reply_text(f"🗑️ Playlist dihapus: {name}")
        else:
            await update.message.reply_text("Playlist tidak ditemukan.")

async def renamepl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    raw = parse_name_arg(update.message.text)
    if "|" not in raw:
        return await update.message.reply_text("Format: /renamepl <lama> | <baru>")
    old, new = [x.strip() for x in raw.split("|", 1)]
    if not old or not new:
        return await update.message.reply_text("Format: /renamepl <lama> | <baru>")

    with db() as con:
        try:
            cur = con.execute("UPDATE playlists SET name=? WHERE lower(name)=lower(?)", (new, old))
            if cur.rowcount:
                await update.message.reply_text(f"✅ Rename: {old} → {new}")
            else:
                await update.message.reply_text("Playlist lama tidak ditemukan.")
        except sqlite3.IntegrityError:
            await update.message.reply_text("Nama playlist baru sudah dipakai.")

async def rm_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")
    arg = parse_name_arg(update.message.text)
    if not arg.isdigit():
        return await update.message.reply_text("Format: /rm <id>")
    item_id = int(arg)
    with db() as con:
        cur = con.execute("DELETE FROM items WHERE id=?", (item_id,))
        if cur.rowcount:
            await update.message.reply_text(f"🗑️ Item #{item_id} dihapus.")
        else:
            await update.message.reply_text("Item tidak ditemukan.")

async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Admin workflow:
    - Reply/forward VIDEO lalu "/add" -> pilih playlist via tombol (judul auto dari caption/file_name)
    - Reply/forward VIDEO lalu "/add <playlist> <judul>" -> langsung simpan
    """
    u = update.effective_user
    if not is_admin(u.id):
        return await update.message.reply_text("Khusus admin.")

    raw = parse_name_arg(update.message.text)  # bisa kosong
    src = update.message.reply_to_message or update.message
    vid = src.video
    if not vid:
        return await update.message.reply_text("Reply/forward VIDEO dulu, lalu ketik /add")

    auto_title = (src.caption or getattr(vid, "file_name", "") or "Untitled").strip()

    # /add <playlist> <judul>
    if raw:
        parts = raw.split(maxsplit=1)
        pl_name = parts[0].strip()
        title = (parts[1].strip() if len(parts) > 1 else auto_title)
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
        return await update.message.reply_text(
            f"✅ Disimpan ke <code>{pl_name}</code>\n• ID: <b>#{item_id}</b>\n• {title}",
            parse_mode=ParseMode.HTML
        )

    # /add (tanpa arg) => pending + tombol pilih playlist
    PENDING_ADD[u.id] = {
        "file_id": vid.file_id,
        "unique": getattr(vid, "file_unique_id", "") or "",
        "mime": getattr(vid, "mime_type", "") or "",
        "dur": int(getattr(vid, "duration", 0) or 0),
        "title": auto_title,
    }

    kb = build_pick_playlist_kb()
    if not kb.inline_keyboard:
        return await update.message.reply_text("Belum ada playlist. Bikin dulu: /newpl <nama>")

    await update.message.reply_text(
        f"<b>Pilih playlist untuk simpan:</b>\nJudul: <code>{auto_title}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb
    )

# =========================
# Callback handler
# =========================
async def cbq_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q:
        return
    data = q.data or ""

    if data == "noop":
        return await q.answer()

    # Open playlist from menu
    if data.startswith("pl_open|"):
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
        return await q.answer()

    # Pagination inside playlist
    if data.startswith("plv|"):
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
        return await q.answer()

    # Pick playlist for pending add
    if data.startswith("add_pick|"):
        _, name = data.split("|", 1)
        pending = PENDING_ADD.get(q.from_user.id)
        if not pending:
            return await q.answer("Session add kosong. Reply video lalu /add", show_alert=True)

        pid = get_playlist_id(name)
        if not pid:
            # auto-create if not exists
            pid = ensure_playlist(name)

        item_id = add_item(
            playlist_id=pid,
            title=pending["title"],
            file_id=pending["file_id"],
            file_unique_id=pending["unique"],
            mime_type=pending["mime"],
            duration=pending["dur"],
            added_by=q.from_user.id,
        )
        PENDING_ADD.pop(q.from_user.id, None)

        await q.edit_message_text(
            f"✅ Disimpan ke <code>{name}</code>\n• ID: <b>#{item_id}</b>\n• {pending['title']}",
            parse_mode=ParseMode.HTML
        )
        return await q.answer("Saved!")

    await q.answer()

# =========================
# Main
# =========================
def main():
    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    # User
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("pl", pl_cmd))
    app.add_handler(CommandHandler("pl_view", pl_view_cmd))
    app.add_handler(CommandHandler("find", find_short_cmd))
    app.add_handler(CommandHandler("get", get_short_cmd))

    # Admin (singkat)
    app.add_handler(CommandHandler("newpl", newpl_cmd))
    app.add_handler(CommandHandler("delpl", delpl_cmd))
    app.add_handler(CommandHandler("renamepl", renamepl_cmd))
    app.add_handler(CommandHandler("rm", rm_cmd))
    app.add_handler(CommandHandler("add", add_cmd))

    # Callback
    app.add_handler(CallbackQueryHandler(cbq_handler))

    log.info("Bot running...")
    app.run_polling(close_loop=False)

if __name__ == "__main__":
    main()
