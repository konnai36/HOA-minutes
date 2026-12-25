"""Local, extractive answers with citations to authorized documents."""
from heapq import nlargest
import re
import unicodedata

from access import visible_documents, visible_minutes

CJK = re.compile(r'[一-龯々〆ヶァ-ヺー]+')
WORDS = re.compile(r'[a-z0-9]{2,}|[一-龯々〆ヶァ-ヺー]+')
GENERIC = {'議事録','管理組合','委員会','規約','内容','資料','質問','回答','教','知'}


def normalized(value):
    return unicodedata.normalize('NFKC',value).casefold()


def query_terms(question):
    result=set()
    for token in WORDS.findall(normalized(question)):
        if token in GENERIC or len(token)<2:
            continue
        result.add(token)
        if CJK.fullmatch(token) and len(token)>3:
            result.update(token[index:index+3] for index in range(len(token)-2)
                          if token[index:index+3] not in GENERIC)
    return result


def passages(text):
    paragraphs=[re.sub(r'\s+',' ',paragraph).strip() for paragraph in re.split(r'\n\s*\n|(?<=[。！？])\s*',text)]
    for paragraph in paragraphs:
        if not paragraph:
            continue
        for offset in range(0,len(paragraph),360):
            yield paragraph[max(0,offset-60):offset+420]


def find_answers(c, access, question, association=None):
    terms=query_terms(question)
    if not terms:
        return []
    documents=[('document',row['id'],row['title'],row['kind']) for row in visible_documents(c, access)
               if row['chars'] and (not association or row['association_id']==association)]
    minutes=[]
    for meeting,version in visible_minutes(c,access):
        group=access.meeting_group(meeting)
        if not association or access.groups[group]['association_id']==association:
            label='正式議事録' if version['official'] else '作成途中の議事録'
            minutes.append(('version',version['id'],meeting['date']+' '+meeting['title'],label))

    def matches():
        for source in documents+minutes:
            kind, item_id,title,label=source
            if kind=='document':
                content=c.execute('SELECT content FROM documents WHERE id=?',(item_id,)).fetchone()['content']
            else:
                content=c.execute('SELECT content FROM versions WHERE id=?',(item_id,)).fetchone()['content']
            heading=normalized(title)
            title_score=sum(min(len(term),10) for term in terms if term in heading)
            best=[]
            for excerpt in passages(content):
                body=normalized(excerpt)
                hits=[term for term in terms if term in body]
                if not hits:
                    continue
                score=max(map(len,hits))*3+sum(min(len(term),6) for term in hits)+min(title_score,12)
                if score>=8:
                    best.append((score,excerpt))
            for score,excerpt in nlargest(2,best):
                yield score,source,excerpt

    result=[]
    seen=set()
    for _, source,excerpt in nlargest(14,matches()):
        kind,item_id,title,label=source
        if (kind,item_id) in seen or any(row['text']==excerpt for row in result):
            continue
        seen.add((kind,item_id))
        href=f'/knowledge/document/{item_id}' if kind=='document' else f'/version/{item_id}/md'
        result.append({'title':title,'label':label,'text':excerpt,'href':href})
        if len(result)==5:
            break
    return result
