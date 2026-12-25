"""Local persistence and pure helpers for HOA-minutes. No data is sent from this module."""
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
import difflib
from dictionary_engine import rank_dictionary
from groups import association_for, migrate, settings
from access import Access, may_process, visible_documents
from pathlib import Path

os.umask(0o077)
DATA = Path(os.getenv("HOA_DATA_DIR", "./data")).resolve()
DB = DATA / "hoa.sqlite3"
MAX_AUDIO = int(os.getenv("HOA_MAX_AUDIO_MB", "300")) * 1024**2
BUSY = ("queued", "processing")
STATES = {"scheduled": "予定", "queued": "処理待ち", "processing": "AI処理中",
          "review": "確認・編集", "submitted": "正式版", "failed": "処理失敗"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('admin','editor')), active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions (
 token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
 csrf TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS committees (
 id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS members (
 id INTEGER PRIMARY KEY, committee_id INTEGER NOT NULL REFERENCES committees(id),
 name TEXT NOT NULL, unit TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS meetings (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, committee_id INTEGER REFERENCES committees(id),
 date TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
 attendees TEXT NOT NULL DEFAULT '', observers TEXT NOT NULL DEFAULT '',
 notes TEXT NOT NULL DEFAULT '', audio TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'scheduled',
 progress TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '', transcript TEXT NOT NULL DEFAULT '',
 duration REAL NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dictionary (
 id INTEGER PRIMARY KEY, term TEXT UNIQUE NOT NULL, reading TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS dictionary_origins (
 term TEXT PRIMARY KEY, source TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dictionary_candidates (
 id INTEGER PRIMARY KEY, term TEXT UNIQUE NOT NULL, reading TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created REAL NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('pending','approved','rejected')) DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS dictionary_evidence (
 candidate_id INTEGER NOT NULL REFERENCES dictionary_candidates(id),
 meeting_id INTEGER NOT NULL REFERENCES meetings(id),
 source TEXT NOT NULL, evidence TEXT NOT NULL, created REAL NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(candidate_id,meeting_id,source));
CREATE TABLE IF NOT EXISTS documents (
 id INTEGER PRIMARY KEY, title TEXT NOT NULL, kind TEXT NOT NULL, filename TEXT NOT NULL,
 path TEXT NOT NULL, content TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS versions (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL REFERENCES meetings(id), number INTEGER NOT NULL,
 content TEXT NOT NULL, questions TEXT NOT NULL DEFAULT '[]', source TEXT NOT NULL,
 author TEXT NOT NULL, created REAL NOT NULL, official INTEGER NOT NULL DEFAULT 0,
 UNIQUE(meeting_id,number));
CREATE TABLE IF NOT EXISTS jobs (
 id INTEGER PRIMARY KEY, meeting_id INTEGER NOT NULL REFERENCES meetings(id), kind TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued', snapshot TEXT NOT NULL, started REAL, finished REAL,
 error TEXT NOT NULL DEFAULT '', created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS usage (
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id), stage TEXT NOT NULL,
 model TEXT NOT NULL, seconds REAL NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
 output_tokens INTEGER NOT NULL DEFAULT 0, usd REAL NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS segments (
 meeting_id INTEGER NOT NULL REFERENCES meetings(id), idx INTEGER NOT NULL, start REAL NOT NULL,
 end REAL NOT NULL, text TEXT NOT NULL, PRIMARY KEY(meeting_id,idx));
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY, user TEXT NOT NULL, event TEXT NOT NULL, meeting_id INTEGER, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS login_attempts (key TEXT PRIMARY KEY, count INTEGER NOT NULL, until REAL NOT NULL);
"""

@contextmanager
def db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()
    return salt + ":" + digest


def check_password(password, value):
    try:
        salt, digest = value.split(":")
        return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode(),
                                   bytes.fromhex(salt), 600_000).hex(), digest)
    except (ValueError, TypeError):
        return False


def bootstrap():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    for sub in ("audio", "documents", "work"):
        (DATA / sub).mkdir(mode=0o700, exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT 1 FROM users").fetchone():
            password = os.getenv("HOA_ADMIN_PASSWORD", "")
            if len(password) < 12:
                raise RuntimeError("Set HOA_ADMIN_PASSWORD (12+ characters) before first start.")
            c.execute("INSERT INTO users(username,password,role) VALUES(?,?,'admin')",
                      (os.getenv("HOA_ADMIN_USER", "admin"), hash_password(password)))
            for name in ("理事会", "総務委員会", "緑化委員会"):
                c.execute("INSERT INTO committees(name) VALUES(?)", (name,))
        migrate(c)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def add_audit(c, user, event, meeting_id=None):
    c.execute("INSERT INTO audit(user,event,meeting_id,created) VALUES(?,?,?,?)",
              (user, event, meeting_id, time.time()))


def current_version(c, meeting_id):
    return c.execute("SELECT * FROM versions WHERE meeting_id=? ORDER BY number DESC LIMIT 1",
                     (meeting_id,)).fetchone()


def save_version(c, meeting_id, content, questions, source, author, official=0):
    number = c.execute("SELECT COALESCE(MAX(number),0)+1 FROM versions WHERE meeting_id=?",
                       (meeting_id,)).fetchone()[0]
    c.execute("""INSERT INTO versions(meeting_id,number,content,questions,source,author,created,official)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (meeting_id, number, content, json.dumps(questions, ensure_ascii=False),
               source, author, time.time(), official))
    return number


def safe_questions(value):
    if not isinstance(value, list):
        return []
    questions = []
    for item in value[:100]:
        if not isinstance(item, dict):
            continue
        q = str(item.get("question", "")).strip()[:1000]
        if not q:
            continue
        try:
            priority = min(3, max(1, int(item.get("priority", 3))))
        except (ValueError, TypeError):
            priority = 3
        questions.append({"priority": priority, "question": q,
                          "reason": str(item.get("reason", ""))[:1000],
                          "evidence": str(item.get("evidence", ""))[:500]})
    return sorted(questions, key=lambda q: q["priority"])


def reference_context(c, meeting, document_ids=None, official_ids=None):
    """Documents are reference material, never evidence of an actual meeting decision."""
    docs = [dict(r) for r in c.execute("SELECT id,title,kind,content FROM documents WHERE association_id=? ORDER BY id DESC",
                                       (association_for(c, meeting),))]
    if document_ids is not None:
        docs = [d for d in docs if d["id"] in document_ids]
    if official_ids:
        for row in c.execute("""SELECT v.id,m.title,m.date,v.content FROM versions v
                                JOIN meetings m ON m.id=v.meeting_id WHERE v.official=1"""):
            if row["id"] in official_ids:
                docs.append({"id": -row["id"], "title": row["date"]+" "+row["title"],
                             "kind": "過去の正式議事録", "content": row["content"]})
    # Explicit bounded MVP retrieval: rank blocks against meeting title, notes and transcript.
    query = " ".join([meeting["title"], meeting["notes"], meeting["transcript"][:12000]])
    terms = set(re.findall(r"[A-Za-z0-9]{2,}|[一-龯]{2,10}", query))
    chunks = []
    for d in docs:
        for pos in range(0, len(d["content"]), 2000):
            piece = d["content"][pos:pos+2000]
            score = sum(1 for t in terms if t in piece)
            chunks.append((score, d["id"], pos, d["title"], d["kind"], piece))
    chunks.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [{"reference_id": ("document:" if x[1]>0 else "version:")+str(abs(x[1])), "title": x[3], "kind": x[4], "offset": x[2], "text": x[5]}
            for x in chunks[:20]]


def job_access(c, meeting, snapshot, kind):
    if 'user_id' in snapshot:
        account=c.execute('SELECT id,role,read_only FROM users WHERE id=? AND active=1',
                          (snapshot['user_id'],)).fetchone()
    else:
        account=c.execute('SELECT id,role,read_only FROM users WHERE username=? AND active=1',
                          (snapshot['user'],)).fetchone()
    if not account:
        raise RuntimeError('実行ユーザーのアクセス権がありません。')
    access=Access(c,account)
    if not may_process(access,meeting,kind):
        raise RuntimeError('会議または処理対象データへのアクセス権がありません。')
    return access


def allowed_job_sources(c, meeting, access):
    scope=access.meeting_group(meeting)
    ancestry=set(access.ancestors(scope))
    association=access.groups[scope]['association_id']
    documents=[row['id'] for row in visible_documents(c,access)
               if row['association_id']==association and row['visibility']=='shared'
               and (row['meeting_id'] is None or row['meeting_id']==meeting['id'])
               and access.document_group(row,meeting if row['meeting_id'] else None) in ancestry]
    minutes=[]
    for row in c.execute("""SELECT m.*,MAX(v.id) AS version_id FROM versions v
                            JOIN meetings m ON m.id=v.meeting_id
                            WHERE v.official=1 AND m.id!=? GROUP BY m.id""",(meeting['id'],)):
        group=access.meeting_group(row)
        if group in ancestry and access.meeting(row).read:
            minutes.append(row['version_id'])
    return documents,minutes


def queue(c, meeting_id, kind, user, notes="", answers=None):
    m = c.execute("SELECT * FROM meetings WHERE id=?", (meeting_id,)).fetchone()
    if not m or m["status"] in BUSY or m["status"] == "submitted":
        raise ValueError("処理中または正式版の会議は変更できません。")
    if kind == "initial" and not m["audio"] and not m["transcript"].strip():
        raise ValueError("音声ファイル、または文字起こしを登録してください。")
    v = current_version(c, meeting_id)
    if kind == "revise" and not v:
        raise ValueError("先に議事録を生成してください。")
    if notes:
        c.execute("UPDATE meetings SET notes=? WHERE id=?", (notes, meeting_id))
    # Snapshot editable inputs; references are extracted once using the resulting transcript.
    history = {}
    for old in c.execute("SELECT questions FROM versions WHERE meeting_id=? ORDER BY number", (meeting_id,)):
        for q in json.loads(old["questions"]):
            if q.get("answer", "").strip():
                history[q["question"]] = q
    for q in answers or []:
        if q.get("answer", "").strip():
            history[q["question"]] = q
    prior_ai = c.execute("SELECT content FROM versions WHERE meeting_id=? AND source LIKE 'AI%' ORDER BY number DESC LIMIT 1", (meeting_id,)).fetchone()
    human_edits = ""
    if v and prior_ai and v["content"] != prior_ai["content"]:
        human_edits = "\n".join(line[2:] for line in difflib.ndiff(
            prior_ai["content"].splitlines(), v["content"].splitlines()) if line.startswith("+ "))[:15000]
    relevance=" ".join((m["title"], m["attendees"], notes or m["notes"], m["transcript"][:40000]))
    access=job_access(c,m,{"user":user},kind)
    association=association_for(c,m)
    documents,minutes=allowed_job_sources(c,m,access)
    dictionary=[]
    if access.admin and association==access.default_group:
        dictionary=rank_dictionary(c.execute("SELECT * FROM dictionary").fetchall(),relevance,2000)
    snapshot={"language":settings(c)["language"],"user":user,"user_id":access.user['id'],
              "notes":notes or m["notes"],"answers":list(history.values()),"human_edits":human_edits,
              "base_version":v["number"] if v else None,"base_content":v["content"] if v else "",
              "dictionary":dictionary,"document_ids":documents,"official_ids":minutes}
    c.execute("INSERT INTO jobs(meeting_id,kind,snapshot,created) VALUES(?,?,?,?)",
              (meeting_id, kind, json.dumps(snapshot, ensure_ascii=False), time.time()))
    c.execute("UPDATE meetings SET status='queued',progress='ワーカーの開始待ち',error='',updated=? WHERE id=?",
              (time.time(), meeting_id))
    add_audit(c, user, "queue:"+kind, meeting_id)


def extract_document(path):
    suffix = Path(path).suffix.lower()
    if suffix in (".txt", ".md"):
        return Path(path).read_text(encoding="utf-8-sig")[:300000]
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(path)
        if len(reader.pages) > 200:
            raise ValueError("PDFは200ページ以内に分割してください。")
        return "\n".join(f"[p.{i+1}]\n{page.extract_text() or ''}" for i, page in enumerate(reader.pages))[:300000]
    if suffix == ".docx":
        import zipfile
        from docx import Document
        with zipfile.ZipFile(path) as z:
            if sum(i.file_size for i in z.infolist()) > 40*1024**2:
                raise ValueError("展開後の文書が大きすぎます。")
        doc = Document(path)
        return ("\n".join(p.text for p in doc.paragraphs) + "\n" +
                "\n".join(" | ".join(cell.text for cell in row.cells)
                          for table in doc.tables for row in table.rows))[:300000]
    raise ValueError("PDF、DOCX、TXT、MDを選択してください。")
