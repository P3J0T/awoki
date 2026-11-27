// Test-only V1 adapter. Never discovered or imported by the production V2 plugin.
// Keep historical race/privacy/attribution cases independent of V2 parity claims.
import { createContinuityEngine } from "../../../.opencode/plugins/awoki-continuity/engine.ts"

export const AwokiContinuity = async (context: Parameters<typeof createContinuityEngine>[0]) => {
  const engine = await createContinuityEngine(context)
  return {
    "experimental.chat.messages.transform": engine.recoverLegacyTranscript,
    "chat.message": engine.acceptedHuman,
    "experimental.text.complete": engine.observeTextComplete,
    "tool.execute.before": engine.beforeTool,
    "tool.execute.after": engine.afterTool,
    event: engine.event,
    "experimental.compaction.autocontinue": engine.observeLegacyAutocontinue,
    "experimental.session.compacting": engine.compacting,
    dispose: engine.dispose,
  }
}
