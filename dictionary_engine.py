"""Evidence-based growing dictionary: models propose, confirmed records promote.

The active dictionary never learns pronunciation or aliases solely from an AI guess.
All learning happens within one HOA's private database.
"""
import csv
import io
import re
import time
import unicodedata

MAX_TERMS=5000
MAX_CANDIDATES=30
CSV_FIELDS=("term","reading","category","note")


def clean_term(raw):
    term=unicodedata.normalize("NFC",str(raw)).strip()
    if not 1<=len(term)<=100 or any(ord(ch)<32 for ch in term):
        return ""
    return term


def rank_dictionary(rows, text, limit=500):
    """Prefer terms actually relevant to the current meeting, then recently registered terms."""
    text=text or ""
    def rank(row):
        term=row["term"]
        reading=row.get("reading","")
        return (int(bool(term and term in text))*4+int(bool(reading and reading in text))*2,
                int(row.get("id",0)))
    return sorted((dict(r) for r in rows),key=rank,reverse=True)[:limit]


def save_active(c, term, reading="", category="", note="", source="manual"):
    term=clean_term(term)
    if not term:
        raise ValueError("用語は1～100文字で入力してください。")
    if not c.execute("SELECT 1 FROM dictionary WHERE term=?",(term,)).fetchone():
        if c.execute("SELECT COUNT(*) FROM dictionary").fetchone()[0]>=MAX_TERMS:
            raise ValueError("辞書の登録上限（5,000件）です。")
    c.execute("""INSERT INTO dictionary(term,reading,category,note) VALUES(?,?,?,?)
             ON CONFLICT(term) DO UPDATE SET reading=excluded.reading,category=excluded.category,note=excluded.note""",
              (term,reading[:100],category[:100],note[:500]))
    c.execute("INSERT OR IGNORE INTO dictionary_origins(term,source,created) VALUES(?,?,?)",(term,source,time.time()))
    c.execute("UPDATE dictionary_candidates SET state='approved' WHERE term=?",(term,))


def learn_member(c, name, member_id):
    """Explicitly entered member names are trusted, but a preexisting/rejected alias is not overridden."""
    term=clean_term(name)
    if term and not c.execute("SELECT 1 FROM dictionary WHERE term=?",(term,)).fetchone():
        if c.execute("SELECT 1 FROM dictionary_candidates WHERE term=? AND state='rejected'",(term,)).fetchone():
            return
        if c.execute("SELECT COUNT(*) FROM dictionary").fetchone()[0]>=MAX_TERMS:
            return
        save_active(c,term,category="人名",source="名簿")


def record_candidates(c, meeting_id, proposed, sources):
    """Require literal evidence in a real input. AI output is not a source of evidence."""
    if not isinstance(proposed,list):
        return
    for item in proposed[:MAX_CANDIDATES]:
        if not isinstance(item,dict):
            continue
        term=clean_term(item.get("term",""))
        source=item.get("source","")
        evidence=str(item.get("evidence","")).strip()[:500]
        if len(term)<2 or not evidence or term not in evidence or not isinstance(source,str) or source not in sources or evidence not in sources[source]:
            continue
        if c.execute("SELECT 1 FROM dictionary WHERE term=?",(term,)).fetchone():
            continue
        if not c.execute("SELECT 1 FROM dictionary_candidates WHERE term=?",(term,)).fetchone():
            if c.execute("SELECT COUNT(*) FROM dictionary_candidates WHERE state='pending'").fetchone()[0]>=5000:
                continue
        c.execute("""INSERT OR IGNORE INTO dictionary_candidates(term,reading,category,note,created,state)
                     VALUES(?,?,?,?,?,'pending')""",
                  (term,str(item.get("reading",""))[:100],str(item.get("category",""))[:100],str(item.get("note",""))[:500],time.time()))
        row=c.execute("SELECT id,state FROM dictionary_candidates WHERE term=?",(term,)).fetchone()
        if row["state"]!="pending":
            continue
        c.execute("""INSERT OR IGNORE INTO dictionary_evidence(candidate_id,meeting_id,source,evidence,created)
                     VALUES(?,?,?,?,?)""",(row["id"],meeting_id,source,evidence,time.time()))


def confirm_from_official(c, meeting_id, content):
    """Promote only when the same candidate is evidenced in TWO distinct human-confirmed minutes.

    We promote the literal spelling, not AI-suggested reading/aliases/definition. Pending
    suggestions can also be explicitly approved with corrections by a reviewer.
    """
    rows=c.execute("SELECT id,term FROM dictionary_candidates WHERE state='pending' ORDER BY id LIMIT 5000").fetchall()
    # If a corrected official version removed a term, discard this meeting's earlier confirmation.
    c.execute("UPDATE dictionary_evidence SET confirmed=0 WHERE meeting_id=?",(meeting_id,))
    for row in rows:
        pos=content.find(row["term"])
        if pos<0:
            continue
        excerpt=content[max(0,pos-100):pos+len(row["term"])+100]
        c.execute("""INSERT INTO dictionary_evidence(candidate_id,meeting_id,source,evidence,created,confirmed)
                     VALUES(?,?,'official',?,?,1)
                     ON CONFLICT(candidate_id,meeting_id,source) DO UPDATE SET evidence=excluded.evidence,
                     confirmed=1,created=excluded.created""",(row["id"],meeting_id,excerpt,time.time()))
        c.execute("UPDATE dictionary_evidence SET confirmed=1 WHERE candidate_id=? AND meeting_id=?",
                  (row["id"],meeting_id))
        n=c.execute("SELECT COUNT(DISTINCT meeting_id) FROM dictionary_evidence WHERE candidate_id=? AND confirmed=1",
                    (row["id"],)).fetchone()[0]
        if n>=2 and not c.execute("SELECT 1 FROM dictionary WHERE term=?",(row["term"],)).fetchone():
            if c.execute("SELECT COUNT(*) FROM dictionary").fetchone()[0]>=MAX_TERMS:
                continue
            save_active(c,row["term"],source="正式議事録×2")


def learn_explicit(c, text):
    """A user explicitly supplies known spellings / corrections. One line per term or 誤→正."""
    if not text.strip():
        return
    lines=[s.strip() for s in text.splitlines() if s.strip()]
    if len(lines)>100:
        raise ValueError("用語の追加入力は一度に100行までです。")
    for line in lines:
        pieces=re.split(r"\s*(?:→|->)\s*",line,maxsplit=1)
        term=clean_term(pieces[-1])
        if not term:
            raise ValueError("用語は1～100文字で入力してください。")
        existing=c.execute("SELECT * FROM dictionary WHERE term=?",(term,)).fetchone()
        note=existing["note"] if existing else ""
        if len(pieces)==2:
            alias="誤変換候補: "+pieces[0][:100]
            if alias not in note:
                note=(note+" / "+alias).strip(" /")[:500]
        save_active(c,term,existing["reading"] if existing else "",
                    existing["category"] if existing else "",note,source="明示的な訂正")


def csv_safe(value):
    value=str(value or "")
    # Protect spreadsheet users from formula execution. Round-trip unescape our prefix.
    if value.startswith(("=","+","-","@","\t","\r","\n","'")):
        value="'"+value
    return value


def csv_unsafe(value):
    if value.startswith("'") and value[1:].startswith(("=","+","-","@","\t","\r","\n","'")):
        return value[1:]
    return value


def export_csv(rows):
    out=io.StringIO(newline="")
    writer=csv.writer(out)
    writer.writerow(CSV_FIELDS)
    for row in rows:
        writer.writerow([csv_safe(row[k]) for k in CSV_FIELDS])
    return out.getvalue().encode("utf-8-sig")


def parse_csv(raw):
    try:
        text=raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSVはUTF-8形式で保存してください。") from exc
    try:
        reader=csv.DictReader(io.StringIO(text,newline=""),strict=True)
        if reader.fieldnames!=list(CSV_FIELDS):
            raise ValueError("CSVヘッダーは term,reading,category,note の順で指定してください。")
        result=[]
        seen=set()
        for row in reader:
            if len(result)>=MAX_TERMS:
                raise ValueError("一度に登録できる用語は5,000件までです。")
            if None in row or any(row.get(k) is None for k in CSV_FIELDS):
                raise ValueError("CSVの列数が正しくありません。")
            parts=[csv_unsafe(row[k]).strip() for k in CSV_FIELDS]
            term=clean_term(parts[0])
            if not term or any(len(v)>limit for v,limit in zip(parts,(100,100,100,500))):
                raise ValueError(f"CSVの{reader.line_num}行目の文字数を確認してください。")
            if term in seen:
                raise ValueError(f"CSV内で用語「{term}」が重複しています。")
            seen.add(term)
            result.append((term,*parts[1:]))
        return result
    except csv.Error as exc:
        raise ValueError("CSVの形式が不正です。") from exc

def remove_active(c, term):
    # A deliberate deletion also suppresses future automatic re-learning.
    c.execute("INSERT OR IGNORE INTO dictionary_candidates(term,created,state) VALUES(?,?,'rejected')",
              (term,time.time()))
    c.execute("UPDATE dictionary_candidates SET state='rejected' WHERE term=?",(term,))
    c.execute("DELETE FROM dictionary_origins WHERE term=?",(term,))
    c.execute("DELETE FROM dictionary WHERE term=?",(term,))
