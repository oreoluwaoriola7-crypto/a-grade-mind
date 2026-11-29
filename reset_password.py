"""Owner tool: set a new password for any account (teacher or student) directly in the database.

Run it on your own computer:
    python reset_password.py 09162184701

It asks for the DATABASE_URL (copy it from Render -> a-grade-mind -> Environment) and the new
password. Neither is shown on screen or saved anywhere. Every device signed in to that account is
signed out. A teacher also gets a fresh recovery code, shown once.
"""
import getpass, hashlib, os, re, secrets, sys, time

from sqlalchemy import create_engine, text

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def hash_secret(value):  # same format as main.py's hp()
    salt = os.urandom(16)
    return salt.hex() + ":" + hashlib.scrypt(value.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def local_phone(raw):
    phone = re.sub(r"[\s\-().+]", "", raw)
    return "0" + phone[3:] if phone.startswith("234") and len(phone) == 13 else phone


def main():
    if len(sys.argv) != 2:
        sys.exit("Usage: python reset_password.py 0XXXXXXXXXX")
    phone = local_phone(sys.argv[1])
    url = os.getenv("DATABASE_URL") or getpass.getpass("Paste DATABASE_URL (hidden): ").strip()
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = url.replace(old, "postgresql+psycopg2://", 1)
    engine = create_engine(url)
    with engine.begin() as db:
        user = db.execute(text("SELECT id, username, role FROM users WHERE phone = :p"), {"p": phone}).first()
        if not user:
            sys.exit(f"No account with phone number {phone}.")
        print(f"Account found: {user.username} ({user.role})")
        pw = getpass.getpass("New password (10+ characters, hidden): ")
        if not 10 <= len(pw) <= 128:
            sys.exit("Password must be 10-128 characters. Nothing was changed.")
        if getpass.getpass("Type it again: ") != pw:
            sys.exit("Passwords do not match. Nothing was changed.")
        db.execute(text("UPDATE users SET pw = :h WHERE id = :i"), {"h": hash_secret(pw), "i": user.id})
        # Bump the token version so every existing sign-in is ended; clear any temporary-password state.
        if db.execute(text("SELECT 1 FROM auth_state WHERE user_id = :i"), {"i": user.id}).first():
            db.execute(text("UPDATE auth_state SET version = version + 1, must_change = false, "
                            "reset_expires = NULL WHERE user_id = :i"), {"i": user.id})
        else:
            db.execute(text("INSERT INTO auth_state (user_id, version, must_change) VALUES (:i, 1, false)"),
                       {"i": user.id})
        db.execute(text("INSERT INTO auth_audit (actor_id, student_id, action, created) "
                        "VALUES (:i, :i, 'owner_db_reset', :t)"), {"i": user.id, "t": time.time()})
        code = None
        if user.role == "teacher":
            raw = "".join(secrets.choice(ALPHABET) for _ in range(12))
            code = "-".join(raw[i:i + 4] for i in range(0, 12, 4))
            db.execute(text("DELETE FROM teacher_recovery WHERE user_id = :i"), {"i": user.id})
            db.execute(text("INSERT INTO teacher_recovery (user_id, code_hash, created) VALUES (:i, :h, :t)"),
                       {"i": user.id, "h": hash_secret(raw), "t": time.time()})
    print(f"\nDone. {user.username} can now sign in with phone {phone} and the new password.")
    if code:
        print(f"\nNew recovery code (write it down, it is not shown again):  {code}")
    print("If sign-in says 'Too many attempts', wait 10 minutes.")


if __name__ == "__main__":
    main()
