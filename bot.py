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

# --- НАСТРОЙКИ ЛИМИТОВ ---
FLOOD_WINDOW = 10
FLOOD_MAX = 5
MEDIA_WINDOW = 30
MEDIA_MAX_SAME = 3  # 4-й одинаковый стикер = мут
MEDIA_MAX_TOTAL = 5 # 6-й любой стикер = мут

# --- СПИСКИ СЛОВ ---
BAD_WORDS_PORN = ["порно", "порн", "секс", "интим", "xxx", "18+", "onlyfans", "эрот", "голый", "голая"]
BAD_WORDS_SPAM = ["заработ", "крипт", "инвест", "казино", "ставк", "1xbet", "1win", "промокод", "реклама"]
BAD_WORDS_INSULT = ["дурак", "идиот", "тупой", "лох", "чмо", "дебил"]
BAD_WORDS_MAT = ["нахуй", "хуй", "пизда", "блядь", "сука", "ебать", "долбоеб", "залупа"]

# --- БАЗА ДАННЫХ ---
conn = sqlite3.connect("mod.db", check_same_thread=False)
cur = conn.cursor()
# Таблица всех нарушений
cur.execute("""CREATE TABLE IF NOT EXISTS violations (
    user_id INTEGER, chat_id INTEGER, reason TEXT, ts INTEGER)""")
# Таблица всех ссылок
cur.execute("""CREATE TABLE IF NOT EXISTS links (
    user_id INTEGER, chat_id INTEGER, url TEXT, ts INTEGER)""")
conn.commit()

# --- ПАМЯТЬ ДЛЯ АНТИФЛУДА ---
flood_history = defaultdict(deque)
media_history = defaultdict(deque)
admin_cache = {}

# --- ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ---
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

def log_violation(user_id, chat_id, reason):
    """Сохраняет нарушение в базу"""
    cur.execute("INSERT INTO violations VALUES (?,?,?,?)", (user_id, chat_id, reason, int(time.time())))
    conn.commit()

async def apply_punishment(chat_id, user, action, duration, reason, message, msgs_to_delete=None):
    # Логируем нарушение в базу
    log_violation(user.id, chat_id, reason)

    # Удаление сообщений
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
        elif action == "warn":
            await bot.send_message(chat_id, f"⚠️ {user.mention_html()}, предупреждение!\nПричина: {reason}", parse_mode="HTML")
    except Exception as e:
        print(f"Ошибка наказания: {e}")

# --- КОМАНДЫ ---
@dp.message(Command("start"))
async def start(message: Message):
    await message.answer("Привет! Я модератор. Добавь меня в группу и дай права администратора.")

@dp.message(Command("rules"))
async def rules(message: Message):
    text = (
        "🗓 <b>Правила чата</b>\n\n"
        "1 - Без оскорблений; мут 30 минут\n"
        "2 - без 18+; бан\n"
        "3 - Пропаганда насилия и расчленёнки; бан навсегда\n"
        "4 - без рекламы; мут 2 часа, далее варн\n"
        "5 - без спама, больше 5 чего либо мут 1 час, далее варн\n"
        "6 - слив чьих-то данных; бан навсегда\n"
        "7 - дезинформация и запутывание других людей; варн\n"
        "8 - слишком много мата; мут 15 минут"
    )
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("links"))
async def show_links(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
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

@dp.message(Command("stats"))
async def stats(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id):
        return
    cur.execute("SELECT reason, COUNT(*) FROM violations WHERE chat_id=? GROUP BY reason ORDER BY COUNT(*) DESC", (message.chat.id,))
    rows = cur.fetchall()
    if not rows:
        await message.answer("Нарушений пока нет.")
        return
    
    text = "📊 <b>Статистика нарушений:</b>\n\n"
    for reason, count in rows:
        text += f"• {reason}: {count} раз\n"
    await message.answer(text, parse_mode="HTML")

# --- ГЛАВНЫЙ ОБРАБОТЧИК ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message):
    if not message.from_user or message.from_user.is_bot:
        return
    if await is_admin(message.chat.id, message.from_user.id):
        return

    user = message.from_user
    text = message.text or message.caption or ""
    norm_text = normalize(text)
    
    # --- 1. УДАЛЕНИЕ И СБОР ВСЕХ ССЫЛОК ---
    urls = re.findall(r"(https?://\S+|t\.me/\S+)", text, re.I)
    if urls:
        now_ts = int(time.time())
        for u in urls:
            # Сохраняем в базу ссылок
            cur.execute("INSERT INTO links VALUES (?,?,?,?)", (user.id, message.chat.id, u, now_ts))
        conn.commit()
        # СРАЗУ УДАЛЯЕМ сообщение со ссылкой и наказываем
        await apply_punishment(message.chat.id, user, "mute", 120, "отправка ссылок", message)
        return

    # --- 2. ОСКОРБЛЕНИЯ ---
    if any(w in norm_text for w in BAD_WORDS_INSULT):
        await apply_punishment(message.chat.id, user, "mute", 30, "оскорбления", message)
        return
        
    # --- 3. 18+ ---
    if any(w in norm_text for w in BAD_WORDS_PORN):
        await apply_punishment(message.chat.id, user, "ban", None, "18+ контент", message)
        return

    # --- 4. РЕКЛАМА ---
    if any(w in norm_text for w in BAD_WORDS_SPAM):
        await apply_punishment(message.chat.id, user, "mute", 120, "реклама", message)
        return

    # --- 5. МАТ ---
    if any(w in norm_text for w in BAD_WORDS_MAT):
        await apply_punishment(message.chat.id, user, "mute", 15, "мат", message)
        return

    # --- 6. АНТИФЛУД ---
    now = time.time()
    dq = flood_history[user.id]
    while dq and now - dq[0][0] > FLOOD_WINDOW: dq.popleft()
    dq.append((now, message.message_id))
    
    if len(dq) > FLOOD_MAX:
        msg_ids = [x[1] for x in dq]
        dq.clear()
        await apply_punishment(message.chat.id, user, "mute", 60, "спам (флуд)", message, msgs_to_delete=msg_ids)
        return

    # --- 7. СПАМ МЕДИА ---
    media_id = None
    if message.sticker: media_id = f"s:{message.sticker.file_unique_id}"
    elif message.animation: media_id = f"a:{message.animation.file_unique_id}"
    elif message.photo: media_id = f"p:{message.photo[-1].file_unique_id}"
    
    if media_id:
        mdq = media_history[user.id]
        while mdq and now - mdq[0][0] > MEDIA_WINDOW: mdq.popleft()
        mdq.append((now, media_id, message.message_id))
        
        ids = [x[1] for x in mdq]
        if ids.count(media_id) > MEDIA_MAX_SAME or len(ids) > MEDIA_MAX_TOTAL:
            msg_ids = [x[2] for x in mdq]
            mdq.clear()
            await apply_punishment(message.chat.id, user, "mute", 60, "спам медиа", message, msgs_to_delete=msg_ids)
            return

async def main():
    print("Бот-модератор запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
