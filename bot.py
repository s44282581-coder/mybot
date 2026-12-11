import os
import asyncio
import time
import re
import sqlite3
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ChatPermissions

# --- НАСТРОЙКИ БОТА ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# --- ЖЕСТКИЕ НАСТРОЙКИ АНТИФЛУДА И СПАМА ---
FLOOD_WINDOW = 15      # Окно в секундах
FLOOD_MAX = 4          # Больше 4 сообщений за 15 сек = мут
REPEAT_MAX = 2         # 2 одинаковых текста подряд = мут
MEDIA_WINDOW = 30
MEDIA_MAX_SAME = 3     # 4 одинаковых стикера/гифки = мут
MEDIA_MAX_TOTAL = 6    # 7 разных стикеров/гифок подряд = мут

# --- МАТЫ ---
MAT_WINDOW = 300  # 5 минут
MAT_MAX = 3       # больше 3 матов = мут

# --- СПИСКИ СЛОВ ---
BAD_WORDS_PORN = ["порно", "порн", "секс", "интим", "xxx", "18+", "onlyfans", "эрот", "голый", "голая"]
BAD_WORDS_SPAM = ["заработ", "крипт", "инвест", "казино", "ставк", "1xbet", "1win", "промокод", "реклама"]
BAD_WORDS_INSULT = ["дурак", "идиот", "тупой", "лох", "чмо", "дебил"]

BAD_WORDS_MAT = [
    "хуй", "хуя", "хую", "хуе", "хуи", "хуйн", "хуё", "хуяк", "нахуй", "нахуя", "похуй", "хуеплет", "хуесос", "хуев", "хуева", "хуево", "хуевый", "хуевая", "хуйня", "хуйню", "нихуя", "охуел", "охуела", "охуеть", "охуенный", "охуенная", "похуист", "похуистка", "охуительно", "хуёво", "хуёвый",
    "пизд", "пизда", "пизды", "пизде", "пизду", "пиздой", "пиздец", "распиздяй", "пиздюк", "пиздюлина", "пиздобрат", "пизданутый", "пизданутая", "пизденыш", "пиздёж", "пиздеть", "пиздишь", "пиздит",
    "ебать", "ебал", "ебу", "ебет", "ебут", "ебан", "ебн", "ебыр", "ебарь", "еблан", "ебланище", "долбоеб", "долбоёб", "заебал", "заебали", "уебок", "уёбок", "уебище", "уёбище", "наебал", "наебать", "наебу", "разъеб", "разъебу", "отъебись", "отъебу", "въебал", "въебу", "проебал", "проебу", "уебал", "уебу", "доебал", "доебу", "ебанутый", "ебанутая", "ебануться", "заебатый", "заебатая",
    "блядь", "бляди", "блядск", "блядство", "блядун", "блядина", "блядюга", "выблядок",
    "сука", "суки", "суке", "суку", "сучка", "сучки", "сучара", "сучонок", "пидор", "пидар", "пидорас", "пидарас", "педик", "пидорский", "пидорская", "мудак", "мудаки", "мудила", "мудло", "мудоха", "мудохать", "мудозвон", "залупа", "залуп", "залупинец", "залупный", "манда", "мандавошка", "шлюха", "шлюхи", "шлюх", "гандон", "гондон"
]

WHITELIST = ["мебель", "мебельный", "бляха", "хутор", "хуторской", "гребля", "ебель"]

PHONE_PATTERN = re.compile(r'(?<!\d)(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)')
CARD_PATTERN = re.compile(r'(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)')

# --- БАЗА ДАННЫХ ---
conn = sqlite3.connect("mod.db", check_same_thread=False)
cur = conn.cursor()
cur.execute("""CREATE TABLE IF NOT EXISTS violations (user_id INTEGER, chat_id INTEGER, reason TEXT, ts INTEGER)""")
cur.execute("""CREATE TABLE IF NOT EXISTS links (user_id INTEGER, chat_id INTEGER, url TEXT, ts INTEGER)""")
cur.execute("""CREATE TABLE IF NOT EXISTS logs (user_id INTEGER, username TEXT, chat_id INTEGER, text TEXT, reason TEXT, ts INTEGER)""")
conn.commit()

# --- ПАМЯТЬ ---
flood_history = defaultdict(deque)
media_history = defaultdict(deque)
mat_history = defaultdict(deque) 
repeat_history = defaultdict(deque) 
admin_cache = {}

# --- ФУНКЦИИ ---
def normalize(text):
    if not text: return ""
    t = unicodedata.normalize("NFKC", text.lower())
    leet = {"0": "о", "3": "е", "4": "а", "1": "и", "@": "а", "$": "s"}
    t = "".join(leet.get(c, c) for c in t)
    t = re.sub(r"(?<=\w)[\s\-_.*+](?=\w)", "", t)
    return re.sub(r"[^\w\s@./]", "", t)

async def is_admin(chat_id, user_id):
    key = (chat_id, user_id)
    now = time.time()
    if key in admin_cache and now - admin_cache[key][1] < 300:
        return admin_cache[key][0]
    try:
        m = await bot.get_chat_member(chat_id, user_id)
        res = m.status in ("administrator", "creator")
    except: res = False
    admin_cache[key] = (res, now)
    return res

def log_violation(user_id, chat_id, reason):
    cur.execute("INSERT INTO violations VALUES (?,?,?,?)", (user_id, chat_id, reason, int(time.time())))
    conn.commit()

def log_suspicious(user, chat_id, text, reason):
    username = f"@{user.username}" if user.username else user.full_name
    cur.execute("INSERT INTO logs VALUES (?,?,?,?,?,?)", (user.id, username, chat_id, text, reason, int(time.time())))
    conn.commit()

async def apply_punishment(chat_id, user, action, duration, reason, message, msgs_to_delete=None, text=""):
    log_violation(user.id, chat_id, reason)
    if text: log_suspicious(user, chat_id, text, reason)
    
    if msgs_to_delete:
        for msg_id in msgs_to_delete:
            try: await bot.delete_message(chat_id, msg_id)
            except: pass
    else:
        try: await message.delete()
        except: pass
    
    try:
        if action == "mute":
            until = datetime.now() + timedelta(minutes=duration)
            await bot.restrict_chat_member(chat_id, user.id, ChatPermissions(can_send_messages=False), until_date=until)
            await bot.send_message(chat_id, f"🔇 {user.mention_html()} замучен на {duration} мин.\nПричина: {reason}", parse_mode="HTML")
        elif action == "ban":
            await bot.ban_chat_member(chat_id, user.id)
            await bot.send_message(chat_id, f"🚫 {user.mention_html()} забанен навсегда.\nПричина: {reason}", parse_mode="HTML")
    except Exception as e: print(f"Ошибка наказания: {e}")

# --- КОМАНДЫ ДЛЯ АДМИНОВ ---
@dp.message(Command("ban"))
async def cmd_ban(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    if not message.reply_to_message:
        await message.reply("⚠️ Ответь на сообщение нарушителя командой /ban")
        return
    user = message.reply_to_message.from_user
    await apply_punishment(message.chat.id, user, "ban", None, "Ручной бан от админа", message.reply_to_message)

@dp.message(Command("mute"))
async def cmd_mute(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    if not message.reply_to_message:
        await message.reply("⚠️ Ответь на сообщение нарушителя командой /mute")
        return
    user = message.reply_to_message.from_user
    await apply_punishment(message.chat.id, user, "mute", 60, "Ручной мут от админа (1 час)", message.reply_to_message)

@dp.message(Command("unmute"))
async def cmd_unmute(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    if not message.reply_to_message: return
    user = message.reply_to_message.from_user
    try:
        await bot.restrict_chat_member(message.chat.id, user.id, ChatPermissions(can_send_messages=True))
        await message.reply(f"🔊 {user.mention_html()} размучен.", parse_mode="HTML")
    except Exception as e:
        await message.reply(f"Ошибка: {e}")

@dp.message(Command("clear"))
async def cmd_clear(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    try:
        count = int(message.text.split()[1])
        if count > 100: count = 100
        await message.delete()
        deleted = 0
        for i in range(1, count + 1):
            try:
                await bot.delete_message(message.chat.id, message.message_id - i)
                deleted += 1
            except: pass
        await bot.send_message(message.chat.id, f"🧹 Удалено {deleted} сообщений.")
    except:
        await message.reply("⚠️ Используй: /clear 20 (где 20 - число сообщений)")

@dp.message(Command("stats"))
async def stats(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    cur.execute("SELECT reason, COUNT(*) FROM violations WHERE chat_id=? GROUP BY reason ORDER BY COUNT(*) DESC", (message.chat.id,))
    rows = cur.fetchall()
    if not rows:
        await message.answer("📊 Нарушений пока нет.")
        return
    
    text = "📊 <b>Статистика нарушений:</b>\n\n"
    for reason, count in rows:
        text += f"• {reason}: {count} раз\n"
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("links"))
async def show_links(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    cur.execute("SELECT url, user_id, ts FROM links WHERE chat_id=? ORDER BY ts DESC LIMIT 5", (message.chat.id,))
    rows = cur.fetchall()
    if not rows:
        await message.answer("База ссылок пуста.")
        return
    
    text = "🔗 <b>Последние 5 ссылок:</b>\n\n"
    for url, user_id, ts in rows:
        dt = datetime.fromtimestamp(ts).strftime('%d.%m %H:%M')
        text += f"• {url}\n  (от {user_id}, {dt})\n"
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("logs"))
async def show_logs(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    cur.execute("SELECT username, text, reason, ts FROM logs WHERE chat_id=? ORDER BY ts DESC LIMIT 10", (message.chat.id,))
    rows = cur.fetchall()
    if not rows:
        await message.answer("Журнал пуст.")
        return
    
    text = "🕵️ <b>Журнал подозрительных сообщений:</b>\n\n"
    for username, msg_text, reason, ts in rows:
        dt = datetime.fromtimestamp(ts).strftime('%d.%m %H:%M')
        short_text = msg_text[:50] + "..." if len(msg_text) > 50 else msg_text
        text += f"• <b>{dt}</b> | {username}\n  Текст: <i>{short_text}</i>\n  Причина: {reason}\n\n"
    await message.answer(text, parse_mode="HTML")

# --- ОБЫЧНЫЕ КОМАНДЫ ---
@dp.message(Command("start"))
async def start(message: Message):
    await message.answer("Привет! Я умный модератор 1.6.1. Добавь меня в группу и дай права администратора.")

@dp.message(Command("help"))
async def help_cmd(message: Message):
    text = (
        "🤖 <b>Помощь по боту:</b>\n\n"
        "🔹 /rules — посмотреть правила чата\n"
        "🔹 /appeal — подать апелляцию на бан\n"
        "🔹 /stats — статистика нарушений (для админов)\n"
        "🔹 /links — последние ссылки (для админов)\n"
        "🔹 /logs — журнал подозрительных сообщений (для админов)\n\n"
        "⚙️ <b>Автоматическая защита:</b>\n"
        "Бот сам удаляет мат, рекламу, спам и ссылки."
    )
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("appeal"))
async def cmd_appeal(message: Message):
    text = (
        "⚖️ <b>Апелляция на наказание</b>\n\n"
        "Если вы считаете, что получили мут или бан несправедливо, напишите создателю бота.\n\n"
        "👤 <b>Создатель:</b> <a href='tg://openmessage?user_id=7204226085'>Написать создателю</a>"
    )
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)

@dp.message(Command("rules"))
async def rules(message: Message):
    text = (
        "🗓 <b>ПРАВИЛА ЧАТА</b>\n\n"
        "1️⃣ Без оскорблений — мут 30 минут.\n"
        "2️⃣ Без 18+ контента — бан.\n"
        "3️⃣ Пропаганда насилия и расчленёнки — бан навсегда.\n"
        "4️⃣ Без рекламы — мут 2 часа, далее варн.\n"
        "5️⃣ Без спама (больше 5 сообщений) — мут 1 час, далее варн.\n"
        "6️⃣ Слив личных данных — бан навсегда.\n"
        "7️⃣ Дезинформация и запутывание других людей — варн.\n"
        "8️⃣ Маты можно, но в меру (не больше 3 раз за 5 минут) — мут 15 минут.\n\n"
        "🚫 <b>ОБХОД БАНА</b>\n"
        "• Создание нового аккаунта после блокировки с использованием того же номера телефона расценивается как попытка обхода блокировки. В таком случае новый аккаунт также будет заблокирован.\n\n"
        "⚠️ <b>ОТВЕТСТВЕННОСТЬ</b>\n"
        "• Незнание правил не освобождает от ответственности."
    )
    await message.answer(text, parse_mode="HTML")

# --- ГЛАВНЫЙ ОБРАБОТЧИК ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message):
    if message.is_automatic_forward or message.sender_chat: return
    if not message.from_user or message.from_user.is_bot: return
    if await is_admin(message.chat.id, message.from_user.id): return

    user = message.from_user
    text = message.text or message.caption or ""
    norm_text = normalize(text)
    
    is_reply_to_admin = False
    if message.reply_to_message and message.reply_to_message.from_user:
        is_reply_to_admin = await is_admin(message.chat.id, message.reply_to_message.from_user.id)

    now = time.time()

    # --- АНТИФЛУД ---
    dq = flood_history[user.id]
    while dq and now - dq[0][0] > FLOOD_WINDOW: dq.popleft()
    dq.append((now, message.message_id))
    
    if len(dq) > FLOOD_MAX:
        msg_ids = [x[1] for x in dq]
        dq.clear()
        await apply_punishment(message.chat.id, user, "mute", 60, "флуд", message, msgs_to_delete=msg_ids)
        return

    # --- АНТИСПАМ (ПОВТОРЫ ТЕКСТА) ---
    if text and len(text) > 3:
        rdq = repeat_history[user.id]
        while rdq and now - rdq[0][0] > 60: rdq.popleft() 
        rdq.append((now, text.lower().strip()))
        repeats = sum(1 for _, t in rdq if t == text.lower().strip())
        if repeats > 1: 
            await apply_punishment(message.chat.id, user, "mute", 30, "спам (повтор текста)", message)
            return

    # --- ПРОВЕРКИ ТЕКСТА ---
    if PHONE_PATTERN.search(text) or CARD_PATTERN.search(text):
        if not is_reply_to_admin:
            await apply_punishment(message.chat.id, user, "mute", 30, "слив личных данных", message, text=text)
            return

    urls = re.findall(r"(https?://\S+|t\.me/\S+)", text, re.I)
    if urls:
        for u in urls:
            cur.execute("INSERT INTO links VALUES (?,?,?,?)", (user.id, message.chat.id, u, now))
        conn.commit()
        if not is_reply_to_admin:
            await apply_punishment(message.chat.id, user, "mute", 120, "отправка ссылок", message, text=text)
            return

    if any(w in norm_text for w in WHITELIST): pass
    else:
        if any(re.search(rf'\b{w}\b', norm_text) for w in BAD_WORDS_INSULT):
            await apply_punishment(message.chat.id, user, "mute", 30, "оскорбления", message, text=text); return
        if any(re.search(rf'\b{w}\b', norm_text) for w in BAD_WORDS_PORN):
            await apply_punishment(message.chat.id, user, "ban", None, "18+ контент", message, text=text); return
        if any(re.search(rf'\b{w}', norm_text) for w in BAD_WORDS_SPAM):
            await apply_punishment(message.chat.id, user, "mute", 120, "реклама", message, text=text); return
        if not is_reply_to_admin:
            has_mat = any(re.search(rf'\b{w}', norm_text) for w in BAD_WORDS_MAT)
            if has_mat:
                mdq = mat_history[user.id]
                while mdq and now - mdq[0] > MAT_WINDOW: mdq.popleft()
                mdq.append(now)
                if len(mdq) > MAT_MAX:
                    mdq.clear() 
                    await apply_punishment(message.chat.id, user, "mute", 15, "превышение лимита матов", message, text=text)
                    return

    # --- СПАМ МЕДИА (ТОЛЬКО СТИКЕРЫ И ГИФКИ!) ---
    media_id = None
    # Убрали проверку message.photo, теперь бот не трогает картинки
    if message.sticker: media_id = f"s:{message.sticker.file_unique_id}"
    elif message.animation: media_id = f"a:{message.animation.file_unique_id}"
    
    if media_id:
        mdq = media_history[user.id]
        while mdq and now - mdq[0][0] > MEDIA_WINDOW: mdq.popleft()
        mdq.append((now, media_id, message.message_id))
        ids = [x[1] for x in mdq]
        if ids.count(media_id) > MEDIA_MAX_SAME or len(ids) > MEDIA_MAX_TOTAL:
            msg_ids = [x[2] for x in mdq]
            mdq.clear()
            await apply_punishment(message.chat.id, user, "mute", 60, "спам стикерами/гифками", message, msgs_to_delete=msg_ids)
            return

async def main():
    print("Бот-модератор v1.6.1 запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
