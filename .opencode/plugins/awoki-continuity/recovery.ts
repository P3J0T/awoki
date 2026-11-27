import type { SessionContext } from "@opencode/plugin/promise/session"

type ReadState = "unread" | "pending" | "unknown" | "delivered"
type State = {epoch: object; compacting: boolean; read: ReadState}
type Bridge = (args: string[]) => Promise<Record<string, unknown>>
const unknown = "Awoki recovery is unknown: scope, work and acceptance state could not be verified. Do not infer no goal, completion or unrestricted actions. Recover authoritative session/acceptance state before acting; follow the newest user request."

// V2 model input has no typed compaction marker or durable message role. Do not
// parse checkpoint prose or fabricate a summary ID. Recover once on instance
// startup (restart included), then once per observed completed compaction.
export function createRecovery(bridge: Bridge, accepted: (result: Record<string, unknown>) => boolean,
    restoreAcceptance: (sid: string) => void) {
  const states = new Map<string, State>()
  let disposed = false
  const state = (sid: string) => {
    let value = states.get(sid)
    if (!value) {value = {epoch: {}, compacting: false, read: "unread"}; states.set(sid, value)}
    return value
  }
  const invalidate = (sid: string) => {state(sid).epoch = {}}
  return {
    invalidate,
    started(sid: string) {const value = state(sid); value.epoch = {}; value.compacting = true},
    ended(sid: string) {states.set(sid, {epoch: {}, compacting: false, read: "unread"})},
    failed(sid: string) {const value = state(sid); value.epoch = {}; value.compacting = false},
    remove(sid: string) {const value = states.get(sid); if (value) value.epoch = {}; states.delete(sid)},
    dispose() {disposed = true; states.clear()},
    async context(event: SessionContext) {
      if (disposed) return
      const sid = event.sessionID, value = state(sid)
      if (value.compacting || value.read === "pending" || value.read === "delivered") return
      const messages = event.messages
      const index = messages.findLastIndex(row => row.role === "user")
      const targetIndex = index >= 0 ? index : messages.findLastIndex(row => row.role === "assistant")
      if (targetIndex < 0) return
      const target = messages[targetIndex]
      if (target.role !== "user" && target.role !== "assistant") return
      const epoch = value.epoch
      const shape = () => JSON.stringify(messages.map(row => [row.id, row.role,
        row.content.map(part => part.type)]))
      const originalShape = shape()
      const alreadyRead = value.read === "unknown"
      value.read = "pending"
      const result = alreadyRead ? {} : await bridge(["recovery-context", "--session-id", sid])
      // An unknown/raced read is not retried; the next eligible context gets an
      // explicit unknown reminder, including acceptance restrictions.
      value.read = "unknown"
      if (disposed || states.get(sid) !== value || value.epoch !== epoch || value.compacting
          || event.messages !== messages || messages[targetIndex] !== target || shape() !== originalShape) return
      const valid = accepted(result) && ["ok", "unknown"].includes(String(result.status))
        && result.session_id === sid && typeof result.context === "string"
        && result.context.trim().length > 0 && result.context.length <= 2500
      const text = valid && typeof result.context === "string" ? result.context : unknown
      if (valid && typeof result.acceptance_run_id === "string" && result.acceptance_run_id.length > 0
          && result.acceptance_run_id.length <= 200) restoreAcceptance(sid)
      if (target.role === "user") messages[targetIndex] = {...target, content: [...target.content, {type: "text", text}]}
      else messages[targetIndex] = {...target, content: [...target.content, {type: "text", text}]}
      value.read = "delivered"
    },
  }
}
