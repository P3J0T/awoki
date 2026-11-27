import { Plugin } from "@opencode/plugin"
import { fileURLToPath } from "node:url"
import type { ToolHooks } from "@opencode/plugin/promise/tool"
import type { SessionRequest } from "@opencode/plugin/promise/session"
import type { OpenCodeEvent } from "@opencode/client"
import { createContinuityEngine } from "./engine.ts"
import { createRecovery } from "./recovery.ts"
import { createTurns } from "./turns.ts"

const record = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value)
const normalized = (name: string) => name.replace(/[^a-zA-Z0-9_-]/g, "_")
const changedPaths = (files: unknown): string[] => {
  if (!Array.isArray(files)) return []
  const paths = new Set<string>()
  let chars = 0
  for (const path of files.slice(0, 256)) {
    if (typeof path !== "string" || !path || path.length > 2048
        || /[\\:\u0000-\u001f\u007f]/.test(path) || path.startsWith("/")
        || path.split("/").some(part => !part || part === "." || part === "..")
        || paths.has(path) || chars + path.length > 8192) continue
    paths.add(path); chars += path.length
    if (paths.size === 30) break
  }
  return [...paths]
}
const identity = (event: ToolHooks["execute.before"] | ToolHooks["execute.after"]) => {
  const info = event.info
  const namespace = info?.options?.namespace
  const effective = info ? (namespace === undefined ? normalized(info.name)
    : `${namespace.replaceAll(".", "_")}_${normalized(info.name)}`) : ""
  const awoki = namespace === "awoki" && effective === event.tool
  return {normalizedTool: awoki ? info!.name : `external:${event.tool}`,
    receiptTool: awoki ? info!.name : event.tool,
    toolClassOverride: awoki ? "awoki_mcp" : namespace ? "other_mcp" : "native"}
}

// Installation identity is not the load location or the investigated session root.
const installation = fileURLToPath(new URL("../../../", import.meta.url))

export default Plugin.define({
  id: "awoki.continuity",
  async setup(ctx) {
    // V2 no longer reads this V1 setting. Validate before owning resources, and
    // never include the configured value in diagnostics.
    const configuredOutputLimit = process.env.OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX
    const outputLimit = configuredOutputLimit === undefined ? undefined : Number(configuredOutputLimit)
    if (configuredOutputLimit !== undefined && (!/^\d+$/.test(configuredOutputLimit)
        || !Number.isSafeInteger(outputLimit) || (outputLimit ?? 0) <= 0)) {
      throw new Error("OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX must be a positive safe decimal integer; unset it to use OpenCode defaults")
    }
    const controller = new AbortController()
    // The pinned Promise adapter discards a second request-options argument.
    // Bound only our wait; this does NOT interrupt or undo the host operation.
    const waitHost = async <T,>(operation: () => Promise<T>): Promise<T> => {
      if (controller.signal.aborted) throw new Error("Plugin unloaded before host call")
      let timeout: ReturnType<typeof setTimeout> | undefined
      let cancel: (() => void) | undefined
      try {
        const cancelled = new Promise<never>((_, reject) => {
          cancel = () => reject(new Error("Host wait abandoned on unload; underlying outcome unknown"))
          controller.signal.addEventListener("abort", cancel, {once: true})
        })
        const deadline = new Promise<never>((_, reject) => {
          timeout = setTimeout(() => reject(new Error("Host wait timed out; underlying outcome unknown")), 15_000)
        })
        return await Promise.race([operation(), cancelled, deadline])
      } finally {
        if (timeout) clearTimeout(timeout)
        if (cancel) controller.signal.removeEventListener("abort", cancel)
      }
    }
    const engine = await createContinuityEngine({directory: installation, terminalAttribution: "unavailable", client: {
      app: {log: async () => {}},
      session: {
        idle: async (sid: string) => {
          const info = await waitHost(() => ctx.session.get({sessionID: sid}))
          return info.id === sid && typeof info.time.idle === "number" && Number.isFinite(info.time.idle)
            && (info.time.busy === undefined || info.time.idle > info.time.busy)
        },
        prompt: async (request: {path: {id: string}; body: {parts: {text: string}[]}}) => {
          if (controller.signal.aborted) throw new Error("Plugin unloaded")
          try {
            const receipt = await waitHost(() => ctx.session.synthetic({sessionID: request.path.id,
              text: request.body.parts.map(part => part.text).join("\n"),
              delivery: "queue", resume: true, description: "Awoki bounded detached continuation",
            }))
            if (receipt.sessionID !== request.path.id || receipt.type !== "synthetic" || !receipt.id)
              throw new Error("Unconfirmed synthetic admission")
            return {admitted: true}
          } catch {
            // Rejection, timeout and unload do not prove failure to admit.
            return {admitted: false, ambiguous: true}
          }
        },
      },
    }})
    const recovery = createRecovery(engine.bridge, engine.acknowledged, engine.restoreAcceptance)
    const turns = createTurns(engine.bridge, engine.acknowledged)
    const eventIDs = new Set<string>()
    const humanSequences = new Map<string, number>()
    const deletedSessions = new Set<string>()
    // Only an explicit setting opts in; retain tighter model/auxiliary budgets.
    const capOutput = (event: SessionRequest) => {
      if (controller.signal.aborted || deletedSessions.has(event.sessionID)) return
      if (outputLimit !== undefined) event.options.maxTokens = Math.min(event.options.maxTokens ?? outputLimit, outputLimit)
    }
    const epochs = new Map<string, object>()
    // File facts survive human/execution authority changes, but not session
    // lifetimes or locally observed project attachment mutations.
    const factScopes = new Map<string, object>()
    const factScope = (sid: string) => {
      let scope = factScopes.get(sid)
      if (!scope) {scope = {}; factScopes.set(sid, scope)}
      return scope
    }
    const nativeTodo = (event: ToolHooks["execute.before"] | ToolHooks["execute.after"]) =>
      event.tool === "todowrite" && event.info?.name === "todowrite" && !event.info.options?.namespace
    await ctx.tool.hook("execute.before", async event => {
      if (controller.signal.aborted || deletedSessions.has(event.sessionID)) return
      const tool = identity(event)
      if (["project_open", "project_create", "project_resume", "project_pause"].includes(tool.normalizedTool)) {
        const target = record(event.input) && typeof event.input.session_id === "string" && event.input.session_id
          ? event.input.session_id : event.sessionID
        factScopes.set(target, {})
        epochs.set(target, {}); turns.clear(target); recovery.invalidate(target)
        engine.authorityBoundary(target)
      }
      recovery.invalidate(event.sessionID)
      await engine.beforeTool({...event, ...tool}, {args: record(event.input) ? event.input : {}})
    })
    await ctx.tool.hook("execute.after", async event => {
      if (controller.signal.aborted || deletedSessions.has(event.sessionID) || event.status !== "completed") return
      if (nativeTodo(event)) {
        const output: unknown = event.result.output
        if (record(output) && Array.isArray(output.todos)
            && output.todos.every(row => record(row) && typeof row.content === "string"
              && ["pending", "in_progress", "completed", "cancelled"].includes(String(row.status)))) {
          // V2 deliberately has no source TODO IDs or priority. Medium is the
          // operational mirror's neutral default, not invented upstream metadata.
          await engine.event({event: {type: "todo.updated", properties: {
            // Live event subscription and independent tool hooks have no common
            // freshness barrier. Even drained local intake cannot prove the
            // newest host admission is visible: never guess TODO ownership.
            sessionID: event.sessionID, observedHuman: "",
            todos: output.todos.map(row => ({...row, priority: "medium"})),
          }}})
        }
      }
      await engine.afterTool({...event, ...identity(event)})
    })
    await ctx.session.hook("context", async event => {
      if (controller.signal.aborted || deletedSessions.has(event.sessionID)) return
      capOutput(event)
      await recovery.context(event)
    })
    await ctx.session.hook("title", async event => {capOutput(event)})
    await ctx.session.hook("generate", async event => {capOutput(event)})
    await ctx.session.hook("compaction", async event => {
      if (controller.signal.aborted || deletedSessions.has(event.sessionID)) return
      capOutput(event)
      const output: {context: string[]} = {context: []}
      await engine.compacting({sessionID: event.sessionID}, output)
      if (controller.signal.aborted || !output.context.length) return
      const index = event.messages.findLastIndex(row => row.role === "user")
      if (index < 0) return
      const target = event.messages[index]
      if (target.role !== "user") return
      event.messages[index] = {...target, content: [...target.content, {type: "text", text: output.context.join("\n\n")}]}
    })
    const jobs: {event: OpenCodeEvent; sid: string; epoch: object; factScope: object}[] = []
    let draining = false
    const stop = () => {
      controller.abort(); jobs.length = 0; recovery.dispose(); turns.dispose()
      deletedSessions.clear(); eventIDs.clear(); humanSequences.clear(); epochs.clear(); factScopes.clear(); engine.dispose()
    }
    const drain = async () => {
      if (draining) return
      draining = true
      try {
        while (jobs.length && !controller.signal.aborted) {
          const {event, sid, epoch, factScope: observedScope} = jobs.shift()!
          const current = () => !controller.signal.aborted && epochs.get(sid) === epoch
          const historical = () => !controller.signal.aborted && !deletedSessions.has(sid)
            && factScopes.get(sid) === observedScope
          try {
            if (current()) {
              if (event.type === "session.compaction.started" || event.type === "session.compaction.ended") turns.clear(sid)
              await turns.event(event)
            }
            if (event.type === "session.step.ended" || event.type === "session.step.failed") {
              // Historical session/path linkage is not human or continuation
              // authority. Keep it ordered across newer humans, but never across
              // deletion/recreation, scope mutation, unload or overload.
              for (const path of changedPaths(event.data.files)) {
                if (!historical()) break
                await engine.event({event: {type: "file.edited", properties: {sessionID: sid, path}}})
              }
            }
            if (!current()) continue
            if (event.type === "session.compaction.ended") {
              recovery.ended(sid)
              await engine.bridge(["compaction-trigger", "--session-id", sid,
                "--trigger", event.data.reason === "auto" ? "automatic_context_pressure" : "explicit_request",
                "--source", "session.compaction.ended:reason"])
              if (current()) await engine.event({event: {type: "session.compacted", properties: {sessionID: sid}}})
            } else if (event.type === "session.compaction.failed") {
              recovery.failed(sid)
            } else if (event.type === "session.execution.succeeded") {
              // Idle is not an attributed answer; parent identity stays unknown.
              await engine.event({event: {type: "session.idle", properties: event.data}})
            } else if (event.type === "session.execution.failed" || event.type === "session.execution.interrupted") {
              await engine.bridge(["checkpoint", "--session-id", sid, "--reason", event.type])
            } else if (event.type === "session.deleted") {
              await engine.event({event: {type: "session.deleted", properties: event.data}})
            }
          } catch { /* A malformed event never leaks its payload or stops intake. */ }
        }
      } finally {draining = false}
    }
    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({signal: controller.signal})) {
          if (controller.signal.aborted) break
          if (!("sessionID" in event.data)) continue
          const sid = String(event.data.sessionID)
          if (eventIDs.has(event.id)) {
            if (!deletedSessions.has(sid) && event.type === "session.inbox.enqueued" && event.data.item.type === "user")
              void engine.retryHuman(sid, event.data.inboxID)
            continue
          }
          eventIDs.add(event.id)
          if (eventIDs.size > 1024) eventIDs.delete(eventIDs.values().next().value!)
          if (event.type === "session.created") {deletedSessions.delete(sid); engine.created(sid); epochs.set(sid, {}); factScopes.set(sid, {})}
          if (deletedSessions.has(sid)) continue
          if (!epochs.has(sid)) epochs.set(sid, {})
          if (event.type === "session.inbox.enqueued" || event.type === "session.execution.started"
              || event.type === "session.deleted") {
            epochs.set(sid, {}); turns.clear(sid)
            engine.authorityBoundary(sid, event.type === "session.deleted")
          }
          if (event.type === "session.inbox.enqueued") {
            recovery.invalidate(sid)
            if (event.data.item.type === "user") {
              const position = event.durable
              if (position.aggregateID !== sid || !Number.isSafeInteger(position.seq)
                  || position.seq < 0 || position.seq <= (humanSequences.get(sid) ?? -1)) continue
              humanSequences.set(sid, position.seq)
              void engine.acceptedHuman({sessionID: sid}, {
                message: {id: event.data.inboxID, sessionID: sid, role: "user"},
              })
            }
            continue
          }
          if (event.type === "session.deleted") {deletedSessions.add(sid); factScopes.set(sid, {}); recovery.remove(sid)}
          if (event.type === "session.compaction.started") {turns.clear(sid); recovery.started(sid)}
          // Intake never waits on bridges. Bound non-admission work; overload
          // disables this instance rather than silently retaining stale authority.
          if (jobs.length >= 128) {stop(); break}
          jobs.push({event, sid, epoch: epochs.get(sid)!, factScope: factScope(sid)})
          void drain()
        }
      } catch {
        // A failed/live-only transport cannot prove current authority.
      } finally {stop()}
    })()
    return stop
  },
})
