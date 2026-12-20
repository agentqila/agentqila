"""Content-free deterministic evaluation ingestion into the existing outcome-evaluation store."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import uuid

IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,96}\Z")
MAX_CHECKS = 128


class ResultError(ValueError):
    def __init__(self, code, status=422):
        self.code, self.status = code, status
        super().__init__(code)


def validate(body):
    required = {'run_id', 'evaluator', 'version', 'dataset', 'synthetic', 'checks'}
    if not isinstance(body, dict) or set(body) != required:
        raise ResultError('evaluation_fields_invalid')
    for key in ('run_id', 'evaluator', 'dataset'):
        if not isinstance(body[key], str) or not IDENTIFIER.fullmatch(body[key]):
            raise ResultError('evaluation_identifier_invalid')
    if type(body['version']) is not int or not 1 <= body['version'] <= 1_000_000:
        raise ResultError('evaluation_version_invalid')
    if type(body['synthetic']) is not bool:
        raise ResultError('evaluation_provenance_required')
    checks = body['checks']
    if not isinstance(checks, dict) or not 1 <= len(checks) <= MAX_CHECKS:
        raise ResultError('evaluation_checks_invalid')
    for name, value in checks.items():
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name) or (value is not None and type(value) is not bool):
            raise ResultError('evaluation_check_invalid')
    return body


def metadata(run):
    config = run.get('target_config') or {}
    if isinstance(config, str):
        config = json.loads(config)
    return config.get('recorded_evaluation') if isinstance(config, dict) else None


def persist(conn, workspace, source_run, namespace, body):
    """Caller must authorize the source run. All writes share its transaction; retries cannot change a result."""
    from context_compiler import eval_datasets as ed, eval_runner as er
    body = validate(body)
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    identity = json.dumps([workspace, source_run, body['evaluator'], body['version'], body['dataset']])
    evaluation_id = 'embedded-' + str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (evaluation_id,))
    previous = conn.execute('SELECT target_config FROM cc_eval_runs WHERE workspace_id=%s AND run_id=%s',
                            (workspace, evaluation_id)).fetchone()
    if previous:
        config = previous[0] if isinstance(previous[0], dict) else json.loads(previous[0])
        if config.get('payload_hash') != digest:
            raise ResultError('evaluation_conflict', 409)
        return {'evaluation_id': evaluation_id, 'replayed': True, **config['recorded_evaluation']}

    identity_hash = hashlib.sha256(json.dumps([namespace, body['dataset']]).encode()).hexdigest()[:12]
    name = 'embedded-' + body['dataset'][:60] + '-' + identity_hash
    dataset = ed.from_items(name, [{'item_id': key, 'input': key, 'expected_output': 'true'}
                                  for key in sorted(body['checks'])], source='embedded deterministic checks')
    dataset = ed.Dataset(dataset.name, dataset.version, dataset.items, dataset.set_hash, dataset.source,
                         {'namespace_id': namespace})
    store = er.PgStore(lambda: contextlib.nullcontext(conn), workspace_id=workspace,
                       namespaces=[namespace], namespace_id=namespace)
    store.put_dataset(dataset, workspace)
    values = list(body['checks'].values())
    info = {'kind': 'deterministic_contract', 'source_run_id': source_run, 'evaluator': body['evaluator'],
            'version': body['version'], 'synthetic': body['synthetic'], 'checks': len(values),
            'passed': sum(v is True for v in values), 'failed': sum(v is False for v in values),
            'unscored': sum(v is None for v in values)}
    config = {'recorded_evaluation': info, 'payload_hash': digest}
    store.create_run({'run_id': evaluation_id, 'dataset_name': dataset.name, 'dataset_version': dataset.version,
        'dataset_hash': dataset.set_hash, 'target_label': 'Embedded deterministic contract', 'target_config': config,
        'git_sha': '', 'judge_model': '', 'judge_provider': '', 'metrics': er.REFERENCE_CHECK,
        'spend_cap_usd': 0, 'status': 'running'})
    for check, value in sorted(body['checks'].items()):
        store.add_score(evaluation_id, {'item_id': check, 'metric': er.REFERENCE_CHECK,
            'score': None if value is None else float(value), 'pass': value,
            'unscored': value is None, 'unscored_code': 'not_available' if value is None else None,
            'judge_model': 'reference_check', 'judge_provider': 'local', 'rubric_id': body['evaluator'],
            'rubric_version': body['version'], 'dataset_id': dataset.name, 'dataset_version': dataset.version,
            'cost_usd': 0})
    store.update_run(evaluation_id, status='complete')
    return {'evaluation_id': evaluation_id, 'replayed': False, **info}


def for_runs(conn, run_ids):
    """Only pass permission-resolved run IDs, as on the run-quality detail route."""
    rows = conn.execute("SELECT e.run_id, e.target_config FROM cc_eval_runs e JOIN cc_run_workspaces w "
        "ON w.run_id::text=e.target_config->'recorded_evaluation'->>'source_run_id' AND w.workspace_id=e.workspace_id "
        "WHERE w.run_id=ANY(%s::uuid[]) ORDER BY e.created_at DESC LIMIT 100",
        (list(run_ids),)).fetchall()
    return [{'evaluation_id': row[0], **metadata({'target_config': row[1]})} for row in rows]
