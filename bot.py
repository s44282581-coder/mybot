import os, io, re, time, json, asyncio, hashlib, tempfile, subprocess, sqlite3
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import httpx
from PIL import Image

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message, ChatPermissions, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

import torch
from transformers import AutoTokenizer, AutoModelForSequenceClassification
from nudenet import NudeDetector
import easyocr
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import train_test_split
import joblib
from scipy.sparse import hstack

# ================= КОНФИГ =================
BOT_TOKEN = os.getenv("BOT_TOKEN")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:1.5b")
USE_LLM = os.getenv("USE_LLM", "1") == "1"

SPAM_MODEL_PATH = Path("spam_model.pkl")
SPAM_MODEL_BACKUP = Path("spam_model.backup.pkl")
SPAM_MIN_SAMPLES = 20
SPAM_AUC_MIN = 0.65

FLOOD_WINDOW = 10
FLOOD_MAX = 5
FLOOD_FLAME_USERS = 3
FLOOD_FLAME_MSGS = 10
CONTEXT_LAST = 5
CONTEXT_REPLY_DEPTH = 3
TRUST_GOOD_EVERY = 10
TRUST_PROTECT = 5

# консенсус
CONSENSUS_THRESHOLD = 2   # из 3 мнений

# самокоррекция
SELF_CORRECT_DOUBLE_CHECK = True   # LLM спрашиваем 2 раза с разными промптами

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ================= AI =================
nude_detector = ocr_reader = tox_model = tox_tokenizer = None
spam_model = spam_word_vec = spam_char_vec = None

NSFW_HARD = {"FEMALE_GENITALIA_EXPOSED","MALE_GENITALIA_EXPOSED","ANUS_EXPOSED","FEMALE_BREAST_EXPOSED"}
NSFW_SOFT = {"BUTTOCKS_EXPOSED","BELLY_EXPOSED"}
NSFW_THRESHOLD = 0.75
NSFW_MIN_AREA = 0.10

AD_WORDS = ["казино","casino","ставк","беттинг","1xbet","1win","mostbet","промокод",
            "заработ","инвест","крипт","crypto","forex","бинарн","трейдинг",
            "накрут","подписчик","onlyfans","интим","секс","18+","xxx","эскорт",
            "пиши в лс","переходи по ссылке","t.me/","vk.me","http","www."]

CONTEXT_SAFE = ["смотрите","скрин","скриншот","что это","это спам","пришло",
                "прислали","реклама какая","забанить этого","смотри какой",
                "смотри какая","вот такой спам","ловите","смотри"]

# ================= БАЗА =================
conn = None
def init_db():
    global conn
    conn = sqlite3.connect("mod.db", check_same_thread=False)
    c = conn.cursor()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS violations (user_id INTEGER, chat_id INTEGER, reason TEXT, ts INTEGER);
    CREATE TABLE IF NOT EXISTS logs (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, chat_id INTEGER, text TEXT, reason TEXT, ts INTEGER, source TEXT, msg_id INTEGER);
    CREATE TABLE IF NOT EXISTS decisions (text_hash TEXT PRIMARY KEY, violation INTEGER, reason TEXT, severity TEXT, ts INTEGER);
    CREATE TABLE IF NOT EXISTS trust (user_id INTEGER, chat_id INTEGER, score REAL DEFAULT 0, good_count INTEGER DEFAULT 0, PRIMARY KEY (user_id, chat_id));
    CREATE TABLE IF NOT EXISTS feedback (text_hash TEXT PRIMARY KEY, label INTEGER, ts INTEGER, source TEXT DEFAULT 'auto');
    CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chat_id INTEGER, action TEXT, until_ts INTEGER, log_msg_id INTEGER, reason TEXT);
    CREATE TABLE IF NOT EXISTS flame (chat_id INTEGER, user_id INTEGER, msg_id INTEGER, ts INTEGER);
    CREATE TABLE IF NOT EXISTS unpunished (text_hash TEXT PRIMARY KEY, text TEXT, ts INTEGER);
    CREATE TABLE IF NOT EXISTS media_feedback (file_uid TEXT PRIMARY KEY, label INTEGER, ts INTEGER);
    CREATE TABLE IF NOT EXISTS metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, key TEXT, value REAL);
    """)
    conn.commit()

# ================= МОДЕЛИ =================
def init_models():
    global nude_detector, ocr_reader, tox_model, tox_tokenizer
    print("[AI] NudeNet...")
    nude_detector = NudeDetector()
    print("[AI] EasyOCR...")
    ocr_reader = easyocr.Reader(["ru","en"], gpu=False, verbose=False)
    print("[AI] RuBERT...")
    name = "cointegrated/rubert-tiny-toxicity"
    tox_tokenizer = AutoTokenizer.from_pretrained(name)
    tox_model = AutoModelForSequenceClassification.from_pretrained(name)
    tox_model.eval()
    load_spam_model()
    print("[AI] Готово")

def load_spam_model():
    global spam_model, spam_word_vec, spam_char_vec
    for p in [SPAM_MODEL_PATH, SPAM_MODEL_BACKUP]:
        if p.exists():
            try:
                data = joblib.load(p)
                spam_model = data["model"]
                spam_word_vec = data["word_vec"]
                spam_char_vec = data["char_vec"]
                print(f"[SPAM] Загружена из {p}")
                return
            except Exception as e:
                print(f"[SPAM] Ошибка {p}: {e}")
    print("[SPAM] Модель отсутствует")

def collect_training_data():
    c = conn.cursor()
    X, y = [], []

    c.execute("SELECT text FROM logs WHERE text IS NOT NULL AND text != ''")
    for (t,) in c.fetchall():
        if t: X.append(t); y.append(1)

    c.execute("SELECT text_hash FROM feedback WHERE label=0")
    neg = {r[0] for r in c.fetchall()}
    c.execute("SELECT text_hash FROM decisions WHERE violation=0")
    neg |= {r[0] for r in c.fetchall()}
    c.execute("SELECT text_hash FROM unpunished")
    neg |= {r[0] for r in c.fetchall()}

    c.execute("SELECT text FROM logs")
    for (t,) in c.fetchall():
        if not t: continue
        h = hashlib.md5(t.encode()).hexdigest()
        if h in neg and t not in X:
            X.append(t); y.append(0)

    c.execute("SELECT text FROM unpunished LIMIT 1000")
    for (t,) in c.fetchall():
        if t and t not in X:
            X.append(t); y.append(0)

    return X, y

def train_spam_model():
    global spam_model, spam_word_vec, spam_char_vec
    X, y = collect_training_data()
    if len(X) < SPAM_MIN_SAMPLES or len(set(y)) < 2:
        print(f"[SPAM] Мало данных ({len(X)})")
        return False

    try:
        X_tr, X_val, y_tr, y_val = train_test_split(X, y, test_size=0.2, random_state=42, stratify=y)
    except Exception:
        X_tr, X_val, y_tr, y_val = X, X, y, y

    word_vec = TfidfVectorizer(max_features=3000, ngram_range=(1,2), min_df=2, sublinear_tf=True)
    char_vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3,5), max_features=2000, min_df=2)

    try:
        Xtr = hstack([word_vec.fit_transform(X_tr), char_vec.fit_transform(X_tr)]).tocsr()
        Xval = hstack([word_vec.transform(X_val), char_vec.transform(X_val)]).tocsr()
    except Exception as e:
        print(f"[SPAM] vec {e}"); return False

    model = LogisticRegression(max_iter=1000, class_weight="balanced", C=1.0)
    model.fit(Xtr, y_tr)

    try:
        auc = roc_auc_score(y_val, model.predict_proba(Xval)[:,1])
    except Exception:
        auc = 0.0

    print(f"[SPAM] N={len(X)} AUC={auc:.3f}")
    if auc < SPAM_AUC_MIN:
        print(f"[SPAM] AUC {auc:.3f} < {SPAM_AUC_MIN} — откат")
        return False

    if SPAM_MODEL_PATH.exists():
        try: SPAM_MODEL_PATH.replace(SPAM_MODEL_BACKUP)
        except Exception: pass

    joblib.dump({"model": model, "word_vec": word_vec, "char_vec": char_vec,
                 "auc": auc, "n": len(X), "ts": int(time.time())}, SPAM_MODEL_PATH)
    spam_model, spam_word_vec, spam_char_vec = model, word_vec, char_vec
    log_metric("spam_auc", auc)
    return True

def predict_spam(text):
    if not spam_model or not text.strip(): return 0.0
    try:
        Xv = hstack([spam_word_vec.transform([text]), spam_char_vec.transform([text])]).tocsr()
        return float(spam_model.predict_proba(Xv)[0][1])
    except Exception: return 0.0

def log_metric(key, value):
    try:
        c = conn.cursor()
        c.execute("INSERT INTO metrics (ts, key, value) VALUES (?,?,?)", (int(time.time()), key, float(value)))
        conn.commit()
    except Exception: pass

# ================= КОНТЕКСТ =================
chat_context = defaultdict(lambda: deque(maxlen=CONTEXT_LAST))

def push_context(chat_id, user, text):
    if text: chat_context[chat_id].append((user.id, user.full_name, text[:200]))

def get_context_str(chat_id):
    return "\n".join(f"[{u}]: {t}" for _, u, t in chat_context[chat_id])

def get_reply_chain(message, depth=CONTEXT_REPLY_DEPTH):
    chain = []
    cur = message.reply_to_message
    while cur and len(chain) < depth:
        author = cur.from_user.full_name if cur.from_user else "?"
        txt = cur.text or cur.caption or "(медиа)"
        chain.append(f"[{author}]: {txt[:150]}")
        cur = cur.reply_to_message
    return "\n".join(reversed(chain))

# ================= TRUST =================
def get_trust(user_id, chat_id):
    c = conn.cursor()
    c.execute("SELECT score FROM trust WHERE user_id=? AND chat_id=?", (user_id, chat_id))
    r = c.fetchone()
    return r[0] if r else 0.0

def bump_trust(user_id, chat_id, delta):
    c = conn.cursor()
    c.execute("""INSERT INTO trust (user_id, chat_id, score, good_count) VALUES (?,?,?,0)
                 ON CONFLICT(user_id, chat_id) DO UPDATE SET score = score + ?""",
              (user_id, chat_id, delta, delta))
    conn.commit()

def register_good(user_id, chat_id):
    c = conn.cursor()
    c.execute("""INSERT INTO trust (user_id, chat_id, score, good_count) VALUES (?,?,0,1)
                 ON CONFLICT(user_id, chat_id) DO UPDATE SET good_count = good_count + 1""",
              (user_id, chat_id))
    c.execute("SELECT good_count FROM trust WHERE user_id=? AND chat_id=?", (user_id, chat_id))
    if c.fetchone()[0] >= TRUST_GOOD_EVERY:
        c.execute("UPDATE trust SET score = score + 1, good_count = 0 WHERE user_id=? AND chat_id=?",
                  (user_id, chat_id))
    conn.commit()

# ================= ТОКСИЧНОСТЬ =================
@torch.no_grad()
def classify_toxicity(text):
    if not text or len(text) < 2: return {"toxic":0,"insult":0,"threat":0,"obscene":0}
    try:
        inp = tox_tokenizer(text[:512], return_tensors="pt", truncation=True, max_length=512)
        p = torch.sigmoid(tox_model(**inp).logits).squeeze().tolist()
        if isinstance(p, float): p = [p]
        return dict(zip(["toxic","insult","threat","obscene"], p[:4]))
    except Exception: return {"toxic":0,"insult":0,"threat":0,"obscene":0}

# ================= LLM (двойной запрос для самокоррекции) =================
async def llm_single(text, context, reply_chain, user_name, trust, mode="normal"):
    """Один запрос к LLM. mode: normal / strict / lenient."""
    style = {
        "normal": "Учитывай контекст.",
        "strict": "Будь строгим: сомневаешься — считай нарушением.",
        "lenient": "Будь мягким: сомневаешься — считай нормой."
    }[mode]

    prompt = f"""Ты — опытный модератор Telegram-чата. Реши, нарушает ли сообщение правила.

ПРАВИЛА:
1. Оскорбления, мат, токсичность — запрещены
2. 18+ — запрещён
3. Реклама, спам, ссылки — запрещены
4. Флуд, флейм, провокации — запрещены
5. Угрозы — запрещены
6. Обсуждение спама/скринов спама — РАЗРЕШЕНО

ВЕТКА РЕПЛАЕВ:
{reply_chain or "(нет)"}

КОНТЕКСТ:
{context or "(нет)"}

АВТОР: {user_name} (trust: {trust:.1f})

СООБЩЕНИЕ:
{text}

{style}

Ответь ТОЛЬКО JSON:
{{"violation": true/false, "reason": "кратко", "severity": "low/medium/high"}}"""

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(f"{OLLAMA_URL}/api/generate", json={
                "model": OLLAMA_MODEL, "prompt": prompt, "stream": False,
                "format": "json",
                "options": {"temperature": 0.1, "num_predict": 120}
            })
            raw = r.json().get("response","").strip()
            m = re.search(r"\{.*\}", raw, re.S)
            if not m: return None
            p = json.loads(m.group(0))
            return {"violation": bool(p.get("violation", False)),
                    "reason": str(p.get("reason",""))[:200],
                    "severity": p.get("severity","low")}
    except Exception as e:
        print(f"[LLM] {e}"); return None

async def llm_judge(text, context="", reply_chain="", user_name="", trust=0.0):
    """Двойной запрос: normal + lenient. Если расходятся — откат."""
    if not USE_LLM: return None

    h = hashlib.md5((text + context + reply_chain).encode()).hexdigest()
    c = conn.cursor()
    c.execute("SELECT violation, reason, severity FROM decisions WHERE text_hash=?", (h,))
    row = c.fetchone()
    if row:
        return {"violation": bool(row[0]), "reason": row[1], "severity": row[2]}

    c.execute("SELECT label FROM feedback WHERE text_hash=?", (h,))
    fb = c.fetchone()
    if fb and fb[0] == 0:
        return {"violation": False, "reason": "ранее отменено", "severity": "low"}

    # первый запрос — обычный
    v1 = await llm_single(text, context, reply_chain, user_name, trust, "normal")
    if v1 is None: return None

    # самокоррекция: если первый сказал «нарушение» — переспросим мягко
    if SELF_CORRECT_DOUBLE_CHECK and v1["violation"]:
        v2 = await llm_single(text, context, reply_chain, user_name, trust, "lenient")
        if v2 is not None and not v2["violation"]:
            # расхождение → откат (сомнительное не наказываем)
            res = {"violation": False, "reason": f"самокоррекция: {v2['reason']}", "severity": "low"}
        else:
            res = v1
    else:
        res = v1

    c.execute("INSERT OR REPLACE INTO decisions VALUES (?,?,?,?,?)",
              (h, int(res["violation"]), res["reason"], res["severity"], int(time.time())))
    conn.commit()
    return res

# ================= МЕДИА =================
async def download_media(message):
    try:
        if message.photo: f = await bot.get_file(message.photo[-1].file_id)
        elif message.video_note: f = await bot.get_file(message.video_note.file_id)
        elif message.sticker and not message.sticker.is_animated and not message.sticker.is_video:
            f = await bot.get_file(message.sticker.file_id)
        elif message.animation: f = await bot.get_file(message.animation.file_id)
        else: return None
        return await bot.download_file(f.file_path)
    except Exception as e:
        print(f"[DL] {e}"); return None

def extract_frames(vb, n=3):
    out = []
    with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
        f.write(vb); p = f.name
    try:
        for i in range(n):
            op = p + f"_{i}.jpg"
            try:
                subprocess.run(["ffmpeg","-y","-i",p,"-vf",f"select='eq(n\\,{i*15})'",
                                "-vframes","1","-q:v","4",op],
                               capture_output=True, timeout=15, check=True)
                if os.path.exists(op) and os.path.getsize(op) > 0:
                    out.append(Image.open(op).convert("RGB")); os.remove(op)
            except Exception: pass
    finally: os.remove(p)
    return out

def check_nsfw(img):
    try:
        arr = np.array(img); dets = nude_detector.detect(arr)
    except Exception: return False, ""
    total = arr.shape[0] * arr.shape[1]
    hard = soft = False
    for d in dets:
        if d.get("score",0) < NSFW_THRESHOLD: continue
        lbl = d.get("class","")
        if lbl not in (NSFW_HARD | NSFW_SOFT): continue
        x1,y1,x2,y2 = d.get("box",[0,0,0,0])
        if max(0,(x2-x1)*(y2-y1)) / total < NSFW_MIN_AREA: continue
        if lbl in NSFW_HARD: hard = True
        else: soft = True
    if hard: return True, "18+ (обнажённые гениталии/грудь)"
    if soft: return True, "18+ (откровенный контент)"
    return False, ""

def check_ad(img):
    try:
        text = " ".join(ocr_reader.readtext(np.array(img), detail=0, paragraph=True)).lower()
    except Exception: return False, ""
    hits = [w for w in AD_WORDS if w.lower() in text]
    if len(hits) >= 2 or (len(hits) >= 1 and any(x in text for x in ["http","t.me","vk.me","@"])):
        return True, f"реклама на изображении: {', '.join(hits[:3])}"
    return False, ""

def get_media_uid(message):
    if message.photo: return message.photo[-1].file_unique_id
    if message.video_note: return message.video_note.file_unique_id
    if message.animation: return message.animation.file_unique_id
    if message.sticker: return message.sticker.file_unique_id
    return None

media_semaphore = asyncio.Semaphore(2)

async def analyze_media(message):
    async with media_semaphore:
        uid = get_media_uid(message)
        if uid:
            c = conn.cursor()
            c.execute("SELECT label FROM media_feedback WHERE file_uid=?", (uid,))
            fb = c.fetchone()
            if fb and fb[0] == 0: return False, ""

        data = await download_media(message)
        if not data: return False, ""
        if message.video_note or message.animation:
            frames = extract_frames(data)
        else:
            try: frames = [Image.open(io.BytesIO(data)).convert("RGB")]
            except Exception: return False, ""
        for f in frames:
            ok, r = check_nsfw(f)
            if ok: return True, r
        for f in frames:
            ok, r = check_ad(f)
            if ok: return True, r
        return False, ""

# ================= АНТИФЛЕЙМ =================
def check_flame(chat_id):
    c = conn.cursor()
    now = int(time.time())
    c.execute("SELECT user_id FROM flame WHERE chat_id=? AND ts > ? ORDER BY ts DESC LIMIT 15",
              (chat_id, now - 60))
    rows = c.fetchall()
    if len(rows) < FLOOD_FLAME_MSGS: return False, []
    users = {r[0] for r in rows}
    if len(users) < FLOOD_FLAME_USERS: return False, []
    return True, list(users)

def log_flame(chat_id, user_id, msg_id):
    c = conn.cursor()
    c.execute("INSERT INTO flame VALUES (?,?,?,?)", (chat_id, user_id, msg_id, int(time.time())))
    c.execute("DELETE FROM flame WHERE ts < ?", (int(time.time()) - 300,))
    conn.commit()

# ================= КОНСЕНСУС =================
def consensus_decision(rule_hit, ml_hit, llm_verdict):
    """3 мнения → решение. Возвращает (violation, reason, severity)."""
    votes = 0
    reasons = []
    severity = "low"

    if rule_hit:
        votes += 1
        reasons.append(rule_hit)
        severity = "high"

    if ml_hit:
        votes += 1
        reasons.append(ml_hit)
        if severity != "high": severity = "medium"

    if llm_verdict and llm_verdict.get("violation"):
        votes += 1
        reasons.append(f"LLM: {llm_verdict.get('reason','')}")
        if llm_verdict.get("severity") == "high": severity = "high"
        elif llm_verdict.get("severity") == "medium" and severity == "low": severity = "medium"

    if votes >= CONSENSUS_THRESHOLD:
        return True, "; ".join(reasons), severity
    return False, "", "low"

# ================= НАКАЗАНИЕ =================
async def punish(chat_id, user, action, duration, reason, message, msgs=None, source="rule"):
    c = conn.cursor()
    c.execute("INSERT INTO violations VALUES (?,?,?,?)", (user.id, chat_id, reason, int(time.time())))
    text = message.text or message.caption or ""
    uname = f"@{user.username}" if user.username else user.full_name
    c.execute("INSERT INTO logs (user_id, username, chat_id, text, reason, ts, source, msg_id) VALUES (?,?,?,?,?,?,?,?)",
              (user.id, uname, chat_id, text, reason, int(time.time()), source, message.message_id))
    conn.commit()
    bump_trust(user.id, chat_id, -1)
    log_metric(f"punish_{action}", 1)

    if msgs:
        for mid in msgs:
            try: await bot.delete_message(chat_id, mid)
            except Exception: pass
    else:
        try: await message.delete()
        except Exception: pass

    try:
        if action == "mute":
            until = datetime.now() + timedelta(minutes=duration)
            await bot.restrict_chat_member
try: await bot.delete_message(chat_id, mid)
            except Exception: pass
    else:
        try: await message.delete()
        except Exception: pass

    try:
        if action == "mute":
            until = datetime.now() + timedelta(minutes=duration)
            await bot.restrict_chat_member(chat_id, user.id,
                ChatPermissions(can_send_messages=False), until_date=until)
            await bot.send_message(chat_id,
                f"🔇 {user.mention_html()} замучен на {duration} мин.\nПричина: {reason}",
                parse_mode="HTML")
        elif action == "ban":
            await bot.ban_chat_member(chat_id, user.id)
            await bot.send_message(chat_id,
                f"🚫 {user.mention_html()} забанен.\nПричина: {reason}",
                parse_mode="HTML")
    except Exception as e:
        print(f"[PUNISH] {e}")

    if LOG_CHANNEL_ID:
        try:
            log_text = (
                f"{'🔇' if action=='mute' else '🚫'} <b>{uname}</b>"
                f"{f' на {duration} мин' if action=='mute' else ''}\n"
                f"<b>Чат:</b> <code>{chat_id}</code>\n"
                f"<b>Причина:</b> {reason}\n"
                f"<b>Источник:</b> {source}\n"
                f"<b>Текст:</b> <i>{(text[:300]+'...') if len(text)>300 else text or '(медиа)'}</i>"
            )
            await bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode="HTML")
        except Exception as e:
            print(f"[LOG] {e}")

# ================= АДМИНЫ =================
async def is_admin(chat_id, user_id):
    key = (chat_id, user_id); now = time.time()
    if key in admin_cache and now - admin_cache[key][1] < 300:
        return admin_cache[key][0]
    try:
        m = await bot.get_chat_member(chat_id, user_id)
        r = m.status in ("administrator","creator")
    except Exception: r = False
    admin_cache[key] = (r, now)
    return r

# ================= АПЕЛЛЯЦИЯ =================
@dp.message(Command("appeal"))
async def cmd_appeal(message: Message):
    if message.chat.type not in ("group","supergroup"): return
    user = message.from_user
    chat_id = message.chat.id
    c = conn.cursor()
    c.execute("SELECT text, reason, ts FROM logs WHERE user_id=? AND chat_id=? ORDER BY ts DESC LIMIT 1",
              (user.id, chat_id))
    row = c.fetchone()
    if not row: return await message.reply("Нет активных наказаний.")
    text, reason, ts = row
    if time.time() - ts > 86400: return await message.reply("Апелляция только в течение суток.")
    verdict = await llm_judge(text or "(медиа)", get_context_str(chat_id),
                              get_reply_chain(message), user.full_name,
                              get_trust(user.id, chat_id))
    if verdict and not verdict["violation"]:
        try:
            await bot.restrict_chat_member(chat_id, user.id, ChatPermissions(can_send_messages=True))
            await bot.unban_chat_member(chat_id, user.id)
        except Exception: pass
        if text:
            h = hashlib.md5(text.encode()).hexdigest()
            c.execute("INSERT OR REPLACE INTO feedback VALUES (?,?,?,?)", (h, 0, int(time.time()), "appeal"))
            conn.commit()
        bump_trust(user.id, chat_id, +2)
        await message.reply(f"✅ Апелляция одобрена: {verdict['reason']}")
    else:
        await message.reply(f"❌ Отклонена: {verdict['reason'] if verdict else 'нет вердикта'}")

# ================= ГЛАВНЫЙ ОБРАБОТЧИК =================
@dp.message(F.chat.type.in_({"group","supergroup"}))
async def moderate(message: Message):
    if not message.from_user or message.from_user.is_bot: return
    if await is_admin(message.chat.id, message.from_user.id): return

    user = message.from_user
    text = message.text or message.caption or ""
    chat = message.chat.id
    key = (chat, user.id)

    ctx = get_context_str(chat)
    reply_chain = get_reply_chain(message)
    push_context(chat, user, text)
    trust = get_trust(user.id, chat)
    now = time.time()

    # 1. Флуд
    dq = flood_history[key]
    while dq and now - dq[0][0] > FLOOD_WINDOW: dq.popleft()
    dq.append((now, message.message_id))
    if len(dq) > FLOOD_MAX:
        ids = [x[1] for x in dq]; dq.clear()
        return await punish(chat, user, "mute", 60, "флуд", message, msgs=ids, source="rule")

    # 2. Флейм
    log_flame(chat, user.id, message.message_id)
    is_flame, flame_users = check_flame(chat)
    if is_flame and user.id in flame_users and trust < TRUST_PROTECT:
        c = conn.cursor()
        c.execute("SELECT user_id FROM pending WHERE chat_id=? AND reason LIKE 'флейм%'", (chat,))
        already = {r[0] for r in c.fetchall()}
        if user.id not in already:
            return await punish(chat, user, "mute", 30, "флейм (ссора)", message, source="flame")

    # 3. Мнения
    rule_hit = None
    ml_hit = None
    llm_verdict = None

    if text.strip():
        if re.search(r"(https?://\S+|t\.me/\S+)", text, re.I):
            rule_hit = "ссылка"
        elif re.search(r"(?<!\d)(?:\+7|8)[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)", text):
            rule_hit = "телефон"
        elif re.search(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)", text):
            rule_hit = "карта"

    has_media = bool(message.photo or message.video_note or message.animation or message.sticker)
    if has_media:
        ok, r = await analyze_media(message)
        if ok:
            caption_low = (text or "").lower()
            safe = any(w in caption_low for w in CONTEXT_SAFE)
            if "реклама на изображении" in r and safe:
                pass
            else:
                action = "ban" if "18+" in r else "mute"
                if action == "mute" and trust >= TRUST_PROTECT:
                    register_good(user.id, chat); return
                return await punish(chat, user, action,
                                    None if action=="ban" else 120, r, message, source="ai_media")

    spam_prob = 0.0
    if text.strip():
        tox = classify_toxicity(text)
        spam_prob = predict_spam(text)
        if tox["threat"] > 0.7:
            ml_hit = f"угрозы ({tox['threat']:.2f})"
        elif tox["insult"] > 0.85 or tox["toxic"] > 0.9:
            ml_hit = f"токсичность ({max(tox['insult'],tox['toxic']):.2f})"
        elif tox["obscene"] > 0.92:
            ml_hit = f"мат ({tox['obscene']:.2f})"
        elif spam_prob > 0.85:
            ml_hit = f"спам ({spam_prob:.2f})"
        if USE_LLM and (ml_hit or 0.35 < tox["toxic"] < 0.9 or 0.35 < spam_prob < 0.9):
            llm_verdict = await llm_judge(text, ctx, reply_chain, user.full_name, trust)

    # 4. Консенсус
    is_violation, reason, severity = consensus_decision(rule_hit, ml_hit, llm_verdict)

    if rule_hit and rule_hit in ("телефон", "карта"):
        return await punish(chat, user, "ban", None, f"слив ЛД: {rule_hit}", message, source="consensus")
    if rule_hit == "ссылка":
        return await punish(chat, user, "mute", 120, "ссылка", message, source="consensus")
    if ml_hit and "угроз" in ml_hit:
        return await punish(chat, user, "mute", 120, ml_hit, message, source="consensus")

    if is_violation:
        dur = {"low":15,"medium":60,"high":180}.get(severity, 30)
        return await punish(chat, user, "mute", dur, reason, message, source="consensus")

    # 5. Спам медиа
    mid = None
    if message.sticker: mid = f"s:{message.sticker.file_unique_id}"
    elif message.animation: mid = f"a:{message.animation.file_unique_id}"
    elif message.photo: mid = f"p:{message.photo[-1].file_unique_id}"
    if mid:
        mdq = media_history[key]
        while mdq and now - mdq[0][0] > 30: mdq.popleft()
        mdq.append((now, mid, message.message_id))
        ids = [x[1] for x in mdq]
        if ids.count(mid) > 3 or len(ids) > 5:
            msg_ids = [x[2] for x in mdq]; mdq.clear()
            return await punish(chat, user, "mute", 60, "спам медиа", message, msgs=msg_ids, source="rule")

    register_good(user.id, chat)
    if text.strip() and len(text) > 10:
        h = hashlib.md5(text.encode()).hexdigest()
        c = conn.cursor()
        c.execute("INSERT OR IGNORE INTO unpunished VALUES (?,?,?)", (h, text[:500], int(time.time())))
        conn.commit()

# ================= КОМАНДЫ =================
@dp.message(Command("start"))
async def start(m: Message):
    mode = "DRY-RUN" if DRY_RUN else "LIVE"
    await m.answer(f"Модератор v5.1 ({mode}). /appeal — оспорить.")

@dp.message(Command("rules"))
async def rules(m: Message):
    await m.answer(
        "🗓 <b>Правила</b>\n\n"
        "1. Без оскорблений — мут 30 мин\n2. Без 18+ — бан\n"
        "3. Без рекламы/спама — мут 2 ч\n4. Без флуда — мут 1 ч\n"
        "5. Без угроз — мут 2 ч\n6. Без флейма — мут 30 мин\n\n"
        "Оспорить: /appeal (24ч)", parse_mode="HTML")

@dp.message(Command("ban"))
async def cmd_ban(m: Message):
    if not await is_admin(m.chat.id, m.from_user.id): return
    if not m.reply_to_message: return await m.reply("Ответь на сообщение.")
    await punish(m.chat.id, m.reply_to_message.from_user, "ban", None, "ручной бан", m.reply_to_message, source="admin")

@dp.message(Command("mute"))
async def cmd_mute(m: Message):
    if not await is_admin(m.chat.id, m.from_user.id): return
    if not m.reply_to_message: return await m.reply("Ответь на сообщение.")
    await punish(m.chat.id, m.reply_to_message.from_user, "mute", 60, "ручной мут", m.reply_to_message, source="admin")

@dp.message(Command("unmute"))
async def cmd_unmute(m: Message):
    if not await is_admin(m.chat.id, m.from_user.id): return
    if not m.reply_to_message: return
    try:
        await bot.restrict_chat_member(m.chat.id, m.reply_to_message.from_user.id, ChatPermissions(can_send_messages=True))
        await m.reply("🔊 Размучен.")
    except Exception as e: await m.reply(f"Ошибка: {e}")

@dp.message(Command("stats"))
async def cmd_stats(m: Message):
    if not await is_admin(m.chat.id, m.from_user.id): return
    c = conn.cursor()
    week_ago = int(time.time()) - 7*86400
    c.execute("SELECT source, COUNT(*) FROM logs WHERE chat_id=? AND ts>? GROUP BY source", (m.chat.id, week_ago))
    by = dict(c.fetchall())
    c.execute("SELECT COUNT(*) FROM unpunished WHERE ts>?", (week_ago,))
    unp = c.fetchone()[0]
    mode = "🧪 DRY-RUN" if DRY_RUN else "🔴 LIVE"
    out = f"📊 <b>Статистика за неделю</b> ({mode})\n\n"
    for k, v in by.items(): out += f"• {k}: {v}\n"
    out += f"\nАвто-негативы: {unp}"
    await m.answer(out, parse_mode="HTML")

@dp.message(Command("trust"))
async def cmd_trust(m: Message):
    if not m.reply_to_message: return
    u = m.reply_to_message.from_user
    await m.reply(f"Trust {u.full_name}: {get_trust(u.id, m.chat.id):.1f}")

# ================= ФОНОВЫЕ =================
async def daily_train():
    while True:
        await asyncio.sleep(86400)
        try: train_spam_model()
        except Exception as e: print(f"[TRAIN] {e}")

async def cleanup_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            c = conn.cursor()
            cutoff = int(time.time()) - 90*86400
            c.execute("DELETE FROM logs WHERE ts < ?", (cutoff,))
            c.execute("DELETE FROM violations WHERE ts < ?", (cutoff,))
            c.execute("DELETE FROM decisions WHERE ts < ?", (cutoff,))
            c.execute("DELETE FROM flame WHERE ts < ?", (int(time.time()) - 600,))
            c.execute("DELETE FROM unpunished WHERE ts < ?", (int(time.time()) - 3*86400,))
            conn.commit()
            chat_context.clear()
            admin_cache.clear()
            print("[CLEANUP] Готово")
        except Exception as e:
            print(f"[CLEANUP] {e}")

async def weekly_report():
    while True:
        now = datetime.now()
        days = (7 - now.weekday()) % 7
        next_run = (now + timedelta(days=days)).replace(hour=9, minute=0, second=0, microsecond=0)
        if next_run <= now: next_run += timedelta(days=7)
        await asyncio.sleep((next_run - now).total_seconds())
        try:
            c = conn.cursor()
            week_ago = int(time.time()) - 7*86400
            c.execute("SELECT source, COUNT(*) FROM logs WHERE ts>? GROUP BY source", (week_ago,))
            by = dict(c.fetchall())
            total = sum(by.values())
            c.execute("SELECT COUNT(*) FROM unpunished WHERE ts>?", (week_ago,))
            unp = c.fetchone()[0]
            text = f"📊 <b>Отчёт за неделю</b>\n\nНаказаний: {total}\n"
            for k, v in by.items(): text += f"  • {k}: {v}\n"
            text += f"\nАвто-негативы: {unp}"
            if LOG_CHANNEL_ID:
                await bot.send_message(LOG_CHANNEL_ID, text, parse_mode="HTML")
        except Exception as e:
            print(f"[WEEKLY] {e}")

# ================= СТАРТ =================
async def main():
    init_db()
    init_models()
    asyncio.create_task(daily_train())
    asyncio.create_task(cleanup_loop())
    asyncio.create_task(weekly_report())
    mode = "DRY-RUN (ничего не удаляет)" if DRY_RUN else "LIVE"
    print(f"Модератор v5.1 [{mode}] запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
