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
                self.assertEqual(c.execute("SELECT input_tokens FROM usage WHERE stage='minutes'").fetchone()[0],300)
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

    def test_question_order(self):
        q=core.safe_questions([{"priority":3,"question":"low"},{"priority":1,"question":"high"},{"priority":2,"question":"medium"}])
        self.assertEqual([x["priority"] for x in q],[1,2,3])

if __name__=="__main__":
    unittest.main()
