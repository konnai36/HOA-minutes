"""Private server-rendered web application for HOA-minutes."""
import html
import io
import json
import os
import secrets
import sqlite3
import time
from calendar import Calendar
from datetime import date, datetime, timedelta, time as clock
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from pathlib import Path
from uuid import uuid4
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile
from starlette.concurrency import run_in_threadpool
from dictionary_engine import (save_active, learn_member, learn_explicit, confirm_from_official,
                               export_csv, parse_csv, remove_active, clean_term)
from exchange_rate import SOURCE_PAGE, effective_rate
from access import Access, may_process, visible_documents
from inquiry import find_answers
from meeting_dashboard import audio_info, group_tree, load_meetings, meeting_stages, redact_meeting, size_label
from groups import COLORS, KINDS, ORG_TYPES, PARENTS, display_cost, paths, settings, write_group, ensure_group
from core import (DATA, MAX_AUDIO, STATES, BUSY, bootstrap, db, digest, check_password,
                  hash_password, add_audit, current_version, save_version, queue, extract_document)

@asynccontextmanager
async def lifespan(app):
    bootstrap()
    yield

app = FastAPI(title="HOA-minutes", version="0.3.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
ORG=os.getenv("HOA_ORGANIZATION","HOA-minutes")
SECURE=os.getenv("HOA_COOKIE_SECURE","0")=="1"
COOKIE="hoa_session"
SESSION_TIME=12*3600
AUDIO_EXT={".mp3",".m4a",".wav",".flac",".ogg",".webm",".mp4",".mpeg",".mpga"}

@app.middleware("http")
async def headers(request, call_next):
    if request.method=="POST":
        try:
            length=int(request.headers.get("content-length","0"))
        except ValueError:
            return Response(status_code=400)
        if length>MAX_AUDIO+2*1024**2:
            return Response("Upload too large",status_code=413)
    response=await call_next(request)
    for key,value in {
        "X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer",
        "X-Frame-Options":"DENY","Cache-Control":"no-store",
        "Content-Security-Policy":"default-src 'none'; style-src 'self'; script-src 'self'; media-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    }.items():
        response.headers[key]=value
    if SECURE:
        response.headers["Strict-Transport-Security"]="max-age=31536000"
    return response

def e(x):
    return html.escape(str(x if x is not None else ""),quote=True)

def redirect(path):
    return RedirectResponse(path,status_code=303)

def auth(req,admin=False):
    token=req.cookies.get(COOKIE,"")
    with db() as c:
        user=c.execute("""SELECT u.id,u.username,u.role,u.read_only,s.csrf FROM users u JOIN sessions s ON u.id=s.user_id
                         WHERE s.token_hash=? AND s.expires>? AND u.active=1""",
                       (digest(token),time.time())).fetchone() if token else None
    if not user:
        raise HTTPException(401,"ログインしてください")
    if admin and user["role"]!="admin":
        raise HTTPException(403,"管理者権限が必要です")
    return dict(user)

async def form(req,admin=False,personal=False):
    user=auth(req,admin)
    if user["read_only"] and not personal and req.url.path != "/logout":
        raise HTTPException(403,"閲覧専用ユーザーは変更できません。")
    f=await req.form(max_files=1,max_fields=400)
    if not secrets.compare_digest(str(f.get("csrf","")),user["csrf"]):
        await f.close()
        raise HTTPException(403,"無効なフォームです。画面を再読み込みしてください。")
    return user,f

def val(f,name,limit=1000):
    value=f.get(name,"")
    if not isinstance(value,str) or len(value)>limit:
        raise HTTPException(400,f"入力が長すぎます: {name}")
    return value.strip()

def csrf(u):
    return f'<input type="hidden" name="csrf" value="{e(u["csrf"])}">'

def badge(status):
    return f'<span class="badge {e(status)}">{e(STATES.get(status,status))}</span>'

def button(label,cls="primary"):
    return f'<button class="{cls}" type="submit">{e(label)}</button>'

def field(label,name,value="",typ="text",required=False):
    return f'<label>{e(label)}<input type="{typ}" name="{e(name)}" value="{e(value)}" {"required" if required else ""}></label>'

def area(label,name,value="",rows=5):
    return f'<label>{e(label)}<textarea name="{e(name)}" rows="{rows}">{e(value)}</textarea></label>'

def post(u,action,content,multipart=False):
    enc=' enctype="multipart/form-data"' if multipart else ''
    return f'<form method="post" action="{action}" class="stack"{enc}>{csrf(u)}{content}</form>'

def table(headers,rows):
    return '<div class="tablewrap"><table><thead><tr>'+''.join(f'<th>{e(x)}</th>' for x in headers)+'</tr></thead><tbody>'+(''.join('<tr>'+''.join(f'<td>{x}</td>' for x in row)+'</tr>' for row in rows) or f'<tr><td colspan="{len(headers)}" class="empty">登録データはありません</td></tr>')+'</tbody></table></div>'

def panel(title,body):
    return f'<section class="panel"><div class="sectionhead"><h2>{title}</h2></div>{body}</section>'

def page(title,body,user=None,refresh=False):
    links=[("/", "ダッシュボード"),("/calendar","カレンダー"),("/new","新規会議"),("/masters","委員会・名簿"),("/knowledge","規約・資料"),("/inquiry","問い合わせ")]
    if user and user["role"]=="admin":
        links.extend((("/groups","グループ・会議タイプ"),("/users","ユーザー管理"),("/settings","全体設定")))
    if user and user["role"]!="admin":
        links=[link for link in links if link[0]!="/masters"]
    if user and user["read_only"]:
        links=[link for link in links if link[0]!="/new"]
    with db() as c:
        config=settings(c)
    if config["language"]=="en":
        labels={"/":"Dashboard","/calendar":"Calendar","/new":"New meeting","/masters":"Committees and members",
                "/knowledge":"Documents","/inquiry":"Ask","/groups":"Groups and meeting types",
                "/users":"Users","/settings":"Settings"}
        links=[(path,labels[path]) for path,label in links]
    nav=''.join(f'<a href="{path}">{e(label)}</a>' for path,label in links)
    brand='<a class="brand" href="/">HOA<span>–minutes</span></a>'
    shell=(f'<aside>{brand}<div class="org">{e(ORG)}</div><nav>{nav}</nav>'
           f'<div class="sidebottom"><span>{e(user["username"])}</span>{post(user,"/logout",button("ログアウト","textbutton"))}</div></aside>'
           f'<main><header><h1>{e(title)}</h1><span class="version">v0.3.0 · MVP</span></header>{body}</main>') if user else f'<main class="login">{brand}<h1>{e(title)}</h1>{body}</main>'
    return HTMLResponse(f'''<!doctype html><html lang="{e(config["language"])}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} | HOA-minutes</title><link rel="stylesheet" href="/static/style.css">{"<meta http-equiv='refresh' content='6'>" if refresh else ""}</head><body>{shell}</body></html>''')

@app.exception_handler(HTTPException)
async def http_error(req,exc):
    if exc.status_code==401:
        return redirect("/login")
    try:
        user=auth(req)
    except HTTPException:
        user=None
    r=page("操作できませんでした",panel("確認",f'<p>{e(exc.detail)}</p><a href="/">会議一覧に戻る</a>'),user)
    r.status_code=exc.status_code
    return r

@app.exception_handler(ValueError)
async def value_error(req,exc):
    return await http_error(req,HTTPException(400,str(exc)))

@app.exception_handler(sqlite3.IntegrityError)
async def integrity_error(req,exc):
    return await http_error(req,HTTPException(409,"名称の重複または関連情報の不整合があります。"))

@app.get("/healthz")
def health():
    with db() as c:
        c.execute("SELECT 1")
    return {"status":"ok"}

@app.get("/login")
def login_view():
    return page("ログイン",f'<p class="muted">{e(ORG)} 議事録管理</p><form class="panel stack" method="post">'+field("ユーザー名","username",required=True)+field("パスワード","password",typ="password",required=True)+button("ログイン")+'</form>')

@app.post("/login")
async def login(req:Request):
    if req.headers.get("sec-fetch-site")=="cross-site":
        raise HTTPException(403,"別サイトからのログインはできません。")
    f=await req.form(max_files=0,max_fields=3)
    username,password=val(f,"username",100),val(f,"password",300)
    key=digest((req.client.host if req.client else "local")+"|"+username)
    now=time.time()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM sessions WHERE expires<?",(now,))
        c.execute("DELETE FROM login_attempts WHERE until<?",(now,))
        attempt=c.execute("SELECT * FROM login_attempts WHERE key=?",(key,)).fetchone()
        if attempt and attempt["count"]>=8:
            raise HTTPException(429,"15分後にお試しください。")
        account=c.execute("SELECT * FROM users WHERE username=? AND active=1",(username,)).fetchone()
        valid=check_password(password,account["password"] if account else "0"*32+":"+"0"*64)
        if not account or not valid:
            c.execute("INSERT INTO login_attempts(key,count,until) VALUES(?,1,?) ON CONFLICT(key) DO UPDATE SET count=count+1",(key,now+900))
            failed=True
        else:
            failed=False
            c.execute("DELETE FROM login_attempts WHERE key=?",(key,))
            token=secrets.token_urlsafe(32)
            c.execute("INSERT INTO sessions VALUES(?,?,?,?)",(digest(token),account["id"],secrets.token_urlsafe(24),now+SESSION_TIME))
    if failed:
        r=page("ログイン",'<p class="alert">ユーザー名またはパスワードが違います。</p><a href="/login">再試行</a>')
        r.status_code=401
        return r
    r=redirect("/")
    r.set_cookie(COOKIE,token,httponly=True,secure=SECURE,samesite="strict",max_age=SESSION_TIME)
    return r

@app.post("/logout")
async def logout(req:Request):
    u,f=await form(req)
    with db() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?",(digest(req.cookies[COOKIE]),))
    r=redirect("/login"); r.delete_cookie(COOKIE,secure=SECURE,httponly=True,samesite="strict")
    return r

DASHBOARD_FILTERS = ('group','q','status','type','favorites','sort','view','month','terms')
SORT_LABELS = [('recent','開催日が新しい順'),('oldest','開催日が古い順'),('updated','更新が新しい順'),
               ('cost','費用が高い順'),('audio','容量が大きい順'),('title','会議名順')]
STAGE_NAMES = ('文字起こし','議事録作成','修正','確定提出','MCP')
STAGE_LABELS = {'done':'完了','skipped':'省略','pending':'未完了','queued':'処理待ち',
                'processing':'処理中','failed':'失敗','unavailable':'未連携','restricted':'閲覧対象外'}


def dashboard_filters(req):
    return {name: value for name in DASHBOARD_FILTERS
            if (value := req.query_params.get(name,'').strip()[:120])}


def dashboard_url(filters, **changes):
    params={**filters,**changes}
    query=urlencode({name:value for name,value in params.items() if value})
    return '/?'+query if query else '/'


def favorite_button(u, row, filters=None):
    url=f'/meeting/{row["id"]}/favorite'
    action='remove' if row['favorite'] else 'add'
    label='お気に入りを外す' if row['favorite'] else 'お気に入りに追加'
    if filters is not None:
        url+='?'+urlencode({**filters,'from':'dashboard'})
    pressed='true' if row['favorite'] else 'false'
    return (f'<form method="post" action="{e(url)}" class="favorite-form">{csrf(u)}'
            f'<button type="submit" name="action" value="{action}" class="favorite" '
            f'aria-label="{label}" aria-pressed="{pressed}" title="{label}">'
            f'{"★" if row["favorite"] else "☆"}</button></form>')


@app.post('/meeting/{mid}/favorite')
async def set_favorite(mid: int, req: Request):
    u,f=await form(req,personal=True)
    action=val(f,'action')
    if action not in ('add','remove'):
        raise HTTPException(400,'お気に入りの操作を確認してください。')
    with db() as c:
        get_meeting(c,mid,u)
        if action=='add':
            c.execute('INSERT OR IGNORE INTO meeting_favorites(user_id,meeting_id) VALUES (?,?)',(u['id'],mid))
        else:
            c.execute('DELETE FROM meeting_favorites WHERE user_id=? AND meeting_id=?',(u['id'],mid))
    if req.query_params.get('from')=='dashboard':
        return redirect(dashboard_url(dashboard_filters(req))+f'#meeting-{mid}')
    return redirect(f'/meeting/{mid}')


def stage_meter(row):
    if not row["rights"].drafts:
        return '<p class="muted">確定提出済み</p>'
    stages=meeting_stages(row)
    if not row['rights'].transcript:
        stages[0]='restricted'
    settled=sum(state in ('done','skipped') for state in stages)
    parts=[]
    for name,state in zip(STAGE_NAMES,stages):
        description=f'{name}：{STAGE_LABELS[state]}'
        parts.append(f'<li class="step-{state}" title="{e(description)}">'
                     f'<span>{e(name)}</span><small>{STAGE_LABELS[state]}</small></li>')
    return (f'<div class="meeting-progress"><p>進捗 <strong>{settled}/{len(stages)} 段階</strong></p>'
            f'<ol aria-label="進捗">{ "".join(parts) }</ol></div>')


def meeting_cost(row, config):
    if not row["rights"].update:
        return ""
    if not row['usage_rows']:
        return '<div class="meeting-cost"><strong>費用記録なし</strong></div>'
    text_usd=max(0,row['usd']-row['audio_usd'])
    breakdown=f'文字起こし {display_cost(row["audio_usd"],config)} ／ 議事録 {display_cost(text_usd,config)}'
    tokens=f'入出力 {row["input_tokens"]:,} / {row["output_tokens"]:,} トークン'
    per_chars=''
    if row['text_chars']:
        rate=display_cost(row['measured_text_usd']*1000/row['text_chars'],config)
        suffix='（文字数記録分）' if row['old_text_rows'] else ''
        per_chars=f'<small>処理文字数 {row["text_chars"]:,} 字 · 1,000字あたり {rate}{suffix}</small>'
    elif row['old_text_rows']:
        per_chars='<small>旧処理の文字数記録なし</small>'
    return (f'<div class="meeting-cost"><strong>推定 {display_cost(row["usd"],config)}</strong>'
            f'<small>{breakdown}</small><small>{tokens}</small>{per_chars}</div>')


def exchange_caption(config):
    rate=effective_rate(config)
    if config.get('fx_mode')=='auto' and config.get('ecb_date'):
        return (f'1 USD = ¥{rate:,.2f} · <a href="{SOURCE_PAGE}" target="_blank" rel="noopener noreferrer">'
                f'ECB 参照レート</a>（{e(config["ecb_date"])}公表）')
    if config.get('fx_mode')=='auto':
        return f'1 USD = ¥{rate:,.2f} · 公表値の取得待ち（設定レート）'
    return f'1 USD = ¥{rate:,.2f} · 設定レート'


def dashboard_card(u,row,config,filters,show_path=False):
    mid=row['id']
    url=f'/meeting/{mid}'
    name,size=row['audio_info']
    audio='<span class="muted">音声なし</span>' if row['rights'].audio else ''
    if size is not None:
        audio=f'<a href="{url}/audio" title="{e(name)}">{e(name)}</a> <small>{size_label(size)}</small>'
        if row['duration']:
            audio+=f'<small>{row["duration"]/60:,.1f} 分</small>'
    elif name:
        audio=f'<span class="muted">{e(name)} · ファイルなし</span>'
    links=[]
    if row['rights'].transcript and row['transcript_chars']:
        links.append(f'<a href="{url}/transcript">文字起こし</a>')
    if vid:=row['version_id']:
        links.extend((f'<a href="/version/{vid}/md">Markdown</a>',f'<a href="/version/{vid}/docx">Word</a>'))
    path=f'<small>{e(row["hierarchy_path"])}</small>' if show_path else ''
    minutes_label='正式版' if row['official'] and row['status']=='submitted' else '議事録'
    sizes=(f'<small>原文 {row["transcript_chars"]:,} 字 · {minutes_label} {row["minutes_chars"] or 0:,} 字</small>'
           if row['transcript_chars'] or row['minutes_chars'] else '')
    return (f'<article class="dashboard-meeting theme-{e(row["theme"])}" id="meeting-{mid}">'
            f'<div class="meeting-card-head"><div><a class="meetinglink" href="{url}">{e(row["title"])}</a>'
            f'{path}<small>{e(row["date"])} {e(row["start"])} {e(row["meeting_type"] or "")}</small></div>'
            f'<div class="meeting-card-actions">{badge(row["status"])}{favorite_button(u,row,filters)}</div></div>'
            f'{stage_meter(row)}<div class="meeting-card-foot"><div class="meeting-files">{audio}{sizes}'
            f'<div class="meeting-links">{ " ".join(links) }</div></div>{meeting_cost(row,config)}</div></article>')


def render_group_tree(u,meetings,hierarchy,config,filters):
    by_group,children,totals=group_tree(meetings,hierarchy,int(config['default_association']))
    cards=lambda rows: ''.join(dashboard_card(u,row,config,filters) for row in rows)
    def branches(parent=None):
        result=[]
        for gid in children[parent]:
            group=hierarchy[gid]
            is_open=' open' if group['kind'] in ('federation','association') else ''
            branch_cards=cards(by_group[gid])
            if branch_cards and group['kind']!='term':
                branch_cards='<details class="unassigned"><summary>このグループの会議</summary>'+branch_cards+'</details>'
            result.append(f'<details class="group-branch theme-{e(group["theme"])}" data-group="{gid}"{is_open}>'
                          f'<summary><span class="theme-dot"></span> {e(group["name"])} '
                          f'<span class="muted">{totals[gid]}件</span></summary>{branches(gid)}{branch_cards}</details>')
        return ''.join(result)
    ungrouped=cards(by_group[None])
    if ungrouped:
        ungrouped='<details open><summary>グループ非表示</summary>'+ungrouped+'</details>'
    return ('<div class="tree-actions" hidden><button type="button" class="secondary" data-tree="open">すべて展開</button>'
            '<button type="button" class="secondary" data-tree="close">すべて折りたたむ</button></div>'
            f'<div id="meeting-tree">{branches()}{ungrouped}</div><script src="/static/meeting-dashboard.js" defer></script>')


def calendar_month(raw):
    if raw:
        try:
            parsed=date.fromisoformat(raw+'-01')
            if 1901<=parsed.year<=9998:
                return parsed
        except ValueError:
            pass
    return datetime.now(ZoneInfo(os.getenv('HOA_TIMEZONE','Asia/Tokyo'))).date().replace(day=1)


def render_calendar(meetings, month, filters):
    before=(month-timedelta(days=1)).replace(day=1)
    after=(month+timedelta(days=32)).replace(day=1)
    by_day={}
    for row in sorted(meetings,key=lambda r:(r['start'] or '24:00',r['title'])):
        by_day.setdefault(row['date'],[]).append(row)
    today=datetime.now(ZoneInfo(os.getenv('HOA_TIMEZONE','Asia/Tokyo'))).date()
    names=('日','月','火','水','木','金','土')
    weeks=[]
    for week in Calendar(firstweekday=6).monthdatescalendar(month.year,month.month):
        cells=[]
        for day in week:
            events=[]
            for row in by_day.get(day.isoformat(),[]):
                begin=f'{e(row["start"])}　' if row['start'] else ''
                star='★ ' if row['favorite'] else ''
                events.append(f'<li><a class="calendar-event theme-{e(row["theme"])}" '
                              f'href="/meeting/{row["id"]}" title="{e(row["hierarchy_path"])}">'
                              f'{star}{begin}{e(row["title"])}</a></li>')
            day_class='calendar-outside' if day.month!=month.month else ''
            day_class+=' calendar-today' if day==today else ''
            current=' aria-current="date"' if day==today else ''
            cells.append(f'<td class="{day_class}"><time datetime="{day.isoformat()}"{current}>{day.day}</time>'
                         f'<ul>{"".join(events)}</ul></td>')
        weeks.append('<tr>'+''.join(cells)+'</tr>')
    controls=[]
    for label,value in (('← 前月',before),('今月',today),('翌月 →',after)):
        controls.append(f'<a class="secondary" href="{e(dashboard_url(filters,view="calendar",month=value.strftime("%Y-%m")))}">{label}</a>')
    head=''.join(f'<th scope="col">{name}</th>' for name in names)
    categories=sorted({(row['organization'],row['theme']) for row in meetings if row['organization']})
    legend=''.join(f'<li><span class="theme-dot theme-{e(theme)}"></span> {e(name)}</li>'
                   for name,theme in categories)
    return (f'<div class="calendar-head"><h2>{month.year}年{month.month}月</h2><div class="actions">'
            f'{"".join(controls)}</div></div><div class="tablewrap calendar-wrap"><table class="monthly-calendar" '
            f'aria-label="{month.year}年{month.month}月の会議"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(weeks)}</tbody></table></div><ul class="calendar-legend">{legend}</ul>')


@app.get("/")
@app.get("/calendar")
def home(req: Request):
    u=auth(req)
    filters=dashboard_filters(req)
    if req.url.path=='/calendar':
        filters['view']='calendar'
    with db() as c:
        config=settings(c)
        access=Access(c,u)
        hierarchy=access.groups
        meetings=[visible for row in load_meetings(c,u['id']) if (visible:=redact_meeting(row,access))]
        types=list(c.execute('SELECT name FROM meeting_types ORDER BY name'))
    month=calendar_month(filters.get('month',''))
    view=filters.get('view','tree')
    if view not in ('tree','list','calendar'):
        raise HTTPException(400,'表示形式を選択してください。')
    selected=filters.get('group')
    nav_groups=access.navigation_groups()
    if selected and (not selected.isdecimal() or int(selected) not in nav_groups):
        raise HTTPException(400,'グループを選択してください。')
    show_terms=filters.get('terms')=='1'
    shown={gid for gid in nav_groups if hierarchy[gid]['dashboard_visible'] and
           (show_terms or hierarchy[gid]['kind']!='term')}
    display_hierarchy={gid:{**hierarchy[gid], 'parent_id':next((ancestor for ancestor in
                       access.ancestors(hierarchy[gid]['parent_id']) if ancestor in shown),None)} for gid in shown}
    eligible=set(hierarchy)
    if selected:
        eligible={int(selected)}
        while children:={row['id'] for row in hierarchy.values() if row['parent_id'] in eligible}-eligible:
            eligible.update(children)
    visible=[]
    for row in meetings:
        group=row['scope']
        chain=[gid for gid in access.ancestors(group) if gid in shown]
        row['display_group']=chain[0] if chain else None
        row['hierarchy_path']=' › '.join(hierarchy[gid]['name'] for gid in reversed(chain))
        row['theme']=hierarchy[group]['theme']
        row['organization']=hierarchy[group]['organization']
        if (group not in eligible
            or filters.get('q','').casefold() not in (row['title']+' '+row['hierarchy_path']).casefold()
            or (filters.get('status') and row['status']!=filters['status'])
            or (filters.get('type') and row['meeting_type']!=filters['type'])
            or (filters.get('favorites')=='1' and not row['favorite'])):
            continue
        if view!='calendar':
            row['audio_info']=audio_info(row,DATA)
        visible.append(row)
    if view=='calendar':
        visible=[row for row in visible if row['date'].startswith(month.strftime('%Y-%m'))]
    sort=filters.get('sort','recent')
    sorters={'recent':lambda row:(row['date'],row['start'],row['id']),
             'oldest':lambda row:(row['date'],row['start'],row['id']),
             'updated':lambda row:(row['updated'],row['id']),
             'cost':lambda row:(row['usd'],row['date'],row['id']),
             'audio':lambda row:(row['audio_info'][1] or 0,row['date'],row['id']),
             'title':lambda row:(row['title'],row['date'],row['id'])}
    if view!='calendar':
        visible.sort(key=sorters.get(sort,sorters['recent']),reverse=sort not in ('oldest','title'))
    totals=[('表示中の会議',len(visible)),('処理中・待機',sum(row['status'] in BUSY for row in visible)),
            ('確定提出',sum(row['status']=='submitted' for row in visible)),
            ('推定API費用',display_cost(sum(row['usd'] for row in visible),config))]
    stats='<div class="stats">'+''.join(f'<div class="stat"><span>{label}</span><strong>{value}</strong></div>'
                                      for label,value in totals)+'</div>'
    mode_links=''.join(f'<a class="{"primary" if view==mode else "secondary"}" '
                       f'href="{e(dashboard_url(filters,view=mode))}">{label}</a>'
                       for mode,label in (('tree','階層'),('list','一覧'),('calendar','月間カレンダー')))
    if access.can_create():
        mode_links+='<a class="primary new-meeting" href="/new">＋ 新規会議</a>'
    fields=field('会議名・グループ','q',filters.get('q',''),typ='search')
    options=sorted(((gid,' › '.join(hierarchy[item]['name'] for item in reversed(list(access.ancestors(gid)))
                                  if item in shown)) for gid in shown),key=lambda row:row[1])
    fields+=select_field('グループ','group',options,selected,'すべて')
    fields+=select_field('状態','status',STATES.items(),filters.get('status'),'すべて')
    fields+=select_field('会議タイプ','type',[(name,name) for (name,) in types],filters.get('type'),'すべて')
    current_month=month.strftime('%Y-%m')
    if view=='calendar':
        fields+=field('表示する月','month',current_month,typ='month')
    else:
        fields+=select_field('並べ替え','sort',SORT_LABELS,sort)
        fields+=f'<input type="hidden" name="month" value="{current_month}">'
    checked=' checked' if filters.get('favorites')=='1' else ''
    fields+=f'<label class="check"><input type="checkbox" name="favorites" value="1"{checked}>お気に入りのみ</label>'
    if view=="tree":
        fields+=f'<label class="check"><input type="checkbox" name="terms" value="1"{" checked" if show_terms else ""}>期を表示</label>'
    filter_bar=(f'<form method="get" action="/" class="stack dashboard-filters">'
                f'<input type="hidden" name="view" value="{view}">'
                f'{fields}'
                f'<div class="actions">{button("適用","secondary")}'
                f'<a href="{e(dashboard_url({},view=view,month=current_month))}">絞り込みを解除</a></div></form>')
    if view=='calendar':
        content=render_calendar(visible,month,filters)
    elif not visible:
        content='<p class="empty">条件に一致する会議はありません。</p>'
    elif view=='tree':
        content=render_group_tree(u,visible,display_hierarchy,config,filters)
    else:
        content=''.join(dashboard_card(u,row,config,filters,True) for row in visible)
    note=('<p class="muted dashboard-note">費用は推定額です。OpenAIの議事録生成は入出力トークン、'
          '文字起こしは処理時間で集計します。文字単価は記録済みの費用を処理文字数で割った目安です。</p>'
          f'<p class="muted dashboard-note">{exchange_caption(config)}</p>')
    return page('会議ダッシュボード',stats+f'<div class="dashboard-modes actions">{mode_links}</div>'+
                '<section class="panel dashboard-panel">'+filter_bar+content+note+'</section>',u)


@app.get("/new")
def new_view(req:Request):
    u=auth(req)
    if u["read_only"]:
        raise HTTPException(403,"閲覧専用ユーザーは会議を登録できません。")
    with db() as c:
        access=Access(c,u)
        if not access.can_create():
            raise HTTPException(403,"会議を登録できる所属グループがありません。")
        placement=meeting_placement(c,access=access)
        groups=[row for row in c.execute("SELECT * FROM committees ORDER BY name") if access.rights(row['group_id']).update]
        members=[row for row in c.execute("SELECT m.*,c.name AS committee,c.group_id FROM members m JOIN committees c ON c.id=m.committee_id ORDER BY c.name,m.name")
                 if access.rights(row['group_id']).update]
    opts='<option value="">その他 / 未指定</option>'+''.join(f'<option value="{g["id"]}">{e(g["name"])}</option>' for g in groups)
    checks=''.join(f'<label class="check"><input type="checkbox" name="member" value="{m["id"]}">{e(m["name"])} <small>{e(m["committee"])} {e(m["role"])}</small></label>' for m in members)
    body=field("会議名","title",required=True)+f'<label>委員会・会議体<select name="committee">{opts}</select></label>'
    body+=placement
    body+='<div class="three">'+field("開催日","date",datetime.now(ZoneInfo(os.getenv("HOA_TIMEZONE","Asia/Tokyo"))).date().isoformat(),"date",True)+field("開始","start","","time",True)+field("終了","end","","time",True)+'</div>'
    body+='<h2>出席者</h2><div class="checks">'+(checks or '<p class="muted">委員会・名簿から委員を事前登録できます。</p>')+'</div>'
    body+=area("その他の出席者","attendees",rows=3)+area("オブザーバー（棟・部屋番号等）","observers",rows=2)+area("事前情報・議題・会議メモ","notes",rows=6)+button("会議を登録")
    return page("新規会議",panel("会議情報",post(u,"/new",body)),u)

@app.post("/new")
async def new_meeting(req:Request):
    u,f=await form(req)
    title,dt,start,end=val(f,"title",200),val(f,"date",10),val(f,"start",5),val(f,"end",5)
    date.fromisoformat(dt); clock.fromisoformat(start); clock.fromisoformat(end)
    if not title or start>=end:
        raise HTTPException(400,"会議名と開始・終了時刻を確認してください（同日内）。")
    selected=[int(i) for i in f.getlist("member")]
    cid=int(val(f,"committee")) if val(f,"committee") else None
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        access=Access(c,u)
        group_id,type_id=placement_values(c,f)
        scope=group_id or access.committees.get(cid) or access.default_group
        if not access.rights(scope).update or (cid and cid not in access.committees):
            raise HTTPException(403,"会議を登録できる所属グループを選択してください。")
        if group_id:
            cid=committee_for_group(c,group_id,cid)
        members=[m["name"] for m in c.execute("SELECT id,name,committee_id FROM members")
                 if m["id"] in selected and (access.admin or
                 (m["committee_id"]==cid and access.rights(access.committees.get(cid)).update))]
        attendees="\n".join(members+[val(f,"attendees",10000)]).strip()
        mid=c.execute("INSERT INTO meetings(title,committee_id,date,start,end,attendees,observers,notes,created,updated,group_id,type_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(title,cid,dt,start,end,attendees,val(f,"observers",10000),val(f,"notes",30000),time.time(),time.time(),group_id,type_id)).lastrowid
        add_audit(c,u["username"],"meeting:create",mid)
    return redirect(f"/meeting/{mid}")

def get_meeting(c,mid,user,permission=None):
    m=c.execute("SELECT m.*,c.name AS committee FROM meetings m LEFT JOIN committees c ON c.id=m.committee_id WHERE m.id=?",(mid,)).fetchone()
    if not m:
        raise HTTPException(404,"会議が見つかりません。")
    rights=Access(c,user).meeting(m)
    official=c.execute('SELECT 1 FROM versions WHERE meeting_id=? AND official=1 LIMIT 1',(mid,)).fetchone()
    if not rights.read or not (rights.drafts or official):
        raise HTTPException(404,"会議が見つかりません。")
    if permission and not getattr(rights,permission):
        raise HTTPException(403,"この操作の権限がありません。")
    return m

def ensure_edit(m):
    if m["status"] in BUSY or m["status"]=="submitted":
        raise HTTPException(409,"処理中または正式版のため変更できません。")

async def save_upload(upload,sub,extensions,max_bytes):
    if not isinstance(upload,UploadFile) or not upload.filename:
        raise HTTPException(400,"ファイルを選択してください。")
    suffix=Path(upload.filename).suffix.lower()
    if suffix not in extensions:
        raise HTTPException(400,"対応していないファイル形式です。")
    relative=f"{sub}/{uuid4().hex}{suffix}"
    path=DATA/relative
    try:
        size=0
        with path.open("xb") as out:
            while chunk:=await upload.read(1024*1024):
                size+=len(chunk)
                if size>max_bytes:
                    raise HTTPException(413,"アップロード上限を超えました。")
                out.write(chunk)
        if not size:
            raise HTTPException(400,"空のファイルは登録できません。")
        return relative
    except Exception:
        path.unlink(missing_ok=True); raise

AUDIO_ENGINE="command" if os.getenv("HOA_TRANSCRIBE_COMMAND","").strip() else os.getenv("HOA_AUDIO_PROVIDER","openai")
TEXT_ENGINE=os.getenv("HOA_TEXT_PROVIDER","openai")
CONSENT=('<p class="muted">文字起こし: '+e(AUDIO_ENGINE)+' · 議事録: '+e(TEXT_ENGINE)+'</p>'
         '<label class="check consent"><input type="checkbox" name="consent" value="yes">会議情報・音声・関連資料を設定されたAI処理環境（外部APIまたはローカル）へ送信することを確認しました。</label>')

@app.get("/meeting/{mid}")
def meeting_view(mid:int,req:Request):
    u=auth(req); url=f"/meeting/{mid}"
    with db() as c:
        m=get_meeting(c,mid,u)
        access=Access(c,u)
        rights=access.meeting(m)
        config=settings(c)
        dashboard_row=redact_meeting(load_meetings(c,u["id"],mid)[0],access)
        location=' › '.join(access.groups[gid]['name'] for gid in
                            reversed(list(access.ancestors(access.meeting_group(m))))
                            if access.groups[gid]['dashboard_visible'])
        meeting_type=c.execute("SELECT name FROM meeting_types WHERE id=?",(m["type_id"],)).fetchone()
        placement=meeting_placement(c,m["group_id"],m["type_id"],access)
        source_docs=visible_documents(c,access,mid)
        versions=c.execute("""SELECT * FROM versions WHERE meeting_id=? AND (official=1 OR ?)
                              ORDER BY number DESC""",(mid,rights.drafts)).fetchall()
        v=versions[0] if versions else None
        jobs=c.execute("""SELECT j.*,COALESCE(SUM(u.usd),0) AS usd,COALESCE(SUM(u.input_tokens),0) AS inp,
                          COALESCE(SUM(u.output_tokens),0) AS oup FROM jobs j LEFT JOIN usage u ON u.job_id=j.id
                          WHERE j.meeting_id=? GROUP BY j.id ORDER BY j.id DESC""",(mid,)).fetchall() if rights.update else []
        can_process=may_process(access,m,'initial')
    busy=rights.drafts and m["status"] in BUSY
    locked=m["status"]=="submitted"
    editable=rights.update and not busy and not locked
    body='<a class="muted" href="/">← 会議一覧</a>'
    detail=f'<div class="meta">{e(location or m["committee"] or "その他")}　{e(meeting_type["name"] if meeting_type else "")}　{e(m["date"])}　{e(m["start"])}–{e(m["end"])}</div>'
    if editable:
        detail+='<details><summary>所属・会議タイプ</summary>'+post(u,url+"/placement",placement+button("保存","secondary"))+'</details>'
    if rights.drafts and m["error"]:
        detail+=f'<p class="alert">{e(m["error"])}</p>'
    if source_docs:
        detail+='<ul>'+''.join(f'<li><a href="/knowledge/document/{d["id"]}">{e(d["title"])}</a> · {e(d["kind"])}</li>'
                                  for d in source_docs)+'</ul>'
    if busy:
        detail+=f'<p class="progress">{e(m["progress"])}　自動更新中</p>'
    if editable:
        detail+='<details><summary>出席者・自由メモを編集</summary>'+post(u,url+"/meta",area("出席者","attendees",m["attendees"],3)+area("オブザーバー","observers",m["observers"],2)+area("自由メモ","notes",m["notes"],5)+(area("辞書へ追加（1行1語、または 誤表記 → 正式表記）","learn_terms",rows=3) if u["role"]=="admin" else "")+button("保存","secondary"))+'</details>'
    elif rights.drafts:
        detail+=f'<p>出席者: {e(m["attendees"])}</p><p>オブザーバー: {e(m["observers"])}</p>'
    detail+=favorite_button(u,dashboard_row)+stage_meter(dashboard_row)+meeting_cost(dashboard_row,config)
    detail+=f'<p class="muted">{exchange_caption(config)}</p>'
    body+=panel(e(m["title"])+" "+badge(dashboard_row["status"]),detail)
    audio=""
    if rights.audio and m["audio"]:
        audio_name,audio_size=audio_info(dashboard_row,DATA)
        duration=f' ／ {m["duration"]/60:,.1f} 分' if m['duration'] else ''
        audio+=f'<p>音声登録済み　{e(audio_name)} ／ {size_label(audio_size)}{duration}</p>'
        if audio_size is not None:
            audio+=f'<audio controls preload="none" src="{url}/audio"></audio><p><a href="{url}/audio" download>音声を保存</a></p>'
    elif editable and not (m["audio"] or m["transcript"]):
        audio+=post(u,url+"/audio",'<label>音声ファイル（1会議1ファイル）<input name="audio" type="file" accept="audio/*,.mp4,.m4a" required></label>'+button("音声を登録","secondary"),True)
    if rights.transcript and m["transcript"]:
        audio+=f'<details><summary>文字起こし原文</summary><a href="{url}/transcript">原文をダウンロード</a><pre>{e(m["transcript"])}</pre></details>'
    if editable and not m["audio"] and not m["transcript"] and not v:
        audio+='<details><summary>文字起こし済みの場合（音声なしの試験）</summary>'+post(u,url+"/transcript",area("文字起こし","transcript",rows=8)+button("原文を登録","secondary"))+'</details>'
    if editable and can_process and not v and (m["audio"] or m["transcript"]):
        audio+=post(u,url+"/run",CONSENT+button("AI議事録作成を開始"))
    if audio:
        body+=panel("録音・文字起こし",audio)
    if v:
        heading=f'議事録 v{v["number"]} <span class="exports"><a href="/version/{v["id"]}/md">Markdown</a> · <a href="/version/{v["id"]}/docx">Word</a></span>'
        if not editable:
            editor=f'<pre>{e(v["content"])}</pre>'
            if locked and u["role"]=="admin":
                editor+=post(u,url+"/reopen",field("訂正版の作成理由","reason",required=True)+button("訂正版の作成を開始","secondary"))
        else:
            questions=json.loads(v["questions"])
            editor=f'<input type="hidden" name="version" value="{v["id"]}">'+area("議事録（直接編集可能）","content",v["content"],20)
            editor+=f'<h2>Grill-me <span class="count">{len(questions)}件</span></h2><p class="muted">重要度の高い順に最大10問を表示。回答はAI改訂に反映できます。</p>'
            def question(q,i):
                return f'<div class="question"><span class="priority p{q["priority"]}">{"高" if q["priority"]==1 else "中" if q["priority"]==2 else "低"}</span> <strong>{i+1}. {e(q["question"])}</strong><p class="muted">{e(q["reason"])}</p><small>{e(q["evidence"])}</small>{area("回答（未回答でも可）",f"q{i}",q.get("answer",""),2)}</div>'
            editor+=''.join(question(q,i) for i,q in enumerate(questions[:10]))
            if len(questions)>10:
                editor+=f'<details><summary>残り{len(questions)-10}件</summary>'+''.join(question(q,i) for i,q in enumerate(questions[10:],10))+'</details>'
            editor+=area("追加情報・自由指示（AI改訂に利用）","notes",m["notes"],5)+(area("確実な用語・訂正を辞書へ追加（1行1語、または 誤表記 → 正式表記）","learn_terms",rows=3) if u["role"]=="admin" else "")+CONSENT
            editor+='<div class="actions"><button class="secondary" name="action" value="save">修正版を保存</button>'
            if can_process:
                editor+='<button class="primary" name="action" value="revise">AIで改訂する</button>'
            editor+='</div><hr><label class="check"><input name="confirm" type="checkbox" value="yes">内容を確認し、正式版として提出します</label><button class="submit" name="action" value="submit">正式版を確定・提出</button>'
            editor=post(u,url+"/review",editor)
        body+=panel(heading,editor)
    elif editable:
        body+='<details class="panel"><summary>AIを使わず手動で議事録を作成</summary>'+post(u,url+"/manual",area("議事録","content",rows=10)+button("初版を保存","secondary"))+'</details>'
    body+=panel("バージョン履歴",table(["版","種類","作成者","出力"],[[f'v{x["number"]} {"· 正式" if x["official"] else ""}',e(x["source"]),e(x["author"]),f'<a href="/version/{x["id"]}/md">MD</a> · <a href="/version/{x["id"]}/docx">Word</a>'] for x in versions]))
    if rights.update:
        body+=panel("処理履歴・推定API費用",table(["処理","状態","秒","入力/出力 token",config["currency"]],[[e(x["kind"]),e(x["state"]),str(int((x["finished"] or time.time())-x["started"])) if x["started"] else "—",f'{x["inp"]:,} / {x["oup"]:,}',display_cost(x["usd"],config)] for x in jobs])+'<p class="muted">成功リクエストの推定額。失敗課金・外部リソースの費用を除きます。</p>')
    return page("会議詳細",body,u,busy)

@app.post("/meeting/{mid}/meta")
async def meta(mid:int,req:Request):
    u,f=await form(req)
    with db() as c:
        c.execute("BEGIN IMMEDIATE"); ensure_edit(get_meeting(c,mid,u,"update"))
        c.execute("UPDATE meetings SET attendees=?,observers=?,notes=?,updated=? WHERE id=?",(val(f,"attendees",10000),val(f,"observers",10000),val(f,"notes",30000),time.time(),mid))
        if u["role"]=="admin":
            learn_explicit(c,val(f,"learn_terms",15000))
        add_audit(c,u["username"],"meeting:edit",mid)
    return redirect(f"/meeting/{mid}")

@app.post("/meeting/{mid}/audio")
async def audio_upload(mid:int,req:Request):
    u,f=await form(req)
    with db() as c:
        m=get_meeting(c,mid,u,"update"); ensure_edit(m)
        if m["audio"] or m["transcript"]:
            raise HTTPException(409,"音声または原文は登録済みです。")
    try:
        upload=f.get("audio")
        relative=await save_upload(upload,"audio",AUDIO_EXT,MAX_AUDIO)
        original=Path((upload.filename or "").replace("\\","/")).name[:200]
    finally:
        await f.close()
    try:
        with db() as c:
            c.execute("BEGIN IMMEDIATE"); m=get_meeting(c,mid,u,"update"); ensure_edit(m)
            if m["audio"] or m["transcript"]:
                raise HTTPException(409,"音声または原文は登録済みです。")
            c.execute("UPDATE meetings SET audio=?,audio_name=?,updated=? WHERE id=?",(relative,original,time.time(),mid))
            add_audit(c,u["username"],"audio:upload",mid)
    except Exception:
        (DATA/relative).unlink(missing_ok=True); raise
    return redirect(f"/meeting/{mid}")

@app.get("/meeting/{mid}/audio")
def audio_file(mid:int,req:Request):
    u=auth(req)
    with db() as c:
        m=get_meeting(c,mid,u,"audio")
    path=DATA/m["audio"]
    if not m["audio"] or not path.is_file():
        raise HTTPException(404,"音声がありません。")
    return FileResponse(path,filename=m["audio_name"] or "meeting"+path.suffix,content_disposition_type="inline",media_type={"mp3":"audio/mpeg","wav":"audio/wav","m4a":"audio/mp4","mp4":"video/mp4","flac":"audio/flac","ogg":"audio/ogg","webm":"audio/webm","mpga":"audio/mpeg","mpeg":"audio/mpeg"}.get(path.suffix[1:],"application/octet-stream"))

@app.post("/meeting/{mid}/transcript")
async def transcript_upload(mid:int,req:Request):
    u,f=await form(req); t=val(f,"transcript",240000)
    if not t:
        raise HTTPException(400,"文字起こしを入力してください。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE"); m=get_meeting(c,mid,u,"update"); ensure_edit(m)
        if m["audio"] or m["transcript"]:
            raise HTTPException(409,"原文は登録済みです。")
        c.execute("UPDATE meetings SET transcript=?,updated=? WHERE id=?",(t,time.time(),mid))
        add_audit(c,u["username"],"transcript:manual",mid)
    return redirect(f"/meeting/{mid}")

@app.get("/meeting/{mid}/transcript")
def transcript_download(mid:int,req:Request):
    u=auth(req)
    with db() as c:
        m=get_meeting(c,mid,u,"transcript")
    if not m["transcript"]:
        raise HTTPException(404,"文字起こしがありません。")
    return Response(m["transcript"],media_type="text/plain; charset=utf-8",headers={"Content-Disposition":'attachment; filename="transcript.txt"'})

@app.post("/meeting/{mid}/run")
async def run(mid:int,req:Request):
    u,f=await form(req)
    if val(f,"consent")!="yes":
        raise HTTPException(400,"AI処理環境への送信確認が必要です。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        meeting=get_meeting(c,mid,u,"update")
        if not may_process(Access(c,u),meeting,'initial'):
            raise HTTPException(403,"AI処理に使う音声・文字起こしの閲覧権限が必要です。")
        if current_version(c,mid):
            raise HTTPException(409,"既存の議事録からAI改訂を開始してください。")
        queue(c,mid,"initial",u["username"])
    return redirect(f"/meeting/{mid}")

@app.post("/meeting/{mid}/manual")
async def manual(mid:int,req:Request):
    u,f=await form(req); content=val(f,"content",150000)
    if not content:
        raise HTTPException(400,"議事録を入力してください。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE"); ensure_edit(get_meeting(c,mid,u,"update"))
        if current_version(c,mid):
            raise HTTPException(409,"既に議事録があります。")
        save_version(c,mid,content,[],"手動作成",u["username"])
        c.execute("UPDATE meetings SET status='review',updated=? WHERE id=?",(time.time(),mid))
        add_audit(c,u["username"],"version:manual",mid)
    return redirect(f"/meeting/{mid}")

@app.post("/meeting/{mid}/review")
async def review(mid:int,req:Request):
    u,f=await form(req); action=val(f,"action")
    content,notes=val(f,"content",150000),val(f,"notes",30000)
    if not content or action not in ("save","revise","submit"):
        raise HTTPException(400,"入力と操作を確認してください。")
    if action=="revise" and val(f,"consent")!="yes":
        raise HTTPException(400,"AI処理環境への送信確認が必要です。")
    if action=="submit" and val(f,"confirm")!="yes":
        raise HTTPException(400,"正式版提出の確認が必要です。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        meeting=get_meeting(c,mid,u,"update")
        ensure_edit(meeting)
        if action=="revise" and not may_process(Access(c,u),meeting,'revise'):
            raise HTTPException(403,"AI処理に使う音声・文字起こしの閲覧権限が必要です。")
        v=current_version(c,mid)
        if not v or str(v["id"])!=val(f,"version"):
            raise HTTPException(409,"版が更新されました。再読み込みしてください。")
        questions=json.loads(v["questions"])
        learn_explicit(c,val(f,"learn_terms",15000))
        for i,q in enumerate(questions):
            q["answer"]=val(f,f"q{i}",4000)
        c.execute("UPDATE meetings SET notes=?,updated=? WHERE id=?",(notes,time.time(),mid))
        if action=="submit":
            save_version(c,mid,content,questions,"正式提出",u["username"],official=1)
            c.execute("UPDATE meetings SET status='submitted',updated=? WHERE id=?",(time.time(),mid))
            if u["role"]=="admin":
                confirm_from_official(c,mid,content)
            add_audit(c,u["username"],"version:submit",mid)
        else:
            save_version(c,mid,content,questions,"手動修正",u["username"])
            c.execute("UPDATE meetings SET status='review',updated=? WHERE id=?",(time.time(),mid))
            add_audit(c,u["username"],"version:save",mid)
            if action=="revise":
                queue(c,mid,"revise",u["username"],notes,questions)
    return redirect(f"/meeting/{mid}")

@app.post("/meeting/{mid}/reopen")
async def reopen(mid:int,req:Request):
    u,f=await form(req,True); reason=val(f,"reason",1000)
    if not reason:
        raise HTTPException(400,"訂正理由を入力してください。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE"); m=get_meeting(c,mid,u,"update"); v=current_version(c,mid)
        if m["status"]!="submitted" or not v["official"]:
            raise HTTPException(409,"正式版ではありません。")
        save_version(c,mid,v["content"],json.loads(v["questions"]),"訂正版開始",u["username"])
        c.execute("UPDATE meetings SET status='review',updated=? WHERE id=?",(time.time(),mid))
        add_audit(c,u["username"],"reopen:"+reason,mid)
    return redirect(f"/meeting/{mid}")

@app.get("/version/{vid}/{fmt}")
def version_download(vid:int,fmt:str,req:Request):
    u=auth(req)
    with db() as c:
        v=c.execute("SELECT * FROM versions WHERE id=?",(vid,)).fetchone()
        if not v:
            raise HTTPException(404,"版が見つかりません。")
        m=get_meeting(c,v["meeting_id"],u,None if v["official"] else "drafts")
    name=f'HOA-minutes-{m["date"]}-meeting{m["id"]}-v{v["number"]}'
    if fmt=="md":
        return Response(v["content"],media_type="text/markdown; charset=utf-8",headers={"Content-Disposition":f'attachment; filename="{name}.md"'})
    if fmt=="docx":
        from docx import Document
        d=Document(); d.add_heading(m["title"],0)
        d.add_paragraph(f'{m["date"]} | v{v["number"]} | {"正式版" if v["official"] else "草案"}')
        for line in v["content"].splitlines():
            if line.startswith("#"):
                d.add_heading(line.lstrip("# ").strip(),min(4,max(1,len(line)-len(line.lstrip("#")))))
            elif line.startswith(("- ","* ")):
                d.add_paragraph(line[2:],style="List Bullet")
            elif line.strip():
                d.add_paragraph(line)
        buf=io.BytesIO(); d.save(buf)
        return Response(buf.getvalue(),media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",headers={"Content-Disposition":f'attachment; filename="{name}.docx"'})
    raise HTTPException(404,"対応していない形式です。")

@app.get("/masters")
def masters(req:Request):
    u=auth(req,True)
    with db() as c:
        groups=c.execute("SELECT * FROM committees ORDER BY name").fetchall()
        members=c.execute("SELECT m.*,c.name AS committee FROM members m JOIN committees c ON c.id=m.committee_id ORDER BY c.name,m.name").fetchall()
    body=panel("委員会・会議体",'<div class="chips">'+''.join(f'<span>{e(g["name"])}</span>' for g in groups)+'</div>'+post(u,"/masters/committee",field("委員会名","name",required=True)+button("追加","secondary")))
    opts=''.join(f'<option value="{g["id"]}">{e(g["name"])}</option>' for g in groups)
    body+=panel("委員名簿",post(u,"/masters/member",f'<label>委員会<select name="committee">{opts}</select></label><div class="three">'+field("氏名","name",required=True)+field("役職","role")+field("棟・部屋番号（任意）","unit")+'</div>'+button("委員を追加","secondary"))+table(["氏名","委員会","役職","部屋"],[[e(m[k]) for k in ("name","committee","role","unit")] for m in members]))
    return page("委員会・名簿",body,u)

@app.post("/masters/{kind}")
async def master_add(kind:str,req:Request):
    u,f=await form(req,True); name=val(f,"name",100)
    if not name:
        raise HTTPException(400,"名前を入力してください。")
    with db() as c:
        if kind=="committee":
            association=int(settings(c)["default_association"])
            group=ensure_group(c,association,"organization",name,"board" if name=="理事会" else "standing")
            c.execute("INSERT INTO committees(name,group_id) VALUES(?,?)",(name,group))
        elif kind=="member":
            member=c.execute("INSERT INTO members(committee_id,name,unit,role) VALUES(?,?,?,?)",(int(val(f,"committee")),name,val(f,"unit",50),val(f,"role",100))).lastrowid
            learn_member(c,name,member)
        else:
            raise HTTPException(404,"不明なマスターです。")
        add_audit(c,u["username"],"master:"+kind)
    return redirect("/masters")

@app.get("/knowledge")
def knowledge(req:Request):
    u=auth(req)
    with db() as c:
        access=Access(c,u)
        docs=visible_documents(c,access)
        locations=[(row["id"],row["path"]) for row in access.groups.values() if row["kind"]!="federation"
                   and access.rights(row["id"]).documents and access.rights(row["id"]).update]
        default_association=access.default_group
        words=c.execute("""SELECT d.*,COALESCE(o.source,'手動') AS origin FROM dictionary d
                       LEFT JOIN dictionary_origins o ON d.term=o.term ORDER BY d.term""").fetchall() if access.admin else []
        candidates=c.execute("""SELECT k.*,COUNT(DISTINCT e.meeting_id) AS meetings,
                          COUNT(DISTINCT CASE WHEN e.confirmed=1 THEN e.meeting_id END) AS confirmed
                          FROM dictionary_candidates k LEFT JOIN dictionary_evidence e ON k.id=e.candidate_id
                          WHERE k.state='pending' GROUP BY k.id ORDER BY confirmed DESC,meetings DESC,k.id DESC""").fetchall() if access.admin else []
    q=req.query_params.get("q","").strip()[:100]
    if q:
        words=[w for w in words if q.lower() in " ".join(w[k] for k in ("term","reading","category","note")).lower()]
    upload=''
    if locations:
        upload=post(u,"/knowledge/document",field("資料名","title",required=True)+
                    select_field("所属","group_id",locations,default_association)+
                    select_field("閲覧範囲","visibility",[("draft","作成途中の閲覧権限がある人"),("shared","資料閲覧権限がある人")])+
                    '<label>種類<select name="kind"><option>管理規約</option><option>細則</option><option>過去議事録</option><option>その他参考資料</option></select></label>'
                    '<label>ファイル<input type="file" name="file" accept=".pdf,.docx,.txt,.md" required></label>'+
                    button("資料を登録","secondary"),True)
    document_rows=[]
    for d in docs:
        visibility='作成途中' if d['visibility']=='draft' else '共有'
        control=''
        if access.admin:
            control='<details><summary>閲覧範囲</summary>'+post(u,f'/knowledge/document/{d["id"]}/visibility',
                        select_field('閲覧範囲','visibility',[('draft','作成途中'),('shared','資料閲覧権限がある人')],
                                     d['visibility'])+button('保存','secondary'))+'</details>'
        document_rows.append([f'<a href="/knowledge/document/{d["id"]}">{e(d["title"])}</a>',
                              e(d['association']),e(d['kind']),visibility,f'{d["chars"]:,}',control])
    body=panel("規約・細則・参考資料",upload+table(["資料名","組合","種類","閲覧範囲","抽出文字数","操作"],document_rows))
    if not access.admin:
        return page("規約・資料",body,u)
    add=post(u,"/knowledge/dictionary",'<div class="three">'+field("登録用語","term",required=True)+field("読み方","reading")+field("分類","category")+'</div>'+field("備考・誤変換候補","note")+button("用語を登録・更新","secondary"))
    io_forms='<a class="secondary" href="/knowledge/dictionary.csv">辞書CSVダウンロード</a>'+post(u,"/knowledge/dictionary/import",'<label>CSV一括アップロード（UTF-8）<input type="file" name="file" accept=".csv,text/csv" required></label><p class="muted">同じ用語は上書き、新規用語は追記します。先にCSVをダウンロードしてバックアップできます。</p><label class="check"><input type="checkbox" name="confirm" value="yes">内容を確認し、辞書を一括更新します。</label>'+button("CSVを取り込む","secondary"),True)
    search=f'<form method="get" action="/knowledge" class="stack">{field("用語検索","q",q)}{button("検索","secondary")}</form>'
    rows=[[e(w[k]) for k in ("term","reading","category","note","origin")]+[f'<a href="/knowledge/dictionary/{w["id"]}/edit">編集</a> · '+post(u,f'/knowledge/dictionary/{w["id"]}/delete',button("削除","textbutton"))] for w in words]
    body+=panel(f'用語辞書 <span class="count">{len(words)}件</span>','<p class="muted">名簿・明示的な訂正・正式議事録から成長する辞書。AIだけの推測は候補に保留します。</p>'+add+'<details><summary>CSVインポート・エクスポート</summary>'+io_forms+'</details>'+search+table(["用語","読み方","分類","備考","登録元","操作"],rows))
    cards=""
    for k in candidates:
        cards+=f'<div class="question"><strong>{e(k["term"])}</strong><p class="muted">登場会議 {k["meetings"]}件 · 人間が確定した議事録 {k["confirmed"]}件</p><p>{e(k["note"])}</p><a href="/knowledge/candidate/{k["id"]}">根拠・編集・承認</a></div>'
    body+=panel(f'AI学習候補 <span class="count">{len(candidates)}件</span>','<p class="muted">2つの異なる正式議事録に根拠がある候補は正式表記だけ自動登録されます。読み・意味は承認時に確認できます。</p>'+(cards or '<p>未確認の候補はありません。</p>'))
    return page("規約・資料・辞書",body,u)

@app.post("/knowledge/dictionary")
async def dictionary(req:Request):
    u,f=await form(req,True)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        save_active(c,val(f,"term",100),val(f,"reading",100),val(f,"category",100),val(f,"note",500))
        add_audit(c,u["username"],"dictionary:upsert")
    return redirect("/knowledge")

@app.get("/knowledge/dictionary.csv")
def dictionary_csv(req:Request):
    auth(req,True)
    with db() as c:
        rows=c.execute("SELECT term,reading,category,note FROM dictionary ORDER BY term").fetchall()
    return Response(export_csv(rows),media_type="text/csv; charset=utf-8",headers={"Content-Disposition":'attachment; filename="hoa-dictionary.csv"'})

@app.post("/knowledge/dictionary/import")
async def dictionary_import(req:Request):
    u,f=await form(req,True)
    try:
        if val(f,"confirm")!="yes":
            raise HTTPException(400,"一括更新の確認が必要です。")
        upload=f.get("file")
        if not isinstance(upload,UploadFile) or not upload.filename.lower().endswith(".csv"):
            raise HTTPException(400,"CSVファイルを選択してください。")
        raw=await upload.read(4*1024**2+1)
        if len(raw)>4*1024**2:
            raise HTTPException(413,"CSVは4MBまでです。")
        rows=parse_csv(raw)
    finally:
        await f.close()
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        for row in rows:
            save_active(c,*row,source="CSV")
        add_audit(c,u["username"],"dictionary:import:"+str(len(rows)))
    return redirect("/knowledge")

@app.get("/knowledge/dictionary/{wid}/edit")
def dictionary_edit(wid:int,req:Request):
    u=auth(req,True)
    with db() as c:
        w=c.execute("SELECT * FROM dictionary WHERE id=?",(wid,)).fetchone()
    if not w:
        raise HTTPException(404,"用語が見つかりません。")
    body=field("用語","term",w["term"],required=True)+field("読み方","reading",w["reading"])+field("分類","category",w["category"])+field("備考","note",w["note"])+button("変更を保存")
    return page("辞書を編集",panel("登録内容",post(u,f"/knowledge/dictionary/{wid}/edit",body)),u)

@app.post("/knowledge/dictionary/{wid}/edit")
async def dictionary_edit_save(wid:int,req:Request):
    u,f=await form(req,True)
    term=clean_term(val(f,"term",100))
    if not term:
        raise HTTPException(400,"有効な用語を入力してください。")
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        old=c.execute("SELECT * FROM dictionary WHERE id=?",(wid,)).fetchone()
        if not old:
            raise HTTPException(404,"用語が見つかりません。")
        if term!=old["term"]:
            if c.execute("SELECT 1 FROM dictionary WHERE term=?",(term,)).fetchone():
                raise HTTPException(409,"同じ用語が既に登録されています。")
            remove_active(c,old["term"])
        save_active(c,term,val(f,"reading",100),val(f,"category",100),val(f,"note",500),source="手動編集")
        add_audit(c,u["username"],"dictionary:edit")
    return redirect("/knowledge")

@app.post("/knowledge/dictionary/{wid}/delete")
async def dictionary_delete(wid:int,req:Request):
    u,f=await form(req,True)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT term FROM dictionary WHERE id=?",(wid,)).fetchone()
        if row:
            remove_active(c,row["term"])
        add_audit(c,u["username"],"dictionary:delete")
    return redirect("/knowledge")

@app.get("/knowledge/candidate/{kid}")
def candidate_view(kid:int,req:Request):
    u=auth(req,True)
    with db() as c:
        k=c.execute("SELECT * FROM dictionary_candidates WHERE id=?",(kid,)).fetchone()
        evidence=c.execute("""SELECT e.*,m.title FROM dictionary_evidence e JOIN meetings m ON m.id=e.meeting_id
                              WHERE candidate_id=? ORDER BY e.created DESC""",(kid,)).fetchall()
    if not k or k["state"]!="pending":
        raise HTTPException(404,"未承認の候補が見つかりません。")
    evidence_rows=[[f'<a href="/meeting/{r["meeting_id"]}">{e(r["title"])}</a>',e(r["source"]),e(r["evidence"]),"確認済" if r["confirmed"] else "未確認"] for r in evidence]
    inputs=field("正式表記","term",k["term"],required=True)+field("読み方（確認できた場合のみ）","reading",k["reading"])+field("分類","category",k["category"])+field("備考（確認済み情報）","note",k["note"])+button("候補を承認・登録")
    body=panel("根拠",table(["会議","入力元","引用","確定状態"],evidence_rows))+panel("候補を確認",post(u,f"/knowledge/candidate/{kid}/approve",inputs)+post(u,f"/knowledge/candidate/{kid}/reject",button("候補を却下","secondary")))
    return page("辞書学習候補",body,u)

@app.post("/knowledge/candidate/{kid}/{action}")
async def candidate_action(kid:int,action:str,req:Request):
    u,f=await form(req,True)
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        k=c.execute("SELECT * FROM dictionary_candidates WHERE id=?",(kid,)).fetchone()
        if not k or k["state"]!="pending":
            raise HTTPException(409,"候補の状態が更新されています。")
        if action=="reject":
            c.execute("UPDATE dictionary_candidates SET state='rejected' WHERE id=?",(kid,))
        elif action=="approve":
            term=clean_term(val(f,"term",100))
            if not term:
                raise HTTPException(400,"有効な用語を入力してください。")
            if c.execute("SELECT 1 FROM dictionary WHERE term=?",(term,)).fetchone():
                raise HTTPException(409,"辞書に既に登録されているため、既存用語を直接修正してください。")
            save_active(c,term,val(f,"reading",100),val(f,"category",100),val(f,"note",500),source="AI候補を承認")
            c.execute("UPDATE dictionary_candidates SET state=? WHERE id=?",("approved" if term==k["term"] else "rejected",kid))
        else:
            raise HTTPException(404,"不明な操作です。")
        add_audit(c,u["username"],"dictionary:candidate:"+action)
    return redirect("/knowledge")

@app.post("/knowledge/document")
async def document(req:Request):
    u,f=await form(req); title=val(f,"title",200); kind=val(f,"kind",100); upload=f.get("file")
    if not title:
        raise HTTPException(400,"資料名を入力してください。")
    try:
        relative=await save_upload(upload,"documents",{".pdf",".docx",".txt",".md"},20*1024**2)
        original=Path(upload.filename).name[:200]
    finally:
        await f.close()
    try:
        content=extract_document(DATA/relative)
        if not content.strip():
            raise HTTPException(400,"文字を抽出できませんでした。OCR済みの文書を使用してください。")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            access=Access(c,u)
            group=int(val(f,"group_id") or val(f,"association_id") or access.default_group)
            association=access.groups.get(group,{}).get("association_id")
            rights=access.rights(group)
            visibility=val(f,"visibility") or ("shared" if access.admin else "draft")
            if not association or not rights.documents or not rights.update:
                raise HTTPException(403,"資料を登録できる所属を選択してください。")
            if visibility not in ("draft","shared"):
                raise HTTPException(400,"資料の閲覧範囲を選択してください。")
            c.execute("""INSERT INTO documents(title,kind,filename,path,content,created,association_id,group_id,visibility)
                         VALUES(?,?,?,?,?,?,?,?,?)""",(title,kind,original,relative,content,time.time(),association,group,visibility))
            add_audit(c,u["username"],"document:upload")
    except HTTPException:
        (DATA/relative).unlink(missing_ok=True); raise
    except Exception:
        (DATA/relative).unlink(missing_ok=True)
        raise HTTPException(400,"文書を解析できませんでした。形式と内容を確認してください。")
    return redirect("/knowledge")

@app.get("/knowledge/document/{did}")
def document_file(did:int,req:Request):
    u=auth(req)
    with db() as c:
        access=Access(c,u)
        d=c.execute("SELECT id,filename,path,group_id,association_id,meeting_id,visibility FROM documents WHERE id=?",(did,)).fetchone()
        if not d:
            raise HTTPException(404,"資料が見つかりません。")
        meeting=c.execute('SELECT id,group_id,committee_id FROM meetings WHERE id=?',
                          (d['meeting_id'],)).fetchone()
        official=c.execute('SELECT 1 FROM versions WHERE meeting_id=? AND official=1 LIMIT 1',
                           (d['meeting_id'],)).fetchone()
        if not access.document(d,meeting,bool(official)):
            raise HTTPException(404,"資料が見つかりません。")
    return FileResponse(DATA/d["path"],filename=d["filename"])


@app.post('/knowledge/document/{did}/visibility')
async def change_document_visibility(did: int, req: Request):
    u,f=await form(req,True)
    visibility=val(f,'visibility')
    if visibility not in ('shared','draft'):
        raise HTTPException(400,'資料の閲覧範囲を選択してください。')
    with db() as c:
        if not c.execute('UPDATE documents SET visibility=? WHERE id=?',(visibility,did)).rowcount:
            raise HTTPException(404,'資料が見つかりません。')
        add_audit(c,u['username'],'document:visibility')
    return redirect('/knowledge')


def select_field(label, name, options, selected=None, empty=None):
    entries = ([('', empty)] if empty is not None else []) + list(options)
    choices = ''.join(f'<option value="{e(key)}"{" selected" if str(key)==str(selected) else ""}>{e(text)}</option>'
                      for key,text in entries)
    return f'<label>{e(label)}<select name="{e(name)}">{choices}</select></label>'


def meeting_placement(c, group_id=None, type_id=None, access=None):
    groups=paths(c)
    options=[row for row in groups.values()
             if row['kind']!='federation' and (access is None or access.rights(row['id']).update)]
    locations=sorted(((row['id'],row['path']) for row in options if row['kind']!='term'),key=lambda row:row[1])
    terms=sorted(((row['id'],row['path']) for row in options if row['kind']=='term'),key=lambda row:row[1])
    selected=groups.get(group_id)
    term=group_id if selected and selected['kind']=='term' else None
    location=selected['parent_id'] if term else group_id
    types=list(c.execute('SELECT id,name FROM meeting_types ORDER BY id'))
    stage=''
    if terms:
        stage=(f'<details{" open" if term else ""}><summary>期を指定（任意）</summary>'+
               select_field('期','term_id',terms,term,'未指定')+'</details>')
    return (select_field('所属','group_id',locations,location,'未指定')+stage+
            select_field('会議タイプ','type_id',types,type_id,'未指定'))


def placement_values(c, form_data):
    group_id=int(val(form_data,'group_id')) if val(form_data,'group_id') else None
    term_id=int(val(form_data,'term_id')) if val(form_data,'term_id') else None
    type_id=int(val(form_data,'type_id')) if val(form_data,'type_id') else None
    if group_id and not c.execute("SELECT 1 FROM groups WHERE id=? AND kind!='federation'",(group_id,)).fetchone():
        raise HTTPException(400,'所属を選択してください。')
    if term_id:
        term=c.execute("SELECT parent_id FROM groups WHERE id=? AND kind='term'",(term_id,)).fetchone()
        if not term or (group_id and term['parent_id']!=group_id):
            raise HTTPException(400,'所属と期の組み合わせを確認してください。')
        group_id=term_id
    if type_id and not c.execute('SELECT 1 FROM meeting_types WHERE id=?',(type_id,)).fetchone():
        raise HTTPException(400,'会議タイプを選択してください。')
    return group_id,type_id


def committee_for_group(c, group_id, current):
    hierarchy=paths(c)
    group=hierarchy[group_id]
    while group['kind'] not in ('association','organization'):
        group=hierarchy[group['parent_id']]
    if group['kind']=='association':
        return None
    if current and c.execute('SELECT 1 FROM committees WHERE id=? AND group_id=?',
                             (current,group['id'])).fetchone():
        return current
    row=c.execute('SELECT id FROM committees WHERE group_id=? ORDER BY id', (group['id'],)).fetchone()
    return row['id'] if row else None


@app.post('/meeting/{mid}/placement')
async def change_placement(mid: int, req: Request):
    u,f=await form(req)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        meeting=get_meeting(c,mid,u,"update")
        ensure_edit(meeting)
        access=Access(c,u)
        group_id,type_id=placement_values(c,f)
        old=access.meeting_group(meeting)
        committee=committee_for_group(c,group_id,meeting['committee_id']) if group_id else meeting['committee_id']
        destination=group_id or access.committees.get(committee) or access.default_group
        if (not access.rights(destination).update or
            access.groups[old]['association_id']!=access.groups[destination]['association_id']):
            raise HTTPException(403,'所属変更先の更新権限を確認してください。')
        if destination!=old and (not access.admin or c.execute(
                'SELECT 1 FROM versions WHERE meeting_id=? AND official=1 LIMIT 1',(mid,)).fetchone()):
            raise HTTPException(409,'所属の移動は確定前に管理者が行ってください。')
        c.execute('UPDATE meetings SET group_id=?,type_id=?,committee_id=?,updated=? WHERE id=?',
                  (group_id,type_id,committee,time.time(),mid))
        add_audit(c,u['username'],'meeting:placement',mid)
    return redirect(f'/meeting/{mid}')


@app.get('/settings')
def site_settings(req: Request):
    u=auth(req,True)
    with db() as c:
        config=settings(c)
    fields=select_field('表示通貨','currency',[('JPY','日本円 (JPY)'),('USD','US dollar (USD)')],config['currency'])
    fields+=select_field("換算レート","fx_mode",[("auto","ECB公表値を自動取得"),("manual","手動設定")],config["fx_mode"])
    fields+=field("手動・予備レート（1 USD あたりの円）","yen_per_usd",config["yen_per_usd"],required=True)
    fields+=f'<p class="muted">{exchange_caption(config)}</p>'
    fields+=select_field('ナビゲーション・AI議事録の言語','language',
                         [('ja','日本語'),('en','English')],config['language'])
    fields+='<p class="muted">API使用量はUSDで記録し、表示時に設定レートで換算します。</p>'
    return page('全体設定',panel('表示と議事録',post(u,'/settings',fields+button('保存'))),u)


@app.post('/settings')
async def update_settings(req: Request):
    u,f=await form(req,True)
    currency,language=val(f,'currency'),val(f,'language')
    rate=float(val(f,'yen_per_usd'))
    fx_mode=val(f,'fx_mode') or 'auto'
    if currency not in ('JPY','USD') or language not in ('ja','en') or fx_mode not in ('auto','manual') or not 0<rate<100000:
        raise HTTPException(400,'通貨・言語・換算レートを確認してください。')
    with db() as c:
        c.executemany('UPDATE settings SET value=? WHERE key=?',
                      [(currency,'currency'),(language,'language'),(str(rate),'yen_per_usd'),(fx_mode,'fx_mode')])
        add_audit(c,u['username'],'settings:update')
    return redirect('/settings')


@app.get('/groups')
def group_admin(req: Request):
    u=auth(req,True)
    with db() as c:
        hierarchy=paths(c)
        types=c.execute('SELECT * FROM meeting_types ORDER BY id').fetchall()
    parent_options=sorted(((row['id'],row['path']) for row in hierarchy.values() if row['kind']!='term'),
                          key=lambda row:row[1])
    create=(field('名称','name',required=True)+select_field('階層','kind',KINDS.items())+
            select_field('親グループ','parent',parent_options,empty='なし（連合）')+
            select_field('組織タイプ','org_type',ORG_TYPES.items(),empty='組織の場合に選択')+
            select_field('テーマ色（組織）','color',COLORS.items(),'slate'))
    body=panel('グループを追加',post(u,'/groups',create+button('追加')))
    rows=[]
    for row in sorted(hierarchy.values(),key=lambda value:value['path']):
        parents=[(gid,label) for gid,label in parent_options if hierarchy[gid]['kind'] in PARENTS[row['kind']]]
        edit=field('名称','name',row['name'],required=True)
        if row['kind']!='federation':
            edit+=select_field('親グループ','parent',parents,row['parent_id'])
        if row['kind']=='organization':
            edit+=select_field('組織タイプ','org_type',ORG_TYPES.items(),row['org_type'])
            edit+=select_field('テーマ色','color',COLORS.items(),row['color'])
        edit+=select_field('ダッシュボード表示','dashboard_visible',[(1,'表示'),(0,'非表示')],row['dashboard_visible'])
        action=f'/groups/{row["id"]}'
        controls='<details><summary>編集</summary>'+post(u,action,edit+button('保存'))+'</details>'
        controls+=post(u,action+'/delete',button('削除','textbutton'))
        rows.append([f'<span class="theme-dot theme-{e(row["theme"])}"></span> '+e(row['path']),e(KINDS[row['kind']]),e(ORG_TYPES.get(row['org_type'],'')),
                     '表示' if row['dashboard_visible'] else '非表示',controls])
    body+=panel('グループ一覧',table(['所属','階層','組織タイプ','ダッシュボード','操作'],rows))
    type_rows=[]
    for item in types:
        url=f'/meeting-types/{item["id"]}'
        type_rows.append([post(u,url,field('名称','name',item['name'],required=True)+button('保存','secondary')),
                          post(u,url+'/delete',button('削除','textbutton'))])
    body+=panel('会議タイプ',post(u,'/meeting-types',field('名称','name',required=True)+button('追加'))+
                table(['登録済み','操作'],type_rows))
    return page('グループ・会議タイプ',body,u)


@app.post('/groups')
@app.post('/groups/{gid}')
async def update_group(req: Request, gid: int | None=None):
    u,f=await form(req,True)
    parent=int(val(f,'parent')) if val(f,'parent') else None
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        old=c.execute('SELECT * FROM groups WHERE id=?',(gid,)).fetchone() if gid is not None else None
        if gid is not None and not old:
            raise HTTPException(404,'グループが見つかりません。')
        kind=old['kind'] if old else val(f,'kind')
        if old and old['parent_id']!=parent:
            hierarchy=paths(c)
            old_association=hierarchy[gid]['association_id']
            new_association=hierarchy.get(parent,{}).get('association_id')
            if kind not in ('association','federation') and old_association!=new_association:
                raise HTTPException(409,'組合をまたぐグループの移動はできません。')
        group=write_group(c,gid,parent,kind,val(f,'name',200),val(f,'org_type'),
                          (val(f,'color') or None) if kind=='organization' else None)
        visibility=val(f,'dashboard_visible')
        if visibility in ('0','1'):
            c.execute('UPDATE groups SET dashboard_visible=? WHERE id=?',(int(visibility),group))
        add_audit(c,u['username'],'group:update' if old else 'group:create')
    return redirect('/groups')


@app.post('/groups/{gid}/delete')
async def delete_group(gid: int, req: Request):
    u,_=await form(req,True)
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if gid==int(settings(c)['default_association']):
            raise HTTPException(409,'既定の組合は削除できません。')
        if not c.execute('DELETE FROM groups WHERE id=?',(gid,)).rowcount:
            raise HTTPException(404,'グループが見つかりません。')
        add_audit(c,u['username'],'group:delete')
    return redirect('/groups')


@app.post('/meeting-types')
@app.post('/meeting-types/{type_id}')
async def save_meeting_type(req: Request, type_id: int | None=None):
    u,f=await form(req,True)
    name=val(f,'name',100)
    if not name:
        raise HTTPException(400,'会議タイプの名称を入力してください。')
    with db() as c:
        if type_id is None:
            c.execute('INSERT INTO meeting_types(name) VALUES (?)',(name,))
        elif not c.execute('UPDATE meeting_types SET name=? WHERE id=?',(name,type_id)).rowcount:
            raise HTTPException(404,'会議タイプが見つかりません。')
        add_audit(c,u['username'],'meeting_type:save')
    return redirect('/groups')


@app.post('/meeting-types/{type_id}/delete')
async def delete_meeting_type(type_id: int, req: Request):
    u,_=await form(req,True)
    with db() as c:
        if not c.execute('DELETE FROM meeting_types WHERE id=?',(type_id,)).rowcount:
            raise HTTPException(404,'会議タイプが見つかりません。')
        add_audit(c,u['username'],'meeting_type:delete')
    return redirect('/groups')


USER_ROLES = [('viewer','閲覧者'),('editor','編集者'),('admin','管理者')]


@app.get('/users')
def users(req: Request):
    u=auth(req,True)
    with db() as c:
        accounts=c.execute('SELECT id,username,role,active,read_only FROM users ORDER BY id').fetchall()
    fields=(field('ユーザー名','username',required=True)+
            field('初期パスワード（12文字以上）','password',typ='password',required=True)+
            select_field('権限','role',USER_ROLES,'editor'))
    body=panel('ユーザー登録',post(u,'/users',fields+button('ユーザー追加')))
    rows=[]
    for x in accounts:
        role='viewer' if x['read_only'] else x['role']
        url=f'/users/{x["id"]}'
        edit=(field('ユーザー名','username',x['username'],required=True)+
              field('新しいパスワード（変更する場合のみ）','password',typ='password')+
              select_field('権限','role',USER_ROLES,role)+
              select_field('状態','active',[(1,'有効'),(0,'停止')],x['active']))
        controls='<details><summary>編集</summary>'+post(u,url,edit+button('保存'))+'</details>'
        if x['role']!='admin':
            controls+=f'<a href="{url}/access">所属・アクセス権</a>'
        if x['id']!=u['id']:
            controls+=post(u,url+'/delete',button('削除','textbutton'))
        rows.append([e(x['username']),e(dict(USER_ROLES)[role]),'有効' if x['active'] else '停止',controls])
    return page('ユーザー管理',body+panel('登録済みユーザー',table(['ユーザー','権限','状態','操作'],rows)),u)


@app.post('/users')
@app.post('/users/{uid}')
async def save_user(req: Request, uid: int | None=None):
    u,f=await form(req,True)
    username,password,role=val(f,'username',100),val(f,'password',300),val(f,'role')
    active=val(f,'active') if uid is not None else '1'
    if (not username or role not in dict(USER_ROLES) or active not in ('0','1') or
        ((uid is None or password) and len(password)<12)):
        raise HTTPException(400,'ユーザー名、権限、状態、12文字以上のパスワードを確認してください。')
    if uid==u['id'] and (role!='admin' or active!='1'):
        raise HTTPException(409,'自分の管理者権限や状態は変更できません。')
    read_only=int(role=='viewer')
    role='editor' if read_only else role
    hashed=hash_password(password) if password else None
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        if uid is None:
            c.execute('INSERT INTO users(username,password,role,read_only) VALUES (?,?,?,?)',
                      (username,hashed,role,read_only))
        else:
            if not c.execute('UPDATE users SET username=?,role=?,read_only=?,active=?,password=COALESCE(?,password) WHERE id=?',
                             (username,role,read_only,int(active),hashed,uid)).rowcount:
                raise HTTPException(404,'ユーザーが見つかりません。')
            if uid!=u['id'] or hashed:
                c.execute('DELETE FROM sessions WHERE user_id=?',(uid,))
        add_audit(c,u['username'],'user:save')
    return redirect('/users')


@app.post('/users/{uid}/delete')
async def delete_user(uid: int, req: Request):
    u,_=await form(req,True)
    if uid==u['id']:
        raise HTTPException(409,'自分のアカウントは削除できません。')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('DELETE FROM sessions WHERE user_id=?',(uid,))
        if not c.execute('DELETE FROM users WHERE id=?',(uid,)).rowcount:
            raise HTTPException(404,'ユーザーが見つかりません。')
        add_audit(c,u['username'],'user:delete')
    return redirect('/users')


GROUP_MODES = [('read','閲覧のみ'),('update','閲覧・更新'),('deny','アクセスなし')]
GROUP_ASSETS = [('drafts','作成途中の議事録・資料'),('transcript','文字起こし'),('audio','音声'),('documents','登録資料・添付')]


@app.get('/users/{uid}/access')
def user_access(uid: int, req: Request):
    u=auth(req,True)
    with db() as c:
        account=c.execute('SELECT username,role,read_only FROM users WHERE id=?',(uid,)).fetchone()
        hierarchy=paths(c)
        grants=c.execute('SELECT * FROM group_access WHERE user_id=? ORDER BY group_id',(uid,)).fetchall()
    if not account or account['role']=='admin':
        raise HTTPException(404,'所属設定の対象ユーザーが見つかりません。')
    options=sorted(((gid,row['path']) for gid,row in hierarchy.items() if row['kind']!='federation'),
                   key=lambda item:item[1])
    url=f'/users/{uid}/access'
    rows=[]
    for grant in grants:
        flags='、'.join(label for key,label in GROUP_ASSETS if grant[key])
        remove=post(u,f'{url}/{grant["group_id"]}/delete',button('割り当て解除','textbutton'))
        rows.append([e(hierarchy[grant['group_id']]['path']),e(dict(GROUP_MODES)[grant['mode']]),e(flags),remove])
    entry=select_field('所属グループ','group_id',options,empty='グループを選択')
    entry+=select_field('操作範囲','mode',GROUP_MODES)
    entry+=''.join(f'<label class="check"><input type="checkbox" name="{key}" value="1">{label}</label>'
                   for key,label in GROUP_ASSETS)
    note=('<p class="muted">既定はアクセスなしです。最も近いグループの設定を下位に適用します。'
          '閲覧許可には正式議事録が含まれます。更新を許可すると作成途中の議事録も閲覧できます。'
          '作成途中の登録資料には登録資料の閲覧権限も必要です。</p>')
    if account['read_only']:
        note+='<p class="muted">このアカウントに設定した閲覧者ロールが、グループ設定より優先されます。</p>'
    body=panel('所属グループの追加・変更',note+post(u,url,entry+button('保存')))
    body+=panel('割り当て済み',table(['グループ','操作範囲','追加の閲覧権限','操作'],rows))
    return page('所属・アクセス権 · '+account['username'],body,u)


@app.post('/users/{uid}/access')
async def update_user_access(uid: int, req: Request):
    u,f=await form(req,True)
    group=int(val(f,'group_id'))
    mode=val(f,'mode')
    if mode not in dict(GROUP_MODES):
        raise HTTPException(400,'操作範囲を選択してください。')
    flags=[int(mode!='deny' and val(f,key)=='1') for key,_ in GROUP_ASSETS]
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        account=c.execute("SELECT role FROM users WHERE id=?",(uid,)).fetchone()
        if not account or account['role']=='admin':
            raise HTTPException(404,'所属設定の対象ユーザーが見つかりません。')
        if not c.execute("SELECT 1 FROM groups WHERE id=? AND kind!='federation'",(group,)).fetchone():
            raise HTTPException(400,'所属グループを選択してください。')
        c.execute("""INSERT INTO group_access(user_id,group_id,mode,drafts,transcript,audio,documents)
                     VALUES (?,?,?,?,?,?,?)
                     ON CONFLICT(user_id,group_id) DO UPDATE SET mode=excluded.mode,drafts=excluded.drafts,
                     transcript=excluded.transcript,audio=excluded.audio,documents=excluded.documents""",
                  (uid,group,mode,*flags))
        add_audit(c,u['username'],f'user:access:{uid}:{group}:{mode}')
    return redirect(f'/users/{uid}/access')


@app.post('/users/{uid}/access/{group}/delete')
async def delete_user_access(uid: int, group: int, req: Request):
    u,_=await form(req,True)
    with db() as c:
        c.execute('DELETE FROM group_access WHERE user_id=? AND group_id=?',(uid,group))
        add_audit(c,u['username'],f'user:access:remove:{uid}:{group}')
    return redirect(f'/users/{uid}/access')


def inquiry_page(u, associations, question='', association=None, answers=None):
    fields=select_field('対象の組合','association_id',associations,association,'閲覧できる組合すべて')
    fields+=area('質問','question',question,4)
    note='<p class="muted">閲覧できる登録資料と議事録から、質問に関連する記載を出典付きで探します。</p>'
    body=panel('質問する',note+post(u,'/inquiry',fields+button('資料から回答を探す')))
    if answers is not None:
        if answers:
            results=''.join(f'<article class="question"><a href="{e(row["href"])}">{e(row["title"])}</a>'
                            f'<small>{e(row["label"])}</small><p>{e(row["text"])}</p></article>' for row in answers)
        else:
            results='<p>閲覧できる資料から、質問に答えられる記載を確認できませんでした。</p>'
        body+=panel('資料に基づく回答',f'<div class="inquiry-results">{results}</div>')
    return page('問い合わせ',body,u)


def inquiry_associations(access):
    return sorted(((gid,access.groups[gid]['name']) for gid in access.navigation_groups()
                   if access.groups[gid]['kind']=='association'),key=lambda value:value[1])


@app.get('/inquiry')
def show_inquiry(req: Request):
    u=auth(req)
    with db() as c:
        associations=inquiry_associations(Access(c,u))
    return inquiry_page(u,associations)


@app.post('/inquiry')
async def ask_inquiry(req: Request):
    u,f=await form(req,personal=True)
    question=val(f,'question',600)
    if not question:
        raise HTTPException(400,'質問を入力してください。')
    association=int(val(f,'association_id')) if val(f,'association_id') else None
    associations,answers=await run_in_threadpool(search_inquiry,u,question,association)
    return inquiry_page(u,associations,question,association,answers)


def search_inquiry(u,question,association):
    with db() as c:
        c.execute('BEGIN')
        access=Access(c,u)
        associations=inquiry_associations(access)
        if association and association not in dict(associations):
            raise HTTPException(404,'対象の組合が見つかりません。')
        return associations,find_answers(c,access,question,association)
