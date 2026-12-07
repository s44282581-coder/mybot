import os
import asyncio
import time
import re
import sqlite3
import hashlib
import unicodedata
from collections import defaultdict, deque
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ChatPermissions

BOT_TOKEN = os.getenv("BOT_TOKEN")
bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# --- НАСТРОЙКИ ---
FLOOD_WINDOW = 10
FLOOD_MAX = 6
MEDIA_WINDOW = 30
MEDIA_MAX_SAME = 3
MEDIA_MAX_TOTAL = 8
REPEAT_WINDOW = 60
REPEAT_MAX = 2

SHORTENERS = {"bit.ly", "goo.gl", "tinyurl.com", "cutt.ly", "clck.ru", "vk.cc"}
BAD_WORDS_PORN = ["порно", "порн", "секс", "интим", "xxx", "18+", "onlyfans", "эрот"]
BAD_WORDS_SPAM = ["заработ", "крипт", "инвест", "казино", "ставк", "1xbet", "1win", "промокод"]

PUNISHMENTS = {1: ("warn", None), 2: ("mute", 60), 3: ("mute", 1440), 4: ("ban", None)}

# --- БАЗА ДАННЫХ ---
conn = sqlite3.connect("mod.db", check_same_thread=False)
cur = conn.cursor()
cur.execute("""CREATE TABLE IF NOT EXISTS violations (
    user_id INTEGER, chat_id INTEGER, reason TEXT, ts INTEGER)""")
conn.commit()

# --- ПАМЯТЬ ---
flood_history = defaultdict(deque)
media_history = defaultdict(deque)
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
    except:
        res = False
    admin_cache[key] = (res, now)
    return res

def add_violation(user_id, chat_id, reason):
    now = int(time.time())
    cur.execute("INSERT INTO violations VALUES (?,?,?,?)", (user_id, chat_id, reason, now))
    conn.commit()
    cur.execute("SELECT COUNT(*) FROM violations WHERE user_id=? AND chat_id=? AND ts>?", 
                (user_id, chat_id, now - 86400))
    return cur.fetchone()[0]

async def punish(chat_id, user, count, reason, message):
    action, duration = PUNISHMENTS.get(count, ("ban", None))
    try: await message.delete()
    except: pass
    
    try:
        if action == "warn":
            await bot.send_message(chat_id, f"⚠️ {user.mention_html()}, предупреждение! Причина: {reason}", parse_mode="HTML")
        elif action == "mute":
            until = datetime.now() + timedelta(minutes=duration)
            await bot.restrict_chat_member(chat_id, user.id, ChatPermissions(can_send_messages=False), until_date=until)
            await bot.send_message(chat_id, f"🔇 {user.mention_html()} замучен на {duration} мин. Причина: {reason}", parse_mode="HTML")
        elif action == "ban":
            await bot.ban_chat_member(chat_id, user.id)
            await bot.send_message(chat_id, f"🚫 {user.mention_html()} забанен. Причина: {reason}", parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка наказания: {e}")

# --- ОБРАБОТЧИКИ ---
@dp.message(Command("start"))
async def start(message: Message):
    await message.answer("Привет! Я модератор. Добавь меня в группу и дай права администратора.")

@dp.message(Command("faq"))
async def faq(message: Message):
    text = "📖 <b>Часто задаваемые вопросы:</b>\n\n"
    text += "1. <b>Как добавить бота?</b> — Нажми на название группы, выбери 'Добавить участника'.\n"
    text += "2. <b>Какие права нужны?</b> — Удаление сообщений и Блокировка участников.\n"
    text += "3. <b>Почему бот молчит?</b> — Включи ему чтение сообщений в BotFather (/setprivacy -> Disable).\n"
    text += "4. <b>Какой штраф за флуд?</b> — Сначала предупреждение, потом мут.\n"
    text += "5. <b>Как снять мут?</b> — Напиши /unmute в ответ на сообщение.\n"
    text += "6. <b>За что банят?</b> — За рекламу, спам и 4 нарушения за сутки.\n"
    text += "7. <b>Можно ли отключить бота?</b> — Просто удали его из группы.\n"
    text += "8. <b>Кто создал бота?</b> — Ты! 😉"
    await message.answer(text, parse_mode="HTML")

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return
    if await is_admin(message.chat.id, message.from_user.id):
        return

    user = message.from_user
    text = message.text or message.caption or ""
    reasons = []
    
    # 1. Флуд
    now = time.time()
    dq = flood_history[user.id]
    while dq and now - dq[0] > FLOOD_WINDOW: dq.popleft()
    dq.append(now)
    if len(dq) > FLOOD_MAX: reasons.append("флуд")

    # 2. Медиа (стикеры)
    media_id = None
    if message.sticker: media_id = f"s:{message.sticker.file_unique_id}"
    elif message.animation: media_id = f"a:{message.animation.file_unique_id}"
    elif message.photo: media_id = f"p:{message.photo[-1].file_unique_id}"
    
    if media_id:
        mdq = media_history[user.id]
        while mdq and now - mdq[0][0] > MEDIA_WINDOW: mdq.popleft()
        mdq.append((now, media_id))
        ids = [x[1] for x in mdq]
        if ids.count(media_id) > MEDIA_MAX_SAME or len(ids) > MEDIA_MAX_TOTAL:
            reasons.append("спам медиа")

    # 3. Текст
    if text:
        h = hashlib.md5(text.lower().strip().encode()).hexdigest()
        rdq = repeat_history[user.id]
        while rdq and now - rdq[0][0] > REPEAT_WINDOW: rdq.popleft()
        rdq.append((now, h))
        if sum(1 for _, x in rdq if x == h) > REPEAT_MAX: reasons.append("повтор текста")

        norm_text = normalize(text)
        if any(w in norm_text for w in BAD_WORDS_PORN): reasons.append("18+")
        if any(w in norm_text for w in BAD_WORDS_SPAM): reasons.append("реклама")
        
        urls = re.findall(r"(https?://\S+|t\.me/\S+)", text, re.I)
        if len(urls) > 3: reasons.append("много ссылок")
        for u in urls:
            d = re.sub(r"^https?://", "", u).split("/")[0].lower()
            if d in SHORTENERS: reasons.append("шорт-ссылка")

    if reasons:
        reason_str = "; ".join(reasons)
        count = add_violation(user.id, message.chat.id, reason_str)
        await punish(message.chat.id, user, count, reason_str, message)

async def main():
    print("Бот-модератор запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
