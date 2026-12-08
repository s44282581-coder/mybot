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
