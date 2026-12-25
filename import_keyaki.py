"""Import the Keyakigaoka archive locally from a read-only directory.

Run with an explicit archive path. The configured association must already exist.
"""
import argparse
from collections import Counter
from datetime import date, timedelta
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import time
import unicodedata

from core import DATA, bootstrap, db, extract_document, save_version, current_version
from groups import ensure_group, settings

ASSOCIATION = 'けやきが丘住宅団地管理組合法人'
ORGANIZATIONS = {
    '理事会': ('board', ('理事会',)),
    '総務・経営委員会': ('standing', ('総務・経営委員会', '総務経営委員会', '総務委員会')),
    '営繕専門委員会': ('standing', ('営繕専門委員会', '営繕委員会')),
    '駐車場管理委員会': ('standing', ('駐車場管理委員会', '駐車場委員会')),
    '防犯委員会': ('standing', ('防犯委員会',)),
    '防災委員会': ('standing', ('防災委員会',)),
    '緑化委員会': ('standing', ('緑化委員会',)),
    '集会所運営委員会': ('standing', ('集会所運営委員会', '集会所委員会')),
    '長期計画検討委員会': ('advisory', ('長期計画検討委員会',)),
    '防災・コミュニティ拠点合同委員会': (
        'advisory', ('防災・コミュニティ拠点合同委員会', '防災コミュニティ拠点合同委員会',
                     '防災・コミュニテイ拠点合同委員会')),
    'けやきが丘森林愛護会': ('voluntary', ('けやきが丘森林愛護会',)),
}
DATE = re.compile(r'(?:(20\d{2})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日')
CLOCK = re.compile(r'(?<!\d)(\d{1,2})\s*[:時]\s*(\d{1,2})?\s*分?')
RANGE = re.compile(r'[~〜～―–−]|から')
NUMBER = re.compile(r'第\s*(\d{1,2})\s*回')
NEWS_HEADING = re.compile(r'^\s*[◇◆●◯○]\s*(.{2,55})$')
ISSUE = re.compile(r'^(20\d{2})-(\d{2})_けやきが丘ニュース\.pdf$')


def normalize(text):
    return unicodedata.normalize('NFKC', text)


def locate(root, prefix):
    for path in sorted(root.glob(prefix+'_*')):
        if path.is_dir():
            return path
    raise ValueError(f'{root} に読み取り可能な {prefix}_ フォルダーがありません。')


def pdf_text(path):
    result = subprocess.run(['pdftotext','-layout',str(path),'-'],capture_output=True,timeout=90,check=True)
    return result.stdout.decode('utf-8', errors='replace').strip()


def organization_for(text):
    label = re.sub(r'\s+', '', normalize(text))
    for name,(kind,aliases) in ORGANIZATIONS.items():
        if name!='理事会' and any(alias in label for alias in aliases):
            return name
    return '理事会' if '理事会' in label else None


def term_number(day):
    if day==date(2026,6,21):
        return 43
    if day.year==2026 and day.month==6:
        return 44 if day>date(2026,6,21) else 43
    return day.year-1982-(1 if day.month<6 else 0)


def dates_in(text, year, month):
    for match in DATE.finditer(text):
        explicit, found_month, day=match.groups()
        found_month=int(found_month)
        candidates=[int(explicit)] if explicit else [year-1,year,year+1]
        issue=date(year,month,25)
        valid=[]
        for candidate in candidates:
            try:
                value=date(candidate,found_month,int(day))
            except ValueError:
                continue
            if issue-timedelta(days=100)<=value<=issue+timedelta(days=8):
                valid.append(value)
        if valid:
            yield min(valid,key=lambda value:abs(value-issue)),match.end()


def times(text):
    match=RANGE.search(text)
    if not match:
        clock=CLOCK.search(text)
        return (format_time(clock), '')
    start=list(CLOCK.finditer(text[:match.start()]))
    end=CLOCK.search(text[match.end():])
    return format_time(start[-1] if start else None),format_time(end)


def format_time(match):
    if not match:
        return ''
    hour,minute=int(match[1]),int(match[2] or 0)
    return f'{hour:02d}:{minute:02d}' if hour<24 and minute<60 else ''


def news_events(text, year, month):
    lines=normalize(text).splitlines()
    for index,line in enumerate(lines):
        header=NEWS_HEADING.fullmatch(line)
        if not header:
            continue
        title=header[1].strip()
        if any(word in title for word in ('報告','日程','予定','名簿','より','について','議事録')):
            continue
        name=organization_for(title)
        if not name or not re.search(r'(理事会|委員会)\s*$', title):
            continue
        for next_line in lines[index+1:index+8]:
            if NEWS_HEADING.fullmatch(next_line):
                break
            if not re.match(r'\s*(?:(?:\d+[.、]\s*)?(?:開催)?日時|(?:\d+\s*月\s*開催日時)|20\d{2}\s*年|\d{1,2}\s*月)',next_line):
                if next_line.strip():
                    break
                continue
            found=next(dates_in(next_line,year,month),None)
            if found:
                day,stop=found
                start,end=times(next_line[stop:])
                if start or '日時' in next_line:
                    yield name,title,day,start,end
                break


def save_document(c, association, path, kind, content, meeting=None):
    with path.open('rb') as stream:
        identity=hashlib.file_digest(stream,'sha256').hexdigest()
    relative=f'documents/archive-{identity}{path.suffix.lower()}'
    existing=c.execute('SELECT id FROM documents WHERE association_id=? AND path=?',
                       (association,relative)).fetchone()
    if existing:
        return False
    destination=DATA/relative
    if not destination.exists():
        staging=destination.with_suffix('.partial')
        shutil.copyfile(path,staging)
        staging.replace(destination)
    c.execute("""INSERT INTO documents(title,kind,filename,path,content,created,association_id,meeting_id,visibility)
                 VALUES (?,?,?,?,?,?,?,?,?)""",
              (path.stem,kind,path.name,relative,content[:300000],time.time(),association,meeting,
               'draft' if meeting is not None and kind!='過去議事録（確定版）' else 'shared'))
    return True


def meeting_record(c, association, name, title, day, start, end, source, term=None):
    kind=ORGANIZATIONS[name][0]
    org=ensure_group(c,association,'organization',name,kind)
    term=term if term is not None else term_number(day)
    group=ensure_group(c,org,'term',f'第{term}期')
    number=NUMBER.search(normalize(title))
    meeting_type='臨時' if any(x in title for x in ('臨時','緊急','拡大')) else '定例'
    type_id=c.execute('SELECT id FROM meeting_types WHERE name=?',(meeting_type,)).fetchone()
    candidates=c.execute("""SELECT m.* FROM meetings m LEFT JOIN committees roster ON roster.id=m.committee_id
                            WHERE (m.group_id=? OR (m.group_id IS NULL AND roster.group_id=?))
                            ORDER BY m.id""",(group,org)).fetchall()
    for row in candidates:
        old_title=normalize(row['title'])
        old_number=NUMBER.search(old_title)
        same_number=number and old_number and int(number[1])==int(old_number[1])
        matching_dates=abs((date.fromisoformat(row['date'])-day).days)<=2
        if (row['date']==day.isoformat() and (normalize(title)==old_title or same_number)) or (
                same_number and matching_dates and not any(t in title+old_title for t in ('拡大','緊急'))):
            notes=row['notes']
            if source not in notes:
                notes='\n'.join(filter(None,(notes,source)))
            c.execute('UPDATE meetings SET group_id=?,type_id=COALESCE(type_id,?),notes=? WHERE id=?',
                      (group,type_id['id'] if type_id else None,notes,row['id']))
            return row['id'],False
    canonical=f'第{int(number[1])}回 {name}' if number else normalize(title)
    if number and meeting_type=='臨時':
        canonical+='（臨時）'
    now=time.time()
    return c.execute("""INSERT INTO meetings(title,date,start,end,notes,created,updated,group_id,type_id)
                        VALUES (?,?,?,?,?,?,?,?,?)""",
                     (canonical,day.isoformat(),start,end,source,now,now,group,
                      type_id['id'] if type_id else None)).lastrowid,True


def date_for_minutes(path, text):
    heading=normalize(text[:2300])
    for line in heading.splitlines()[:35]:
        if not re.search(r'日\s*時|開催日|^\s*20\d{2}\s*年',line):
            continue
        match=DATE.search(line)
        if not match:
            continue
        year,month,day=match.groups()
        if year:
            try:
                return date(int(year),int(month),int(day)),times(line[match.end():])
            except ValueError:
                continue
        fiscal=re.search(r'(20\d{2})年度',normalize(path.name))
        dated=re.search(r'(20\d{6})',normalize(path.name+' '+path.parent.name))
        if fiscal or dated:
            inferred=int(fiscal[1] if fiscal else dated[1][:4])
            inferred+=int(bool(fiscal and int(month)<4))
            try:
                return date(inferred,int(month),int(day)),times(line[match.end():])
            except ValueError:
                continue
    for candidate in (path.name,path.parent.name):
        match=re.search(r'^((?:20)?\d{6})(?!\d)',normalize(candidate))
        if match:
            stamp=match[1] if len(match[1])==8 else '20'+match[1]
            try:
                return date.fromisoformat(f'{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}'),('','')
            except ValueError:
                continue
    return None,('','')


def minute_quality(path):
    label=normalize(path.stem).lower()
    final=bool(re.search(r'確定版|最終版|正式版',label))
    draft='案' in label or bool(re.search(r'[rv]0(?:\D|$)',label))
    revision=re.search(r'(?:[rv]|revision\s+)(\d+)',label)
    return final,not draft,int(revision[1]) if revision else 0,path.suffix.lower()=='.docx'


def minutes_candidates(root):
    for prefix,name in (('521','集会所運営委員会'),('522','総務・経営委員会'),('523','緑化委員会')):
        folder=locate(root,prefix)
        for path in sorted(folder.rglob('*')):
            if path.suffix.lower() not in ('.pdf','.docx') or path.name.startswith(('.', '~')):
                continue
            if any(x in part for part in path.relative_to(folder).parts[:-1] for x in ('秘密','重複','ゴミ','ごみ')):
                continue
            label=normalize(path.stem)
            if '議事録' in label and organization_for(label)==name and '議題外' not in label:
                yield path,name


def run(root):
    bootstrap()
    archive=locate(root,'511')
    counts=Counter()
    active=set()
    with db() as c:
        association=int(settings(c)['default_association'])
        if not c.execute("SELECT 1 FROM groups WHERE id=? AND kind='association' AND name=?",
                         (association,ASSOCIATION)).fetchone():
            raise ValueError('けやきが丘住宅団地管理組合法人が既定の組合であることを確認してください。')
        for name in ('理事会','けやきが丘森林愛護会'):
            ensure_group(c,association,'organization',name,ORGANIZATIONS[name][0])
        old=c.execute("""SELECT id FROM groups WHERE parent_id=? AND name='総務委員会'""",
                      (association,)).fetchone()
        general=ensure_group(c,association,'organization','総務・経営委員会','standing')
        if old:
            c.execute('UPDATE committees SET group_id=? WHERE group_id=?',(general,old['id']))
            c.execute('DELETE FROM groups WHERE id=?',(old['id'],))
        for path in sorted(locate(archive,'01').glob('*.pdf')):
            issue=ISSUE.fullmatch(path.name)
            if not issue:
                continue
            text=pdf_text(path)
            counts['news']+=save_document(c,association,path,'けやきが丘ニュース',text)
            if not text:
                counts['image_only_news']+=1
            year,month=map(int,issue.groups())
            for name,title,day,start,end in news_events(text,year,month):
                source=f'{path.stem}（{title}、{day.isoformat()}）'
                counts['news_meetings']+=meeting_record(c,association,name,title,day,start,end,source)[1]
                if term_number(day)==44 and name!='理事会':
                    active.add(name)
        rules=locate(archive,'02')
        for path in sorted(rules.rglob('*.pdf')):
            if path.parent!=rules and path.parent.name!='使用細則_個別分割済み':
                continue
            kind='管理規約' if '規約' in path.name else '細則' if '細則' in path.name else '参考資料'
            counts['rules']+=save_document(c,association,path,kind,pdf_text(path))
        selected={}
        for path,name in minutes_candidates(root):
            try:
                content=pdf_text(path) if path.suffix.lower()=='.pdf' else extract_document(path)
            except (ValueError,OSError,subprocess.SubprocessError) as exc:
                counts['minutes_unreadable']+=1
                print(f'資料を読めません: {path.name} ({type(exc).__name__})')
                continue
            day,(start,end)=date_for_minutes(path,content)
            number=NUMBER.search(normalize(path.name))
            fiscal=re.match(r'(20\d{2})年度',normalize(path.name))
            recorded=None
            if not day and fiscal and number:
                organization=c.execute("SELECT id FROM groups WHERE parent_id=? AND name=?",
                                       (association,name)).fetchone()
                if organization:
                    recorded=c.execute("""SELECT m.id,m.date,m.start,m.end FROM meetings m
                                          JOIN groups g ON m.group_id=g.id
                                          WHERE g.parent_id=? AND g.name=? AND m.title=?
                                          ORDER BY m.date LIMIT 2""",
                                       (organization['id'],f'第{int(fiscal[1])-1982}期',
                                        f'第{int(number[1])}回 {name}')).fetchall()
                    if len(recorded)==1:
                        day=date.fromisoformat(recorded[0]['date'])
                        start,end=recorded[0]['start'],recorded[0]['end']
            if not day or not number:
                counts['minutes_unassigned']+=save_document(c,association,path,'過去議事録（開催日要確認）',content)
                continue
            key=(name,term_number(day),int(number[1]))
            quality=minute_quality(path)
            if key not in selected or quality>selected[key][0]:
                selected[key]=(quality,path,content,day,start,end)
        for (name,term,number),(quality,path,content,day,start,end) in sorted(selected.items()):
            title=f'第{number}回 {name}'+('（臨時）' if '臨時' in path.name else '')
            meeting,created=meeting_record(c,association,name,title,day,start,end,
                                           f'原資料: {path.name}（記載日 {day.isoformat()}）',term)
            if save_document(c,association,path,'過去議事録（確定版）' if quality[0] else '過去議事録（原資料）',
                             content,meeting):
                counts['minutes']+=1
                if content.strip() and not current_version(c,meeting):
                    save_version(c,meeting,content[:150000],[],'資料取込','archive',official=int(quality[0]))
                    c.execute("UPDATE meetings SET status=? WHERE id=?",
                              ('submitted' if quality[0] else 'review',meeting))
            counts['meetings_from_minutes']+=created
        print(dict(counts))
        print(f'第44期のニュースで会議を確認した委員会 ({len(active)}): '+ '、'.join(sorted(active)))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive',type=Path)
    run(parser.parse_args().archive)
