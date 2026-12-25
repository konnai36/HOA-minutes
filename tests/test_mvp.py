"""Synthetic, network-free integration tests. No real HOA data and no external charges."""
import os
import json
import sqlite3
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import BytesIO

TMP=tempfile.TemporaryDirectory()
os.environ["HOA_DATA_DIR"]=TMP.name
os.environ["HOA_ADMIN_PASSWORD"]="test-only-local-password"
os.environ["HOA_ADMIN_USER"]="admin"
os.environ["HOA_COOKIE_SECURE"]="0"
os.environ["HOA_AUDIO_PROVIDER"]="openai"
os.environ["HOA_TEXT_PROVIDER"]="openai"

from fastapi.testclient import TestClient
from app import app
import core
import worker

class MVP(unittest.TestCase):
    def test_roundtrip(self):
        with TestClient(app,follow_redirects=False) as client:
            self.assertEqual(client.get("/").status_code,303)
            self.assertEqual(client.get("/meeting/1/audio").status_code,303)
            self.assertEqual(client.get("/healthz").json(),{"status":"ok"})
            self.assertEqual(client.post("/login",data={"username":"admin","password":"invalid"}).status_code,401)
            self.assertEqual(client.post("/login",data={"username":"admin","password":"test-only-local-password"}).status_code,303)
            home=client.get("/")
            self.assertEqual(home.status_code,200)
            token=re.search(r'name="csrf" value="([^"]+)"',home.text).group(1)
            def submit(url,data=None,files=None,expected=303):
                r=client.post(url,data={"csrf":token,**(data or {})},files=files)
                self.assertEqual(r.status_code,expected,r.text[:1000])
                return r
            self.assertEqual(client.post("/new",data={"title":"CSRF"}).status_code,403)
            submit("/masters/committee",{"name":"試験委員会"})
            with core.db() as c:
                cid=c.execute("SELECT id FROM committees WHERE name='試験委員会'").fetchone()[0]
            submit("/masters/member",{"committee":str(cid),"name":"テスト委員","role":"委員"})
            with core.db() as c:
                member=c.execute("SELECT id FROM members WHERE committee_id=?",(cid,)).fetchone()[0]
            submit("/knowledge/dictionary",{"term":"テスト用語","reading":"てすと"})
            submit("/knowledge/document",{"title":"試験規約","kind":"管理規約"},{"file":("rules.md","規約：決議の結果を明記する。".encode(),"text/markdown")})
            result=submit("/new",{"title":"架空会議","committee":str(cid),"date":"2026-12-25","start":"10:00","end":"12:00","member":str(member)})
            url=result.headers["location"]; mid=int(url.split("/")[-1])
            self.assertIn("架空会議",client.get(url).text)
            self.assertEqual(client.post(url+"/audio",data={"csrf":token},files={"audio":("not_audio.html",b"bad","text/html")}).status_code,400)
            submit(url+"/meta",{"attendees":"テスト委員","observers":"12-101","notes":"金額は未決定"})
            submit(url+"/transcript",{"transcript":"委員：試験固有語の提案のみです。金額は次回確認します。"})
            submit(url+"/run",{"consent":""},expected=400)
            submit(url+"/run",{"consent":"yes"})
            self.assertIn("処理待ち",client.get(url).text)
            job=worker.claim(); self.assertEqual(job["meeting_id"],mid)
            snapshot=json.loads(job["snapshot"])
            self.assertIn("テスト用語",{d["term"] for d in snapshot["dictionary"]})
            self.assertIn("テスト委員",{d["term"] for d in snapshot["dictionary"]})
            self.assertTrue(snapshot["document_ids"])
            fake_response={"status":"completed","usage":{"input_tokens":300,"output_tokens":100},"output":[{"content":[{"type":"output_text","text":json.dumps({"minutes":"# 議事録\n金額は次回確認。決議なし。","questions":[{"priority":1,"question":"決議は成立しましたか？","reason":"確認が必要","evidence":"提案のみ"}],"dictionary_candidates":[{"term":"試験固有語","reading":"","category":"専門語","note":"","source":"transcript","evidence":"試験固有語"}]},ensure_ascii=False)}]}]}
            with patch.object(worker,"api_post",return_value=fake_response) as api:
                worker.process(job)
                self.assertEqual(api.call_args.args[0],"/responses")
                self.assertFalse(api.call_args.kwargs["json"]["store"])
                request=json.loads(api.call_args.kwargs["json"]["input"])
                self.assertEqual(request["references"][0]["title"],"試験規約")
            view=client.get(url)
            self.assertIn("Grill-me",view.text)
            self.assertIn("決議は成立しましたか？",view.text)
            knowledge=client.get("/knowledge")
            self.assertIn("試験固有語",knowledge.text)
            with core.db() as c:
                candidate=c.execute("SELECT * FROM dictionary_candidates WHERE term='試験固有語'").fetchone()
                self.assertEqual(candidate["state"],"pending")
            self.assertIn("根拠",client.get(f'/knowledge/candidate/{candidate["id"]}').text)
            submit(f'/knowledge/candidate/{candidate["id"]}/approve',{"term":"試験固有語","reading":"しけんこゆうご","category":"専門語","note":"確認済"})
            with core.db() as c:
                v=core.current_version(c,mid); first=v["id"]
                self.assertEqual(v["number"],1)
                self.assertEqual(c.execute("SELECT input_tokens FROM usage WHERE stage='minutes' AND job_id=?", (job["id"],)).fetchone()[0],300)
            submit(url+"/review",{"version":str(first),"content":"# 修正版\n決議なし。","notes":"追加メモ","q0":"成立していない。","action":"revise","consent":"yes"})
            job=worker.claim()
            snapshot=json.loads(job["snapshot"])
            self.assertEqual(snapshot["answers"][0]["answer"],"成立していない。")
            self.assertEqual(snapshot["base_content"],"# 修正版\n決議なし。")
            revised={"status":"completed","usage":{"input_tokens":400,"output_tokens":100},"output":[{"content":[{"type":"output_text","text":json.dumps({"minutes":"# 確定案\n決議なし。","questions":[]},ensure_ascii=False)}]}]}
            with patch.object(worker,"api_post",return_value=revised):
                worker.process(job)
            with core.db() as c:
                v=core.current_version(c,mid); self.assertEqual(v["number"],3)
            submit(url+"/review",{"version":str(v["id"]),"content":v["content"],"action":"submit","confirm":"yes"})
            with core.db() as c:
                official=core.current_version(c,mid); self.assertEqual(official["official"],1)
            self.assertEqual(client.get(f'/version/{official["id"]}/md').status_code,200)
            docx=client.get(f'/version/{official["id"]}/docx')
            from docx import Document
            self.assertIn("決議なし。",[p.text for p in Document(BytesIO(docx.content)).paragraphs])
            submit(url+"/meta",{"notes":"禁止"},expected=409)
            submit(url+"/reopen",{"reason":"追記"})
            with core.db() as c:
                self.assertEqual(c.execute("SELECT official FROM versions WHERE id=?",(official["id"],)).fetchone()[0],1)
            submit("/knowledge/dictionary/import",{"confirm":"yes"},{"file":("terms.csv","term,reading,category,note\nCSV試験,しーえすぶい,分類,備考\n".encode(),"text/csv")})
            self.assertIn("CSV試験",client.get("/knowledge?q=CSV").text)
            self.assertIn("CSV試験",client.get("/knowledge/dictionary.csv").content.decode("utf-8-sig"))
            with core.db() as c:
                wid=c.execute("SELECT id FROM dictionary WHERE term='CSV試験'").fetchone()[0]
            self.assertEqual(client.get(f"/knowledge/dictionary/{wid}/edit").status_code,200)
            submit(f"/knowledge/dictionary/{wid}/edit",{"term":"CSV修正","reading":"しーえすぶい","category":"分類","note":"更新"})
            with core.db() as c:
                row=c.execute("SELECT id FROM dictionary WHERE term='CSV修正'").fetchone()
                self.assertIsNotNone(row)
            submit(f'/knowledge/dictionary/{row["id"]}/delete')
            self.assertNotIn("CSV修正",client.get("/knowledge/dictionary.csv").content.decode("utf-8-sig"))
            submit("/users",{"username":"editor","password":"editor-test-password","role":"editor"})
            submit("/logout")
            self.assertEqual(client.get(f'/version/{official["id"]}/md').status_code,303)
            self.assertEqual(client.post("/login",data={"username":"editor","password":"editor-test-password"}).status_code,303)
            self.assertEqual(client.get("/users").status_code,403)
    def test_dashboard_calendar_favorites_and_costs(self):
        with TestClient(app,follow_redirects=False) as client:
            self.assertEqual(client.post("/login",data={"username":"admin","password":"test-only-local-password"}).status_code,303)
            token=re.search(r'name="csrf" value="([^"]+)"',client.get("/").text)[1]

            def submit(path, data=None, files=None):
                response=client.post(path,data={"csrf":token,**(data or {})},files=files)
                self.assertEqual(response.status_code,303,response.text[:200])
                return response.headers['location']

            with core.db() as c:
                board=c.execute("SELECT id,parent_id,name,color FROM groups WHERE org_type='board'").fetchone()
                term=c.execute("INSERT INTO groups(parent_id,kind,name) VALUES (?,'term','試験カレンダー期')",
                               (board['id'],)).lastrowid
            submit(f"/groups/{board['id']}",{"parent":board["parent_id"],"name":board["name"],
                                           "org_type":"board","color":"rose"})
            meeting=submit("/new",{"date":"2026-12-25","start":"09:00","end":"10:00",
                                  "title":"カレンダー音声試験","group_id":term})
            mid=int(meeting.rsplit('/',1)[1])
            recording=b"fixture bytes for upload and file size"
            submit(meeting+"/audio",files={"audio":("会議試験.mp3",recording,"audio/mpeg")})
            self.assertIn(f'{len(recording)} B',client.get(meeting).text)
            self.assertEqual(client.get(meeting+"/audio").content,recording)
            with core.db() as c:
                c.execute("UPDATE meetings SET transcript='音声の原文' WHERE id=?",(mid,))
                job=c.execute("""INSERT INTO jobs(meeting_id,kind,state,snapshot,created)
                                 VALUES (?,'initial','done','{}',0)""",(mid,)).lastrowid
            worker.usage(job,"minutes","fixture",input_tokens=10,output_tokens=5,usd=.02,input_chars=50,output_chars=20)
            submit(meeting+"/manual",{"content":"初版の議事録"})
            with core.db() as c:
                version=core.current_version(c,mid)["id"]
            submit(meeting+"/review",{"version":version,"content":"修正済み議事録","action":"save"})
            with core.db() as c:
                version=core.current_version(c,mid)["id"]
            submit(meeting+"/review",{"version":version,"content":"修正済み議事録","action":"submit","confirm":"yes"})
            html=client.get(f"/?group={term}&sort=cost").text
            for item in ("会議試験.mp3","4/5 段階","MCP：未連携","1,000字あたり", "Markdown","theme-rose"):
                self.assertIn(item,html)
            calendar=client.get("/calendar?month=2026-12&q=カレンダー音声試験").text
            for item in ("2026年12月", "2026-11","2027-01","カレンダー音声試験","theme-rose"):
                self.assertIn(item,calendar)
            self.assertNotIn("カレンダー音声試験</a>",client.get("/calendar?month=2026-11").text)
            submit("/users",{"username":"dashboard-reader","password":"test-dashboard-reader","role":"viewer"})
            with core.db() as c:
                reader_id=c.execute("SELECT id FROM users WHERE username='dashboard-reader'").fetchone()[0]
            submit(f"/users/{reader_id}/access",{"group_id":term,"mode":"read"})
            with TestClient(app,follow_redirects=False) as viewer:
                self.assertEqual(viewer.post("/login",data={"username":"dashboard-reader","password":"test-dashboard-reader"}).status_code,303)
                favorite_token=re.search(r'name="csrf" value="([^"]+)"',viewer.get(meeting).text)[1]
                self.assertEqual(viewer.post(meeting+"/favorite",data={"action":"add","csrf":"wrong"}).status_code,403)
                response=viewer.post(meeting+"/favorite?from=dashboard&favorites=1",data={"action":"add","csrf":favorite_token})
                self.assertEqual(response.headers["location"],f"/?favorites=1#meeting-{mid}")
                self.assertIn("カレンダー音声試験",viewer.get("/?favorites=1").text)
                self.assertNotIn("カレンダー音声試験",client.get("/?favorites=1").text)
                self.assertEqual(viewer.post(meeting+"/favorite",data={"action":"remove","csrf":favorite_token}).status_code,303)
                self.assertNotIn("カレンダー音声試験",viewer.get("/?favorites=1").text)

    def test_ecb_reference_conversion(self):
        from exchange_rate import effective_rate, parse_rate
        xml=b'<Envelope xmlns:x="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><x:Cube><x:Cube time="2026-12-24"><x:Cube currency="USD" rate="2"/><x:Cube currency="JPY" rate="324"/></x:Cube></x:Cube></Envelope>'
        rate,day=parse_rate(xml)
        self.assertEqual(day,"2026-12-24")
        self.assertEqual(effective_rate({"fx_mode":"auto","ecb_rate":rate,"yen_per_usd":"150"}),162)
        self.assertEqual(effective_rate({"fx_mode":"manual","ecb_rate":rate,"yen_per_usd":"150"}),150)

    def test_group_access_and_inquiry_isolation(self):
        from groups import ensure_group
        with TestClient(app,follow_redirects=False) as admin:
            self.assertEqual(admin.post("/login",data={"username":"admin","password":"test-only-local-password"}).status_code,303)
            token=re.search(r'name="csrf" value="([^"]+)"',admin.get("/").text)[1]

            def admin_post(path, **fields):
                response=admin.post(path,data={"csrf":token,**fields})
                self.assertEqual(response.status_code,303,response.text[:250])
                return response.headers["location"]

            with core.db() as c:
                federation=ensure_group(c,None,"federation","分離試験連合")
                first=ensure_group(c,federation,"association","分離試験第一組合")
                other=ensure_group(c,federation,"association","分離試験第二組合")
                scope=ensure_group(c,first,"organization","表示切替試験委員会","standing")
                sibling=ensure_group(c,first,"organization","非所属試験委員会","standing")
                c.execute("UPDATE groups SET dashboard_visible=0 WHERE id=?",(scope,))
            meeting=admin_post("/new",group_id=scope,title="権限分離試験会議",date="2026-12-25",start="10:00",end="11:00")
            mid=int(meeting.rsplit("/",1)[1])
            admin_post(meeting+"/manual",content="修繕特殊識別子 作成途中だけの本文")
            with core.db() as c:
                draft=core.current_version(c,mid)["id"]
                c.execute("UPDATE meetings SET audio='audio/access-fixture.mp3',transcript='原文専用の文字列' WHERE id=?",(mid,))
            (core.DATA/"audio/access-fixture.mp3").write_bytes(b"Authorization fixture only")
            admin_post(meeting+"/review",version=draft,content="修繕特殊識別子 公開議事録の根拠",action="submit",confirm="yes")
            with core.db() as c:
                official=core.current_version(c,mid)["id"]
                source_ids=[]
                for group,association,visibility,label in (
                    (scope,first,"shared","自分の組合の根拠"),
                    (scope,first,"draft","作成途中文書専用"),
                    (sibling,first,"shared","同じ組合の別委員会専用"),
                    (other,other,"shared","別組合秘密専用"),
                ):
                    filename=f"access-fixture-{group}-{visibility}.txt"
                    (core.DATA/"documents"/filename).write_text("修繕特殊識別子 "+label)
                    source_ids.append(c.execute("""INSERT INTO documents(title,kind,filename,path,content,created,group_id,association_id,visibility)
                                                   VALUES (?,'試験',?,?,?,0,?,?,?)""",
                                                (label,filename,"documents/"+filename,"修繕特殊識別子 "+label,
                                                 group,association,visibility)).lastrowid)
            admin_post("/users",username="scope-reader",role="viewer",password="scope-reader-password")
            admin_post("/users",username="scope-editor",role="editor",password="scope-editor-password")
            with core.db() as c:
                reader=c.execute("SELECT id FROM users WHERE username='scope-reader'").fetchone()[0]
                editor=c.execute("SELECT id FROM users WHERE username='scope-editor'").fetchone()[0]
            admin_post(f"/users/{reader}/access",group_id=scope,mode="read",documents="1")
            admin_post(f"/users/{editor}/access",group_id=first,mode="update",documents="1",transcript="1",audio="1")
            admin_post(f"/users/{editor}/access",group_id=sibling,mode="deny")

            with TestClient(app,follow_redirects=False) as read_client:
                self.assertEqual(read_client.post("/login",data={"username":"scope-reader","password":"scope-reader-password"}).status_code,303)
                reader_token=re.search(r'name="csrf" value="([^"]+)"',read_client.get("/inquiry").text)[1]
                def ask(**fields):
                    return read_client.post("/inquiry",data={"csrf":reader_token,"question":"修繕特殊識別子",**fields})
                self.assertNotIn("表示切替試験委員会",read_client.get("/").text)
                self.assertIn("権限分離試験会議",read_client.get("/").text)
                self.assertEqual(read_client.get(f"/version/{official}/md").status_code,200)
                for path in (meeting+"/audio",meeting+"/transcript",f"/version/{draft}/docx"):
                    self.assertEqual(read_client.get(path).status_code,403)
                self.assertEqual(read_client.get(f"/knowledge/document/{source_ids[0]}").status_code,200)
                for did in source_ids[1:]:
                    self.assertEqual(read_client.get(f"/knowledge/document/{did}").status_code,404)
                answer=ask()
                self.assertEqual(answer.status_code,200)
                self.assertIn("自分の組合の根拠",answer.text)
                self.assertIn("公開議事録の根拠",answer.text)
                for secret in ("別組合秘密専用","同じ組合の別委員会専用","作成途中文書専用","作成途中だけの本文","原文専用の文字列"):
                    self.assertNotIn(secret,answer.text)
                self.assertEqual(ask(association_id=other).status_code,404)
                self.assertEqual(read_client.get("/knowledge/dictionary.csv").status_code,403)
                admin_post(f"/users/{reader}/access/{scope}/delete")
                self.assertEqual(read_client.get(meeting).status_code,404)
                self.assertNotIn("自分の組合の根拠",ask().text)

            with TestClient(app,follow_redirects=False) as edit_client:
                self.assertEqual(edit_client.post("/login",data={"username":"scope-editor","password":"scope-editor-password"}).status_code,303)
                editor_token=re.search(r'name="csrf" value="([^"]+)"',edit_client.get(meeting).text)[1]
                self.assertEqual(edit_client.get(meeting+"/audio").status_code,200)
                self.assertEqual(edit_client.get(meeting+"/transcript").status_code,200)
                self.assertEqual(edit_client.get(f"/knowledge/document/{source_ids[2]}").status_code,404)
                self.assertEqual(edit_client.post(meeting+"/meta",data={"csrf":editor_token,"notes":"禁止"}).status_code,409)
                self.assertEqual(edit_client.post(meeting+"/placement",data={"csrf":editor_token,"group_id":scope}).status_code,409)
                self.assertEqual(edit_client.post("/new",data={"csrf":editor_token,"group_id":other,"title":"禁止","date":"2026-12-25","start":"10:00","end":"11:00"}).status_code,403)
                admin_post(meeting+"/reopen",reason="訂正版試験")
                self.assertEqual(edit_client.post(meeting+"/meta",data={"csrf":editor_token,"notes":"訂正版のみ更新"}).status_code,303)
                self.assertEqual(edit_client.get(f"/version/{official}/md").text,"修繕特殊識別子 公開議事録の根拠")
                with core.db() as c:
                    revised=core.current_version(c,mid)["id"]
                response=edit_client.post(meeting+"/review",data={"csrf":editor_token,"version":revised,
                             "content":"訂正版の確認","action":"revise","consent":"yes"})
                self.assertEqual(response.status_code,303)
                pending=worker.claim()
                self.assertEqual(pending["meeting_id"],mid)
                admin_post(f"/users/{editor}/access/{first}/delete")
                with patch.object(worker,"api_post") as provider:
                    worker.process(pending)
                    provider.assert_not_called()
                with core.db() as c:
                    self.assertEqual(c.execute("SELECT state FROM jobs WHERE id=?",(pending["id"],)).fetchone()[0],"failed")

    def test_dictionary_engine(self):
        from dictionary_engine import record_candidates,confirm_from_official,learn_explicit,remove_active,export_csv,parse_csv
        c=sqlite3.connect(":memory:"); c.row_factory=sqlite3.Row
        c.executescript(core.SCHEMA)
        for mid in (1,2):
            c.execute("INSERT INTO meetings(id,title,date,start,end,created,updated) VALUES(?,?,'2026-12-01','10:00','11:00',0,0)",(mid,"架空"))
            candidate={"term":"共用施設","reading":"きょうようしせつ","category":"施設","note":"AI推測","source":"transcript","evidence":"共用施設を確認"}
            fake={"term":"幻覚用語","source":"transcript","evidence":"幻覚用語"}
            if mid==1:
                record_candidates(c,mid,[candidate,fake],{"transcript":"共用施設を確認"})
            confirm_from_official(c,mid,"共用施設を確認")
            self.assertEqual(bool(c.execute("SELECT 1 FROM dictionary WHERE term='共用施設'").fetchone()),mid==2)
        self.assertIsNone(c.execute("SELECT 1 FROM dictionary_candidates WHERE term='幻覚用語'").fetchone())
        row=c.execute("SELECT * FROM dictionary WHERE term='共用施設'").fetchone()
        self.assertEqual(row["reading"],"")
        self.assertEqual(row["note"],"")
        learn_explicit(c,"誤字→正式名称")
        self.assertIn("誤字",c.execute("SELECT note FROM dictionary WHERE term='正式名称'").fetchone()[0])
        remove_active(c,"共用施設")
        record_candidates(c,2,[candidate],{"transcript":"共用施設を確認"})
        self.assertEqual(c.execute("SELECT state FROM dictionary_candidates WHERE term='共用施設'").fetchone()[0],"rejected")
        raw=export_csv([{"term":"=formula","reading":"","category":"test","note":"備考"}])
        self.assertIn("'=formula",raw.decode("utf-8-sig"))
        self.assertEqual(parse_csv(raw)[0][0],"=formula")
        c.close()

    def test_429_messages(self):
        import httpx
        for code in ("rate_limit_exceeded","credit_balance_exhausted","billing_not_active","api_key_spend_limit_exceeded"):
            response=httpx.Response(429,json={"error":{"code":code,"message":"SECRET PRIVATE RESPONSE"}})
            msg=worker.api_error(response,"/audio/transcriptions")
            self.assertIn(code,msg)
            self.assertIn("文字起こし",msg)
            self.assertNotIn("SECRET",msg)
        self.assertIn("議事録生成",worker.api_error(httpx.Response(429,text="private"),"/responses"))

    def test_local_provider(self):
        # Fake bytes and mocked conversion/HTTP, not generated audio; no model download or inference.
        core.bootstrap()
        mid=None
        with core.db() as c:
            mid=c.execute("INSERT INTO meetings(title,date,start,end,audio,created,updated) VALUES(?,'2026-12-25','10:00','10:01','audio/local-test.mp3',0,0)",("ローカル試験",)).lastrowid
            core.queue(c,mid,"initial","admin")
        (core.DATA/"audio/local-test.mp3").write_bytes(b"test input - not a recording")
        job=worker.claim()
        self.assertEqual(job["meeting_id"],mid)
        def fake_ffmpeg(argv,**kw):
            self.assertTrue(argv[-1].endswith(".wav"))
            self.assertIn("pcm_s16le",argv)
            Path(argv[-1]).write_bytes(b"test output - not a recording")
        def fake_local(path,**kwargs):
            if path=="/v1/audio/transcriptions":
                self.assertEqual(kwargs["files"]["file"][2],"audio/wav")
                self.assertEqual(kwargs["data"]["language"],"ja")
                return {"text":"ローカル文字起こしの試験"}
            self.assertEqual(path,"/api/chat")
            self.assertFalse(kwargs["json"]["stream"])
            self.assertEqual(kwargs["json"]["format"],worker.SCHEMA)
            return {"done":True,"done_reason":"stop","prompt_eval_count":100,"eval_count":30,
                    "message":{"content":json.dumps({"minutes":"# ローカル議事録","questions":[],"dictionary_candidates":[]},ensure_ascii=False)}}
        with patch.object(worker,"AUDIO_PROVIDER","ollama"),patch.object(worker,"TEXT_PROVIDER","ollama"),patch.dict(os.environ,{"HOA_TRANSCRIBE_COMMAND":"","OPENAI_API_KEY":""}),patch.object(worker,"ffprobe",return_value=60),patch.object(worker.subprocess,"run",side_effect=fake_ffmpeg),patch.object(worker,"ollama_post",side_effect=fake_local) as local,patch.object(worker,"api_post") as openai:
            worker.process(job)
            openai.assert_not_called()
            self.assertEqual(local.call_count,2)
        with core.db() as c:
            self.assertEqual(c.execute("SELECT status FROM meetings WHERE id=?",(mid,)).fetchone()[0],"review")
            self.assertEqual(core.current_version(c,mid)["content"],"# ローカル議事録")
            records=c.execute("SELECT stage,usd FROM usage WHERE job_id=? ORDER BY id",(job["id"],)).fetchall()
            self.assertEqual([(r["stage"],r["usd"]) for r in records],[("transcribe_local",0),("minutes_local",0)])
        self.assertFalse(list((core.DATA/"work").glob("**/*.wav")))

    def test_group_settings_and_viewer_permissions(self):
        with TestClient(app,follow_redirects=False) as client:
            credentials={"username":"admin","password":"test-only-local-password"}
            self.assertEqual(client.post("/login",data=credentials).status_code,303)
            token=re.search(r'name="csrf" value="([^"]+)"',client.get("/groups").text)[1]

            def submit(url, expected=303, **fields):
                response=client.post(url,data={"csrf":token,**fields})
                self.assertEqual(response.status_code,expected,response.text[:500])
                return response

            submit("/settings",currency="JPY",language="en",yen_per_usd="155")
            self.assertIn('lang="en"',client.get("/").text)
            self.assertIn("¥",client.get("/").text)
            submit("/groups",kind="federation",name="試験連合")
            with core.db() as c:
                federation=c.execute("SELECT id FROM groups WHERE name='試験連合'").fetchone()[0]
            submit("/groups",kind="association",parent=federation,name="試験組合")
            with core.db() as c:
                association=c.execute("SELECT id FROM groups WHERE name='試験組合'").fetchone()[0]
            submit("/groups",kind="organization",parent=association,name="試験理事会",org_type="board")
            submit("/groups",400,kind="organization",parent=association,name="重複理事会",org_type="board")
            submit(f"/groups/{association}/delete",409)
            with core.db() as c:
                organization=c.execute("SELECT id FROM groups WHERE name='試験理事会'").fetchone()[0]
            submit("/groups",kind="suborganization",parent=organization,name="試験小組織")
            with core.db() as c:
                subgroup=c.execute("SELECT id FROM groups WHERE name='試験小組織'").fetchone()[0]
            submit("/groups",kind="term",parent=subgroup,name="試験第1期")
            submit("/meeting-types",name="試験会議タイプ")
            with core.db() as c:
                term=c.execute("SELECT id FROM groups WHERE name='試験第1期'").fetchone()[0]
                meeting_type=c.execute("SELECT id FROM meeting_types WHERE name='試験会議タイプ'").fetchone()[0]
            meeting=submit("/new",title="権限試験会議",date="2026-12-25",start="10:00",end="10:30",
                           group_id=term,type_id=meeting_type).headers["location"]
            self.assertIn("試験第1期",client.get(meeting).text)
            with core.db() as c:
                c.execute("INSERT INTO documents(title,kind,filename,path,content,created,association_id) VALUES (?,?,?,?,?,?,?)",
                          ("他組合の資料","参考資料","source.txt","documents/source.txt","参照本文",0,association))
            submit(meeting+"/transcript",transcript="内容を確認した。")
            submit(meeting+"/run",consent="yes")
            with core.db() as c:
                snapshot=json.loads(c.execute("SELECT snapshot FROM jobs WHERE meeting_id=?",(int(meeting.split("/")[-1]),)).fetchone()[0])
                self.assertEqual(snapshot["language"],"en")
                self.assertEqual(len(snapshot["document_ids"]),1)
                c.execute("DELETE FROM jobs WHERE meeting_id=?",(int(meeting.split("/")[-1]),))
                c.execute("UPDATE meetings SET status='scheduled' WHERE id=?",(int(meeting.split("/")[-1]),))
            submit("/users",username="viewer-test",role="viewer",password="test-viewer-password")
            with core.db() as c:
                uid=c.execute("SELECT id FROM users WHERE username='viewer-test'").fetchone()[0]
            submit(f"/users/{uid}/access",group_id=term,mode="read",drafts="1")
            with TestClient(app,follow_redirects=False) as viewer:
                self.assertEqual(viewer.post("/login",data={"username":"viewer-test","password":"test-viewer-password"}).status_code,303)
                self.assertEqual(viewer.get(meeting).status_code,200)
                self.assertEqual(viewer.get("/groups").status_code,403)
                self.assertEqual(viewer.post(meeting+"/meta",data={"notes":"拒否される"}).status_code,403)
                submit(f"/users/{uid}",username="viewer-test",role="editor",active="0",password="")
                self.assertEqual(viewer.get(meeting).status_code,303)
            submit(f"/users/{uid}/delete")
            submit("/settings",currency="JPY",language="ja",yen_per_usd="150")

    def test_question_order(self):
        q=core.safe_questions([{"priority":3,"question":"low"},{"priority":1,"question":"high"},{"priority":2,"question":"medium"}])
        self.assertEqual([x["priority"] for x in q],[1,2,3])

if __name__=="__main__":
    unittest.main()
