import asyncio
import os
import re
import urllib.parse
from io import BytesIO
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from telegram.error import RetryAfter, Forbidden, BadRequest, TelegramError

try:
    import qrcode
except ImportError:
    qrcode = None

import config
import database as db

users_state = {}
admin_states = {}

def refresh_admins():
    try:
        config.ADMINS = db.get_admin_ids()
    except Exception:
        config.ADMINS = [config.PERMANENT_ADMIN]
    return config.ADMINS

def is_admin(user_id: int) -> bool:
    return int(user_id) in refresh_admins()

def is_permanent_admin(user_id: int) -> bool:
    return int(user_id) == int(config.PERMANENT_ADMIN)


async def enforce_admin_access(update: Update, context: ContextTypes.DEFAULT_TYPE, action="use this feature"):
    """Return True for Permanent Admin or an active, non-limited New Admin."""
    uid = int(update.effective_user.id)
    if is_permanent_admin(uid):
        return True
    access = db.get_admin_access(uid)
    if not access:
        return False
    limited, reason = db._is_expired_or_limited(access)
    if limited:
        first = db.mark_access_expired(uid, reason)
        # Notify Permanent Admin once per limit/expiry event.
        if first:
            reason_text = {
                "USERS": "User limit reached",
                "REVENUE": "Revenue limit reached",
                "TIME": "Premium/Free time period ended",
                "EXPIRED": "Premium access ended",
            }.get(reason, "Premium access ended")
            try:
                await context.bot.send_message(
                    chat_id=config.PERMANENT_ADMIN,
                    text=(
                        "🚨 <b>NEW ADMIN ACCESS ALERT</b>\n\n"
                        f"👤 Admin ID: <code>{uid}</code>\n"
                        f"📌 Plan: <b>{access.get('plan')}</b>\n"
                        f"⚠️ Reason: <b>{reason_text}</b>\n"
                        f"👥 Users: <b>{access.get('users')}</b> / {access.get('user_limit') if access.get('user_limit') is not None else 'Unlimited'}\n"
                        f"💰 Revenue: <b>₹{access.get('revenue')}</b> / {access.get('revenue_limit') if access.get('revenue_limit') is not None else 'Unlimited'}\n\n"
                        "🇮🇳 Hinglish: New Admin ki limit/premium khatam ho gayi hai. Access rok diya gaya hai."
                    ),
                    parse_mode="HTML"
                )
            except Exception:
                pass
            # Restore the Permanent Admin's UPI when a New Admin's access ends.
            permanent_upi = db.get_setting("permanent_upi_id")
            if permanent_upi:
                db.update_setting("upi_id", permanent_upi)
        await update.effective_message.reply_text(
            "⛔ <b>Access Expired / Limit Reached</b>\n\n"
            f"Your <b>{access.get('plan')}</b> access is no longer active.\n"
            "🇮🇳 Hinglish: Aapka premium/free access ya limit khatam ho gaya hai. "
            "Permanent Admin se naya premium key maangiye.",
            parse_mode="HTML"
        )
        return False
    return True


async def monitor_admin_access(bot):
    """Background monitor: notify Permanent Admin when a New Admin expires or crosses a limit."""
    while True:
        try:
            for row in db.get_new_admins():
                uid = int(row[0])
                access = db.get_admin_access(uid)
                limited, reason = db._is_expired_or_limited(access)
                if not limited:
                    continue
                first = db.mark_access_expired(uid, reason)
                if not first:
                    continue
                reason_text = {
                    "USERS": "User limit reached",
                    "REVENUE": "Revenue limit reached",
                    "TIME": "Premium/Free time period ended",
                    "EXPIRED": "Premium access ended",
                }.get(reason, "Premium access ended")
                try:
                    await bot.send_message(
                        chat_id=config.PERMANENT_ADMIN,
                        text=(
                            "🚨 <b>NEW ADMIN LIMIT NOTIFICATION</b>\n\n"
                            f"👤 Admin ID: <code>{uid}</code>\n"
                            f"📦 Plan: <b>{access.get('plan')}</b>\n"
                            f"⚠️ Reason: <b>{reason_text}</b>\n"
                            f"👥 Users: <b>{access.get('users')}</b> / {_format_limit(access.get('user_limit'))}\n"
                            f"💰 Revenue: <b>₹{access.get('revenue')}</b> / {_format_limit(access.get('revenue_limit'))}\n\n"
                            "🇮🇳 Hinglish: New Admin ki Free/Premium limit ya time khatam ho gaya hai. "
                            "Uska admin access ab block hai."
                        ),
                        parse_mode="HTML"
                    )
                except Exception:
                    pass
                permanent_upi = db.get_setting("permanent_upi_id")
                if permanent_upi:
                    db.update_setting("upi_id", permanent_upi)
        except Exception:
            pass
        await asyncio.sleep(60)

def _format_limit(value):
    return "Unlimited" if value is None else str(value)

def _format_access(access):
    if not access:
        return "No access record"
    return (
        f"📦 <b>Plan:</b> {access['plan']}\n"
        f"📊 <b>Users:</b> {access['users']} / {_format_limit(access['user_limit'])}\n"
        f"💰 <b>Revenue:</b> ₹{access['revenue']} / {_format_limit(access['revenue_limit'])}\n"
        f"⏳ <b>Expires:</b> {access['expires_at'] or 'Lifetime'}\n"
        f"🟢 <b>Status:</b> {access['status']}"
    )

# ========================================================
# 📢 FAST NON-BLOCKING BROADCAST SYSTEM
# ========================================================

BROADCAST_CONCURRENCY = 15
BROADCAST_RETRY_LIMIT = 5

broadcast_running = False

async def send_to_user(context, uid: int, source_chat_id: int, message_id: int, delay: int):
    retries = 0
    while retries < BROADCAST_RETRY_LIMIT:
        try:
            sent = await context.bot.copy_message(
                chat_id=uid,
                from_chat_id=source_chat_id,
                message_id=message_id
            )
            # Auto delete
            context.application.create_task(
                delete_message_after(context, uid, sent.message_id, delay)
            )
            return "success", uid

        # Telegram flood control
        except RetryAfter as e:
            retries += 1
            wait_time = int(e.retry_after) + 1
            await asyncio.sleep(wait_time)

        # User blocked bot / chat inaccessible
        except Forbidden:
            return "dead", uid

        # Permanent Telegram errors
        except BadRequest as e:
            error_text = str(e).lower()
            permanent_errors = (
                "chat not found",
                "user not found",
                "bot was blocked",
                "user is deactivated",
                "forbidden"
            )
            if any(error in error_text for error in permanent_errors):
                return "dead", uid
            return "failed", uid

        # Other Telegram errors
        except TelegramError:
            retries += 1
            if retries >= BROADCAST_RETRY_LIMIT:
                return "failed", uid
            await asyncio.sleep(min(2 ** retries, 10))

        # Unknown errors
        except Exception:
            retries += 1
            if retries >= BROADCAST_RETRY_LIMIT:
                return "failed", uid
            await asyncio.sleep(min(2 ** retries, 10))

    return "failed", uid


async def run_broadcast(context, admin_chat_id: int, users: list, source_chat_id: int, message_id: int, delay: int):
    semaphore = asyncio.Semaphore(BROADCAST_CONCURRENCY)
    sent_count = 0
    dead_count = 0
    failed_count = 0
    dead_users = []

    async def worker(uid):
        nonlocal sent_count, dead_count, failed_count
        async with semaphore:
            status, user_id = await send_to_user(
                context=context, uid=uid, source_chat_id=source_chat_id,
                message_id=message_id, delay=delay
            )
            if status == "success":
                sent_count += 1
            elif status == "dead":
                dead_count += 1
                dead_users.append(user_id)
            else:
                failed_count += 1

    tasks = [asyncio.create_task(worker(uid)) for uid in users]
    await asyncio.gather(*tasks)

    for uid in dead_users:
        try: db.remove_user(uid)
        except Exception: pass

    try:
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text=(
                "✅ <b>Broadcast Finished</b>\n\n"
                f"📨 Sent: <b>{sent_count}</b>\n"
                f"💀 Dead/Blocked Removed: <b>{dead_count}</b>\n"
                f"⚠️ Failed: <b>{failed_count}</b>\n"
                f"👥 Total Processed: <b>{len(users)}</b>"
            ),
            parse_mode="HTML"
        )
    except Exception:
        pass


async def start_background_broadcast(context, admin_chat_id: int, users: list, source_chat_id: int, message_id: int, delay: int):
    global broadcast_running

    if broadcast_running:
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text="⚠️ A broadcast is already running."
        )
        return

    broadcast_running = True
    try:
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text=(
                "🚀 <b>Broadcast Started</b>\n\n"
                f"👥 Live Users: <b>{len(users)}</b>\n"
                "⚡ Running in background..."
            ),
            parse_mode="HTML"
        )
        await run_broadcast(
            context=context, admin_chat_id=admin_chat_id, users=users,
            source_chat_id=source_chat_id, message_id=message_id, delay=delay
        )
    finally:
        broadcast_running = False


async def send_file_to_user(context, uid, file_bytes, file_path, delay):
    retries = 0
    while retries < BROADCAST_RETRY_LIMIT:
        try:
            if file_path.lower().endswith(".mp4"):
                sent = await context.bot.send_video(chat_id=uid, video=BytesIO(file_bytes))
            else:
                sent = await context.bot.send_document(chat_id=uid, document=BytesIO(file_bytes))
            
            context.application.create_task(delete_message_after(context, uid, sent.message_id, delay))
            return "success", uid

        except RetryAfter as e:
            retries += 1
            await asyncio.sleep(int(e.retry_after) + 1)
        except Forbidden:
            return "dead", uid
        except BadRequest as e:
            error_text = str(e).lower()
            permanent_errors = ("chat not found", "user not found", "bot was blocked", "user is deactivated", "forbidden")
            if any(error in error_text for error in permanent_errors):
                return "dead", uid
            return "failed", uid
        except Exception:
            retries += 1
            if retries >= BROADCAST_RETRY_LIMIT:
                return "failed", uid
            await asyncio.sleep(min(2 ** retries, 10))
    return "failed", uid


async def run_file_broadcast(context, admin_chat_id, users, file_path, file_bytes, delay):
    semaphore = asyncio.Semaphore(BROADCAST_CONCURRENCY)
    sent_count = 0
    dead_count = 0
    failed_count = 0
    dead_users = []

    async def worker(uid):
        nonlocal sent_count, dead_count, failed_count
        async with semaphore:
            status, user_id = await send_file_to_user(context=context, uid=uid, file_bytes=file_bytes, file_path=file_path, delay=delay)
            if status == "success":
                sent_count += 1
            elif status == "dead":
                dead_count += 1
                dead_users.append(user_id)
            else:
                failed_count += 1

    tasks = [asyncio.create_task(worker(uid)) for uid in users]
    await asyncio.gather(*tasks)

    for uid in dead_users:
        try: db.remove_user(uid)
        except Exception: pass

    try:
        await context.bot.send_message(
            chat_id=admin_chat_id,
            text=(
                "✅ <b>File Broadcast Finished</b>\n\n"
                f"📨 Sent: <b>{sent_count}</b>\n"
                f"💀 Dead/Blocked Removed: <b>{dead_count}</b>\n"
                f"⚠️ Failed: <b>{failed_count}</b>\n"
                f"👥 Total Processed: <b>{len(users)}</b>"
            ),
            parse_mode="HTML"
        )
    except Exception:
        pass


# ========================================================
# 🎨 DYNAMIC COLOR LOGIC
# ========================================================

def get_menu_style(btn_id: int) -> str:
    """Return Telegram's native button style. Custom admin color always wins.
    Default menu: Blue, Green, Blue, Green, ... with the final button Red.
    """
    color = (db.get_setting(f"menu_color_{btn_id}") or "").upper()
    if color == "R":
        return "danger"
    if color == "G":
        return "success"
    if color == "B":
        return "primary"

    buttons = db.get_menu_buttons()
    last_id = max(buttons.keys(), default=btn_id)
    if btn_id == last_id:
        return "danger"
    return "primary" if btn_id % 2 == 1 else "success"


def get_premium_style(btn_id: int) -> str:
    color = db.get_setting(f"btn_color_{btn_id}")
    if color:
        color = color.upper()
        if color == "R": return "danger"    
        if color == "G": return "success"   
        if color == "B": return "primary"   

    if btn_id % 2 != 0:
        return "success" 
    else:
        return "primary" 


# ========================================================
# 🎨 BOT BUTTONS & MENUS
# ========================================================

def main_menu():
    demo_link = db.get_setting("demo_link")
    contact_link = db.get_setting("contact_link")
    m_btns = db.get_menu_buttons()

    keyboard = []
    for btn_id, (text, link) in m_btns.items():
        btn_style = get_menu_style(btn_id)

        if btn_id == 1:
            keyboard.append([InlineKeyboardButton(text, callback_data="premium", style=btn_style)])
        elif btn_id == 2:
            url = link if link else demo_link
            keyboard.append([InlineKeyboardButton(text, url=url, style=btn_style)])
        elif btn_id == 3:
            url = link if link else contact_link
            keyboard.append([InlineKeyboardButton(text, url=url, style=btn_style)])
        else:
            if link:
                keyboard.append([InlineKeyboardButton(text, url=link, style=btn_style)])
            else:
                keyboard.append([InlineKeyboardButton(text, callback_data=f"custom_btn_{btn_id}", style=btn_style)])

    return InlineKeyboardMarkup(keyboard)

def premium_menu():
    btns = db.get_premium_buttons()
    keyboard = []
    for btn in btns:
        btn_id = btn[0]
        btn_style = get_premium_style(btn_id)
        keyboard.append([InlineKeyboardButton(f"{btn[1]} - ₹{btn[2]}", callback_data=f"plan_{btn_id}", style=btn_style)])
    keyboard.append([InlineKeyboardButton("⬅️ BACK", callback_data="back_main", style="danger")])
    return InlineKeyboardMarkup(keyboard)

def payment_menu(btn_id):
    keyboard = [
        [InlineKeyboardButton("✅ VERIFY PAYMENT", callback_data=f"verify_{btn_id}", style="success")],
        [InlineKeyboardButton("⬅️ BACK", callback_data="premium", style="danger")]
    ]
    return InlineKeyboardMarkup(keyboard)

def admin_menu():
    labels = [("📊 Dashboard","admin_dashboard"),("ℹ️ INFO","admin_info"),("📢 Broadcast","admin_broadcast"),("📦 Manage Plans","admin_manage_button"),("💳 Edit UPI","admin_edit_upi"),("📝 Edit Welcome","admin_edit_welcome"),("💎 Edit Premium","admin_edit_premium"),("🔗 Manage Demo","admin_manage_demo"),("⚙️ Edit Menu","admin_edit_menu"),("✅ Set Approved","admin_set_approved"),("📞 Contact Link","admin_contact_link"),("📝 Log Channel","admin_log_channel")]
    keyboard=[]
    for i in range(0,len(labels),2):
        row=[]
        for j in range(i,min(i+2,len(labels))):
            text,cb=labels[j]; style="primary" if j%2==0 else "success"
            if j==len(labels)-1: style="danger"
            row.append(InlineKeyboardButton(text,callback_data=cb,style=style))
        keyboard.append(row)
    return InlineKeyboardMarkup(keyboard)

def padmin_menu():
    labels=[("🗄️ DATABASE","padmin_database"),("➕ ADDDATA","padmin_adddata"),("👑 NEW ADMIN","padmin_new_admin"),("🗑️ REMOVE ADMIN","padmin_remove_admin"),("🔎 CHECK ADMIN","padmin_check_admin"),("💎 PREMIUM","padmin_premium"),("♻️ RESET","padmin_reset"),("💾 SAVE LOGS","padmin_save_logs")]
    keyboard=[]
    for i in range(0,len(labels),2):
        row=[]
        for j in range(i,min(i+2,len(labels))):
            text,cb=labels[j]; style="danger" if cb=="padmin_reset" else ("primary" if j%2==0 else "success")
            row.append(InlineKeyboardButton(text,callback_data=cb,style=style))
        keyboard.append(row)
    return InlineKeyboardMarkup(keyboard)


async def delete_message_after(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, delay: int = 30):
    await asyncio.sleep(delay)
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


# ========================================================
# 🚀 USER START & WELCOME LOGIC
# ========================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    db.add_user(user_id)
    users_state[user_id] = {"status": "idle", "rejects": 0}

    w_msg_id = db.get_setting("welcome_msg_id")
    w_chat_id = db.get_setting("welcome_chat_id")

    if update.message:
        if w_msg_id and w_chat_id:
            try:
                await context.bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=int(w_chat_id),
                    message_id=int(w_msg_id),
                    reply_markup=main_menu()
                )
                return
            except Exception:
                pass
        
        await update.message.reply_text("Welcome to the Bot!", reply_markup=main_menu())


# ========================================================
# 📜 ALL COMMANDS GUIDE (/cmds)
# ========================================================

async def list_all_cmds(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not await enforce_admin_access(update, context):
        return

    cmds_guide = """
🛠 <b>COMPLETE ADMIN COMMANDS GUIDE (A-Z)</b>

🔹 <b>/padmin</b>
👉 Permanent Admin Panel

🔹 <b>/premiumkey</b>
👉 New Admin Premium Activation: <code>/premiumkey YOUR-KEY</code>

🔹 <b>/adddata</b>
👉 Add users manually: <code>/adddata 123456 789012</code>
👉 From file: Reply to .txt file with <code>/adddata</code>

🔹 <b>/addlink</b>
👉 <code>/addlink [LINK] [BUTTON_ID]</code>

🔹 <b>/admin</b> or <b>/dashboard</b>
👉 Open Admin Panel

🔹 <b>/broadcast</b> or <b>/sendall</b>
👉 Reply to msg: <code>/broadcast [60]</code> (60s auto-delete)
👉 Local file: <code>/broadcast video.mp4 [120]</code>
<i>*Without time brackets, defaults to 6 hours.</i>

🔹 <b>/button</b>
👉 <code>/button VIP PLAN [99] [1]</code>

🔹 <b>/buttoncolor</b> (🌟 NEW)
👉 Change Premium Button Color: <code>/buttoncolor [BUTTON_ID] [R/G/B]</code>
👉 Example: <code>/buttoncolor [2] [G]</code>

🔹 <b>/cmds</b>
👉 Show this guide

🔹 <b>/database</b>
👉 Download User Database (.txt)

🔹 <b>/demo</b> & <b>/link</b>
👉 <code>/demo https://t.me/your_demo_channel</code>
👉 <code>/link https://t.me/your_contact_link</code>

🔹 <b>/menu</b>
👉 With Link: <code>/menu [MY CHANNEL][4][https://t.me/example]</code>
👉 Without Link: <code>/menu [MY CHANNEL][4]</code>

🔹 <b>/addlogchnl</b>
👉 <code>/addlogchnl https://t.me/yourchannel</code>
👉 Bot must be able to access the channel.

🔹 <b>/menucolor</b> (🌟 NEW)
👉 Change Main Menu Color: <code>/menucolor [BUTTON_ID] [R/G/B]</code>
👉 Example: <code>/menucolor [5] [R]</code>

🔹 <b>/remove</b>
👉 Remove menu button: <code>/remove 4</code>

🔹 <b>/save</b> & <b>/fset</b>
👉 Backup Bot Settings: <code>/save</code>
👉 Restore Settings: Reply to the backup file with <code>/fset</code>

🔹 <b>/setapprove</b>
👉 Reply to approval message/video: <code>/setapprove</code>

🔹 <b>/setupi</b>
👉 <code>/setupi your_upi@ybl</code>

🔹 <b>/setwelcome</b> & <b>/setpremium</b>
👉 Reply to message/photo: <code>/setwelcome</code>
👉 Reply to message/photo: <code>/setpremium</code>

🔹 <b>/sms</b>
👉 Reply to msg: <code>/sms 123456789 [60]</code> (60s auto-delete)
    """
    await update.message.reply_text(cmds_guide, parse_mode='HTML')


# ========================================================
# 🛠 INTERACTIVE ADMIN PANEL & COMMANDS
# ========================================================

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_admin(user_id):
        return
    if not await enforce_admin_access(update, context, "open the Admin Panel"):
        return
    reply_markup = admin_menu()
    await update.message.reply_text("🛠 **Admin Control Panel**", reply_markup=reply_markup, parse_mode='Markdown')

async def padmin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_permanent_admin(update.effective_user.id): return
    refresh_admins()
    await update.message.reply_text("⚡️ <b>PERMANENT ADMIN PANEL</b> ⚡️",parse_mode="HTML",reply_markup=padmin_menu())

async def _send_backup_files(chat_id, context):
    snap=db.get_dashboard_snapshot(); admins=db.get_new_admins()
    logs=(f"BOT LOG SNAPSHOT\n================\nTotal Users: {snap['total_users']}\nLive Users: {snap['live_users']}\nTotal Payments: {snap['total_payments']}\nTotal Revenue: INR {snap['total_amount']}\nNew Admin Count: {snap['new_admin_count']}\n\nNo UPI, usernames, user IDs, screenshots or personal payment details are stored in this log file.\n")
    lf=BytesIO(logs.encode()); lf.name="bot_logs.txt"
    cfg=[]
    for key,cmd in (("upi_id","/setupi"),("demo_link","/demo"),("contact_link","/link")):
        val=db.get_setting(key)
        if val: cfg.append(f"{cmd} {val}")
    for bid,(text,link) in db.get_menu_buttons().items(): cfg.append(f"/menu [{text}][{bid}]"+(f"[{link}]" if link else ""))
    for bid,text,price in db.get_premium_buttons(): cfg.append(f"/button {text} [{price}] [{bid}]")
    for aid,_ in admins: cfg.append(f"/newadmin {aid}")
    cf=BytesIO(("\n".join(cfg)+"\n").encode()); cf.name="bot_config_backup.txt"
    await context.bot.send_document(chat_id=chat_id,document=lf,caption="📊 <b>BOT LOGS BACKUP</b>",parse_mode="HTML")
    await context.bot.send_document(chat_id=chat_id,document=cf,caption="⚙️ <b>BOT CONFIG BACKUP</b> — reply with /fset to restore",parse_mode="HTML")


def padmin_premium_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💎 PREMIUM LITE • ₹99", callback_data="padmin_key_PREMIUM_LITE", style="primary")],
        [InlineKeyboardButton("🚀 PREMIUM XD • ₹249", callback_data="padmin_key_PREMIUM_XD", style="success")],
        [InlineKeyboardButton("👑 PREMIUM PRO • ₹499", callback_data="padmin_key_PREMIUM_PRO", style="primary")],
        [InlineKeyboardButton("📋 KEY STATUS", callback_data="padmin_key_status", style="success")],
    ])

async def admin_info_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = int(update.effective_user.id)
    if not is_admin(uid):
        return
    access = db.get_admin_access(uid)
    try:
        chat = await context.bot.get_chat(uid)
        name = f"@{chat.username}" if chat.username else (chat.first_name or "Unknown")
    except Exception:
        name = "Unknown"
    text = (
        "╭━━━━━━━━━━━━━━━━━━━━━━╮\n"
        "│ ℹ️ <b>NEW ADMIN INFO</b>\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        f"👤 <b>Admin:</b> {name}\n"
        f"🆔 <b>ID:</b> <code>{uid}</code>\n\n"
        f"{_format_access(access)}\n\n"
        "📌 <b>Free:</b> 500 users • ₹150 revenue • 7 days\n"
        "💎 <b>Lite:</b> 1500 users • ₹800 revenue • 7 days\n"
        "🚀 <b>XD:</b> 3000 users • ₹1500 revenue • 14 days\n"
        "👑 <b>Pro:</b> Unlimited • Lifetime"
    )
    await update.effective_message.reply_text(text, parse_mode="HTML")

async def padmin_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query=update.callback_query; await query.answer(); uid=query.from_user.id
    if not is_permanent_admin(uid): return
    data=query.data
    if data=="padmin_database": return await view_database(update,context)
    if data=="padmin_adddata":
        await query.message.reply_text("Use /adddata 123456 789012 or reply to a .txt file with /adddata"); return
    if data=="padmin_new_admin":
        admin_states[uid]="WAITING_FOR_NEW_ADMIN"; await query.message.reply_text("👑 Send new Admin ID (numeric).",parse_mode="HTML"); return
    if data=="padmin_remove_admin":
        admin_states[uid]="WAITING_FOR_REMOVE_ADMIN"; await query.message.reply_text("🗑️ Send Admin ID to remove. Permanent Admin cannot be removed."); return
    if data=="padmin_premium":
        await query.message.reply_text(
            "💎 <b>PREMIUM KEY GENERATOR</b>\n\n"
            "Select the plan. A one-time key will be generated for the New Admin.",
            parse_mode="HTML", reply_markup=padmin_premium_menu()
        ); return
    if data=="padmin_key_status":
        rows=db.get_premium_keys()
        if not rows:
            await query.message.reply_text("📭 No premium keys generated yet."); return
        text=["🔑 <b>RECENT PREMIUM KEYS</b>",""]
        for hint,plan,status,created,used_by,used_at in rows:
            text.append(f"• <b>{plan.replace('PREMIUM_','')}</b> | ...{hint} | {status} | Used: {used_by or '-'}")
        await query.message.reply_text("\n".join(text), parse_mode="HTML"); return
    if data.startswith("padmin_key_"):
        plan=data.replace("padmin_key_","",1)
        if plan not in ("PREMIUM_LITE","PREMIUM_XD","PREMIUM_PRO"):
            return
        try:
            key=db.create_premium_key(plan, uid)
            p=db.PREMIUM_PLANS[plan]
            await query.message.reply_text(
                "🔐 <b>PREMIUM KEY CREATED</b>\n\n"
                f"📦 Plan: <b>{plan.replace('PREMIUM_','')}</b>\n"
                f"💰 Price reference: <b>₹{p['price']}</b>\n"
                f"🔑 Key:\n<code>{key}</code>\n\n"
                "⚠️ One-time key. Send this key to the New Admin.\n"
                "🇮🇳 Hinglish: New Admin is key ko /premiumkey KEY se redeem karega.",
                parse_mode="HTML"
            )
        except Exception as e:
            await query.message.reply_text(f"❌ Key generation failed: {e}")
        return
    if data=="padmin_check_admin":
        lines=["<b>👑 CURRENT ADMINS</b>","",f"<b>PERMANENT ADMIN</b>\nADMIN ID: <code>{config.PERMANENT_ADMIN}</code>"]
        try:
            c=await context.bot.get_chat(config.PERMANENT_ADMIN); lines[2]=f"<b>PERMANENT ADMIN</b>\nADMIN USERNAME: {('@'+c.username) if c.username else (c.first_name or 'Unknown')}\nADMIN ID: <code>{config.PERMANENT_ADMIN}</code>"
        except Exception: pass
        rows=db.get_new_admins()
        for i,(aid,added) in enumerate(rows,1):
            name="Unknown / inaccessible"
            try:
                c=await context.bot.get_chat(aid); name='@'+c.username if c.username else (c.first_name or name)
            except Exception: pass
            access = db.get_admin_access(aid)
            plan = access['plan'] if access else 'FREE'
            status = access['status'] if access else 'UNKNOWN'
            lines.append(f"\n<b>{'OWNER' if i==1 else 'ADMIN #'+str(i)}</b>\nADMIN USERNAME: {name}\nADMIN ID: <code>{aid}</code>\nADDED: {added}\nPLAN: <b>{plan}</b> | STATUS: <b>{status}</b>")
        await query.message.reply_text("\n".join(lines),parse_mode="HTML"); return
    if data=="padmin_save_logs":
        await _send_backup_files(uid,context); return
    if data=="padmin_reset":
        await _send_backup_files(uid,context)
        db.reset_non_database_state(); refresh_admins(); users_state.clear(); admin_states.clear()
        await query.message.reply_text("♻️ <b>BOT RESET COMPLETE</b>\nDatabase preserved. New admins and configurable bot settings were reset.",parse_mode="HTML",reply_markup=padmin_menu()); return

async def admin_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data

    if not is_admin(user_id):
        return

    if data == 'admin_info':
        await admin_info_message(update, context)
        return

    if not await enforce_admin_access(update, context, "use the Admin Panel"):
        return

    if data == 'admin_edit_upi':
        admin_states[user_id] = 'WAITING_FOR_UPI'
        await query.message.reply_text("WRITE DOWN 👇 YOUR UPI\nexample: yourupi@fam")
        
    elif data == 'admin_broadcast':
        admin_states[user_id] = 'WAITING_FOR_BROADCAST'
        await query.message.reply_text("SEND BROADCAST MASSAGE (TEXT , VIDEO, IMAGES) 👇")
        
    elif data == 'admin_edit_welcome':
        admin_states[user_id] = 'WAITING_FOR_WELCOME'
        await query.message.reply_text("SEND WELCOME MASSAGE 👇\n(You can send text, or a photo with caption. It will be saved exactly as you send it!)")

    elif data == 'admin_edit_premium':
        admin_states[user_id] = 'WAITING_FOR_PREMIUM'
        await query.message.reply_text("SEND PREMIUM MASSAGE 👇\n(You can send text, or a photo like 1000275769.jpg with a caption!)")
        
    elif data == 'admin_manage_button':
        admin_states[user_id] = 'WAITING_FOR_MANAGE_BUTTON'
        await query.message.reply_text("CUSTOMIZE YOUR BOT BUTTON\n\nSEND WHICH BUTTON YOU WANT TO SAVE\nExample: VIP VIP Plan 1 [99] [1]")
        
    elif data == 'admin_edit_menu':
        admin_states[user_id] = 'WAITING_FOR_EDIT_MENU'
        await query.message.reply_text("CUSTOMIZE YOUR BOT BUTTON\n\nSEND WHICH BUTTON YOU WANT TO SAVE\nWith Link Example: `[MY CHANNEL][4][https://t.me/example]`\nWithout Link Example: `[MY CHANNEL][4]`", parse_mode="Markdown")
        
    elif data == 'admin_manage_demo':
        admin_states[user_id] = 'WAITING_FOR_DEMO'
        await query.message.reply_text("WRITE DOWN 👇 LINK\nexample: https://t.me/+TJ2DyxyVX3BlMzg1")
        
    elif data == 'admin_contact_link':
        admin_states[user_id] = 'WAITING_FOR_CONTACT'
        await query.message.reply_text("WRITE DOWN 👇 LINK\nexample: https://t.me/yourusername")
        
    elif data == 'admin_set_approved':
        admin_states[user_id] = 'WAITING_FOR_SET_APPROVED'
        await query.message.reply_text("Send the file/video to set for approved users.")
        
    elif data == 'admin_log_channel':
        admin_states[user_id] = 'WAITING_FOR_LOG_CHANNEL'
        await query.message.reply_text(
            "Send log channel now.\n"
            "Example: https://t.me/mychannel or @mychannel or -1001234567890\n"
            "Private invite links (+...) are not valid send targets."
        )
        
    elif data == 'admin_dashboard':
        total_users = db.get_total_users_count()
        total_payments = db.get_stat("payments")
        total_amount = db.get_stat("total_amount")
        upi = db.get_setting("upi_id")
        
        new_admins = db.get_new_admins()
        owner_id = new_admins[0][0] if new_admins else None
        try:
            owner_chat = await context.bot.get_chat(owner_id) if owner_id else None
            new_admin_name = f"@{owner_chat.username}" if owner_chat and owner_chat.username else (owner_chat.first_name if owner_chat else "Not Set")
        except Exception:
            new_admin_name = "Not Set"
        dash_text = f"""╭━━━━━━━━━━━━━━━━━━━━━━╮

⚡️ <b>𝗔𝗗𝗠𝗜𝗡 𝗖𝗘𝗡𝗧𝗘𝗥</b> ⚡️

╰━━━━━━━━━━━━━━━━━━━━━━╯

🤖 <b>BOT INFORMATION</b>

│ 🟢 Status     : <b>ONLINE</b>

│ 🆔 Bot        : <code>@{context.bot.username}</code>

│ 👑 Owner      : <b>{new_admin_name}</b>

╭─ 📊 <b>STATISTICS</b>

│ 👥 Users      : <b>{total_users}</b>

│ 💳 Payments   : <b>{total_payments}</b>

│ 💰 Revenue    : <b>₹{total_amount}</b>

╰──────────────────────

🏦 <b>PAYMENT GATEWAY</b>

│ 🔗 UPI        : <code>{upi}</code>

│ 🟢 System     : <b>ACTIVE</b>

━━━━━━━━━━━━━━━━━━━━━━

🛡️ <b>SECURE ADMIN PANEL</b>

⚙️ Full System Management

━━━━━━━━━━━━━━━━━━━━━━

⚡ <i>Powered &amp; Developed by @HEXAZONxHERE </i>"""
        await query.message.reply_text(dash_text, parse_mode='HTML')

async def admin_input_receiver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_admin(user_id) or user_id not in admin_states:
        return
    if not await enforce_admin_access(update, context):
        return

    state = admin_states[user_id]
    msg_text = update.message.text or update.message.caption or ""

    if state == 'WAITING_FOR_NEW_ADMIN':
        raw=msg_text.strip()
        if not raw.isdigit():
            await update.message.reply_text("❌ Invalid Admin ID. Send numeric Telegram user ID only."); return
        ok,reason=db.add_new_admin(int(raw)); refresh_admins(); admin_states.pop(user_id,None)
        if ok: await update.message.reply_text(f"✅ {'OWNER' if reason=='owner' else 'NEW ADMIN'} added: <code>{raw}</code>",parse_mode='HTML')
        elif reason=='permanent': await update.message.reply_text("❌ Permanent Admin cannot be added as a new admin.")
        else: await update.message.reply_text("⚠️ This Admin ID is already added.")

    elif state == 'WAITING_FOR_REMOVE_ADMIN':
        raw=msg_text.strip()
        if not raw.isdigit():
            await update.message.reply_text("❌ Invalid Admin ID. Send numeric Telegram user ID only."); return
        ok,reason=db.remove_new_admin(int(raw)); refresh_admins(); admin_states.pop(user_id,None)
        if ok: await update.message.reply_text(f"✅ Admin <code>{raw}</code> removed. The next oldest new admin is now owner.",parse_mode='HTML')
        elif reason=='permanent': await update.message.reply_text("❌ Permanent Admin cannot be removed.")
        else: await update.message.reply_text("❌ That Admin is not set.")

    elif state == 'WAITING_FOR_UPI':
        db.update_setting("upi_id", msg_text.strip())
        await update.message.reply_text(f"✅ UPI ID successfully updated to: `{msg_text}`", parse_mode="Markdown")
        del admin_states[user_id]

    elif state == 'WAITING_FOR_BROADCAST':
        # Safely fall back if get_live_users isn't updated in db yet
        users = db.get_live_users() if hasattr(db, "get_live_users") else db.get_all_users()
        delay = 21600 # 6 hours default
        
        context.application.create_task(
            start_background_broadcast(
                context=context,
                admin_chat_id=user_id,
                users=users,
                source_chat_id=update.message.chat_id,
                message_id=update.message.message_id,
                delay=delay
            )
        )
        del admin_states[user_id]

    elif state == 'WAITING_FOR_WELCOME':
        db.update_setting("welcome_msg_id", update.message.message_id)
        db.update_setting("welcome_chat_id", update.message.chat_id)
        await update.message.reply_text("✅ Welcome Message Set Successfully!")
        del admin_states[user_id]

    elif state == 'WAITING_FOR_PREMIUM':
        db.update_setting("premium_msg_id", update.message.message_id)
        db.update_setting("premium_chat_id", update.message.chat_id)
        await update.message.reply_text("✅ Premium Message Set Successfully!")
        del admin_states[user_id]

    elif state == 'WAITING_FOR_MANAGE_BUTTON':
        match = re.search(r"(.*)\[(\d+)\]\s*\[(\d+)\]", msg_text)
        if match:
            text = match.group(1).strip()
            price = int(match.group(2))
            btn_id = int(match.group(3))
            db.set_button_data(btn_id, text, price)
            await update.message.reply_text(f"✅ Button {btn_id} updated: {text} | ₹{price}")
            del admin_states[user_id]
        else:
            await update.message.reply_text("❌ Format Error. Ex: VIP VIP Plan 1 [99] [1]")

    elif state == 'WAITING_FOR_EDIT_MENU':
        match = re.search(r"\[(.*?)\]\s*\[(\d+)\](?:\s*\[(.*?)\])?", msg_text)
        if match:
            text = match.group(1).strip()
            btn_id = int(match.group(2))
            link = match.group(3).strip() if match.group(3) else ""
            db.update_menu_button(btn_id, text, link)
            await update.message.reply_text(f"✅ Menu Button {btn_id} added successfully!")
            del admin_states[user_id]
        else:
            await update.message.reply_text("❌ Format Error. Ex:\n`[NAME][NUMBER][LINK]`", parse_mode="Markdown")

    elif state == 'WAITING_FOR_DEMO':
        db.update_setting("demo_link", msg_text.strip())
        await update.message.reply_text(f"✅ Demo link updated!")
        del admin_states[user_id]

    elif state == 'WAITING_FOR_CONTACT':
        db.update_setting("contact_link", msg_text.strip())
        await update.message.reply_text(f"✅ Contact link updated!")
        del admin_states[user_id]
        
    elif state == 'WAITING_FOR_LOG_CHANNEL':
        normalized = normalize_log_channel(msg_text.strip())
        if not normalized:
            await update.message.reply_text("❌ Invalid channel. Use a public https://t.me/channel link, @channelusername, or numeric -100... chat ID.")
            return
        db.update_setting("log_channel", normalized)
        await update.message.reply_text(f"✅ Log channel saved: {normalized}")
        del admin_states[user_id]

    elif state == 'WAITING_FOR_SET_APPROVED':
        db.update_setting("approve_msg_id", update.message.message_id)
        db.update_setting("approve_chat_id", update.message.chat_id)
        await update.message.reply_text("✅ Approval Media/Message Set! (Auto-deletes in 30s)")
        del admin_states[user_id]


# ========================================================
# 🛡 CONFIGURATION BACKUP & RESTORE (/save & /fset)
# ========================================================

async def save_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
        
    config_lines = []
    upi = db.get_setting("upi_id")
    if upi: config_lines.append(f"/setupi {upi}")
    
    demo = db.get_setting("demo_link")
    if demo: config_lines.append(f"/demo {demo}")
    
    contact = db.get_setting("contact_link")
    if contact: config_lines.append(f"/link {contact}")
    
    for btn_id, (text, link) in db.get_menu_buttons().items():
        if link: config_lines.append(f"/menu [{text}][{btn_id}][{link}]")
        else: config_lines.append(f"/menu [{text}][{btn_id}]")
            
    for btn in db.get_premium_buttons():
        config_lines.append(f"/button {btn[1]} [{btn[2]}] [{btn[0]}]")
        
    file_content = "\n".join(config_lines)
    file = BytesIO(file_content.encode('utf-8'))
    file.name = "bot_settings_backup.txt"
    
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=file,
        caption="✅ **BOT CONFIGURATION BACKUP**\n\nRestart k baad settings restore karne ke liye is file ko reply me tag karke `/fset` use karein.",
        parse_mode="Markdown"
    )

async def fset_config(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
        
    if not update.message.reply_to_message or not update.message.reply_to_message.document:
        await update.message.reply_text("❌ Kripya backup `.txt` file ko reply karke `/fset` use karein.")
        return
        
    doc = update.message.reply_to_message.document
    if doc.mime_type == 'text/plain' or doc.file_name.endswith('.txt'):
        processing_msg = await update.message.reply_text("⏳ Restoring settings from file...")
        try:
            file = await context.bot.get_file(doc.file_id)
            file_bytes = await file.download_as_bytearray()
            content = file_bytes.decode('utf-8')
            
            for line in content.splitlines():
                line = line.strip()
                if not line: continue
                
                if line.startswith("/setupi"):
                    db.update_setting("upi_id", line.replace("/setupi", "").strip())
                elif line.startswith("/demo"):
                    db.update_setting("demo_link", line.replace("/demo", "").strip())
                elif line.startswith("/link"):
                    db.update_setting("contact_link", line.replace("/link", "").strip())
                elif line.startswith("/menu"):
                    match = re.search(r"\[(.*?)\]\s*\[(\d+)\](?:\s*\[(.*?)\])?", line)
                    if match:
                        text = match.group(1).strip()
                        btn_id = int(match.group(2))
                        link = match.group(3).strip() if match.group(3) else ""
                        db.update_menu_button(btn_id, text, link)
                elif line.startswith("/newadmin"):
                    raw_admin = line.replace("/newadmin", "", 1).strip()
                    if raw_admin.isdigit(): db.add_new_admin(int(raw_admin))
                elif line.startswith("/button"):
                    match = re.search(r"/button\s+(.*?)\[(\d+)\]\s*\[(\d+)\]", line)
                    if match:
                        text = match.group(1).strip()
                        price = int(match.group(2))
                        btn_id = int(match.group(3))
                        db.set_button_data(btn_id, text, price)
                        
            await processing_msg.edit_text("✅ All settings have been successfully restored!")
        except Exception as e:
            await processing_msg.edit_text(f"❌ Error restoring settings: {e}")


# ========================================================
# 🛡 RESTRICTED COMMANDS (COLOR SETTINGS & OTHERS)
# ========================================================

def normalize_log_channel(value: str):
    value = value.strip()
    if re.fullmatch(r"-100\d+", value):
        return value
    if value.startswith("@"): 
        return value
    m = re.fullmatch(r"https?://t\.me/([A-Za-z0-9_]{4,})/?", value)
    if m:
        return "@" + m.group(1)
    return None


async def set_menu_color_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not await enforce_admin_access(update, context):
        return
    raw = update.message.text.replace("/menucolor", "", 1).strip()
    match = re.fullmatch(r"\s*\[?\s*(\d+)\s*\]?\s*\[?\s*([RGBrgb])\s*\]?\s*", raw)
    if not match:
        await update.message.reply_text("❌ Format Error!\nUse: /menucolor [button number] [R/G/B]\nExample: /menucolor [5] [R]")
        return
    btn_id, color = int(match.group(1)), match.group(2).upper()
    if btn_id not in db.get_menu_buttons():
        await update.message.reply_text(f"❌ Menu button {btn_id} does not exist. Add it first with /menu [NAME][{btn_id}]")
        return
    db.update_setting(f"menu_color_{btn_id}", color)
    names = {"R": "🔴 RED", "G": "🟢 GREEN", "B": "🔵 BLUE"}
    await update.message.reply_text(f"✅ Main Menu Button {btn_id} color updated to {names[color]}.")


async def set_button_color_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not await enforce_admin_access(update, context):
        return
    raw = update.message.text.replace("/buttoncolor", "", 1).strip()
    match = re.fullmatch(r"\s*\[?\s*(\d+)\s*\]?\s*\[?\s*([RGBrgb])\s*\]?\s*", raw)
    if not match:
        await update.message.reply_text("❌ Format Error!\nUse: /buttoncolor [button number] [R/G/B]")
        return
    btn_id, color = int(match.group(1)), match.group(2).upper()
    if not db.get_button_by_id(btn_id):
        await update.message.reply_text(f"❌ Premium button {btn_id} does not exist. Create it first with /button NAME [PRICE] [{btn_id}]")
        return
    db.update_setting(f"btn_color_{btn_id}", color)
    names = {"R": "🔴 RED", "G": "🟢 GREEN", "B": "🔵 BLUE"}
    await update.message.reply_text(f"✅ Premium Button {btn_id} color updated to {names[color]}.")


async def add_log_channel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not await enforce_admin_access(update, context):
        return
    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Use: /addlogchnl https://t.me/yourchannel")
        return
    normalized = normalize_log_channel(raw)
    if not normalized:
        await update.message.reply_text(
            "❌ Invalid channel. Use a public channel link like https://t.me/mychannel, @mychannel, or numeric -100... chat ID.\n"
            "Private invite links such as https://t.me/+... cannot be used as a send target."
        )
        return
    try:
        chat = await context.bot.get_chat(normalized)
        if chat.type != "channel":
            await update.message.reply_text("❌ The target must be a Telegram channel.")
            return
        db.update_setting("log_channel", normalized)
        await update.message.reply_text(f"✅ Log channel connected: {chat.title} ({normalized})")
    except Exception as e:
        await update.message.reply_text(
            "❌ I could not access that channel. Add the bot to the channel (preferably as admin) and try again.\n"
            f"Details: {e}"
        )


async def set_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    if not update.message.reply_to_message: return
    db.update_setting("welcome_msg_id", update.message.reply_to_message.message_id)
    db.update_setting("welcome_chat_id", update.message.chat_id)
    await update.message.reply_text("✅ Live Welcome message set successfully with exact formatting!")

async def set_premium_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    if not update.message.reply_to_message: return
    db.update_setting("premium_msg_id", update.message.reply_to_message.message_id)
    db.update_setting("premium_chat_id", update.message.chat_id)
    await update.message.reply_text("✅ Live Premium menu message set successfully!")

async def add_database(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != config.PERMANENT_ADMIN: return
    if update.message.reply_to_message and update.message.reply_to_message.document:
        doc = update.message.reply_to_message.document
        if doc.mime_type == 'text/plain' or doc.file_name.endswith('.txt'):
            try:
                file = await context.bot.get_file(doc.file_id)
                content = (await file.download_as_bytearray()).decode('utf-8')
                added = db.add_users_bulk(re.findall(r'\b\d+\b', content))
                await update.message.reply_text(f"✅ Added {added} users!")
            except: pass
            return
    if not context.args: return
    added = db.add_users_bulk(context.args)
    await update.message.reply_text(f"✅ Successfully added {added} users!")

async def dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if is_admin(update.effective_user.id): await admin_panel(update, context)

async def set_approve_msg(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    if not update.message.reply_to_message: return
    db.update_setting("approve_msg_id", update.message.reply_to_message.message_id)
    db.update_setting("approve_chat_id", update.message.chat_id)
    await update.message.reply_text("✅ Approval content updated!")

async def set_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    try:
        raw = update.message.text.replace("/button", "").strip()
        parts = [p.strip("[] ") for p in raw.split("]") if p.strip()]
        text, price, btn_id = parts[0], int(parts[1]), int(parts[2])
        db.set_button_data(btn_id, text, price)
        await update.message.reply_text(f"✅ Button {btn_id} updated: {text} | ₹{price}")
    except Exception: pass

async def edit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    try:
        raw = update.message.text.replace("/menu", "").strip()
        match = re.search(r"\[(.*?)\]\s*\[(\d+)\](?:\s*\[(.*?)\])?", raw)
        if match:
            text = match.group(1).strip()
            btn_id = int(match.group(2))
            link = match.group(3).strip() if match.group(3) else ""
            db.update_menu_button(btn_id, text, link)
            await update.message.reply_text(f"✅ Menu Button {btn_id} [{text}] updated successfully!")
    except Exception: pass

async def add_link_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    raw = update.message.text.replace("/addlink", "").strip()
    parts = [p.strip("[] ") for p in raw.split() if p.strip()]
    if len(parts) >= 2:
        p1, p2 = parts[0], parts[1]
        link, btn_id = (p1, int(p2)) if p2.isdigit() else (p2, int(p1))
        db.set_menu_button_link(btn_id, link)
        await update.message.reply_text(f"✅ Link added!")

async def remove_menu_button_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args: return
    if not await enforce_admin_access(update, context): return
    try:
        db.delete_menu_button(int(context.args[0]))
        await update.message.reply_text(f"✅ Button {context.args[0]} removed successfully!")
    except Exception: pass

async def setupi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not context.args: return
    if not await enforce_admin_access(update, context): return
    new_upi = context.args[0]
    db.update_setting("upi_id", new_upi)
    if is_permanent_admin(update.effective_user.id):
        db.update_setting("permanent_upi_id", new_upi)
    await update.message.reply_text(f"✅ UPI ID successfully updated!")

async def simple_links(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return
    cmd = update.message.text.split()[0].lower()
    link = " ".join(context.args)
    if cmd == "/demo": db.update_setting("demo_link", link)
    elif cmd == "/link": db.update_setting("contact_link", link)
    await update.message.reply_text("✅ Link updated!")


# ========================================================
# 📢 TIMED BROADCAST COMMANDS
# ========================================================

async def broadcast_or_sms(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if not await enforce_admin_access(update, context): return

    cmd = update.message.text.split()[0].lower()
    delay = 21600 # Default 6 hours
    cleaned_args = []

    for arg in context.args:
        if re.match(r'^\[\d+\]$', arg):
            delay = int(arg.strip("[]"))
        else:
            cleaned_args.append(arg)

    if cmd == "/sms":
        if not update.message.reply_to_message or not cleaned_args:
            await update.message.reply_text("❌ Reply to a message and use:\n`/sms 123456789 [60]`", parse_mode="Markdown")
            return

        target_user = int(cleaned_args[0])
        try:
            sent = await context.bot.copy_message(
                chat_id=target_user,
                from_chat_id=update.message.chat_id,
                message_id=update.message.reply_to_message.message_id
            )
            context.application.create_task(delete_message_after(context, target_user, sent.message_id, delay))
            await update.message.reply_text(f"✅ SMS sent successfully!\n🗑 Auto-delete: {delay}s")
        except Exception as e:
            await update.message.reply_text(f"❌ Failed to send:\n{e}")
        return

    if cmd not in ["/broadcast", "/sendall"]: return

    users = db.get_live_users() if hasattr(db, "get_live_users") else db.get_all_users()
    if not users:
        await update.message.reply_text("❌ No live users found.")
        return

    if cleaned_args and os.path.exists(cleaned_args[0]):
        file_path = cleaned_args[0]
        file_bytes = await asyncio.to_thread(lambda: open(file_path, "rb").read())
        
        context.application.create_task(
            run_file_broadcast(
                context=context, admin_chat_id=update.effective_chat.id,
                users=users, file_path=file_path, file_bytes=file_bytes, delay=delay
            )
        )
        await update.message.reply_text(
            "🚀 <b>File Broadcast Started!</b>\n\n"
            f"👥 Live Users: <b>{len(users)}</b>\n"
            "⚡ Bot will remain responsive.", parse_mode="HTML"
        )
        return

    if not update.message.reply_to_message:
        await update.message.reply_text("❌ Reply to a message and use:\n`/broadcast [60]`", parse_mode="Markdown")
        return

    msg_id = update.message.reply_to_message.message_id
    context.application.create_task(
        start_background_broadcast(
            context=context, admin_chat_id=update.effective_chat.id,
            users=users, source_chat_id=update.message.chat_id,
            message_id=msg_id, delay=delay
        )
    )

    await update.message.reply_text(
        "🚀 <b>Broadcast Started!</b>\n\n"
        f"👥 Live Users: <b>{len(users)}</b>\n"
        "⚡ Running in background.\n"
        "🤖 Bot remains responsive.", parse_mode="HTML"
    )

# ========================================================
# 🗃️ DATABASE / LIVE USERS FILE
# ========================================================

async def view_database(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != config.PERMANENT_ADMIN:
        await update.message.reply_text("⛔ Sirf Permanent Admin ye command use kar sakta hai.")
        return

    # Fallback applied incase get_live_users() doesn't exist in your db file yet
    raw_users = db.get_live_users() if hasattr(db, "get_live_users") else db.get_all_users()
    users = [str(u) for u in raw_users]

    total_live = len(users)
    file_content = "\n".join(users)
    file = BytesIO(file_content.encode("utf-8"))
    file.name = "database_live_users.txt"
    caption = (
        f"📊 <b>LIVE USERS:</b> {total_live}\n\n"
        "💀 Dead/Blocked users are excluded.\n"
        "👨‍💻 DEV: @HEXAZONxHERE"
    )

    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=file, caption=caption, parse_mode="HTML"
    )

# ========================================================
# 💳 PAYMENT & BUTTON HANDLING
# ========================================================

async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id
    upi = db.get_setting("upi_id")

    if data == "premium":
        p_msg_id = db.get_setting("premium_msg_id")
        p_chat_id = db.get_setting("premium_chat_id")
        try: await query.message.delete()
        except: pass

        if p_msg_id and p_chat_id:
            try:
                await context.bot.copy_message(
                    chat_id=user_id, from_chat_id=int(p_chat_id),
                    message_id=int(p_msg_id), reply_markup=premium_menu()
                )
            except Exception:
                await context.bot.send_message(chat_id=user_id, text="✨ Select a Premium Plan:", reply_markup=premium_menu())
        else:
            await context.bot.send_message(chat_id=user_id, text="✨ Select a Premium Plan:", reply_markup=premium_menu())

    elif data.startswith("plan_"):
        btn_id = int(data.split("_")[1])
        b_data = db.get_button_by_id(btn_id)
        if not b_data: return

        amount = int(b_data[1])
        if not upi or upi == "your_upi@ybl":
            await query.message.reply_text("❌ UPI ID is not configured. Ask admin to use /setupi first.")
            return
        if qrcode is None:
            await query.message.reply_text("❌ QR module is missing on the server. Install: qrcode[pil]")
            return

        # Amount is embedded directly in the UPI URI, so the payer does not need to type it manually.
        upi_uri = "upi://pay?" + urllib.parse.urlencode({
            "pa": upi,
            "pn": b_data[0],
            "am": f"{amount:.2f}",
            "cu": "INR",
        })
        qr = qrcode.make(upi_uri)
        qr_bytes = BytesIO()
        qr.save(qr_bytes, format="PNG")
        qr_bytes.seek(0)
        qr_bytes.name = f"payment_qr_{btn_id}.png"

        plan_text = f"✨ <b>{b_data[0]}</b>\n💰 <b>Price: ₹{amount}</b>\n\nScan this QR to pay. The amount is already included in the QR."
        kb = payment_menu(btn_id)
        try: await query.message.delete()
        except: pass
        await context.bot.send_photo(chat_id=user_id, photo=qr_bytes, caption=plan_text, parse_mode="HTML", reply_markup=kb)
        users_state[user_id] = {"status": "pending", "button_id": btn_id, "price": amount, "plan_name": b_data[0]}

    elif data == "back_main":
        try: await query.message.delete()
        except: pass
        await start(update, context)

    elif data.startswith("verify_"):
        await query.message.reply_text("📸 Please send your payment screenshot now.")

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    state = users_state.get(user_id, {})
    if state.get("status") != "pending":
        return
    if state.get("rejects", 0) >= config.MAX_REJECT:
        await update.message.reply_text("🚫 You are blocked for spamming.")
        return

    button_id = int(state.get("button_id", 0))
    price = int(state.get("price", 0))
    plan_name = state.get("plan_name", "Premium Plan")
    if not button_id or price <= 0:
        await update.message.reply_text("❌ Payment session expired. Please select the plan again.")
        users_state[user_id] = {"status": "idle", "rejects": state.get("rejects", 0)}
        return

    file_id = update.message.photo[-1].file_id
    payment_id = db.create_payment(user_id, button_id, price, file_id)
    username = f"@{update.effective_user.username}" if update.effective_user.username else "Not set"
    caption = (
        "💳 <b>NEW PAYMENT SCREENSHOT</b>\n"
        f"🆔 Payment ID: <code>#{payment_id}</code>\n"
        f"👤 User ID: <code>{user_id}</code>\n"
        f"👤 Username: {username}\n"
        f"📦 Plan: <b>{plan_name}</b>\n"
        f"💰 Price: <b>₹{price}</b>"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ APPROVE", callback_data=f"app_{payment_id}", style="success"),
        InlineKeyboardButton("❌ REJECT", callback_data=f"rej_{payment_id}", style="danger")
    ]])

    sent_admins = set()
    for admin_id in config.ADMINS:
        try:
            await context.bot.send_photo(chat_id=admin_id, photo=file_id, caption=caption, parse_mode="HTML", reply_markup=kb)
            sent_admins.add(admin_id)
        except Exception:
            pass

    users_state[user_id]["status"] = "sent"
    if not sent_admins:
        await update.message.reply_text("❌ Could not forward the screenshot to an admin. Please try again later.")
        return
    await update.message.reply_text("✅ Screenshot sent to Admin for verification! Please wait.")



async def redeem_premium_key_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Redeem a one-time key. This is intentionally available before admin activation."""
    if is_permanent_admin(update.effective_user.id):
        await update.message.reply_text("ℹ️ Permanent Admin is unrestricted and does not need Premium.")
        return
    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text(
            "🔑 <b>Premium Key Required</b>\n\nUse:\n<code>/premiumkey YOUR-KEY</code>",
            parse_mode="HTML"
        )
        return
    ok, reason, plan = db.redeem_premium_key(update.effective_user.id, raw)
    if ok:
        refresh_admins()
        p=db.PREMIUM_PLANS[plan]
        await update.message.reply_text(
            "🎉 <b>PREMIUM ACTIVATED</b>\n\n"
            f"📦 Plan: <b>{plan.replace('PREMIUM_','')}</b>\n"
            f"👥 User Limit: <b>{'Unlimited' if p['user_limit'] is None else p['user_limit']}</b>\n"
            f"💰 Revenue Limit: <b>{'Unlimited' if p['revenue_limit'] is None else '₹'+str(p['revenue_limit'])}</b>\n"
            f"⏳ Duration: <b>{'Lifetime' if p['days'] is None else str(p['days'])+' days'}</b>\n\n"
            "🇮🇳 Hinglish: Premium access successfully activate ho gaya.",
            parse_mode="HTML"
        )
    elif reason == "USED":
        await update.message.reply_text("❌ This premium key has already been used.")
    elif reason == "PERMANENT":
        await update.message.reply_text("ℹ️ Permanent Admin ko Premium ki zarurat nahi hai.")
    else:
        await update.message.reply_text("❌ Invalid premium key. Please check the key and try again.")

async def admin_action(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not await enforce_admin_access(update, context, "approve/reject payments"):
        return
    query = update.callback_query
    await query.answer()
    data = query.data
    try:
        payment_id = int(data.split("_")[1])
    except (ValueError, IndexError):
        return

    if data.startswith("app_"):
        payment, changed = db.approve_payment(payment_id, update.effective_user.id)
        if not payment:
            await query.message.reply_text("❌ Payment record not found.")
            return
        if not changed:
            await query.message.reply_text("⚠️ This payment was already processed by another admin.")
            return

        user_id, button_id, amount, _ = payment
        app_msg_id = db.get_setting("approve_msg_id")
        app_chat_id = db.get_setting("approve_chat_id")
        approval_ok = False
        try:
            if app_msg_id and app_chat_id:
                sent_msg = await context.bot.copy_message(
                    chat_id=user_id, from_chat_id=int(app_chat_id), message_id=int(app_msg_id)
                )
                approval_ok = True
                if sent_msg.video or sent_msg.document:
                    context.application.create_task(delete_message_after(context, user_id, sent_msg.message_id, 30))
                await context.bot.send_message(user_id, f"💰 Price: ₹{amount}\n🆔 Payment ID: #{payment_id}")
            else:
                await context.bot.send_message(user_id, f"✅ Payment Verified! Access Granted.\n💰 Price: ₹{amount}\n🆔 Payment ID: #{payment_id}")
                approval_ok = True
        except Exception:
            pass

        # Log only approved payments, including the original screenshot + approval caption.
        log_channel = db.get_setting("log_channel")
        if log_channel:
            payment_row = db.get_payment(payment_id)
            screenshot_id = payment_row[4] if payment_row else ""
            username = "Unknown"
            try:
                u = await context.bot.get_chat(user_id)
                username = f"@{u.username}" if u.username else u.first_name
            except Exception:
                pass
            log_caption = (
                "✅ <b>PAYMENT APPROVED</b>\n"
                f"🆔 Payment ID: <code>#{payment_id}</code>\n"
                f"👤 User ID: <code>{user_id}</code>\n"
                f"👤 Username: {username}\n"
                f"📦 Button ID: <b>{button_id}</b>\n"
                f"💰 Price: <b>₹{amount}</b>\n"
                f"👮 Approved By: <code>{update.effective_user.id}</code>"
            )
            try:
                if screenshot_id:
                    await context.bot.send_photo(chat_id=log_channel, photo=screenshot_id, caption=log_caption, parse_mode="HTML")
                else:
                    await context.bot.send_message(chat_id=log_channel, text=log_caption, parse_mode="HTML")
            except Exception:
                pass

        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(
            f"✅ User {user_id} Approved!\n💰 Amount: ₹{amount}\n📊 Total Approved Amount: ₹{db.get_stat('total_amount')}"
        )

    elif data.startswith("rej_"):
        payment, changed = db.reject_payment(payment_id)
        if not payment:
            await query.message.reply_text("❌ Payment record not found.")
            return
        if not changed:
            await query.message.reply_text("⚠️ This payment was already processed by another admin.")
            return
        user_id, button_id, amount, _ = payment
        if user_id not in users_state:
            users_state[user_id] = {"rejects": 0}
        users_state[user_id]["rejects"] = users_state[user_id].get("rejects", 0) + 1
        users_state[user_id]["status"] = "idle"
        try:
            await context.bot.send_message(user_id, f"🫣 FAKE PAYMENT SCREENSHOT 🚫 TRY AGAIN AND SEND SCREENSHOT\n💰 Plan Price: ₹{amount}")
        except Exception:
            pass
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await query.message.reply_text(f"❌ User {user_id} Rejected!\n💰 Amount: ₹{amount}")

