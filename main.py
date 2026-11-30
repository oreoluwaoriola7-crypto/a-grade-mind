"""A Grade Mind backend: auth, ALOC questions, server-timed CBT, teacher PDF -> test."""
import os, re, json, time, random, base64, hashlib, hmac, threading
from collections import defaultdict
import httpx, jwt
from fastapi import FastAPI, Depends, HTTPException, UploadFile, File, Form, Request
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional
from sqlalchemy import create_engine, Column, Integer, String, Float, Boolean, ForeignKey, JSON, update, text, func, inspect
from sqlalchemy.orm import sessionmaker, declarative_base

# ---------- config ----------
DB = os.getenv("DATABASE_URL", "sqlite:///./agrademind.db")
for old in ("postgres://", "postgresql://"):
    if DB.startswith(old):
        DB = DB.replace(old, "postgresql+psycopg2://", 1)
SECRET = os.environ["JWT_SECRET"]  # required
TEACHER_CODE = os.getenv("TEACHER_CODE", "")
# Site owners (the developer and Mr Alewi). Only they can reset other people's passwords.
OWNER_PHONES = {p.strip() for p in os.getenv("OWNER_PHONES", "09162184701,08129144743").split(",") if p.strip()}
ALOC = os.getenv("ALOC_BASE", "https://dev.aloc.com.ng/api/v1")
ALOC_KEY = os.getenv("ALOC_TOKEN", "")
PRODUCTION = os.getenv("APP_ENV") == "production"
if PRODUCTION:
    if not DB.startswith("postgresql+psycopg2://"):
        raise RuntimeError("Production requires DATABASE_URL pointing to PostgreSQL.")
    if len(SECRET) < 32 or SECRET.startswith("change-me"):
        raise RuntimeError("Production JWT_SECRET must be a random value of at least 32 characters.")
    if not ALOC_KEY:
        raise RuntimeError("Set ALOC_TOKEN before production startup.")
EXAM_MIN = int(os.getenv("EXAM_MINUTES", "120"))
GRACE = 30  # seconds allowed after the deadline for the final submit

kw = ({"connect_args": {"check_same_thread": False}} if DB.startswith("sqlite")
      # Small pool: stays under the Supabase pooler's client limit; extra requests wait their turn.
      else {"pool_size": int(os.getenv("DB_POOL", "5")), "max_overflow": int(os.getenv("DB_OVERFLOW", "5")),
            "pool_timeout": 60, "pool_pre_ping": True, "pool_recycle": 1800})
engine = create_engine(DB, **kw)
Session = sessionmaker(bind=engine, autoflush=False)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    phone = Column(String(11), unique=True, index=True, nullable=False)
    username = Column(String(40), nullable=False)
    pw = Column(String(300), nullable=False)
    role = Column(String(10), default="student")
    created = Column(Float, default=time.time)


class Test(Base):
    __tablename__ = "tests"
    id = Column(Integer, primary_key=True)
    title = Column(String(200))
    subject = Column(String(80))
    minutes = Column(Integer, default=60)
    published = Column(Boolean, default=True)   # answer key confirmed by the uploading teacher
    opened = Column(Boolean, default=False)     # any teacher has unlocked it for students
    released = Column(Boolean, default=False)   # any teacher has let students see their results
    owner_id = Column(Integer, ForeignKey("users.id"), index=True)
    created = Column(Float, default=time.time)


class TQ(Base):
    __tablename__ = "test_questions"
    id = Column(Integer, primary_key=True)
    test_id = Column(Integer, ForeignKey("tests.id"), index=True)
    num = Column(Integer)
    q = Column(String)
    o = Column(JSON)
    a = Column(Integer)
    review = Column(Boolean, default=False)


class Attempt(Base):
    __tablename__ = "attempts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    kind = Column(String(8))  # aloc | test
    test_id = Column(Integer, index=True, nullable=True)
    title = Column(String(200))
    deadline = Column(Float)
    submitted = Column(Boolean, default=False)
    late = Column(Boolean, default=False)
    qdata = Column(JSON)
    answers = Column(JSON, default=dict)
    result = Column(JSON, nullable=True)
    score = Column(Float, nullable=True)
    created = Column(Float, default=time.time)


class AuthState(Base):
    __tablename__ = "auth_state"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    version = Column(Integer, nullable=False, default=0)
    must_change = Column(Boolean, nullable=False, default=False)
    reset_expires = Column(Float, nullable=True)


class AuthAudit(Base):
    __tablename__ = "auth_audit"
    id = Column(Integer, primary_key=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    student_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(40), nullable=False)
    created = Column(Float, default=time.time)


class TeacherRecovery(Base):
    """Recovery code any user (student or teacher) saves to reset a forgotten password themselves."""
    __tablename__ = "teacher_recovery"
    user_id = Column(Integer, ForeignKey("users.id"), primary_key=True)
    code_hash = Column(String(300), nullable=False)
    created = Column(Float, default=time.time)


class QuestionBank(Base):
    __tablename__ = "question_bank"
    subject = Column(String(80), primary_key=True)
    fingerprint = Column(String(64), primary_key=True)
    data = Column(JSON, nullable=False)


class BankProgress(Base):
    __tablename__ = "question_bank_progress"
    subject = Column(String(80), primary_key=True)
    cursor = Column(String, nullable=True)
    exhausted = Column(Boolean, nullable=False, default=False)
    retry_after = Column(Float, nullable=False, default=0)


Base.metadata.create_all(engine)
# Add the lock/release columns to an existing tests table. Tests that were already live stay
# open with results visible, so nothing changes for students mid-term; new tests start locked.
_test_cols = {c["name"] for c in inspect(engine).get_columns("tests")}
with engine.begin() as conn:
    for col in ("opened", "released"):
        if col not in _test_cols:
            conn.execute(text(f"ALTER TABLE tests ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT FALSE"))
            conn.execute(text(f"UPDATE tests SET {col} = TRUE WHERE published = TRUE"))
# Existing flagged tests must also respect the publishing gate after upgrade.
with Session.begin() as session:
    if engine.dialect.name == "postgresql":
        # Backend connects as table owner; public Supabase Data API roles receive no policies.
        for table in Base.metadata.sorted_tables:
            session.execute(text(f'ALTER TABLE "{table.name}" ENABLE ROW LEVEL SECURITY'))
            session.execute(text(f'REVOKE ALL ON TABLE "{table.name}" FROM anon, authenticated'))
    session.execute(update(Test).where(Test.id.in_(
        session.query(TQ.test_id).filter(TQ.review == True)
    )).values(published=False))

app = FastAPI(title="A Grade Mind")


def db():
    s = Session()
    try:
        yield s
    finally:
        s.close()


# ---------- auth ----------
# Each password hash needs ~16 MB of memory and real CPU. When a whole class signs in at once, run
# only a few at a time so the rest queue for a moment instead of exhausting a small server's memory.
HASH_SLOTS = threading.BoundedSemaphore(int(os.getenv("HASH_CONCURRENCY", "2")))


def hp(pw):
    salt = os.urandom(16)
    with HASH_SLOTS:
        return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def vp(pw, stored):
    salt, h = stored.split(":")
    with HASH_SLOTS:
        t = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()
    return hmac.compare_digest(t, h)


def auth_state(s, uid):
    state = s.get(AuthState, uid)
    if state is None:
        state = AuthState(user_id=uid, version=0, must_change=False)
        s.add(state)
        s.flush()
    return state


# Nigerian mobile numbers: 070x, 080x, 081x, 090x, 091x (MTN, Airtel, Glo, 9mobile and others).
# 0700/0800 are toll and toll-free service numbers, not phones.
NG_MOBILE = re.compile(r"0(?:70[1-9]|80[2-9]|81\d|90[1-9]|91\d)\d{7}")


def normalise_phone(raw):
    """'+234 803-123-4567', '2348031234567' and '0803 123 4567' all become '08031234567'."""
    phone = re.sub(r"[\s\-().]", "", raw or "")[:20]
    if phone.startswith("+"):
        phone = phone[1:]
    if phone.startswith("234") and len(phone) == 13:
        phone = "0" + phone[3:]
    return phone


def valid_nigerian_phone(raw):
    phone = normalise_phone(raw)
    if not NG_MOBILE.fullmatch(phone):
        raise HTTPException(422, "Enter a real Nigerian mobile number, e.g. 0803 123 4567. "
                                 "It must be 11 digits starting with 070, 080, 081, 090 or 091.")
    return phone


RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I mix-ups


def new_recovery_code(s, uid):
    """Replace the teacher's recovery code and return the new one. Only its hash is stored."""
    raw = "".join(random.SystemRandom().choice(RECOVERY_ALPHABET) for _ in range(12))
    row = s.get(TeacherRecovery, uid)
    if row is None:
        row = TeacherRecovery(user_id=uid, code_hash="")
        s.add(row)
    row.code_hash, row.created = hp(raw), time.time()
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))


def ensure_recovery_code(s, u, out):
    """Give an account that has no recovery code one now, shown once in this response."""
    if not s.get(TeacherRecovery, u.id):
        out["recovery_code"] = new_recovery_code(s, u.id)
        s.add(AuthAudit(actor_id=u.id, student_id=u.id, action="recovery_code_created"))
        s.commit()
    return out


def clean_recovery_code(value):
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())[:24]


def valid_password(value):
    if not 10 <= len(value) <= 128:
        raise HTTPException(422, "Use a password between 10 and 128 characters.")


def token(u, state):
    return jwt.encode({"sub": str(u.id), "ver": state.version,
                       "exp": int(time.time()) + 12 * 3600}, SECRET, "HS256")


def me(request: Request, s=Depends(db)):
    h = request.headers.get("authorization", "")
    try:
        claims = jwt.decode(h[7:], SECRET, algorithms=["HS256"])
        uid = int(claims["sub"])
    except Exception:
        raise HTTPException(401, "Please log in again.")
    u = s.get(User, uid)
    if not u:
        raise HTTPException(401, "Please log in again.")
    state = s.get(AuthState, uid)
    if claims.get("ver", 0) != (state.version if state else 0):
        raise HTTPException(401, "Your password changed. Please log in again.")
    if state and state.must_change:
        if not state.reset_expires or time.time() > state.reset_expires:
            raise HTTPException(401, "Temporary password expired. Ask your teacher for another reset.")
        if request.url.path not in ("/api/auth/change-password", "/api/auth/me"):
            raise HTTPException(403, "Change your temporary password before continuing.")
    return u


def is_owner(u):
    return u.role == "teacher" and u.phone in OWNER_PHONES


def owner(u=Depends(me)):
    if not is_owner(u):
        raise HTTPException(403, "Only the site owners can reset passwords.")
    return u


def teacher(u=Depends(me)):
    if u.role != "teacher":
        raise HTTPException(403, "Teachers only.")
    return u


class Reg(BaseModel):
    phone: str
    username: str
    password: str
    role: str = "student"
    teacher_code: str = ""


class Login(BaseModel):
    phone: str
    password: str


FAILS = {}


def user_out(u, s):
    state = auth_state(s, u.id)
    s.commit()
    return {"token": token(u, state), "user": {"id": u.id, "username": u.username,
            "role": u.role, "is_owner": is_owner(u), "must_change_password": state.must_change}}


@app.get("/api/auth/me")
def profile(u=Depends(me), s=Depends(db)):
    state = s.get(AuthState, u.id)
    return {"id": u.id, "username": u.username, "role": u.role, "is_owner": is_owner(u),
            "must_change_password": bool(state and state.must_change)}


class ChangePassword(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/auth/change-password")
def change_password(b: ChangePassword, u=Depends(me), s=Depends(db)):
    valid_password(b.new_password)
    user = s.query(User).filter_by(id=u.id).with_for_update().one()
    if len(b.current_password) > 128 or not vp(b.current_password, user.pw):
        raise HTTPException(400, "Current password is incorrect.")
    if b.current_password == b.new_password:
        raise HTTPException(422, "Choose a different password.")
    state = auth_state(s, user.id)
    user.pw = hp(b.new_password)
    state.version += 1
    state.must_change, state.reset_expires = False, None
    s.add(AuthAudit(actor_id=user.id, student_id=user.id, action="password_changed"))
    return ensure_recovery_code(s, user, user_out(user, s))


@app.post("/api/auth/register")
def register(b: Reg, s=Depends(db)):
    phone = valid_nigerian_phone(b.phone)
    valid_password(b.password)
    if len(b.username.strip()) < 3:
        raise HTTPException(422, "Username needs at least 3 characters.")
    if b.role == "teacher" and (not TEACHER_CODE or not hmac.compare_digest(b.teacher_code, TEACHER_CODE)):
        raise HTTPException(403, "Wrong teacher code.")
    if s.query(User).filter_by(phone=phone).first():
        raise HTTPException(409, "This phone number is already registered. Log in instead.")
    u = User(phone=phone, username=b.username.strip()[:40], pw=hp(b.password),
             role="teacher" if b.role == "teacher" else "student")
    s.add(u); s.flush()
    code = new_recovery_code(s, u.id)
    s.commit()
    out = user_out(u, s)
    if code:
        out["recovery_code"] = code
    return out


@app.post("/api/auth/login")
def login(b: Login, s=Depends(db)):
    phone = normalise_phone(b.phone)
    n, t0 = FAILS.get(phone, (0, time.time()))
    if time.time() - t0 > 600:
        n, t0 = 0, time.time()
    if n >= 8:
        raise HTTPException(429, "Too many attempts. Wait a few minutes.")
    u = s.query(User).filter_by(phone=phone).first()
    stored = u.pw if u else None
    s.rollback()  # hand the DB connection back while this sign-in waits for a password-check slot
    if not u or len(b.password) > 128 or not vp(b.password, stored):
        FAILS[phone] = (n + 1, t0)
        raise HTTPException(401, "Wrong phone number or password.")
    state = auth_state(s, u.id)
    if state.must_change and (not state.reset_expires or time.time() > state.reset_expires):
        raise HTTPException(401, "Temporary password expired. Ask your teacher for another reset.")
    FAILS.pop(phone, None)
    out = user_out(u, s)
    return out if state.must_change else ensure_recovery_code(s, u, out)


class Recover(BaseModel):
    phone: str
    recovery_code: str
    new_password: str


RECOVER_FAILS = {}


@app.post("/api/auth/recover")
def recover(b: Recover, s=Depends(db)):
    """Forgot password: phone + saved recovery code -> new password and a fresh code. Any role."""
    phone = normalise_phone(b.phone)
    n, t0 = RECOVER_FAILS.get(phone, (0, time.time()))
    if time.time() - t0 > 900:
        n, t0 = 0, time.time()
    if n >= 5:
        raise HTTPException(429, "Too many attempts. Wait 15 minutes and try again.")
    valid_password(b.new_password)
    code = clean_recovery_code(b.recovery_code)
    u = s.query(User).filter_by(phone=phone).with_for_update().first()
    row = s.get(TeacherRecovery, u.id) if u else None
    if not u or not row or len(code) != 12 or not vp(code, row.code_hash):
        RECOVER_FAILS[phone] = (n + 1, t0)
        raise HTTPException(401, "Wrong phone number or recovery code. If you never saved a recovery code, "
                                 "ask Mr Alewi to reset your account.")
    state = auth_state(s, u.id)
    u.pw = hp(b.new_password)
    state.version += 1  # signs out every other device
    state.must_change, state.reset_expires = False, None
    fresh = new_recovery_code(s, u.id)  # the used code stops working
    s.add(AuthAudit(actor_id=u.id, student_id=u.id, action="self_recovered"))
    s.commit()
    RECOVER_FAILS.pop(phone, None)
    FAILS.pop(phone, None)
    out = user_out(u, s)
    out["recovery_code"] = fresh
    return out


class NewRecoveryCode(BaseModel):
    password: str


@app.post("/api/auth/recovery-code")
def regenerate_recovery_code(b: NewRecoveryCode, u=Depends(me), s=Depends(db)):
    if len(b.password) > 128 or not vp(b.password, u.pw):
        raise HTTPException(400, "Current password is incorrect.")
    code = new_recovery_code(s, u.id)
    s.add(AuthAudit(actor_id=u.id, student_id=u.id, action="recovery_code_created"))
    s.commit()
    return {"recovery_code": code}


# ---------- text cleaning (questions may carry HTML) ----------
TAG = re.compile(r"<\s*(/?)\s*([a-zA-Z][a-zA-Z0-9]*)[^>]*>")
OK = ("sub", "sup", "b", "i", "u", "br")


def clean(t):
    t = TAG.sub(lambda m: f"<{m.group(1)}{m.group(2).lower()}>" if m.group(2).lower() in OK else "", str(t or ""))
    return re.sub(r"<(?!/?(?:sub|sup|b|i|u|br)>)", "&lt;", t).strip()


# ---------- ALOC ----------
SLUG = {"Use of English": "english", "Mathematics": "mathematics", "Biology": "biology", "Chemistry": "chemistry",
        "Physics": "physics", "Economics": "economics", "Government": "government", "Commerce": "commerce",
        "Accounts": "accounting", "Literature in English": "literature", "Christian Religious Studies": "crs",
        "Islamic Religious Studies": "irs", "History": "history", "Geography": "geography",
        "Yoruba": "yoruba"}


def norm(x):
    try:
        options = x.get("options")
        if not isinstance(options, dict):
            return None
        o = {str(k).lower(): v for k, v in options.items()}
        keys = [k for k in "abcde" if str(o.get(k, "")).strip()]
        answer = str(x.get("correctAnswer", "")).strip().lower()
        if not x.get("text") or len(keys) < 2 or answer not in keys:
            return None
        img = str(x.get("imageUrl") or "")
        passage = x.get("section") or x.get("passage") or ""
        if x.get("hasPassage") and not isinstance(passage, str):
            return None
        if x.get("hasPassage") and not passage:
            return None
        return {"id": x.get("id"), "q": clean((passage + "\n\n" if passage else "") + x["text"]),
                "o": [clean(o[k]) for k in keys], "a": keys.index(answer),
                "sol": clean(x.get("explanation")), "img": img if img.startswith("https://") else ""}
    except (TypeError, ValueError):
        return None


def _aloc_page(slug, n, cursor=None):
    if not ALOC_KEY:
        raise HTTPException(503, "ALOC_TOKEN is not set on the server.")
    try:
        r = httpx.get(ALOC.rstrip("/") + "/questions",
                      params={"subject": slug, "examType": "jamb", "limit": min(n, 15), **({"cursor": cursor} if cursor else {})}, timeout=20,
                      headers={"X-API-Key": ALOC_KEY, "Accept": "application/json"})
        if r.status_code != 200:
            detail = ""
            try:
                payload = r.json()
                if isinstance(payload, dict):
                    detail = payload.get("message") or payload.get("error") or ""
                if not isinstance(detail, str):
                    detail = ""
                detail = detail.replace(ALOC_KEY, "[redacted]")
                detail = re.sub(r"(?i)(?:aloc_|alc_)[a-z0-9_-]+", "[redacted]", detail)
                detail = re.sub(r"https?://\S+", "[provider link]", detail)
                detail = re.sub(r"[\x00-\x1f\x7f]", " ", detail)[:300]
            except ValueError:
                pass
            reason = f" {detail}" if detail else " Please contact your teacher."
            raise HTTPException(502, f"Question provider returned HTTP {r.status_code} for {slug}.{reason}")
        items = r.json().get("data", [])
        if not isinstance(items, list):
            raise ValueError("Invalid provider response")
        out = [q for q in map(norm, items) if q]
        if not out:
            raise HTTPException(502, "No usable questions available for this subject.")
        return out, r.json().get("pagination", {})
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Question provider is unavailable. Please try later.")


def fetch_aloc(slug, n=40):
    questions, cursor, seen_cursors = {}, None, set()
    # Bounded pagination; never keep requesting the same page or inflate scores
    # by repeating questions. ALOC caps each page at 15.
    for _ in range(12):
        rows, pagination = _aloc_page(slug, min(15, n - len(questions)), cursor)
        for q in rows:
            questions[q["id"] if q["id"] is not None else q["q"]] = q
        if len(questions) >= n:
            break
        cursor = pagination.get("nextCursor")
        if not pagination.get("hasMore") or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    return list(questions.values())[:n], "/questions"


LOCKS = defaultdict(threading.Lock)
START_LOCKS = defaultdict(threading.Lock)


def question_key(q):
    # Stable across provider ID changes and shuffled options.
    value = json.dumps([q["q"].strip(), sorted(q["o"])], ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def question_history(s, uid):
    history = defaultdict(dict)
    for data, created in s.query(Attempt.qdata, Attempt.created).filter_by(user_id=uid, kind="aloc").all():
        for q in data or []:
            slug = SLUG.get(q.get("s"))
            if not slug:
                continue
            key = question_key(q)
            count, last = history[slug].get(key, (0, 0))
            history[slug][key] = (count + 1, max(last, created or 0))
    return history


def get_q(slug, n, seen=None):
    seen = seen or {}
    error = None
    with LOCKS[slug], Session() as bank:
        if engine.dialect.name == "postgresql":
            # Serialise bank advancement across overlapping Render deploys.
            lock_id = int.from_bytes(hashlib.sha256(slug.encode()).digest()[:4], "big")
            bank.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})
        progress = bank.get(BankProgress, slug)
        if progress is None:
            progress = BankProgress(subject=slug, exhausted=False, retry_after=0)
            bank.add(progress)
        questions = {q.fingerprint: q.data for q in bank.query(QuestionBank).filter_by(subject=slug).all()}
        # Grow on demand, retaining cursor position across students and restarts.
        # Bound each start to eight pages; stop on quota/rate errors instead of retrying.
        for _ in range(8):
            unseen = sum(key not in seen for key in questions)
            if unseen >= n + 15 or progress.exhausted or progress.retry_after > time.time():
                break
            try:
                rows, pagination = _aloc_page(slug, 15, progress.cursor)
            except HTTPException as exc:
                error = exc
                progress.retry_after = time.time() + 300
                break
            for q in rows:
                key = question_key(q)
                if key not in questions:
                    bank.add(QuestionBank(subject=slug, fingerprint=key, data=q))
                    questions[key] = q
            next_cursor = pagination.get("nextCursor")
            if not pagination.get("hasMore") or not next_cursor or next_cursor == progress.cursor:
                progress.exhausted = True
            else:
                progress.cursor = next_cursor
        bank.commit()
    if len(questions) < n:
        if error:
            raise error
        raise HTTPException(503, "Not enough distinct questions for a full exam. Please ask your teacher to check the question bank.")
    keys = list(questions)
    random.shuffle(keys)
    # Unseen first, then least frequent and oldest; randomise equal-priority ties.
    keys.sort(key=lambda k: seen.get(k, (0, 0)))
    return [{**questions[k], "repeated": k in seen} for k in keys[:n]]


@app.get("/api/health")
def health(s=Depends(db)):
    try:
        s.execute(text("SELECT 1"))
    except Exception:
        raise HTTPException(503, "Database unavailable.")
    return {"ok": True}


@app.get("/api/aloc/test")
def aloc_test(u=Depends(teacher)):
    items, path = fetch_aloc("chemistry", 5)
    return {"working_endpoint": path, "got": len(items), "sample": items[0]}


# ---------- attempts ----------
def payload(a):
    return {"id": a.id, "kind": a.kind, "title": a.title, "deadline": a.deadline, "now": time.time(),
            "answers": a.answers or {},
            "repeated_questions": sum(bool(q.get("repeated")) for q in a.qdata),
            "questions": [{"s": q["s"], "q": q["q"], "o": q["o"], "img": q.get("img", "")} for q in a.qdata]}


def mark(a, ans):
    by = {}
    for i, q in enumerate(a.qdata):
        b = by.setdefault(q["s"], {"c": 0, "n": 0})
        b["n"] += 1
        b["c"] += ans.get(str(i)) == q["a"]
    subs = [{"s": k, "c": v["c"], "n": v["n"], "p": round(v["c"] / v["n"] * 100)} for k, v in by.items()]
    total = sum(x["p"] for x in subs) if a.kind == "aloc" else subs[0]["p"]
    review = [{"s": q["s"], "q": q["q"], "o": q["o"], "a": q["a"], "you": ans.get(str(i)), "sol": q.get("sol", "")}
              for i, q in enumerate(a.qdata)]
    return {"subjects": subs, "total": total, "max": 400 if a.kind == "aloc" else 100, "review": review}


def finalize(s, a, ans, late=False):
    a.result = mark(a, ans)
    a.score, a.answers, a.submitted, a.late = a.result["total"], ans, True, late
    s.commit()
    return a.result


def clean_answers(raw, n):
    out = {}
    for k, v in (raw or {}).items():
        if str(k).isdigit() and int(k) < n and type(v) is int and 0 <= v <= 4:
            out[str(k)] = v
    return out


def active(s, uid):
    for a in s.query(Attempt).filter_by(user_id=uid, submitted=False).order_by(Attempt.id.desc()).all():
        if time.time() > a.deadline + GRACE:
            finalize(s, a, a.answers or {}, late=True)
        else:
            return a
    return None


class StartIn(BaseModel):
    subjects: list[str]


@app.get("/api/attempts/active")
def get_active(u=Depends(me), s=Depends(db)):
    a = active(s, u.id)
    return payload(a) if a else None


@app.post("/api/exams/start")
def start_exam(b: StartIn, u=Depends(me), s=Depends(db)):
    with START_LOCKS[u.id]:
        return create_exam(b, u, s)


def create_exam(b, u, s):
    a = active(s, u.id)
    if a:
        return payload(a)
    subs = [x for x in dict.fromkeys(b.subjects) if x in SLUG and x != "Use of English"]
    if len(subs) != 3:
        raise HTTPException(422, "Pick exactly 3 subjects besides Use of English.")
    qd = []
    history = question_history(s, u.id)
    for sub in ["Use of English"] + subs:
        for q in get_q(SLUG[sub], 60 if sub == "Use of English" else 40, history[SLUG[sub]]):
            qd.append({**q, "s": sub})
    a = Attempt(user_id=u.id, kind="aloc", title="JAMB practice", qdata=qd, answers={},
                deadline=time.time() + EXAM_MIN * 60)
    s.add(a); s.commit()
    return payload(a)


class AnsIn(BaseModel):
    answers: dict = {}


def own(s, u, aid):
    a = s.query(Attempt).filter_by(id=aid).with_for_update().first()
    if not a or a.user_id != u.id:
        raise HTTPException(404, "Attempt not found.")
    return a


@app.put("/api/attempts/{aid}/save")
def save(aid: int, b: AnsIn, u=Depends(me), s=Depends(db)):
    a = own(s, u, aid)
    if not a.submitted and time.time() <= a.deadline + GRACE:
        a.answers = clean_answers(b.answers, len(a.qdata))
        s.commit()
    return {"ok": True}


def hidden(s, a):
    """A class-test result stays hidden from the student until a teacher releases that test's results."""
    if a.kind != "test":
        return False
    t = s.get(Test, a.test_id) if a.test_id else None
    return not (t and t.released)


WAITING = {"status": "pending_release",
           "message": "Your answers are submitted. Your teacher will release the results."}


@app.post("/api/attempts/{aid}/submit")
def submit(aid: int, b: AnsIn, u=Depends(me), s=Depends(db)):
    a = own(s, u, aid)
    if not a.submitted:
        late = time.time() > a.deadline + GRACE
        ans = (a.answers or {}) if late else clean_answers(b.answers, len(a.qdata))
        finalize(s, a, ans, late)
    return dict(WAITING, title=a.title) if hidden(s, a) else a.result


# ---------- teacher: PDF -> test ----------
def extract_objectives(pdf: bytes, notes=None):
    """PDF -> questions. Problems the teacher can fix on the review screen are flagged, not rejected;
    `notes` receives messages to show the teacher after upload."""
    import subprocess, sys
    from objective_parser import parse_objectives
    notes = [] if notes is None else notes
    try:
        result = subprocess.run(
            [sys.executable, os.path.join(os.path.dirname(__file__), "extract_pdf.py")],
            input=pdf, capture_output=True, timeout=60, check=True)
        if b"HAS_IMAGES" in result.stderr:
            notes.append("This PDF contains pictures or diagrams. They are not shown to students, so check any "
                         "question that needs a diagram and reword it or remove it.")
        questions = parse_objectives(result.stdout.decode("utf-8"), notes)
        # Questions without a confirmed answer have a = None and are flagged: the teacher picks the
        # answer on the review screen, and publishing stays blocked until every flag is cleared.
        return [{"q": clean(q["text"]), "o": [clean(v) for v in q["options"].values()],
                 "a": list(q["options"]).index(q["correctAnswer"]) if q["correctAnswer"] else None,
                 "review": q["needs_review"]} for q in questions]
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    except subprocess.TimeoutExpired:
        raise HTTPException(422, "This PDF took too long to read. Split it into smaller files and upload each one.")
    except subprocess.CalledProcessError as exc:
        err = (exc.stderr or b"").decode("utf-8", "replace")
        if "Invalid text length" in err:
            raise HTTPException(422, "No readable text was found. This looks like a scanned or photographed PDF. "
                                     "Type the questions in Word or Google Docs and save/download as PDF.")
        if "Invalid pages" in err:
            raise HTTPException(422, "This PDF is password-protected or longer than 60 pages. Remove the password "
                                     "or split it into smaller files.")
        raise HTTPException(422, "This file could not be opened as a PDF. Save it again as PDF and retry.")
    except (subprocess.SubprocessError, UnicodeError):
        raise HTTPException(422, "This file could not be opened as a PDF. Save it again as PDF and retry.")


@app.post("/api/teacher/tests/upload")
def upload(file: UploadFile = File(...), title: str = Form(...), subject: str = Form("General"),
           minutes: int = Form(60), publish: bool = Form(True), u=Depends(teacher), s=Depends(db)):
    data = file.file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024 or not data.startswith(b"%PDF"):
        raise HTTPException(422, "Upload a PDF smaller than 10 MB.")
    notes = []
    qs = extract_objectives(data, notes)
    t = Test(title=title.strip()[:200], subject=subject.strip()[:80] or "General",
             minutes=max(5, min(minutes, 180)), published=False, owner_id=u.id)
    s.add(t); s.flush()
    for i, q in enumerate(qs, 1):
        s.add(TQ(test_id=t.id, num=i, q=q["q"], o=q["o"], a=q["a"], review=q["review"]))
    s.commit()
    return {"id": t.id, "count": len(qs), "flagged": sum(q["review"] for q in qs), "published": False,
            "note": " ".join(notes)}


@app.get("/api/teacher/tests")
def my_tests(u=Depends(teacher), s=Depends(db)):
    return [{"id": t.id, "title": t.title, "subject": t.subject, "published": t.published,
             "opened": bool(t.opened), "released": bool(t.released),
             "count": s.query(TQ).filter_by(test_id=t.id).count()}
            for t in s.query(Test).filter_by(owner_id=u.id).order_by(Test.id.desc()).all()]


def own_test(s, u, tid):
    t = s.get(Test, tid)
    if not t or t.owner_id != u.id:
        raise HTTPException(404, "Test not found.")
    return t


@app.get("/api/teacher/tests/{tid}")
def test_detail(tid: int, u=Depends(teacher), s=Depends(db)):
    own_test(s, u, tid)
    return [{"id": q.id, "num": q.num, "q": q.q, "o": q.o, "a": q.a, "review": q.review}
            for q in s.query(TQ).filter_by(test_id=tid).order_by(TQ.num).all()]


class AIn(BaseModel):
    a: int
    q: Optional[str] = None        # corrected question text (e.g. maths symbols retyped)
    o: Optional[List[str]] = None  # corrected options, same count as before


# Symbols a PDF lost when it was made (missing-glyph box, replacement character).
LOST_SYMBOL = re.compile("[■□�]")


@app.put("/api/teacher/tests/{tid}/questions/{qid}")
def set_answer(tid: int, qid: int, b: AIn, u=Depends(teacher), s=Depends(db)):
    t = own_test(s, u, tid)
    q = s.get(TQ, qid)
    if not q or q.test_id != tid or not 0 <= b.a < len(q.o):
        raise HTTPException(404, "Question not found.")
    text = q.q if b.q is None else clean(b.q)
    opts = q.o if b.o is None else [clean(v) for v in b.o]
    if (text, opts) != (q.q, q.o):
        if t.published:
            raise HTTPException(409, "Unpublish the test before editing its questions.")
        if len(opts) != len(q.o) or not 3 <= len(text) <= 2000 or any(not 1 <= len(v) <= 500 for v in opts):
            raise HTTPException(422, f"Question {q.num}: the question and every option need text.")
    if LOST_SYMBOL.search(text) or any(LOST_SYMBOL.search(v) for v in opts):
        raise HTTPException(422, f"Question {q.num} still contains ■. Replace each ■ with the right "
                                 "symbol using the maths keys, then publish again.")
    q.q, q.o, q.a, q.review = text, opts, b.a, False
    s.commit()
    return {"ok": True}


@app.post("/api/teacher/tests/{tid}/toggle")
def toggle(tid: int, u=Depends(teacher), s=Depends(db)):
    t = own_test(s, u, tid)
    if not t.published:
        questions = s.query(TQ).filter_by(test_id=tid).all()
        if not questions or any(q.review for q in questions):
            raise HTTPException(409, "Review and confirm every flagged answer before publishing.")
    t.published = not t.published
    if not t.published:
        t.opened = False
    s.commit()
    return {"published": t.published}


class FlagIn(BaseModel):
    on: bool


@app.post("/api/teacher/tests/{tid}/open")
def open_test(tid: int, b: FlagIn, u=Depends(teacher), s=Depends(db)):
    """Any teacher can unlock a test for students, or lock it again."""
    t = s.get(Test, tid)
    if not t:
        raise HTTPException(404, "Test not found.")
    if b.on and not t.published:
        raise HTTPException(409, "This test's answer key has not been confirmed yet, so it cannot be opened.")
    t.opened = b.on
    s.commit()
    return {"opened": t.opened}


@app.post("/api/teacher/tests/{tid}/release")
def release_results(tid: int, b: FlagIn, u=Depends(teacher), s=Depends(db)):
    """Any teacher can let students see their scores for a test, or hide them again."""
    t = s.get(Test, tid)
    if not t:
        raise HTTPException(404, "Test not found.")
    t.released = b.on
    s.commit()
    return {"released": t.released}


@app.get("/api/teacher/tests/{tid}/results")
def results(tid: int, u=Depends(teacher), s=Depends(db)):
    """Every teacher can see every student's result for any test, not only tests they uploaded."""
    if not s.get(Test, tid):
        raise HTTPException(404, "Test not found.")
    rows = s.query(Attempt, User).join(User, User.id == Attempt.user_id) \
        .filter(Attempt.test_id == tid, Attempt.submitted == True).order_by(Attempt.score.desc()).all()  # noqa: E712
    return [{"username": x.username, "phone": x.phone, "score": a.score, "late": a.late, "taken": a.created}
            for a, x in rows]


@app.get("/api/teacher/all-tests")
def all_tests(u=Depends(teacher), s=Depends(db)):
    """All tests from all teachers, with how many students have submitted each."""
    owners = {x.id: x.username for x in s.query(User).filter_by(role="teacher").all()}
    done = dict(s.query(Attempt.test_id, func.count(Attempt.id))
                .filter(Attempt.kind == "test", Attempt.submitted == True)  # noqa: E712
                .group_by(Attempt.test_id).all())
    return [{"id": t.id, "title": t.title, "subject": t.subject, "published": t.published,
             "opened": bool(t.opened), "released": bool(t.released),
             "teacher": owners.get(t.owner_id, ""), "mine": t.owner_id == u.id,
             "submitted": done.get(t.id, 0), "created": t.created}
            for t in s.query(Test).order_by(Test.id.desc()).all()]


class ResetIn(BaseModel):
    phone: str
    password: str


@app.post("/api/teacher/students/reset")
def reset_student(b: ResetIn, u=Depends(owner), s=Depends(db)):
    phone = normalise_phone(b.phone)
    st = s.query(User).filter_by(phone=phone, role="student").with_for_update().first()
    if not st:
        raise HTTPException(404, "No student account with that phone number.")
    valid_password(b.password)
    st.pw = hp(b.password)
    state = auth_state(s, st.id)
    state.version += 1
    state.must_change = True
    state.reset_expires = time.time() + 24 * 3600
    s.add(AuthAudit(actor_id=u.id, student_id=st.id, action="teacher_reset"))
    s.commit()
    FAILS.pop(phone, None)
    return {"ok": True, "username": st.username, "expires_in_hours": 24}


@app.get("/api/owner/users")
def owner_users(u=Depends(owner), s=Depends(db)):
    """Owner dashboard: every account with sign-up date and activity. Never returns passwords."""
    from sqlalchemy import func
    stats = {uid: (n, last) for uid, n, last in s.query(
        Attempt.user_id, func.count(Attempt.id), func.max(Attempt.created)).filter(
        Attempt.submitted == True).group_by(Attempt.user_id).all()}  # noqa: E712
    users = s.query(User).order_by(User.id.desc()).all()
    return {"total": len(users),
            "students": sum(x.role == "student" for x in users),
            "teachers": sum(x.role == "teacher" for x in users),
            "users": [{"id": x.id, "username": x.username, "phone": x.phone, "role": x.role,
                       "owner": is_owner(x), "joined": x.created,
                       "attempts": stats.get(x.id, (0, None))[0],
                       "last_active": stats.get(x.id, (0, None))[1]} for x in users]}


# ---------- students: teacher tests ----------
@app.get("/api/tests")
def tests(u=Depends(me), s=Depends(db)):
    return [{"id": t.id, "title": t.title, "subject": t.subject, "minutes": t.minutes, "open": bool(t.opened)}
            for t in s.query(Test).filter_by(published=True).order_by(Test.id.desc()).limit(50).all()]


@app.post("/api/tests/{tid}/start")
def start_test(tid: int, u=Depends(me), s=Depends(db)):
    a = active(s, u.id)
    if a:
        return payload(a)
    t = s.get(Test, tid)
    if not t or not t.published:
        raise HTTPException(404, "Test not available.")
    if not t.opened:
        raise HTTPException(403, "This test is locked. Your teacher will open it when it's time.")
    qd = [{"s": t.subject, "q": q.q, "o": q.o, "a": q.a, "sol": "", "img": ""}
          for q in s.query(TQ).filter_by(test_id=tid).order_by(TQ.num).all()]
    a = Attempt(user_id=u.id, kind="test", test_id=tid, title=t.title, qdata=qd, answers={},
                deadline=time.time() + t.minutes * 60)
    s.add(a); s.commit()
    return payload(a)


def tally(result):
    """Right / wrong / unanswered counts from a stored result's review."""
    review = (result or {}).get("review") or []
    correct = sum(q.get("you") is not None and q.get("you") == q.get("a") for q in review)
    skipped = sum(q.get("you") is None for q in review)
    return {"correct": correct, "wrong": len(review) - correct - skipped, "skipped": skipped, "total": len(review)}


@app.get("/api/results")
def student_results(u=Depends(me), s=Depends(db)):
    import datetime
    released = {t.id for t in s.query(Test.id).filter_by(released=True)}
    out = []
    for a in s.query(Attempt).filter_by(user_id=u.id, submitted=True).order_by(Attempt.id.desc()).limit(100):
        row = {"id": a.id, "title": a.title, "kind": a.kind, "out_of": 400 if a.kind == "aloc" else 100,
               "created_at": datetime.datetime.fromtimestamp(a.created, datetime.timezone.utc).isoformat()}
        if a.kind == "test" and a.test_id not in released:
            row.update(score=None, hidden=True, status="Waiting for your teacher to release results")
        else:
            row.update(score=a.score, **tally(a.result), subjects=(a.result or {}).get("subjects", []))
        out.append(row)
    return out


@app.get("/api/attempts/{aid}/result")
def attempt_result(aid: int, u=Depends(me), s=Depends(db)):
    """Full per-question breakdown of one of the student's own submitted attempts."""
    a = s.get(Attempt, aid)
    if not a or a.user_id != u.id or not a.submitted or not a.result:
        raise HTTPException(404, "Result not found.")
    if hidden(s, a):
        raise HTTPException(403, "Your teacher hasn't released the results for this test yet.")
    return {**a.result, "title": a.title, "late": a.late}


STATIC = os.path.join(os.path.dirname(__file__), "static")
app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
