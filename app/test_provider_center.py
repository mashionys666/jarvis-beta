"""End-user account inventory and explicit inference. Synthetic clients and loopback only."""
import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import TestCase, mock, skipUnless

from app import brain_config as bc, http_providers as http, model_sync, provider_center as center
from core import api_catalog as catalog
from core import proc


class ModelCenterTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(catalog, "get_data_dir", return_value=self.root))
        self.enterContext(mock.patch.object(bc, "MODEL_CACHE_FILE", self.root / "cli.json"))
        for method in ("inspect_agy_status", "inspect_codex_auth_status"):
            self.enterContext(mock.patch.object(bc, method, return_value=dict(installed=False, logged_in=False)))
        self.paths = dict(config_path=self.root / "brain.json", env_path=self.root / "env")
        self.key = "synthetic-only-account"
        self.spec = dict(base_url="https://relay.invalid/v1", api_key=self.key, protocol="openai")
        self.pid = "custom:custom_demo"

    def save(self, **kwargs):
        item = dict(self.spec, id="custom_demo", name="Demo", enabled=True, models=["lab-2"])
        item.update(kwargs)
        bc.save_brain_config(dict(custom_providers=[item], routing_slots={"fast": {"primary": {
            "provider_id": self.pid, "model": "lab-2", "model_policy": "pinned"}}}),
            config_path=self.paths["config_path"])

    def refresh(self, **kwargs):
        raw = dict(refresh_saved=True, provider_id=self.pid)
        raw.update(kwargs)
        return http.fetch_provider_models(raw, **self.paths)

    def state(self):
        state = bc.get_masked_cockpit_state(**self.paths)
        self.assertNotIn(self.key, json.dumps(state))
        return state["custom_providers"][0]

    def test_real_directory_roundtrip_and_retry_without_inference_or_pin_edits(self):
        requests = []
        replies = [(200, ["lab-2"]), (200, ["lab-3"]), (429, []), (401, []), (404, []), (200, ["lab-4"])]

        class Service(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                status, names = replies.pop(0)
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps({"data": [{"id": n} for n in names]}).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Service) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            try:
                self.save(base_url=f"http://127.0.0.1:{server.server_port}/v1", use_proxy="direct")
                initial = self.paths["config_path"].read_bytes()
                self.assertEqual(self.state()["directory"]["status"], "unknown")
                for expected in ("ok", "ok", "limited", "auth", "unsupported", "ok"):
                    self.assertEqual(self.refresh()["ok"], expected == "ok")
                    cfg = self.state()
                    self.assertEqual(cfg["source"], "localApi")
                    self.assertEqual(cfg["directory"]["status"], expected)
                    if 2 <= len(requests) <= 5:
                        self.assertEqual(cfg["catalog_models"], ["lab-3"])
                        self.assertEqual(cfg["directory"]["added"], ["lab-3"])
                    self.assertEqual(cfg["models"], ["lab-2"])
                    self.assertEqual(self.paths["config_path"].read_bytes(), initial)
                self.assertEqual(self.state()["catalog_models"], ["lab-4"])
                self.assertEqual(requests, [("/v1/models", "Bearer " + self.key)] * 6)
            finally:
                server.shutdown()

    def test_channel_source_by_origin_and_cli_cache_provenance(self):
        for url in ("https://api.openai.com.evil.invalid", "https://api.openai.com:8443",
                    "https://a" + "@" + "api.openai.com", "https://x.invalid/api.deepseek.com"):
            self.assertNotEqual(center.origin(url), "official")
        self.assertEqual(center.origin("https://api.deepseek.com/v1"), "official")
        self.paths["env_path"].write_text("OPENAI_BASE_URL=https://relay.invalid/v1\nOPENAI_API_KEY=" +
                                          self.key, encoding="utf8")
        bc.inspect_codex_auth_status.return_value = dict(installed=True, logged_in=True,
                                                        auth_mode="apikey", models=["gpt-example"])
        with mock.patch.object(model_sync, "codex_home", return_value=self.root):
            def sources():
                return {p["id"]: p for p in bc.get_masked_cockpit_state(**self.paths)["builtin_providers"]}
            self.assertEqual(sources()["watergate_openai"]["source"], "custom")
            self.assertEqual(sources()["codex"]["source"], "cli_api")
            self.assertFalse(sources()["codex"]["catalog_models"])
            self.assertFalse(self.refresh(provider_id="codex")["ok"])
            (self.root / "models_cache.json").write_text('{"models":[{"slug":"gpt-new"}]}', encoding="utf8")
            self.assertTrue(self.refresh(provider_id="codex")["ok"])
            self.assertEqual(sources()["codex"]["catalog_models"], ["gpt-new"])

    def test_disabled_unknown_draft_and_concurrent_refresh_do_not_fetch(self):
        self.save(enabled=False)
        with mock.patch.object(http, "query_model_list") as fetch:
            self.assertFalse(self.refresh()["ok"])
            self.assertFalse(self.refresh(provider_id="unknown")["ok"])
            self.save()
            self.assertFalse(self.refresh(base_url="https://wrong.invalid")["ok"])
            def fetch_once(spec):
                self.assertFalse(self.refresh()["ok"])
                return {"ok": True, "models": ["lab-3"]}
            fetch.assert_not_called()
            fetch.side_effect = fetch_once
            self.assertTrue(self.refresh()["ok"])
            fetch.assert_called_once()

    def test_cannot_send_or_save_old_key_to_different_endpoint(self):
        self.save()
        with (mock.patch.object(http, "query_model_list") as fetch,
              mock.patch.object(bc, "execute_protocol_call_sync") as inference):
            for change in (dict(protocol="anthropic"), dict(base_url="https://wrong.invalid/v1")):
                draft = dict(self.spec, id="custom_demo", name="Demo", models=["lab-2"])
                draft.update(change, api_key="__KEEP__")
                self.assertEqual(center.check_save(draft, **self.paths), center.REENTER)
                self.assertFalse(http.fetch_provider_models(draft, **self.paths)["ok"])
                self.assertFalse(http.test_provider_connectivity(draft, **self.paths)["ok"])
                self.assertFalse(center.check_save(dict(draft, api_key="new-fake-value"), **self.paths))
            self.paths["env_path"].write_text("DOMESTIC_API_KEY=" + self.key, encoding="utf8")
            for key in ("", "__KEEP__", None):
                draft = dict(action="save_builtin", id="domestic", base_url="https://wrong.invalid", api_key=key)
                self.assertEqual(center.check_save(draft, **self.paths), center.REENTER)
            self.assertFalse(center.check_save(dict(action="save_builtin", id="domestic"), **self.paths))
            fetch.assert_not_called()
            inference.assert_not_called()

    def test_test_result_is_separate_per_secret_and_not_a_catalog(self):
        self.save()
        with mock.patch.object(bc, "execute_protocol_call_sync", side_effect=[("  ", 1), ("private-fake-text", 3)]):
            for ok in (False, True):
                self.assertEqual(http.test_provider_connectivity(self.pid, **self.paths)["ok"], ok)
                d = self.state()["directory"]
                self.assertEqual(d["status"], "unknown")
                self.assertEqual(d["test_ok"], ok)
                self.assertEqual(d["test_model"], "lab-2")
                self.assertGreater(d["tested"], 0)
        raw = catalog._path(self.root).read_text(encoding="utf8")
        for word in (self.key, "private-fake-text", "relay.invalid", "Reply with OK"):
            self.assertNotIn(word, raw)
        self.save(api_key="other-synthetic-token")
        self.assertFalse(self.state()["directory"]["tested"])

    @skipUnless(shutil.which("node"), "Node.js needed for account-center interactions")
    def test_refresh_all_without_loss_of_form_or_routing_drafts(self):
        js = r"""
const assert = require("node:assert/strict"), code = require("fs").readFileSync("scripts/cockpit_assets/cockpit_config.js","utf8");
const esc = s=>String(s).replaceAll("<","&lt;"), uiT = (k,v)=>k + JSON.stringify(v||{}), showCfgToast=()=>{};
let CFG_STATE={builtin_providers:[{kind:"oauth",connected:true,id:"codex",source:"subscription"}],
  custom_providers:[{name:"<img src=x>",id:"a",provider_ref:"custom:a",enabled:true,has_key:true,
    directory:{status:"ok"},catalog_models:["lab-3"]},{provider_ref:"custom:b",name:"Off",enabled:false,has_key:true}],
  effective_slots:{fast:{primary:{provider_id:"custom:a",model:"lab-2"}}}};
const panel={querySelectorAll:()=>[],innerHTML:""}, form = {value:"unsaved"};
const document={getElementById:id=>id==="cfgModelCenter"?panel:id==="mcProgress"?null:form};
const routingDraftDirty=true, syncDraftSlotsFromState=()=>assert.fail("draft overwritten");
const calls=[];
async function apiCall(path,method,payload) {
  if (path==="/api/config/state") return {ok:true,data:{state:structuredClone(CFG_STATE)}};
  assert.equal(path,"/api/config/provider/models");
  calls.push(payload);
  return {ok:true};
}
const cut=code.slice(code.indexOf("function modelSources("),code.indexOf("function renderProvidersTab("));
eval(cut + "(async()=>{await Promise.all([refreshSources(),refreshSources()]);})()").then(()=>{
  assert.equal(form.value,"unsaved");
  assert.deepEqual(calls,[{provider_id:"custom:a",refresh_saved:true},{provider_id:"codex",refresh_saved:true}]);
  assert.ok(panel.innerHTML.includes("sources.missing"));
  assert.ok(panel.innerHTML.includes("lab-3"));
  assert.ok(!panel.innerHTML.includes("<img"));
});
"""
        proc.run([shutil.which("node"), "-e", js], check=True, timeout=10)
