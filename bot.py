import os
import asyncio
import time
import re
import sqlite3
import unicodedata
import httpx
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ChatPermissions

# --- НАСТРОЙКИ ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
GIGACHAT_CLIENT_ID = os.getenv("GIGACHAT_CLIENT_ID")
GIGACHAT_CLIENT_SECRET = os.getenv("GIGACHAT_CLIENT_SECRET")
VERIFY_SSL = os.getenv("GIGACHAT_VERIFY_SSL", "false").lower() == "true"

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# --- ЛИМИТЫ ---
FLOOD_WINDOW = 15      
FLOOD_MAX = 4          
MEDIA_WINDOW = 30
MEDIA_MAX_SAME = 3     
MEDIA_MAX_TOTAL = 6    
MAT_WINDOW = 300  
MAT_MAX = 3       

# --- СПИСКИ СЛОВ ---
BAD_WORDS_PORN = ["порно", "порн", "xxx", "18+", "onlyfans", "эрот", "обнаж"]
BAD_WORDS_SPAM = ["заработ", "крипт", "инвест", "казино", "ставк", "1xbet", "1win", "промокод", "реклама"]
BAD_WORDS_INSULT = ["дурак", "идиот", "тупой", "лох", "чмо", "дебил"]
BAD_WORDS_MAT = [
    "хуй", "хуя", "хую", "хуе", "хуи", "хуйн", "хуё", "хуяк", "нахуй", "нахуя", "похуй", "хуеплет", "хуесос", "хуев", "хуева", "хуево", "хуевый", "хуевая", "хуйня", "хуйню", "нихуя", "охуел", "охуела", "охуеть", "охуенный", "охуенная", "похуист", "похуистка", "охуительно", "хуёво", "хуёвый",
    "пизд", "пизда", "пизды", "пизде", "пизду", "пиздой", "пиздец", "распиздяй", "пиздюк", "пиздюлина", "пиздобрат", "пизданутый", "пизданутая", "пизденыш", "пиздёж", "пиздеть", "пиздишь", "пиздит",
    "ебать", "ебал", "ебу", "ебет", "ебут", "ебан", "ебн", "ебыр", "ебарь", "еблан", "ебланище", "долбоеб", "долбоёб", "заебал", "заебали", "уебок", "уёбок", "уебище", "уёбище", "наебал", "наебать", "наебу", "разъеб", "разъебу", "отъебись", "отъебу", "въебал", "въебу", "проебал", "проебу", "уебал", "уебу", "доебал", "доебу", "ебанутый", "ебанутая", "ебануться", "заебатый", "заебатая",
    "блядь", "бляди", "блядск", "блядство", "блядун", "блядина", "блядюга", "выблядок",
    "сука", "суки", "суке", "суку", "сучка", "сучки", "сучара", "сучонок", "пидор", "пидар", "пидорас", "пидарас", "педик", "пидорский", "пидорская", "мудак", "мудаки", "мудила", "мудло", "мудоха", "мудохать", "мудозвон", "залупа", "залуп", "залупинец", "залупный", "манда", "мандавошка", "шлюха", "шлюхи", "шлюх", "гандон", "гондон"
]
WHITELIST_WORDS = ["мебель", "мебельный", "бляха", "хутор", "хуторской", "гребля", "сексология", "сексуальный"]
SAFE_DOMAINS = ["youtube.com", "youtu.be", "github.com", "wikipedia.org", "google.com", "yandex.ru"]

PHONE_PATTERN = re.compile(r'(?<!\d)(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)')
CARD_PATTERN = re.compile(r'(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)')

# --- БАЗА ДАННЫХ ---
conn = sqlite3.connect("mod.db", check_same_thread=False)
cur = conn.cursor()
cur.execute("""CREATE TABLE IF NOT EXISTS violations (user_id INTEGER, chat_id INTEGER, reason TEXT, ts INTEGER)""")
cur.execute("""CREATE TABLE IF NOT EXISTS links (user_id INTEGER, chat_id INTEGER, url TEXT, ts INTEGER)""")
cur.execute("""CREATE TABLE IF NOT EXISTS logs (user_id INTEGER, username TEXT, chat_id INTEGER, text TEXT, reason TEXT, ts INTEGER)""")
conn.commit()

flood_history = defaultdict(deque)
media_history = defaultdict(deque)
mat_history = defaultdict(deque) 
repeat_history = defaultdict(deque) 
admin_cache = {}
giga_token = {"token": None, "expires": 0}

# --- ФУНКЦИИ ---
def normalize(text):
    if not text: return ""
    t = unicodedata.normalize("NFKC", text.lower())
    leet = {"0": "о", "3": "е", "4": "а", "1": "и", "@": "а", "$": "s"}
    t = "".join(leet.get(c, c) for c in t)
    t = re.sub(r"(?<=\w)[\s\-_.*+](?=\w)", "", t)
    return re.sub(r"[^\w\s@./]", "", t)

def smart_search(text, bad_words):
    if any(w in text for w in WHITELIST_WORDS): return False 
    for w in bad_words:
        if re.search(rf'(?<![а-яА-ЯёЁa-zA-Z]){re.escape(w)}', text): return True
    return False

# --- GIGACHAT API ---
async def get_giga_token():
    if giga_token["token"] and time.time() < giga_token["expires"] - 60:
        return giga_token["token"]
    url = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "RqUID": str(uuid.uuid4()),
        "Authorization": f"Basic {GIGACHAT_CLIENT_SECRET}"
    }
    payload = {"scope": "GIGACHAT_API_PERS"}
    try:
        async with httpx.AsyncClient(verify=VERIFY_SSL, timeout=15) as client:
            r = await client.post(url, headers=headers, data=payload)
            if r.status_code == 200:
                data = r.json()
                giga_token["token"] = data["access_token"]
                giga_token["expires"] = time.time() + 1800
                return giga_token["token"]
    except Exception as e:
        print(f"GigaChat Auth Error: {e}")
    return None

async def check_ai(text):
    if not GIGACHAT_CLIENT_ID or not GIGACHAT_CLIENT_SECRET: return False, ""
    token = await get_giga_token()
    if not token: return False, ""
    
    prompt = f"""Ты модератор Telegram-чата. Определи, нарушает ли сообщение правила.
ПРАВИЛА: 1. Мат, оскорбления - нельзя. 2. Реклама, спам - нельзя. 3. 18+ - нельзя. 4. Обычные шутки - можно.
Сообщение: "{text}"
Ответь ТОЛЬКО JSON: {{"violation": true/false, "reason": "причина"}}"""
    
    url = "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "model": "GigaChat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1
    }
    
    try:
        async with httpx.AsyncClient(verify=VERIFY_SSL, timeout=15) as client:
            r = await client.post(url, headers=headers, json=payload)
            if r.status_code == 200:
                raw_text = r.json()["choices"][0]["message"]["content"]
                match = re.search(r'\{.*\}', raw_text, re.DOTALL)
                if match:
                    import json
                    data = json.loads(match.group(0))
                    if data.get("violation"):
                        return True, f"AI: {data.get('reason')}"
    except Exception as e:
        print(f"GigaChat AI Error: {e}")
    return False, ""

# --- ОСТАЛЬНЫЕ ФУНКЦИИ ---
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
            await bot.send_message(chat_id, f"🚫 {user.mention_html()} забанен.\nПричина: {reason}", parse_mode="HTML")
    except Exception as e: print(f"Ошибка: {e}")

# --- КОМАНДЫ ---
@dp.message(Command("start"))
async def start(message: Message): await message.answer("Привет! Я модератор с GigaChat (v3.0).")

@dp.message(Command("rules"))
async def rules(message: Message):
    text = "🗓 <b>ПРАВИЛА ЧАТА</b>\n\n1️⃣ Без оскорблений — мут 30 минут.\n2️⃣ Без 18+ — бан.\n3️⃣ Пропаганда насилия — бан навсегда.\n4️⃣ Без рекламы — мут 2 часа.\n5️⃣ Без спама — мут 1 час.\n6️⃣ Слив данных — бан.\n7️⃣ Дезинформация — варн.\n8️⃣ Маты в меру (до 3 раз за 5 минут) — мут 15 минут."
    await message.answer(text, parse_mode="HTML")

@dp.message(Command("appeal"))
async def cmd_appeal(message: Message):
    text = "⚖️ <b>Апелляция</b>\n\nНапишите создателю: <a href='tg://openmessage?user_id=7204226085'>Написать</a>"
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)

@dp.message(Command("ban"))
async def cmd_ban(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    if not message.reply_to_message: return await message.reply("⚠️ Ответь на сообщение нарушителя.")
    await apply_punishment(message.chat.id, message.reply_to_message.from_user, "ban", None, "Ручной бан", message.reply_to_message)

@dp.message(Command("mute"))
async def cmd_mute(message: Message):
    if not await is_admin(message.chat.id, message.from_user.id): return
    if not message.reply_to_message: return await message.reply("⚠️ Ответь на сообщение нарушителя.")
    await apply_punishment(message.chat.id, message.reply_to_message.from_user, "mute", 60, "Ручной мут", message.reply_to_message)

# --- ГЛАВНЫЙ ОБРАБОТЧИК ---
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message):
    if message.is_automatic_forward or message.sender_chat: return
    if not message.from_user or message.from_user.is_bot: return
    if await is_admin(message.chat.id, message.from_user.id): return

    user = message.from_user
    text = message.text or message.caption or ""
    norm_text = normalize(text)
    now = time.time()
    is_reply_to_admin = False
    if message.reply_to_message and message.reply_to_message.from_user:
        is_reply_to_admin = await is_admin(message.chat.id, message.reply_to_message.from_user.id)

    # 1. ФЛУД
    dq = flood_history[user.id]
    while dq and now - dq[0][0] > FLOOD_WINDOW: dq.popleft()
    dq.append((now, message.message_id))
    if len(dq) > FLOOD_MAX:
        msg_ids = [x[1] for x in dq]; dq.clear()
        return await apply_punishment(message.chat.id, user, "mute", 60, "флуд", message, msgs_to_delete=msg_ids)

    # 2. ПОВТОРЫ
    if text and len(text) > 3:
        rdq = repeat_history[user.id]
        while rdq and now - rdq[0][0] > 60: rdq.popleft() 
        rdq.append((now, text.lower().strip()))
        if sum(1 for _, t in rdq if t == text.lower().strip()) > 1: 
            return await apply_punishment(message.chat.id, user, "mute", 30, "спам (повтор)", message)

    # 3. ДАННЫЕ
    if PHONE_PATTERN.search(text) or CARD_PATTERN.search(text):
        if not is_reply_to_admin: return await apply_punishment(message.chat.id, user, "mute", 30, "слив данных", message, text=text)

    # 4. ССЫЛКИ
    urls = re.findall(r"(https?://\S+|t\.me/\S+)", text, re.I)
    if urls:
        for u in urls: cur.execute("INSERT INTO links VALUES (?,?,?,?)", (user.id, message.chat.id, u, now))
        conn.commit()
        if not is_reply_to_admin:
            has_bad = any(not any(safe in urlparse(u).netloc.lower() for safe in SAFE_DOMAINS) for u in urls if urlparse(u).netloc)
            if has_bad: return await apply_punishment(message.chat.id, user, "mute", 120, "ссылки", message, text=text)

    # 5. ЖЕСТКИЕ СЛОВА
    if smart_search(norm_text, BAD_WORDS_INSULT): return await apply_punishment(message.chat.id, user, "mute", 30, "оскорбления", message, text=text)
    if smart_search(norm_text, BAD_WORDS_PORN): return await apply_punishment(message.chat.id, user, "ban", None, "18+", message, text=text)
    if smart_search(norm_text, BAD_WORDS_SPAM): return await apply_punishment(message.chat.id, user, "mute", 120, "реклама", message, text=text)
    
    if not is_reply_to_admin and smart_search(norm_text, BAD_WORDS_MAT):
        mdq = mat_history[user.id]
        while mdq and now - mdq[0] > MAT_WINDOW: mdq.popleft()
        mdq.append(now)
        if len(mdq) > MAT_MAX:
            mdq.clear() 
            return await apply_punishment(message.chat.id, user, "mute", 15, "лимит матов", message, text=text)

    # 6. ИИ (GigaChat)
    if text and len(text) > 10 and not is_reply_to_admin:
        ai_violation, ai_reason = await check_ai(text)
        if ai_violation:
            return await apply_punishment(message.chat.id, user, "mute", 60, ai_reason, message, text=text)

    # 7. МЕДИА
    media_id = f"s:{message.sticker.file_unique_id}" if message.sticker else (f"a:{message.animation.file_unique_id}" if message.animation else None)
    if media_id:
        mdq = media_history[user.id]
        while mdq and now - mdq[0][0] > MEDIA_WINDOW: mdq.popleft()
        mdq.append((now, media_id, message.message_id))
        ids = [x[1] for x in mdq]
        if ids.count(media_id) > MEDIA_MAX_SAME or len(ids) > MEDIA_MAX_TOTAL:
            msg_ids = [x[2] for x in mdq]; mdq.clear()
            return await apply_punishment(message.chat.id, user, "mute", 60, "спам медиа", message, msgs_to_delete=msg_ids)

async def main():
    print("Бот-модератор v3.0 (GigaChat) запущен!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
