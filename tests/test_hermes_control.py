import os, tempfile, unittest, secrets, asyncio, json
from urllib.parse import urlparse, parse_qs
from pathlib import Path
from unittest.mock import patch
from starlette.applications import Starlette
from starlette.testclient import TestClient
from template_helpers.hermes_control import Control, CALLBACK, challenge, TOOL_SCHEMA, digest

class ControlTests(unittest.TestCase):
    def setUp(self):
        self.root=tempfile.TemporaryDirectory()
        self.c=Control("https://test.example",self.root.name,lambda r:r.cookies.get("owner")=="yes",lambda:True)
        self.client=TestClient(Starlette(routes=self.c.routes()),base_url="https://test.example",follow_redirects=False)
        self.path="/hermes-control"
        self.res=self.c.resource
    def tearDown(self):
        self.client.close()
        self.root.cleanup()
    def reg(self):
        res=self.client.post(self.path+"/register",json={"redirect_uris":[CALLBACK],"token_endpoint_auth_method":"none"})
        self.assertEqual(res.status_code,201)
        return res.json()["client_id"]
    def auth(self):
        cid=self.reg()
        v=secrets.token_urlsafe(43)
        q={"client_id":cid,"redirect_uri":CALLBACK,"response_type":"code","code_challenge_method":"S256","code_challenge":challenge(v),"resource":self.res,"scope":"hermes.control","state":"test"}
        a=self.client.get(self.path+"/authorize",params=q)
        self.assertEqual(a.status_code,302)
        self.assertIn("/setup/login",a.headers["location"])
        self.client.cookies.set("owner","yes")
        a=self.client.get(self.path+"/authorize",params=q)
        self.assertEqual(a.status_code,200)
        import re
        nonce=re.search(r'name=request_id value="([^"]+)"',a.text)[1]
        a=self.client.post(self.path+"/authorize",data={"request_id":nonce,"decision":"allow"},headers={"Origin":"https://evil.example"})
        self.assertEqual(a.status_code,403)
        a=self.client.post(self.path+"/authorize",data={"request_id":nonce,"decision":"allow"},headers={"Origin":"https://test.example"})
        self.assertEqual(a.status_code,303)
        values=parse_qs(urlparse(a.headers["location"]).query)
        self.assertEqual(values["iss"],[self.c.issuer])
        code=values["code"][0]
        d={"grant_type":"authorization_code","client_id":cid,"redirect_uri":CALLBACK,"code":code,"resource":self.res,"code_verifier":v}
        self.assertEqual(self.client.post(self.path+"/token",data={**d,"code_verifier":"a"*43}).status_code,400)
        r=self.client.post(self.path+"/token",data=d)
        self.assertEqual(r.status_code,200)
        self.assertEqual(self.client.post(self.path+"/token",data=d).status_code,400)
        return cid,r.json()
    def rpc(self,method,params=None,token=None):
        headers={"Authorization":"Bearer "+token} if token else {}
        return self.client.post(self.path+"/mcp",json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}},headers=headers)
    def test_oauth_and_mcp(self):
        self.assertEqual(self.rpc("tools/list").status_code,401)
        cid,t=self.auth()
        a=t["access_token"]
        self.assertEqual(self.rpc("initialize",{"protocolVersion":"2025-11-25"},a).json()["result"]["serverInfo"]["name"],"Hermes Control")
        tools=self.rpc("tools/list",token=a).json()["result"]["tools"]
        self.assertEqual(set(x["name"] for x in tools),{"get_status","get_latest_report","send_task","get_task"})
        r=self.rpc("tools/call",{"name":"get_status","arguments":{}},a).json()["result"]
        self.assertTrue(json.loads(r["content"][0]["text"])["ready"])
        # the credentials themselves are absent from durable storage
        self.assertNotIn(a,self.c.db_path.read_bytes().decode("latin1"))
        r=self.client.post(self.path+"/token",data={"grant_type":"refresh_token","client_id":cid,"refresh_token":t["refresh_token"]})
        self.assertEqual(r.status_code,200)
        a2=r.json()["access_token"]
        self.assertEqual(self.client.post(self.path+"/token",data={"grant_type":"refresh_token","client_id":cid,"refresh_token":t["refresh_token"]}).status_code,400)
        self.assertEqual(self.client.post(self.path+"/revoke",data={"client_id":cid,"token":a2}).status_code,200)
        self.assertEqual(self.rpc("tools/list",token=a2).status_code,401)
    def test_bad_client_redirect(self):
        self.assertEqual(self.client.post(self.path+"/register",json={"redirect_uris":["https://evil.example"]}).status_code,400)
    def test_task_gate_idempotency(self):
        _,t=self.auth()
        token=t["access_token"]
        def call(args):
            return self.rpc("tools/call",{"name":"send_task","arguments":args},token).json()["result"]
        args={"task":"Analyze public prices","request_id":"test-request"}
        self.assertTrue(call(args)["isError"])
        self.assertTrue(call({**args,"paid_fallback_authorized":True,"mode":"catalog"})["isError"])
        self.assertTrue(call({**args,"task":"read password","paid_fallback_authorized":True})["isError"])
        async def fake(jid,task,mode):
            with self.c.db() as db: db.execute("UPDATE jobs SET status='complete',report='done',finished=1 WHERE id=?",(jid,))
        with patch.object(self.c,"run_job",fake):
            res=call({**args,"paid_fallback_authorized":True})
            j=json.loads(res["content"][0]["text"])["job_id"]
            again=call({**args,"paid_fallback_authorized":True})
            self.assertEqual(json.loads(again["content"][0]["text"])["job_id"],j)
            self.assertTrue(call({**args,"task":"Different","paid_fallback_authorized":True})["isError"])
    def test_report_safety(self):
        name="controlled-price-batch-api-20260101-0101/run.log"
        p=Path(self.root.name)/name; p.parent.mkdir(); p.write_text("Test report. api_key=sk-abcABCD123456789 abc@example.com")
        with patch.dict(os.environ,{"HERMES_CONTROL_LEGACY_REPORT":name}):
            report=self.c.report()["report"]
            self.assertIn("Test report",report)
            self.assertNotIn("sk-abc",report)
            self.assertNotIn("abc@example.com",report)
        with patch.dict(os.environ,{"HERMES_CONTROL_LEGACY_REPORT":"../secret.env"}):
            self.assertEqual(self.c.report()["status"],"no_report")
if __name__=="__main__":
    unittest.main()
