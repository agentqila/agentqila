import Collapsible from './ds/Collapsible'
import { AgenticPanel, useAgentic } from './ds/AgenticRows'

const IDS = ['tool_success', 'cache_read_share', 'prompt_clarity', 'tool_call_validity', 'no_rework', 'plan_adherence', 'task_completion', 'answer_relevancy', 'tool_call_correctness', 'step_efficiency', 'trajectory_match']

// Agentic quality of the workspace: the counted figures and, when judging is on, the judged scores, each with n and its basis.
// Mount: Quality > Results, beside "Judged quality of production traffic" (the table of judged scores per client and agent).
export default function EvalAgentic({ window = '7d' }) {
  const [s] = useAgentic({ window })
  const body = s.data
  return (
    <Collapsible title="Agentic quality" summary="counted from recorded data, plus judged scores when content judging is on" testid="eval-agentic" anchor="eval-agentic">
      {s.error && !body ? <p className="text-xs text-amber-300 font-mono" role="status">The figures could not be read: {s.error}</p> : null}
      {body ? (
        <>
          <AgenticPanel body={body} ids={IDS} />
        </>
      ) : <p className="text-xs text-cyan-400 font-mono animate-pulse">Loading…</p>}
    </Collapsible>
  )
}
