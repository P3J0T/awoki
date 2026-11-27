"""Real bridge persistence and checkpoint source-identity regressions (RR2/RR3)."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import opencode_events
import project_workspace
from test_plugin_v2 import BUN, MODULES, ROOT


class PathActivityContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="awoki-path-contract-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.sid = "ses_paths"
        project_workspace.project_create(self.root, "demo", session_id=self.sid)

    def activity(self, path):
        # Execute the actual CLI parser, normalizer, locks and persistence.
        env = {"HOME": str(self.root), "PATH": os.environ["PATH"], "TMPDIR": os.environ["TMPDIR"],
               "LANG": "C.UTF-8", "AWOKI_ROOT": str(self.root)}
        p = subprocess.run([sys.executable, str(ROOT / ".harness/opencode_events.py"), "activity",
                            "--session-id", self.sid, "--event", "file.edited", "--path", path],
                           env=env, cwd=self.root, capture_output=True, text=True, timeout=15)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def checkpoint_paths(self):
        result = opencode_events.checkpoint_session(self.root, self.sid, reason="identity-contract", force=True)
        self.assertEqual(result["status"], "checkpointed")
        saved = [json.loads(line) for line in project_workspace.paths_for(self.root, "demo").continuity.read_text().splitlines()]
        record = next(row for row in saved if row["id"] == result["reflection"]["id"])
        return [row["path"] for row in record["sources"]], record

    def test_dot_prefixed_identity_survives_actual_activity_and_checkpoint(self):
        paths = [".github/workflows/check.yml", ".env", "src/.hidden.py"]
        for path in paths:
            self.assertEqual(self.activity(path)["status"], "recorded")
        state = json.loads(project_workspace.session_state_path(self.root, self.sid).read_text())
        self.assertEqual(state["activity"]["changed_files"], paths)
        self.assertEqual(self.checkpoint_paths()[0], paths)

    def test_internal_significant_whitespace_survives_checkpoint(self):
        paths = ["src/ leading /trailing .py", "docs/two  spaces.md"]
        for path in paths:
            self.assertEqual(self.activity(path)["status"], "recorded")
        self.assertEqual(self.checkpoint_paths()[0], paths)

    def test_unsupported_outer_whitespace_rejected_without_fabricated_repair(self):
        for path in [" leading.py", "trailing.py ", " dir/file.py "]:
            with self.subTest(path=path):
                result = self.activity(path)
                self.assertEqual((result["status"], result.get("reason")), ("ignored", "unsupported_path_identity"))
        state = json.loads(project_workspace.session_state_path(self.root, self.sid).read_text())
        self.assertFalse(state.get("activity", {}).get("changed_files"))

    def test_valid_long_multicomponent_path_preserved_or_explicitly_rejected(self):
        accepted = "/".join(["segment" * 20] * 6 + ["file.py"])
        unsupported = "/".join(["segment" * 20] * 9 + ["file.py"])
        self.assertLess(len(accepted), 1000)
        self.assertGreater(len(unsupported), 1000)
        self.assertLess(len(unsupported), 2048)
        self.assertEqual(self.activity(accepted)["status"], "recorded")
        rejected = self.activity(unsupported)
        self.assertEqual((rejected["status"], rejected.get("reason")), ("ignored", "unsupported_path_identity"))
        self.assertEqual(self.checkpoint_paths()[0], [accepted])

    def test_ignored_paths_remain_ignored_before_any_identity_rewrite(self):
        for path in [".git/config", ".harness/state/session.json", ".pytest_cache/log", "src/__pycache__/x.pyc",
                     "node_modules/a.js", "SITUATION.md", "HANDOFF.md", "project-index.json"]:
            with self.subTest(path=path):
                result = self.activity(path)
                self.assertEqual((result["status"], result.get("reason")), ("ignored", "ignored_path"))
                self.assertEqual(result["path"], path)
        self.assertEqual(self.activity(".github/workflows/check.yml")["status"], "recorded")
        self.assertEqual(self.checkpoint_paths()[0], [".github/workflows/check.yml"])

    def test_unsafe_identities_rejected_not_normalized_into_other_files(self):
        for path in ["../escape", "src/../escape", "./src/a.py", "src//a.py", "src/./a.py", "src/a.py/", "C:\\a.py"]:
            with self.subTest(path=path):
                result = self.activity(path)
                self.assertEqual((result["status"], result.get("reason")), ("ignored", "unsupported_path_identity"))

    def test_no_rag_source_body_never_enters_activity_checkpoint_or_generated_views(self):
        path = self.root / "private.py"
        path.write_text("# awoki:no-rag\nPRIVATE_SOURCE_BODY_NEVER_FORWARD = 'local-only'\n")
        import indexing_policy
        self.assertTrue(indexing_policy._has_no_rag_marker(path, path.read_bytes()))
        self.assertEqual(self.activity("private.py")["status"], "recorded")
        references, record = self.checkpoint_paths()
        self.assertEqual(references, ["private.py"])
        pp = project_workspace.paths_for(self.root, "demo")
        rendered = json.dumps(record) + pp.continuity.read_text() + pp.situation.read_text() + pp.handoff.read_text()
        self.assertNotIn("PRIVATE_SOURCE_BODY_NEVER_FORWARD", rendered)

    def test_legacy_absolute_in_root_path_retains_supported_relative_identity(self):
        self.assertEqual(self.activity(str(self.root / ".github/workflows/check.yml"))["status"], "recorded")
        self.assertEqual(self.checkpoint_paths()[0], [".github/workflows/check.yml"])
        self.assertEqual(self.activity("/outside/root.py")["status"], "ignored")


BACKLOG_SCRIPT = r'''
import assert from "node:assert/strict";
const [entry,root,python,mode]=process.argv.slice(2);
const spawn=Bun.spawn.bind(Bun), calls=[], receipts=[];
let release,blocked=false;
const arg=(a,k)=>a.includes(k)?a[a.indexOf(k)+1]:"";
const tick=()=>new Promise(r=>setTimeout(r,2));
const until=async(predicate,label)=>{for(let i=0;i<3000;i++){if(predicate())return;await tick()}throw new Error(`timeout: ${label}`)};
Bun.spawn=(args,options)=>{
  const command=args[2], sid=arg(args,"--session-id");
  calls.push(args.slice(2));
  const proc=spawn(args,{...options,env:{...options.env,AWOKI_ROOT:root}});
  const gate=!blocked && (mode==="interrupted" ? command==="activity" && args.includes("--path")
    : command==="checkpoint" && sid==="ses_block");
  if(gate) blocked=true;
  const done=Promise.all([new Response(proc.stdout).text(),proc.exited]).then(async([text,exit])=>{
    assert.equal(exit,0,text);const result=JSON.parse(text);receipts.push({command,sid,result,args:args.slice(2)});
    if(gate)await new Promise(r=>{release=r});
    return {text,exit};
  });
  return {stdout:new ReadableStream({async start(c){c.enqueue(new TextEncoder().encode((await done).text));c.close()}}),
    stderr:proc.stderr,exited:done.then(r=>r.exit),kill:signal=>proc.kill(signal)};
};
let send;const queue=[];
const stream={[Symbol.asyncIterator](){return this},next(){return queue.length?Promise.resolve({value:queue.shift(),done:false}):new Promise(r=>{send=r})}};
let seq=0;const enqueue=(type,data)=>{const n=++seq;const e={id:`evt_${n}`,type,data,created:100,durable:{aggregateID:data.sessionID,seq:n,version:1}};
  if(send){const r=send;send=undefined;r({value:e,done:false})}else queue.push(e)};
const sid="ses_paths", hooks=new Map();let signal;
const {default:plugin}=await import(entry);
const stop=await plugin.setup({location:{directory:"/not-state"},options:{},
  session:{hook:async()=>{},get:async()=>{throw new Error("no automatic continuation")},synthetic:async()=>{throw new Error("no synthetic authority")}},
  tool:{hook:async(name,fn)=>hooks.set(name,fn)},event:{subscribe(options){signal=options.signal;signal.addEventListener("abort",()=>send?.({done:true}));return stream}}});
const human=id=>enqueue("session.inbox.enqueued",{sessionID:sid,inboxID:id,item:{type:"user",payload:{text:"PRIVATE_NEW_HUMAN"}}});
const native=(action)=>{
 const p=Bun.spawnSync([python,"-c",`import os; from pathlib import Path; import project_workspace as p; r=Path(os.environ['AWOKI_ROOT']); ${action}`],
   {env:{...process.env,AWOKI_ROOT:root},stdout:"pipe",stderr:"pipe"});
 assert.equal(p.exitCode,0,new TextDecoder().decode(p.stderr));
};
try{
  human("msg_old");
  await until(()=>receipts.some(r=>r.command==="user-turn"),"initial human persisted");
  if(mode!=="interrupted"){
    enqueue("session.execution.failed",{sessionID:"ses_block",error:{type:"unknown"}});
    await until(()=>release,"checkpoint blocked after real response");
  }
  const paths=[".github/workflows/check.yml","src/ leading /trailing .py","private.py"];
  const step={sessionID:sid,assistantMessageID:"msg_old_assistant",files:paths,finish:"stop",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0};
  enqueue("session.step.started",{sessionID:sid,assistantMessageID:step.assistantMessageID,agent:"build",model:{providerID:"fixture",id:"fixture"},started:1});
  enqueue(mode==="failed_step"?"session.step.failed":"session.step.ended",{...step,error:{type:"unknown"}});
  enqueue("session.execution.succeeded",{sessionID:sid});
  if(mode==="interrupted")await until(()=>release,"first actual path blocked");
  if(mode==="deleted" || mode==="recreated"){
    enqueue("session.deleted",{sessionID:sid});
    if(mode==="recreated")enqueue("session.created",{sessionID:sid});
  }else if(mode==="scope_switch"){
    await until(()=>queue.length===0 && send,"intake observed historical step before scope mutation");
    await hooks.get("execute.before")({tool:"awoki_project_open",info:{name:"project_open",options:{namespace:"awoki"}},
      sessionID:"ses_other",messageID:"msg_other",id:"call_switch",input:{name:"other",session_id:sid}});
    native("p.attach_session_project(r, 'other', session_id='ses_paths')");
  }else if(mode==="detached")native("p.detach_session_project(r, session_id='ses_paths')");
  else if(mode==="unload")stop();
  else if(mode==="execution_started")enqueue("session.execution.started",{sessionID:sid});
  else human("msg_newest");
  // Do not await each event: let intake observe all boundaries while drain waits.
  if(!["deleted","recreated","scope_switch","detached","unload","execution_started"].includes(mode))
    await until(()=>receipts.some(r=>r.command==="user-turn" && arg(r.args,"--message-id")==="msg_newest"),"new human persisted behind blocked drain");
  else for(let i=0;i<30;i++)await tick();
  release();
  if(mode==="unload"){
    await tick();assert.equal(signal.aborted,true);
    assert.equal(calls.filter(a=>a[0]==="activity"&&a.includes("--path")).length,0);
  }else{
    enqueue("session.execution.failed",{sessionID:"ses_flush",error:{type:"unknown"}});
    await until(()=>receipts.some(r=>r.command==="checkpoint"&&r.sid==="ses_flush"),"ordered queue drained");
    const changes=receipts.filter(r=>r.command==="activity"&&r.args.includes("--path"));
    const preserve=["backlog","interrupted","failed_step","execution_started"].includes(mode);
    assert.deepEqual(changes.map(r=>arg(r.args,"--path")),preserve || mode==="detached"?paths:[],"observed historical files survive human/execution authority revocation, not deletion/unload/scope revocation");
    if(preserve)assert.ok(changes.every(r=>r.result.status==="recorded"));
    if(mode==="detached")assert.ok(changes.every(r=>r.result.reason==="session_not_attached"),"canonical attachment guard refuses detached history");
    const terminals=calls.filter(a=>a[0]==="agent-turn-terminal"&&arg(a,"--message-id")==="msg_old_assistant");
    if(mode!=="detached")assert.equal(terminals.length,0,"old authority work cannot run after an observed revocation");
    assert.ok(terminals.every(a=>arg(a,"--parent-message-id")===""),"historical diagnostics never claim a new human parent");
    // Fresh idle checkpoints preserved history; the stale queued idle must not run.
    if(preserve || ["deleted","recreated","scope_switch"].includes(mode))
      assert.equal(calls.filter(a=>a[0]==="checkpoint"&&arg(a,"--reason")==="session.idle").length,0);
    if(preserve){
      enqueue("session.execution.succeeded",{sessionID:sid});
      await until(()=>receipts.some(r=>r.command==="checkpoint"&&r.sid===sid),"fresh idle checkpoint");
      const checkpoint=calls.findIndex(a=>a[0]==="checkpoint"&&arg(a,"--session-id")===sid);
      assert.ok(calls.slice(0,checkpoint).filter(a=>a[0]==="activity"&&a.includes("--path")).length===paths.length,"all file projections precede the fresh checkpoint");
    }
  }
  assert.ok(!JSON.stringify(calls).includes("PRIVATE_"),"no prompt/source/reasoning bodies on bridge argv");
  console.log(JSON.stringify({mode,calls,receipts}));
}finally{stop()}
'''


@unittest.skipUnless(BUN.is_file(), "real Bun toolchain required")
class BackloggedPathActivityTests(unittest.TestCase):
    def exercise(self, mode):
        with tempfile.TemporaryDirectory(prefix="awoki-backlog-contract-") as td:
            root = Path(td)
            project_workspace.project_create(root, "demo", session_id="ses_paths")
            project_workspace.project_create(root, "other", session_id="ses_other")
            private = root / "private.py"
            private.write_text("# awoki:no-rag\nPRIVATE_SOURCE_BODY_NEVER_FORWARD\n")
            import indexing_policy
            self.assertTrue(indexing_policy._has_no_rag_marker(private, private.read_bytes()))
            script = root / "exercise.ts"
            script.write_text(BACKLOG_SCRIPT)
            env = {"HOME": td, "TMPDIR": os.environ["TMPDIR"], "PATH": os.environ["PATH"], "LANG": "C.UTF-8",
                   "NODE_PATH": str(MODULES), "PYTHONPATH": str(ROOT / ".harness")}
            p = subprocess.run([str(BUN), str(script), str(ROOT / ".opencode/plugins/awoki-continuity/index.ts"),
                                td, sys.executable, mode], env=env, cwd=td, capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            observed = json.loads(p.stdout)
            print("real-backlog-contract=" + json.dumps({"mode": mode, "receipts": [
                {"command": row["command"], "session_id": row["sid"],
                 "result": {key: value for key, value in row["result"].items()
                            if key in {"status", "reason", "activity", "reflection", "current_turn"}}}
                for row in observed["receipts"]]}, sort_keys=True))
            if mode in {"backlog", "interrupted", "failed_step", "execution_started"}:
                rows = [json.loads(line) for line in project_workspace.paths_for(root, "demo").continuity.read_text().splitlines()]
                record = next(row for row in rows if row.get("metadata", {}).get("checkpoint_reason") == "session.idle")
                self.assertEqual([row["path"] for row in record["sources"]],
                                 [".github/workflows/check.yml", "src/ leading /trailing .py", "private.py"])
                self.assertNotIn("PRIVATE_SOURCE_BODY_NEVER_FORWARD", json.dumps(rows))
                import agent_runtime
                runtime = agent_runtime.status(root, "ses_paths")
                if mode != "execution_started":
                    self.assertEqual(runtime["current_turn"]["user_message_id"], "msg_newest")
                    self.assertNotEqual(runtime["runtime_state"], "completed")
            elif mode == "scope_switch":
                for name in ["demo", "other"]:
                    self.assertNotIn(".github/workflows/check.yml", project_workspace.paths_for(root, name).continuity.read_text())

    def test_observed_files_survive_blocked_drain_new_human(self):
        self.exercise("backlog")

    def test_interrupted_multipath_loop_retains_remaining_historical_files(self):
        self.exercise("interrupted")

    def test_failed_step_files_survive_blocked_drain_new_human(self):
        self.exercise("failed_step")

    def test_execution_start_revokes_authority_not_historical_files(self):
        self.exercise("execution_started")

    def test_deleted_session_drops_queued_historical_files(self):
        self.exercise("deleted")

    def test_recreated_session_does_not_revive_prior_lifetime_files(self):
        self.exercise("recreated")

    def test_explicit_other_session_scope_switch_drops_old_project_files(self):
        self.exercise("scope_switch")

    def test_external_detach_refuses_queued_files(self):
        self.exercise("detached")

    def test_unload_drops_queued_files(self):
        self.exercise("unload")


if __name__ == "__main__":
    unittest.main()
