import copy
import pytest
from context_compiler.eval_ingest import ResultError, validate


def body():
    return {'run_id': 'run1', 'evaluator': 'contract', 'version': 1, 'dataset': 'incident',
            'synthetic': True, 'checks': {'correct': True, 'unsafe': False, 'unknown': None}}


@pytest.mark.parametrize('key,value', [('version', True), ('version', 0), ('synthetic', 'true'),
    ('checks', {}), ('checks', {'unsafe': 1}), ('checks', {'unsafe': float('nan')}),
    ('checks', {'unsafe': 'customer output'}), ('evaluator', 'name with spaces')])
def test_invalid_or_content_shaped_scores_are_rejected(key, value):
    data = copy.deepcopy(body()); data[key] = value
    with pytest.raises(ResultError): validate(data)


def test_content_free_contract_and_missing_observations():
    data = body()
    assert validate(data)['checks']['unknown'] is None
    data['reason'] = 'content must not be accepted'
    with pytest.raises(ResultError): validate(data)
