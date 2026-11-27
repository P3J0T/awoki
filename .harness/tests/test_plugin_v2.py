"""Behavioral contracts against the real OpenCode 2 plugin entrypoint (Bun)."""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
LOCAL_MODULES = ROOT / ".opencode/node_modules"
MODULES = Path(os.environ.get("AWOKI_PLUGIN_NODE_MODULES", LOCAL_MODULES if LOCAL_MODULES.is_dir()
                              else ROOT.parent / "toolchain/v2/node_modules"))
PACKAGED_BUN = MODULES / "@oven/bun-linux-aarch64/bin/bun"
BUN = PACKAGED_BUN if PACKAGED_BUN.is_file() else Path(shutil.which("bun") or "/nonexistent-bun")

SCRIPT = r'''
import assert from "node:assert/strict";
const scenario = process.argv[3];
const nativeSetTimeout=globalThis.setTimeout, nativeClearTimeout=globalThis.clearTimeout;
const activeDeadlines=new Set(); let deadlineFires=0;
globalThis.setTimeout=(fn,ms,...args)=>{
  let handle;
  handle=nativeSetTimeout(()=>{activeDeadlines.delete(handle); if(ms===15000) deadlineFires++; fn(...args)},
    scenario.startsWith("hostwait_") && scenario.endsWith("timeout") && ms===15000 ? 5 : ms);
  if(ms===15000) activeDeadlines.add(handle);
  return handle;
};
globalThis.clearTimeout=handle=>{activeDeadlines.delete(handle); return nativeClearTimeout(handle)};
const {default: plugin} = await import(process.argv[2]);
assert.equal(plugin?.id, "awoki.continuity", "V2 needs a stable plugin definition, not a V1 factory");
const sessionHooks = new Map(), toolHooks = new Map();
let signal;
const calls = [], payloads = [], prompts = [], spawnOptions = [];
let continuation = false;
let recoveryRelease, blockRecovery = false, killed = 0;
let failUsers = 0;
let blockClaim=false, claimRelease, blockIdle=false, idleRelease;
let blockUser=false, userRelease;
let blockCheckpoint=false, checkpointRelease;
let blockSynthetic=false, syntheticRelease; const commits=[];
let continuationState="claimed", continuationGeneration=1;
let scopeConflict=false;
const claimedRecord=()=>({project_id:"demo",origin_project_id:"demo",status:continuationState,generation:continuationGeneration,continuation_id:"cnt_real",claimed_at:"2026-11-24T00:00:00Z",lease_until:"2099-01-01T00:00:00Z",workflow:"repository-readiness"});
const arg = (a, flag) => a[a.indexOf(flag) + 1];
Bun.spawn = function(args, options) {
  calls.push(args.slice(2)); spawnOptions.push({args,options});
  if (options.stdin !== "ignore") payloads.push(options.stdin.text().then(JSON.parse));
  const cmd = args[2], mid = arg(args, "--message-id"), sid = arg(args, "--session-id");
  const result = cmd === "user-turn" ? {status: "marked", agent_runtime: {status: "user_turn_recorded", current_turn: {user_message_id: mid}}}
    : cmd === "context" ? {context:"Awoki bounded reference state"}
    : cmd === "recovery-context" ? {status: "ok", session_id: sid, context: "Awoki verified recovery; acceptance_run_next first", acceptance_run_id: "acr_active"}
    : cmd === "continuation-pending" && continuation ? {pending:[{session_id:"ses_v2",continuation:scenario==="restored_claimed"
      ? {...claimedRecord(),lease_until:"2020-01-01T00:00:00Z"} : {status:"ready",not_before:"2020-01-01T00:00:00Z",generation:1}}]}
    : cmd === "continuation-claim" && continuation ? {status:"due",continuation:claimedRecord()}
    : cmd === "continuation-status" ? {status: "ok", current_project_id:"demo", scope_conflict:scopeConflict, continuation: continuation ? claimedRecord() : {status: "done"}}
    : {};
  if(cmd==="continuation-cancel") continuationState="cancelled";
  return {stdout: new Response(JSON.stringify(result)).body, stderr: new Response("").body,
    exited: cmd === "continuation-claim" && blockClaim ? new Promise(resolve=>{claimRelease=resolve})
      : cmd === "checkpoint" && blockCheckpoint ? new Promise(resolve=>{checkpointRelease=resolve})
      : cmd === "user-turn" && blockUser ? new Promise(resolve=>{userRelease=resolve})
      : cmd === "user-turn" && failUsers-- > 0 ? Promise.resolve(1)
      : cmd === "recovery-context" && blockRecovery ? new Promise(resolve => {recoveryRelease = resolve}) : Promise.resolve(0), kill() {killed++}};
};
let send, close;
const events = [];
const queue = [];
const stream = {
  [Symbol.asyncIterator]() {return this},
  next() {return queue.length ? Promise.resolve({value: queue.shift(), done:false}) : new Promise(resolve => {send = resolve})},
};
const ctx = {
  location: {directory: "/not-the-harness-or-session"}, options: {},
  session: {hook: async (name, fn) => {sessionHooks.set(name, fn)},
    // Pinned Promise adapter accepts only input, not request options. These
    // promises deliberately ignore abort; issuing and committing are distinct.
    synthetic: async value => {
      prompts.push(value);
      if(blockSynthetic) await new Promise(resolve=>{syntheticRelease=resolve});
      commits.push(value);
      return {sessionID:value.sessionID,id:"msg_resume",type:"synthetic"};
    }, get: async ({sessionID}) => {
      if(blockIdle) await new Promise(resolve=>{idleRelease=resolve});
      return {id:sessionID,time:{busy:1,idle:2}};
    }},
  tool: {hook: async (name, fn) => {toolHooks.set(name, fn)}, list: async () => []},
  event: {subscribe(options) {signal = options.signal; signal.addEventListener("abort", () => send?.({done:true})); return stream}},
};
const cleanup = await plugin.setup(ctx);
const tick = () => new Promise(resolve => setImmediate(resolve));
const enqueue = (type, data, id = `evt_${events.length}`, seq = events.length+1) => {
  const event = {type, data, id, created: 100, durable:{aggregateID:data.sessionID,seq,version:1}}; events.push(event);
  if(send) {const resolve = send; send = undefined; resolve({value:event, done:false})} else queue.push(event);
};
const emit = async (...args) => {
  enqueue(...args);
  for(let i=0;i<15;i++) await tick();
};
const sid = "ses_v2";
const user = (id) => emit("session.inbox.enqueued", {sessionID:sid, inboxID:id, item:{type:"user", delivery:"steer", payload:{text:"PRIVATE_PROMPT"}}});
const info = (name="project_open", namespace="awoki") => ({name, options:{namespace}});
const tool = (name="project_open", extra={}) => ({tool:`awoki_${name}`, info:info(name), sessionID:sid, messageID:"msg_answer", id:"call_1", agent:"build", codemode:false, input:{}, ...extra});
try {
if(scenario === "lifecycle") {
  assert.equal(typeof cleanup, "function"); assert.ok(signal);
  assert.ok(sessionHooks.has("context")); assert.ok(sessionHooks.has("compaction"));
  assert.ok(!sessionHooks.has("prompt"), "pre-admission prompt must not count as a human");
  cleanup(); assert.equal(signal.aborted, true);
  await new Promise(resolve => setTimeout(resolve, 80));
  assert.equal(calls.filter(a => a[0] === "continuation-pending").length, 0, "unload must cancel bootstrap timer");
} else if(scenario === "deleted_session") {
  await user("msg_human");
  const t = tool("todowrite",{tool:"todowrite",info:{name:"todowrite",options:{}},input:{todos:[]}});
  await toolHooks.get("execute.before")(t);
  await emit("session.deleted",{sessionID:sid});
  const before=calls.length;
  await toolHooks.get("execute.after")({...t,status:"completed",result:{output:{todos:[]}}});
  const request={sessionID:sid,messages:[{id:"msg_user",role:"user",content:[]}],system:[],tools:{},options:{}};
  await sessionHooks.get("context")(request);
  await user("msg_delayed");
  assert.equal(calls.length,before,"late hooks/events must not recreate deleted session state");
} else if(scenario === "terminal_metadata") {
  await user("msg_human");
  const start = mid => emit("session.step.started",{sessionID:sid,assistantMessageID:mid,agent:"build",model:{providerID:"fixture",id:"fixture"},started:10});
  const ended = (mid,finish) => emit("session.step.ended",{sessionID:sid,assistantMessageID:mid,finish,tokens:{input:2,output:3,reasoning:1,cache:{read:0,write:0}},cost:0});
  await start("msg_tools");
  await emit("session.reasoning.ended",{sessionID:sid,assistantMessageID:"msg_tools",ordinal:0,text:"PRIVATE_REASONING"});
  await emit("session.tool.input.started",{sessionID:sid,assistantMessageID:"msg_tools",id:"tool_1",name:"read"});
  await emit("session.tool.success",{sessionID:sid,assistantMessageID:"msg_tools",id:"tool_1",executed:false,content:[{type:"text",text:"PRIVATE_RESULT"}]});
  await ended("msg_tools","tool-calls"); await emit("session.execution.succeeded",{sessionID:sid});
  const terminals=()=>calls.filter(a=>a[0]==="agent-turn-terminal");
  assert.equal(terminals().length,1,"V2 terminal metadata remains observable even when attribution is unknown");
  assert.equal(arg(terminals()[0],"--parent-message-id"),"");
  assert.ok(terminals()[0].includes("--has-reasoning")); assert.ok(terminals()[0].includes("--has-tool"));
  assert.ok(!terminals()[0].includes("--has-text")); assert.equal(arg(terminals()[0],"--tool-executions-completed"),"1");
  await user("msg_newest"); await start("msg_answer");
  await emit("session.text.ended",{sessionID:sid,assistantMessageID:"msg_answer",ordinal:0,text:"PRIVATE_ANSWER"});
  await ended("msg_answer","stop"); await emit("session.execution.succeeded",{sessionID:sid});
  assert.equal(terminals().length,2); assert.equal(arg(terminals()[1],"--parent-message-id"),"");
  assert.ok(terminals()[1].includes("--has-text"));
  await emit("session.compaction.ended",{sessionID:sid,reason:"manual",text:"PRIVATE_SUMMARY",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0});
  await emit("session.execution.succeeded",{sessionID:sid}); assert.equal(terminals().length,2,"compaction summaries cannot become terminal answers");
  await start("msg_interrupted");
  await emit("session.execution.interrupted",{sessionID:sid,reason:"user"});
  assert.equal(terminals().length,3);
  assert.equal(arg(terminals()[2],"--error-type"),"aborted");
  assert.ok(!terminals()[2].includes("--step-finish-seen"),"execution interruption is not a step finish event");
} else if(scenario === "unload_pending") {
  blockRecovery=true;
  const request={sessionID:sid,messages:[{id:"msg_user",role:"user",content:[{type:"text",text:"PRIVATE_PROMPT"}]}],system:[],tools:{},options:{}};
  const pending=sessionHooks.get("context")(request);
  for(let i=0;i<100&&!recoveryRelease;i++) await tick(); assert.ok(recoveryRelease);
  await cleanup();
  assert.equal(await Promise.race([pending.then(()=>true),new Promise(resolve=>setTimeout(()=>resolve(false),100))]),true,"unload releases owned subprocess waits");
  assert.equal(killed,1,"unload kills the hanging bridge");
  assert.equal(request.messages[0].content.length,1,"late recovery is never delivered after unload");
} else if(scenario === "continuation") {
  continuation=true;
  await new Promise(resolve => setTimeout(resolve,220));
  assert.equal(prompts.length,1,"restore claims one due continuation and wakes with a V2 synthetic message");
  assert.equal(prompts[0].sessionID,sid); assert.equal(prompts[0].delivery,"queue"); assert.equal(prompts[0].resume,true);
  assert.ok(prompts[0].text.includes("project_continuation_status"));
  assert.equal(calls.filter(a=>a[0]==="user-turn").length,0,"automatic continuation cannot become human authority");
  assert.equal(calls.filter(a=>a[0]==="continuation-release").length,0,"admission is not model completion: retain claim lease");
  const count=calls.length; await cleanup(); await new Promise(resolve=>setTimeout(resolve,100)); assert.equal(calls.length,count);
  const spawn = spawnOptions[0];
  assert.equal(spawn.args[1],process.argv[2].replace(".opencode/plugins/awoki-continuity/index.ts",".harness/opencode_events.py"));
  assert.equal(spawn.options.env.OPENAI_API_KEY,undefined); assert.equal(spawn.options.env.ANTHROPIC_API_KEY,undefined);
  assert.ok(spawn.options.env.PATH); assert.ok(spawn.options.env.HOME);
} else if(scenario === "compaction_recovery") {
  await user("msg_human");
  const make = () => ({sessionID:sid,system:[{type:"text",text:"existing system"}],
    messages:[{id:"msg_checkpoint",role:"user",content:[{type:"text",text:"PRIVATE_SUMMARY"}]},
              {id:"msg_human",role:"user",content:[{type:"text",text:"PRIVATE_NEWEST"}]}],tools:{},options:{}});
  const first = make(), original = first.messages.at(-1);
  await sessionHooks.get("context")(first);
  assert.equal(first.messages.length,2); assert.equal(first.system.length,1);
  assert.equal(original.content.length,1,"recovery never mutates retained canonical objects");
  assert.equal(first.messages.at(-1).content.length,2,"fresh instance delivers bounded recovery without parsing summary prose");
  const reads = () => calls.filter(a=>a[0]==="recovery-context").length;
  assert.equal(reads(),1); await sessionHooks.get("context")(make()); assert.equal(reads(),1);
  await emit("session.compaction.started",{sessionID:sid,reason:"auto",inputID:"msg_compaction"},"evt_compaction_start");
  const during = make(); await sessionHooks.get("context")(during); assert.equal(during.messages.at(-1).content.length,1);
  const reference = make(); await sessionHooks.get("compaction")(reference);
  assert.ok(reference.messages.at(-1).content.at(-1).text.includes("summarization only"));
  await emit("session.compaction.ended",{sessionID:sid,reason:"auto",text:"PRIVATE_SUMMARY",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0},"evt_compaction_end");
  await emit("session.compaction.ended",{sessionID:sid,reason:"auto",text:"PRIVATE_SUMMARY",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0},"evt_compaction_end");
  assert.equal(calls.filter(a=>a[0]==="compacted").length,1,"duplicate native events cannot advance generation twice");
  assert.ok(calls.some(a=>a[0]==="compaction-trigger" && arg(a,"--trigger")==="automatic_context_pressure"));
  const after = make(); await sessionHooks.get("context")(after);
  assert.equal(after.messages.at(-1).content.length,2); assert.equal(reads(),2);
  await emit("session.compaction.started",{sessionID:sid,reason:"manual",inputID:"msg_manual"},"evt_manual_start");
  await emit("session.compaction.ended",{sessionID:sid,reason:"manual",text:"PRIVATE_SUMMARY",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0},"evt_manual_end");
  assert.ok(calls.some(a=>a[0]==="compaction-trigger" && arg(a,"--trigger")==="explicit_request"));
  blockRecovery=true; const raced=make(); const pending=sessionHooks.get("context")(raced);
  for(let i=0;i<100 && !recoveryRelease;i++) await tick(); assert.ok(recoveryRelease);
  await user("msg_newer"); recoveryRelease(0); await pending;
  assert.equal(raced.messages.at(-1).content.length,1,"newer accepted human invalidates an in-flight snapshot");
  const next=make(); next.messages.at(-1).id="msg_newer"; await sessionHooks.get("context")(next);
  assert.ok(next.messages.at(-1).content.at(-1).text.includes("unknown")); assert.equal(reads(),3,"a raced snapshot is not retried");
} else if(scenario === "admission_todos") {
  await emit("session.inbox.enqueued",{sessionID:sid,inboxID:"msg_synthetic",item:{type:"synthetic",payload:{text:"PRIVATE_SYNTHETIC"},delivery:"steer"}});
  await user("msg_human1"); await user("msg_human1");
  assert.deepEqual(calls.filter(a=>a[0]==="user-turn").map(a=>arg(a,"--message-id")),["msg_human1"]);
  const t = tool("todowrite",{tool:"todowrite",info:info("todowrite",undefined),input:{todos:[{content:"PRIVATE_TODO",status:"pending"}]}});
  t.info.options = {};
  await toolHooks.get("execute.before")(t);
  await user("msg_human2");
  await toolHooks.get("execute.after")({...t,status:"completed",result:{output:{todos:t.input.todos},metadata:{todos:t.input.todos}}});
  const todo = await payloads.at(-1);
  assert.equal(todo.source_user_message_id,"","public event/hook transport cannot prove invocation-time human freshness");
  assert.deepEqual(todo.todos,[{id:"",content:"PRIVATE_TODO",status:"pending",priority:"medium",content_truncated:false}]);
  const count = payloads.length;
  await toolHooks.get("execute.after")({...t,status:"error",error:{message:"PRIVATE_ERROR"}});
  await toolHooks.get("execute.after")({...t,status:"completed",result:{output:{todos:"bad"}}});
  assert.equal(payloads.length,count,"failed/malformed results cannot clear previous TODOs");
  const clear = {...t,id:"call_clear",input:{todos:[]}};
  await toolHooks.get("execute.before")(clear);
  await toolHooks.get("execute.after")({...clear,status:"completed",result:{output:{todos:[]}}});
  assert.deepEqual((await payloads.at(-1)).todos,[]);
  assert.equal((await payloads.at(-1)).source_user_message_id,"","a quiet fixture cannot manufacture a host freshness barrier");
  await emit("session.step.started",{sessionID:sid,assistantMessageID:"msg_answer",agent:"build",model:{providerID:"fixture",id:"fixture"},started:10});
  await emit("session.text.ended",{sessionID:sid,assistantMessageID:"msg_answer",ordinal:0,text:"PRIVATE_ANSWER"});
  await emit("session.step.ended",{sessionID:sid,assistantMessageID:"msg_answer",finish:"stop",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0});
  await emit("session.execution.succeeded",{sessionID:sid});
  assert.ok(calls.filter(a=>a[0]==="agent-turn-terminal").every(a=>arg(a,"--parent-message-id")===""),"V2 has no exact parent linkage: never fabricate attribution");
  assert.ok(calls.some(a=>a[0]==="checkpoint" && arg(a,"--reason")==="session.idle"));
} else if(scenario === "intake_eof") {
  continuation=true;
  for(let i=0;i<20&&!send;i++) await tick(); assert.ok(send);
  const finish=send; send=undefined; finish({done:true});
  for(let i=0;i<20;i++) await tick();
  assert.equal(signal.aborted,true,"closed live transport must revoke automatic authority and owned resources");
  await new Promise(r=>setTimeout(r,140));
  assert.equal(calls.length,0,"no bootstrap wake after live transport closes");
} else if(scenario === "intake_bounds") {
  blockCheckpoint=true;
  enqueue("session.execution.failed",{sessionID:sid,error:{type:"unknown"}});
  for(let i=0;i<100&&!checkpointRelease;i++) await tick(); assert.ok(checkpointRelease);
  for(let i=0;i<200;i++) enqueue("session.step.started",{sessionID:sid,assistantMessageID:`msg_${i}`,agent:"build",model:{providerID:"fixture",id:"fixture"},started:10});
  for(let i=0;i<40;i++) await tick();
  assert.equal(signal.aborted,true,"bounded non-admission intake fails closed on overload");
  assert.equal(killed,1,"overload releases the wedged owned bridge");
  assert.equal(activeDeadlines.size,0);
  const before=calls.length;
  blockCheckpoint=false; checkpointRelease(0);
  await user("msg_late_after_overload");
  assert.equal(calls.length,before,"overload cannot leak queued bridge work or accept late humans");
} else if(scenario === "changed_files") {
  await user("msg_human");
  await emit("file.watcher.updated",{path:"src/unlocated.ts"});
  await emit("session.step.started",{sessionID:sid,assistantMessageID:"msg_edit",agent:"build",model:{providerID:"fixture",id:"fixture"},started:10});
  const data={sessionID:sid,assistantMessageID:"msg_edit",finish:"stop",tokens:{input:0,output:0,reasoning:0,cache:{read:0,write:0}},cost:0,
    files:["src/x.ts","src/x.ts","docs/readme.md","/absolute","../escape","src/../escape","C:\\escape","\\\\server\\secret","bad\u0000path","x".repeat(2049),...Array.from({length:100},(_,i)=>`src/file${i}.ts`)]};
  await emit("session.step.ended",data,"evt_files");
  await emit("session.step.ended",data,"evt_files");
  for(let i=0;i<150;i++) await tick();
  await emit("session.execution.succeeded",{sessionID:sid});
  const changes=calls.filter(a=>a[0]==="activity" && a.includes("--path"));
  assert.deepEqual(changes.slice(0,2).map(a=>arg(a,"--path")),["src/x.ts","docs/readme.md"],"session-linked native file evidence survives");
  assert.equal(changes.length,30,"deduplicated bounded changed-file projection, no duplicate event or unlocated watcher attribution");
  assert.ok(changes.every(a=>arg(a,"--session-id")===sid && arg(a,"--event")==="file.edited"));
  const idle=calls.findIndex(a=>a[0]==="checkpoint"&&arg(a,"--reason")==="session.idle");
  assert.ok(idle>calls.lastIndexOf(changes.at(-1)),"changed-file projection precedes idle checkpoint");
} else if(scenario === "restored_claimed") {
  continuation=true;
  await new Promise(r=>setTimeout(r,250));
  assert.equal(prompts.length,0,"restart cannot distinguish an ambiguous committed admission from a crashed pre-issue claim");
  assert.equal(calls.filter(a=>a[0]==="continuation-claim").length,0,"expired V2 claims require explicit reconciliation, never blind resubmission");
} else if(scenario.startsWith("hostwait_")) {
  continuation=true;
  const synthetic=scenario.includes("synthetic"), timeout=scenario.endsWith("timeout");
  if(synthetic) blockSynthetic=true; else blockIdle=true;
  for(let i=0;i<500 && !(synthetic ? syntheticRelease : idleRelease);i++) await new Promise(r=>nativeSetTimeout(r,2));
  assert.ok(synthetic ? syntheticRelease : idleRelease,"host call was actually issued");
  if(!timeout) assert.ok(activeDeadlines.size>0,"owned host waits need deadlines, not ignored signal options");
  if(timeout) {
    await new Promise(r=>nativeSetTimeout(r,30));
    assert.ok(deadlineFires>0,"host wait settled through a local deadline");
    assert.equal(activeDeadlines.size,0,"local host wait is released although underlying operation is pending");
    for(let i=0;i<3;i++) await emit("session.execution.succeeded",{sessionID:sid});
    await new Promise(r=>nativeSetTimeout(r,130));
    assert.equal(prompts.length,synthetic?1:0,"ambiguous admission cannot be retried by idle/lease timers");
    assert.equal(calls.filter(a=>a[0]==="continuation-release").length,0,"ambiguous host outcome is not a retryable failure");
  }
  cleanup(); await tick();
  assert.equal(activeDeadlines.size,0,"unload settles owned waits and clears deadlines");
  const before=calls.length;
  if(synthetic) {blockSynthetic=false; syntheticRelease()} else {blockIdle=false; idleRelease()}
  await new Promise(r=>nativeSetTimeout(r,30));
  assert.equal(calls.length,before,"late host resolution cannot cause plugin work after unload");
  assert.equal(prompts.length,synthetic?1:0);
  assert.equal(commits.length,synthetic?1:0,"local bounding cannot undo an already-issued uninterruptible host commit");
} else if(scenario === "backlogged_humans") {
  await user("msg_old");
  blockUser=true;
  enqueue("session.inbox.enqueued",{sessionID:sid,inboxID:"msg_middle",item:{type:"user"}});
  for(let i=0;i<100&&!userRelease;i++) await tick(); assert.ok(userRelease);
  // Real async-iterator backlog: admissions do not wait for bridge settlement.
  for(let i=0;i<200;i++) enqueue("session.inbox.enqueued",{sessionID:sid,inboxID:`msg_queued_${i}`,item:{type:"user"}});
  for(let i=0;i<20;i++) await tick();
  const t=tool("todowrite",{tool:"todowrite",info:{name:"todowrite",options:{}},input:{todos:[]}});
  await toolHooks.get("execute.before")(t);
  blockUser=false; userRelease(0);
  for(let i=0;i<50;i++) await tick();
  await toolHooks.get("execute.after")({...t,status:"completed",result:{output:{todos:[]}}});
  const source=(await payloads.at(-1)).source_user_message_id;
  assert.ok(source==="" || source==="msg_queued_199","TODO cannot claim stale human behind bridge backlog");
  const writes=calls.filter(a=>a[0]==="user-turn").map(a=>arg(a,"--message-id"));
  assert.equal(writes.at(-1),"msg_queued_199","newest observation survives a blocked older write");
  assert.ok(writes.length<=3,"bounded persistence coalesces queued intermediate humans");
} else if(scenario.startsWith("authority_")) {
  continuation=true;
  const idle=scenario.includes("idle"), deletion=scenario.includes("delete"), replaced=scenario.includes("replaced");
  if(idle) blockIdle=true; else blockClaim=true;
  for(let i=0;i<500 && !(idle ? idleRelease : claimRelease);i++) await new Promise(r=>setTimeout(r,2));
  assert.ok(idle ? idleRelease : claimRelease,"timer reached controlled await");
  if(scenario.includes("scope")) scopeConflict=true;
  else if(replaced) continuationGeneration=2;
  else if(deletion) await emit("session.deleted",{sessionID:sid});
  else await user("msg_new_authority");
  if(idle) {blockIdle=false; idleRelease()} else {blockClaim=false; claimRelease(0)}
  await new Promise(r=>setTimeout(r,120));
  assert.equal(prompts.length,0,"no stale synthetic issue after authority/claim boundary");
  if(idle) assert.equal(calls.filter(a=>a[0]==="continuation-claim").length,0,"revalidate authority after idle lookup before claiming");
  if(replaced) assert.equal(calls.filter(a=>a[0]==="continuation-release").length,0,"never release a replacement claim");
} else if(scenario === "human_out_of_order") {
  failUsers=1;
  const newer={sessionID:sid,inboxID:"msg_newer",item:{type:"user"}};
  await emit("session.inbox.enqueued",newer,"evt_newer",20);
  await emit("session.inbox.enqueued",{sessionID:sid,inboxID:"msg_unseen_older",item:{type:"user"}},"evt_older",10);
  await emit("session.inbox.enqueued",newer,"evt_newer",20);
  assert.deepEqual(calls.filter(a=>a[0]==="user-turn").map(a=>arg(a,"--message-id")),["msg_newer","msg_newer"],"older durable sequence cannot replace a newer human, including failed persistence replay");
} else if(scenario.startsWith("human_retry_")) {
  const mode=scenario.slice("human_retry_".length);
  failUsers=mode==="bounded" ? 100 : 1;
  const data={sessionID:sid,inboxID:"msg_failed",item:{type:"user",delivery:"steer",payload:{text:"PRIVATE_PROMPT"}}};
  await emit("session.inbox.enqueued",data,"evt_replayed");
  if(mode==="newer") await user("msg_newer");
  if(mode!=="idle") await emit("session.inbox.enqueued",data,"evt_replayed");
  if(mode==="idle" || mode==="bounded") {
    for(let i=0;i<4;i++) await emit("session.execution.succeeded",{sessionID:sid});
  }
  const writes=calls.filter(a=>a[0]==="user-turn").map(a=>arg(a,"--message-id"));
  assert.deepEqual(writes,mode==="newer" ? ["msg_failed","msg_newer"] : ["msg_failed","msg_failed"],"one retry by replay/idle, never stale or unbounded");
  await new Promise(resolve=>setTimeout(resolve,100));
  assert.equal(calls.filter(a=>a[0]==="user-turn").length,2,"no autonomous polling of failed human persistence");
} else if(scenario === "tools") {
  assert.ok(toolHooks.has("execute.before"));
  for(const codemode of [false,true]) {
    const e = tool("code_source_window", {codemode});
    await toolHooks.get("execute.before")(e);
    assert.equal(e.input.session_id,sid, "direct and Code Mode inner tools receive exact session identity");
  }
  const explicit = tool("project_open", {input:{session_id:"ses_explicit"}});
  await toolHooks.get("execute.before")(explicit); assert.equal(explicit.input.session_id,"ses_explicit");
  for(const e of [tool("project_open", {info:info("project_open",""),tool:"project_open"}),
                  tool("project_open", {info:info("project_open","other"),tool:"other_project_open"}),
                  tool("project_open", {info:info("awoki_project_open",""),tool:"awoki_project_open"}),
                  tool("project_open", {info:info("project_open","other"),tool:"awoki_project_open"}),
                  tool("project_open", {info:info("project_open"),tool:"awoki.project_open"}),
                  tool("project_open", {info:undefined,tool:"untrusted_awoki_project_open"}),
                  tool("project_open", {info:info("unrelated_project_open"),tool:"awoki_unrelated_project_open"})]) {
    await toolHooks.get("execute.before")(e); assert.equal(e.input.session_id,undefined,"suffix resemblance grants no identity");
  }
  await toolHooks.get("execute.after")(tool("acceptance_run_start", {status:"completed",result:{content:"PRIVATE_RESULT"}}));
  const before = calls.length;
  await toolHooks.get("execute.after")(tool("code_source_window", {status:"error",error:{message:"PRIVATE_ERROR"}}));
  assert.equal(calls.slice(before).filter(a=>a[0]==="activity").length,0,"failed calls are not successful activity");
  assert.equal(calls.slice(before).filter(a=>a[0]==="acceptance-tool" && arg(a,"--phase")==="completed").length,0);
  await toolHooks.get("execute.before")(tool("code_source_window",{codemode:true}));
  assert.ok(calls.some(a=>a[0]==="acceptance-tool" && arg(a,"--tool")==="code_source_window" && arg(a,"--phase")==="started"));
  await toolHooks.get("execute.after")(tool("code_source_window", {status:"completed",result:{content:"PRIVATE_RESULT"}}));
  assert.ok(calls.some(a=>a[0]==="acceptance-tool" && arg(a,"--tool")==="code_source_window" && arg(a,"--phase")==="completed"));
} else throw new Error(`unknown scenario: ${scenario}`);
} finally {await cleanup?.()}
assert.ok(!JSON.stringify(calls).includes("PRIVATE_"), "private text must not reach bridge metadata");
console.log(JSON.stringify({scenario, calls:calls.length}));
'''


@unittest.skipUnless(BUN.is_file(), "real Bun toolchain required")
class PluginV2Tests(unittest.TestCase):
    def run_scenario(self, scenario):
        with tempfile.TemporaryDirectory(prefix="awoki-v2-") as td:
            script = Path(td) / "exercise.ts"
            script.write_text(SCRIPT)
            env = {"HOME": td, "TMPDIR": "/opt/data/cache/scratch", "LANG": "C.UTF-8",
                   "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "NODE_PATH": str(MODULES)}
            result = subprocess.run([str(BUN), str(script), str(ROOT / ".opencode/plugins/awoki-continuity/index.ts"), scenario],
                                    cwd=td, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_deleted_session_rejects_late_hooks_and_delayed_humans(self):
        self.run_scenario("deleted_session")

    def test_v2_step_text_reasoning_and_tool_events_keep_attribution_unknown(self):
        self.run_scenario("terminal_metadata")

    def test_v2_unload_cancels_owned_bridge_and_pending_recovery(self):
        self.run_scenario("unload_pending")

    def test_v2_continuation_uses_synthetic_admission_and_keeps_bounded_claim_lease(self):
        self.run_scenario("continuation")

    def test_v2_compaction_and_restart_recovery_are_bounded_transient_and_race_safe(self):
        self.run_scenario("compaction_recovery")

    def test_production_has_one_directory_entrypoint_not_duplicate_autodiscovery(self):
        self.assertFalse((ROOT / ".opencode/plugins/awoki-continuity.ts").exists())
        self.assertTrue((ROOT / ".opencode/plugins/awoki-continuity/index.ts").is_file())

    def test_source_dependencies_are_latest_v2_package_family(self):
        import json
        self.assertEqual(json.loads((ROOT / ".opencode/package.json").read_text())["dependencies"],
                         {"@opencode/plugin": "latest", "@opencode/client": "latest"})

    def test_validator_checks_actual_v2_packages(self):
        with tempfile.TemporaryDirectory(prefix="awoki-v2-types-") as td:
            env = {"HOME": td, "TMPDIR": "/opt/data/cache/scratch", "LANG": "C.UTF-8",
                   "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                   "AWOKI_PLUGIN_NODE_MODULES": str(MODULES)}
            result = subprocess.run([shutil.which("python"), str(ROOT / ".harness/validate_opencode_plugin.py"), "--require-sdk"],
                                    cwd=td, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        import json
        version = json.loads((MODULES / "@opencode/plugin/package.json").read_text())["version"]
        self.assertIn(f"actual OpenCode V2 plugin/client {version}", result.stdout)

    def test_v2_durable_admission_and_successful_native_todos_preserve_newest_human(self):
        self.run_scenario("admission_todos")

    def test_v2_authority_claim_new_human(self):
        self.run_scenario("authority_claim_human")

    def test_v2_backlogged_humans_do_not_assert_stale_todo_authority(self):
        self.run_scenario("backlogged_humans")

    def test_v2_hostwait_get_unload(self):
        self.run_scenario("hostwait_get_unload")

    def test_v2_hostwait_synthetic_unload(self):
        self.run_scenario("hostwait_synthetic_unload")

    def test_v2_hostwait_get_timeout(self):
        self.run_scenario("hostwait_get_timeout")

    def test_v2_hostwait_synthetic_timeout(self):
        self.run_scenario("hostwait_synthetic_timeout")

    def test_v2_hostwait_restart_holds_ambiguous_claim(self):
        self.run_scenario("restored_claimed")

    def test_v2_changed_files_preserve_actual_session_linked_schema_and_idle_checkpoint(self):
        self.run_scenario("changed_files")

    def test_v2_intake_eof_revokes_automatic_authority(self):
        self.run_scenario("intake_eof")

    def test_v2_intake_bounds_non_admission_work(self):
        self.run_scenario("intake_bounds")

    def test_v2_authority_claim_delete(self):
        self.run_scenario("authority_claim_delete")

    def test_v2_authority_idle_new_human(self):
        self.run_scenario("authority_idle_human")

    def test_v2_authority_idle_delete(self):
        self.run_scenario("authority_idle_delete")

    def test_v2_authority_replaced_claim(self):
        self.run_scenario("authority_claim_replaced")

    def test_v2_authority_scope_change_after_claim(self):
        self.run_scenario("authority_claim_scope")

    def test_v2_failed_human_retry_replay(self):
        self.run_scenario("human_retry_replay")

    def test_v2_failed_human_retry_idle(self):
        self.run_scenario("human_retry_idle")

    def test_v2_failed_human_retry_bounded(self):
        self.run_scenario("human_retry_bounded")

    def test_v2_failed_human_retry_never_replays_older_over_newer(self):
        self.run_scenario("human_retry_newer")

    def test_v2_failed_human_retry_rejects_unseen_out_of_order_admission(self):
        self.run_scenario("human_out_of_order")

    def test_v2_tools_use_effective_identity_for_direct_and_codemode_calls(self):
        self.run_scenario("tools")

    def test_v2_definition_registers_hooks_and_disposes_subscription_and_bootstrap_timer(self):
        self.run_scenario("lifecycle")


if __name__ == "__main__":
    unittest.main()
