"""Synthetic, network-free integration tests. No real HOA data and no external charges."""
import os
import json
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
            submit(url+"/transcript",{"transcript":"委員：提案のみです。金額は次回確認します。"})
            submit(url+"/run",{"consent":""},expected=400)
            submit(url+"/run",{"consent":"yes"})
            self.assertIn("処理待ち",client.get(url).text)
            job=worker.claim(); self.assertEqual(job["meeting_id"],mid)
            snapshot=json.loads(job["snapshot"])
            self.assertEqual(snapshot["dictionary"][0]["term"],"テスト用語")
            self.assertTrue(snapshot["document_ids"])
            fake_response={"status":"completed","usage":{"input_tokens":300,"output_tokens":100},"output":[{"content":[{"type":"output_text","text":json.dumps({"minutes":"# 議事録\n金額は次回確認。決議なし。","questions":[{"priority":1,"question":"決議は成立しましたか？","reason":"確認が必要","evidence":"提案のみ"}]},ensure_ascii=False)}]}]}
            with patch.object(worker,"api_post",return_value=fake_response) as api:
                worker.process(job)
                self.assertEqual(api.call_args.args[0],"/responses")
                self.assertFalse(api.call_args.kwargs["json"]["store"])
                request=json.loads(api.call_args.kwargs["json"]["input"])
                self.assertEqual(request["references"][0]["title"],"試験規約")
            view=client.get(url)
            self.assertIn("Grill-me",view.text)
            self.assertIn("決議は成立しましたか？",view.text)
            with core.db() as c:
                v=core.current_version(c,mid); first=v["id"]
                self.assertEqual(v["number"],1)
                self.assertEqual(c.execute("SELECT input_tokens FROM usage").fetchone()[0],300)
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
            submit("/users",{"username":"editor","password":"editor-test-password","role":"editor"})
            submit("/logout")
            self.assertEqual(client.get(f'/version/{official["id"]}/md').status_code,303)
            self.assertEqual(client.post("/login",data={"username":"editor","password":"editor-test-password"}).status_code,303)
            self.assertEqual(client.get("/users").status_code,403)
    def test_question_order(self):
        q=core.safe_questions([{"priority":3,"question":"low"},{"priority":1,"question":"high"},{"priority":2,"question":"medium"}])
        self.assertEqual([x["priority"] for x in q],[1,2,3])

if __name__=="__main__":
    unittest.main()
