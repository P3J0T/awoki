"""Compose the V2 entrypoint with real canonical claim/status/detach responses.

Only the host event stream and get/synthetic transport are fixtures. Python bridge
commands execute unchanged; a spawn wrapper redirects their state to this test's
root (production deliberately strips AWOKI_ROOT). No mock scope/status fields.
"""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import continuations
import project_workspace
from test_plugin_v2 import BUN, MODULES, ROOT

SCRIPT = r'''
import assert from "node:assert/strict";
const [entry, root, python, mode] = process.argv.slice(2);
const spawn = Bun.spawn.bind(Bun);
const receipts = [];
let detached = false, reads = 0;
const detach = () => {
  if (detached || mode === "attached" || mode === "explicit_unattached") return;
  const result = Bun.spawnSync([python, "-c", "import json,os; from pathlib import Path; import project_workspace as p; print(json.dumps(p.project_pause(Path(os.environ['AWOKI_ROOT']), session_id='ses_scope')))"],
    {env:{...process.env,AWOKI_ROOT:root}, stdout:"pipe",stderr:"pipe"});
  assert.equal(result.exitCode,0,new TextDecoder().decode(result.stderr));
  const paused = JSON.parse(new TextDecoder().decode(result.stdout));
  assert.equal(paused.status,"paused"); detached = true;
};
Bun.spawn = (args, options) => {
  const proc = spawn(args, {...options,env:{...options.env,AWOKI_ROOT:root}});
  const command = args[2];
  const output = new Response(proc.stdout).text();
  const completed = Promise.all([output,proc.exited]).then(([text,exit])=>{
    assert.equal(exit,0,text);
    const receipt=JSON.parse(text); receipts.push({command,receipt});
    if(command === "continuation-claim" && mode === "detach_after_claim") {
      assert.equal(receipt.status,"due"); detach();
    }
    return {text,exit};
  });
  return {stdout:new ReadableStream({async start(c){c.enqueue(new TextEncoder().encode((await completed).text));c.close()}}),
    stderr:proc.stderr, exited:completed.then(row=>row.exit),kill:signal=>proc.kill(signal)};
};
let close;
const stream = {[Symbol.asyncIterator](){return this},next(){return new Promise(resolve=>{close=resolve})}};
const prompts=[];
const {default:plugin}=await import(entry);
const stop=await plugin.setup({location:{directory:"/not-state"},options:{},
  session:{hook:async()=>{},get:async({sessionID})=>{
    reads++; if(reads===2 && mode==="detach_final_idle") detach();
    return {id:sessionID,time:{busy:1,idle:2}};
  },synthetic:async input=>{prompts.push(input);return {id:"msg_wake",sessionID:input.sessionID,type:"synthetic"}}},
  tool:{hook:async()=>{}},event:{subscribe({signal}){signal.addEventListener("abort",()=>close?.({done:true}));return stream}}});
try {
  for(let i=0;i<600;i++) {
    if(prompts.length || receipts.some(row=>row.command==="continuation-status" && row.receipt.continuation?.status==="claimed")) {
      await new Promise(r=>setTimeout(r,150)); break;
    }
    await new Promise(r=>setTimeout(r,10));
  }
  const claim=receipts.find(row=>row.command==="continuation-claim")?.receipt;
  assert.equal(claim?.status,"due","real canonical claim must have been acquired");
  if(mode.startsWith("detach_")) {
    assert.equal(detached,true);
    const p=Bun.spawnSync([python,"-c","import json,os; from pathlib import Path; import continuations as c; r=Path(os.environ['AWOKI_ROOT']); print(json.dumps({'status':c.status(r,'ses_scope'),'claim':c.claim_due(r,'ses_scope')}))"],{env:{...process.env,AWOKI_ROOT:root},stdout:"pipe",stderr:"pipe"});
    assert.equal(p.exitCode,0,new TextDecoder().decode(p.stderr));
    const actual=JSON.parse(new TextDecoder().decode(p.stdout));
    assert.equal(actual.status.scope_conflict,false,"canonical passive flag is intentionally weaker");
    assert.equal(actual.status.current_project_id,"");
    assert.equal(actual.claim.status,"scope_conflict");
    for(const key of ["generation","continuation_id","claimed_at","lease_until"])
      assert.equal(actual.status.continuation[key],claim.continuation[key],`detach must retain ${key}`);
    assert.equal(prompts.length,0,"canonical attached-origin detach must forbid pre-issue synthetic admission despite passive flag=false");
  } else assert.equal(prompts.length,1,"real permitted canonical scope should still wake once");
  console.log(JSON.stringify({mode,prompts:prompts.length,receipts}));
} finally {stop()}
'''


@unittest.skipUnless(BUN.is_file(), "real Bun toolchain required")
class ContinuationContractTests(unittest.TestCase):
    def exercise(self, mode):
        with tempfile.TemporaryDirectory(prefix="awoki-scope-contract-") as td:
            root = Path(td)
            project_workspace.project_create(root, "demo", session_id="ses_scope")
            if mode == "explicit_unattached":
                project_workspace.detach_session_project(root, session_id="ses_scope")
            result = continuations.schedule(root, "ses_scope", workflow="repository-readiness", phase="prepare",
                wait_tool="repository_prepare_status", wait_job_id="rpr_nonexistent", wait_seconds=2, project_id="demo")
            self.assertEqual(result["status"], "scheduled")
            # Fixture clock preparation only; poll/claim/status/detach are real.
            path = project_workspace.session_state_path(root, "ses_scope")
            state = json.loads(path.read_text())
            state["continuation"]["not_before"] = "2000-01-01T00:00:00Z"
            path.write_text(json.dumps(state))
            self.assertEqual(continuations.poll_due(root, "ses_scope")["status"], "ready")
            script = root / "exercise.ts"
            script.write_text(SCRIPT)
            env = {"HOME": td, "TMPDIR": os.environ["TMPDIR"], "PATH": os.environ["PATH"],
                   "LANG": "C.UTF-8", "NODE_PATH": str(MODULES), "PYTHONPATH": str(ROOT / ".harness")}
            result = subprocess.run([str(BUN), str(script), str(ROOT / ".opencode/plugins/awoki-continuity/index.ts"),
                                     td, sys.executable, mode], env=env, cwd=td, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            observed = json.loads(result.stdout)
            print("real-continuation-contract=" + json.dumps(observed, sort_keys=True))

    def test_real_detach_after_claim_forbids_submission(self):
        self.exercise("detach_after_claim")

    def test_real_detach_during_final_idle_forbids_submission(self):
        self.exercise("detach_final_idle")

    def test_real_attached_scope_remains_eligible(self):
        self.exercise("attached")

    def test_real_explicit_unattached_origin_remains_eligible(self):
        self.exercise("explicit_unattached")


if __name__ == "__main__":
    unittest.main()
