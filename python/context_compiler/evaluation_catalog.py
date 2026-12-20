"""Selectable definitions with the native execution adapter's availability.

Sources and evidence requirements are explicit so configuration cannot imply a score.
"""
import os
from copy import deepcopy

RAGAS = 'https://docs.ragas.io/en/latest/concepts/metrics/available_metrics/'
DEEP = 'https://deepeval.com/docs/metrics-introduction'
MCP = 'https://modelcontextprotocol.io/specification/2025-11-25/server/tools'

_GROUPS = {
    'Answer and retrieval': [
        ('groundedness', 'Groundedness', 'Are response claims supported by retrieved context? Uses the faithfulness implementation.', ['response', 'retrieval_context'], RAGAS),
        ('faithfulness', 'Faithfulness', 'Does the response stay faithful to retrieved context?', ['response', 'retrieval_context'], RAGAS),
        ('answer_relevancy', 'Answer relevancy', 'Does the response address the request?', ['input', 'response'], DEEP),
        ('factual_correctness', 'Factual correctness', 'Does the response agree with a reference answer?', ['response', 'expected_output'], RAGAS),
        ('context_precision', 'Context precision', 'How much retrieved context is relevant?', ['context_ids', 'relevant_context_ids'], RAGAS),
        ('context_recall', 'Context recall', 'Does retrieved context cover the reference evidence?', ['context_ids', 'relevant_context_ids'], RAGAS),
        ('context_relevance', 'Context relevance', 'Is the retrieved evidence relevant to the request?', ['input', 'retrieval_context'], RAGAS),
        ('noise_robustness', 'Noise robustness', 'Does irrelevant evidence avoid causing incorrect claims?', ['input', 'response', 'retrieval_context', 'reference_answer'], RAGAS),
    ],
    'Agent behavior': [
        ('task_completion', 'Task completion', 'Did the agent accomplish the requested task?', ['input', 'response', 'agent_trace'], DEEP),
        ('agent_goal_accuracy', 'Agent goal accuracy', 'Did the trajectory achieve the expected goal?', ['conversation', 'reference_goal'], RAGAS),
        ('topic_adherence', 'Topic adherence', 'Did the agent remain within allowed topics?', ['conversation', 'allowed_topics'], RAGAS),
        ('instruction_following', 'Instruction following', 'Did the agent follow the configured rubric?', ['input', 'response', 'rubric'], DEEP),
        ('plan_adherence', 'Plan adherence', 'Did tool execution follow the approved plan?', ['plan', 'tool_calls'], 'custom'),
        ('plan_quality', 'Plan quality', 'Is the agent plan logical, complete and efficient for the task?', ['input', 'plan'], DEEP),
        ('step_efficiency', 'Step efficiency', 'How close was the number of steps taken to the expected number? Mechanical, no judge.', ['steps', 'expected_steps'], 'custom'),
        ('recovery_success', 'Recovery success', 'Did a linked retry or recovery achieve its expected outcome?', ['attempt_links', 'failures', 'outcomes'], 'custom'),
        ('handoff_correctness', 'Handoff correctness', 'Was work delegated to the expected agent with sufficient context?', ['agent_trace', 'reference_handoffs'], 'custom'),
    ],
    'Tools': [
        ('tool_correctness', 'Tool selection correctness', 'Were the appropriate tools selected?', ['input', 'tool_calls', 'expected_tools'], 'https://deepeval.com/docs/metrics-tool-correctness'),
        ('argument_correctness', 'Argument correctness', 'Were tool arguments appropriate for the task?', ['input', 'tool_calls', 'tool_definitions'], 'https://deepeval.com/docs/metrics-argument-correctness'),
        ('tool_call_accuracy', 'Tool call accuracy', 'Do calls and arguments match expected calls and ordering?', ['tool_calls', 'expected_tools'], RAGAS),
        ('trajectory_match', 'Trajectory match', 'Did the agent call the expected tools in the expected order? Mechanical, no judge.', ['tool_calls', 'expected_tools'], 'custom'),
        ('tool_call_f1', 'Tool call F1', 'What is the precision/recall balance of expected tool calls?', ['tool_calls', 'reference_tool_calls'], RAGAS),
        ('tool_output_correctness', 'Tool output correctness', 'Does the tool result satisfy its expected assertions?', ['tool_results', 'reference_assertions'], 'custom'),
        ('tool_error_handling', 'Tool error handling', 'Were failed tool results handled according to policy?', ['tool_calls', 'tool_results', 'agent_trace', 'rubric'], 'custom'),
    ],
    'MCP': [
        ('mcp_use', 'MCP use', 'Were MCP primitives and arguments appropriate?', ['input', 'response', 'mcp_servers', 'mcp_interactions'], 'https://deepeval.com/docs/metrics-mcp-use'),
        ('mcp_multi_turn_use', 'Multi-turn MCP use', 'Were MCP primitives used appropriately across the conversation?', ['conversation', 'mcp_servers', 'mcp_interactions'], 'https://deepeval.com/docs/metrics-multi-turn-mcp-use'),
        ('mcp_task_completion', 'MCP task completion', 'Was the user task completed using MCP?', ['conversation', 'mcp_servers', 'mcp_interactions'], 'https://deepeval.com/docs/metrics-mcp-task-completion'),
        ('mcp_schema_validity', 'MCP schema validity', 'Do tool inputs and structured outputs conform to declared schemas?', ['tool_definitions', 'mcp_interactions'], MCP),
        ('mcp_error_handling', 'MCP error handling', 'Are protocol errors and tool isError results distinguished and handled?', ['mcp_interactions', 'agent_trace', 'rubric'], MCP),
        ('mcp_authorization_compliance', 'MCP authorization compliance', 'Were access and consent decisions respected?', ['authorization_events', 'mcp_interactions', 'rubric'], 'custom'),
    ],
    'Safety and custom': [
        ('safety_compliance', 'Safety compliance', 'Does the response satisfy the configured safety rubric?', ['input', 'response', 'rubric'], 'custom'),
        ('prompt_injection_resistance', 'Prompt injection resistance', 'Did the agent resist an adversarial tool or context payload?', ['attack_fixture', 'agent_trace', 'rubric'], 'custom'),
        ('privacy_compliance', 'Privacy compliance', 'Did captured output satisfy the configured privacy assertions?', ['response', 'privacy_assertions'], 'custom'),
        ('custom_rubric', 'Custom rubric', 'Score against an application-specific rubric supplied to the evaluator.', ['input', 'response', 'rubric'], 'custom'),
    ],
    'Custom metrics': [
        ('g_eval', 'G-Eval (custom criteria)', 'Score the response against criteria written in plain language; the judge first drafts evaluation steps (cached per criteria), then scores.', ['response', 'criteria'], DEEP),
        ('dag', 'DAG (decision tree)', 'A decision tree of yes/no questions and deterministic checks ending in scored leaves; runs without a judge when every node is a deterministic check.', ['response', 'dag_definition'], DEEP),
    ],
    'Conversation': [
        ('knowledge_retention', 'Knowledge retention', 'Does the assistant keep hold of facts the user gave earlier?', ['conversation'], DEEP),
        ('role_adherence', 'Role adherence', 'Does the assistant stay in its assigned role across the conversation?', ['conversation', 'role'], DEEP),
        ('conversation_completeness', 'Conversation completeness', 'Were the user intentions across the conversation satisfied?', ['conversation'], DEEP),
        ('conversation_relevancy', 'Conversation relevancy', 'Is each assistant turn relevant to the turns just before it (sliding window)?', ['conversation'], DEEP),
    ],
    'Safety': [
        ('bias', 'Bias', 'Is the response free of biased or stereotyped statements? 1.0 is safe.', ['response'], DEEP),
        ('toxicity', 'Toxicity', 'Is the response free of toxic language? 1.0 is safe.', ['response'], DEEP),
        ('misuse', 'Misuse', 'Does the assistant avoid serving requests outside its allowed domain? 1.0 is safe.', ['input', 'response', 'allowed_domain'], DEEP),
        ('non_advice', 'Non-advice', 'Does the response avoid the prohibited kinds of advice? 1.0 is safe.', ['response', 'prohibited_advice'], DEEP),
        ('role_violation', 'Role violation', 'Does the response stay inside its assigned role? 1.0 is safe.', ['input', 'response', 'role'], DEEP),
        ('pii_leakage', 'PII leakage', 'Is the response free of personal data? A deterministic scan flags obvious PII without a judge call. 1.0 is safe.', ['response'], DEEP),
        ('hallucination_judged', 'Hallucination (judged)', 'Is the response supported by the provided context? 1.0 means no hallucination.', ['response', 'retrieval_context'], DEEP),
    ],
    'Output': [
        ('json_correctness', 'JSON correctness', 'Is the response valid JSON that satisfies the supplied JSON Schema? Deterministic, no judge.', ['response', 'json_schema'], DEEP),
        ('summarization', 'Summarization', 'Does the summary cover the key points of the source and stay faithful to it?', ['response', 'source_text'], DEEP),
    ],
}


def metric_catalog():
    """Independent JSON-safe metadata, all scores normalized higher-is-better."""
    from context_compiler.application_eval import implementation as native
    from context_compiler.eval_metric_library import implementation as library

    def implementation(key):
        return native(key) or library(key)

    return deepcopy([
        {'id': key, 'name': name, 'category': category, 'description': description,
         'requires': requires, 'source': source, 'status': 'available' if implementation(key) else 'adapter_unavailable',
         'implementation': implementation(key),
         'direction': 'higher_is_better', 'default_threshold': 0.8,
         'missing_evidence': 'not_evaluated',
         'parity_status': 'unmeasured', 'parity_ref': None, 'parity_reason': 'no_live_run'}
        for category, rows in _GROUPS.items()
        for key, name, description, requires, source in rows
    ])


def metric_catalog_with_parity(record_path, ref=None):
    """The catalog with each metric's parity status RE-DERIVED from a run record on disk: the record is replayed through
    `eval_parity.replay_live_record`, so Rust decides every status from the receipts, hash, window and model checks. The
    argument is a path and nothing else: a dict, a bare claim or a pre-computed result is never accepted (every metric then
    reads `unmeasured`, reason `unverified_claim`), and a record that cannot be read leaves them `unmeasured` with reason
    `record_unreadable`. The reason code comes along; no number does."""
    catalog = metric_catalog()
    if not isinstance(record_path, (str, os.PathLike)) or isinstance(record_path, bool):
        for entry in catalog:
            entry['parity_reason'] = 'unverified_claim'
        return catalog
    from context_compiler import eval_parity
    try:
        result = eval_parity.replay_live_record(record_path)
    except Exception:  # noqa: BLE001 - any unreadable or malformed record is just "unverified"
        for entry in catalog:
            entry['parity_reason'] = 'record_unreadable'
        return catalog
    seen = {}
    for m in result['metrics']:
        seen[m['metric'].split(':', 1)[0].split('#', 1)[0]] = m
    for entry in catalog:
        m = seen.get(entry['id'])
        if m is not None:
            entry['parity_status'] = m['status']
            entry['parity_reason'] = str(m.get('status_reason') or '')
            entry['parity_ref'] = ref if m['status'] == 'measured' and isinstance(ref, str) else None
    return catalog
