import type { OpenCodeEvent } from "@opencode/client"

type Turn = {
  id: string; provider: string; model: string; agent: string; finish: string; error: string;
  text: boolean; reasoning: boolean; tool: boolean; ended: boolean; stepFinished: boolean;
  input: number; output: number; reasoningTokens: number; completed: Set<string>;
  attempts: number; recorded: boolean;
}
type Bridge = (args: string[]) => Promise<Record<string, unknown>>
const count = (value: number) => Number.isFinite(value) ? Math.max(0, Math.floor(value)) : 0

// The V2 public schema has no assistant parentID. Keep useful structural
// diagnostics but leave parent_message_id empty. Never infer a human parent from
// proximity, the current user, context text, a compaction or synthetic input.
export function createTurns(bridge: Bridge, acknowledged: (result: Record<string, unknown>) => boolean) {
  const turns = new Map<string, Turn>()
  return {
    clear(sid: string) {turns.delete(sid)},
    dispose() {turns.clear()},
    async event(event: OpenCodeEvent) {
      if (event.type === "session.step.started") {
        const d = event.data
        turns.set(d.sessionID, {id: d.assistantMessageID, provider: d.model.providerID,
          model: d.model.id, agent: d.agent, finish: "", error: "", text: false,
          reasoning: false, tool: false, ended: false, stepFinished: false, input: 0, output: 0,
          reasoningTokens: 0, completed: new Set(), attempts: 0, recorded: false})
      } else if (event.type === "session.text.ended" || event.type === "session.reasoning.ended") {
        const turn = turns.get(event.data.sessionID)
        if (!turn || turn.id !== event.data.assistantMessageID) return
        if (event.type === "session.text.ended") turn.text ||= event.data.text.trim().length > 0
        else turn.reasoning = true
      } else if (event.type === "session.tool.input.started" || event.type === "session.tool.success"
          || event.type === "session.tool.failed") {
        const turn = turns.get(event.data.sessionID)
        if (!turn || turn.id !== event.data.assistantMessageID) return
        turn.tool = true
        if (event.type === "session.tool.success" && !event.data.executed && turn.completed.size < 512)
          turn.completed.add(event.data.id)
      } else if (event.type === "session.step.ended" || event.type === "session.step.failed") {
        const turn = turns.get(event.data.sessionID)
        if (!turn || turn.id !== event.data.assistantMessageID) return
        turn.ended = true
        turn.stepFinished = event.type === "session.step.ended"
        turn.finish = event.data.finish || ""
        if (event.type === "session.step.failed") turn.error = event.data.error.type
        if (event.data.tokens) {
          turn.input = count(event.data.tokens.input); turn.output = count(event.data.tokens.output)
          turn.reasoningTokens = count(event.data.tokens.reasoning)
        }
      } else if (event.type === "session.execution.succeeded" || event.type === "session.execution.failed"
          || event.type === "session.execution.interrupted") {
        const sid = event.data.sessionID, turn = turns.get(sid)
        if (!turn || turn.recorded || turn.attempts >= 2) return
        if (event.type === "session.execution.failed") {turn.error = event.data.error.type; turn.ended = true}
        if (event.type === "session.execution.interrupted") {turn.error = "aborted"; turn.ended = true}
        if (!turn.ended) return
        turn.attempts++
        const args = ["agent-turn-terminal", "--session-id", sid, "--message-id", turn.id,
          "--parent-message-id", "", "--finish-reason", turn.finish, "--error-type", turn.error,
          "--provider-id", turn.provider, "--model-id", turn.model, "--agent-mode", turn.agent,
          "--input-tokens", String(turn.input), "--output-tokens", String(turn.output),
          "--reasoning-tokens", String(turn.reasoningTokens), "--tool-executions-completed", String(turn.completed.size)]
        if (turn.stepFinished) args.push("--step-finish-seen")
        if (turn.text) args.push("--has-text")
        if (turn.reasoning) args.push("--has-reasoning")
        if (turn.tool) args.push("--has-tool")
        const result = await bridge(args)
        const receipt = result.last_terminal_turn
        if (acknowledged(result) && ["recorded", "duplicate"].includes(String(result.status))
            && receipt !== null && typeof receipt === "object" && "message_id" in receipt
            && receipt.message_id === turn.id && "parent_message_id" in receipt && receipt.parent_message_id === "")
          turn.recorded = true
      }
    },
  }
}
