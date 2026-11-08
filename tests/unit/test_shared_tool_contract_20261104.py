import json
from dataclasses import fields
from pathlib import Path

import pytest

from mariposa.capabilities.input_schemas import schema_for, validate
from mariposa.errors import Forbidden
from mariposa.memory import categories
from mariposa.recall.models import QueryPlan, validate_query_plan
from mariposa.retrieval.query_plan import plan_token_groups


def test_export_is_public_schema_and_query_plan_fields_have_rules():
    artifact = json.loads((Path(__file__).parents[2] / 'contracts/capabilities.v1.json').read_text())
    exported = {cap['canonical_name']: cap for cap in artifact['capabilities']}
    for name in ('memory.hold','memory.recall.start','memory.recall.refine','memory.recall.round2','memory.relations.trace'):
        assert exported[name]['input_schema'] == schema_for(name)
    plan = schema_for('memory.recall.start')['properties']['query_plan']
    assert set(plan['properties']) == {f.name for f in fields(QueryPlan)}
    assert plan['properties']['channels']['items']['enum'] == ['event','words']
    assert plan['properties']['explicit_constraints']['properties']['event_date']['properties'].keys() == {'from','to'}
    hold = schema_for('memory.hold')['properties']
    assert hold['categories']['items']['enum'] == list(categories.CATEGORIES)
    assert hold['categories']['x-exclusive'] == sorted(categories.EXCLUSIVE)
    assert len(artifact['source_commit']) == 40


def test_emotion_text_count_excludes_tag_only_rows(actors):
    from mariposa.capabilities import registry
    actor=actors['jiaming']
    for mood in ({'tags':['开心']},{'tags':[]},{'text':'合成心情文字'}):
        registry.invoke(actor,'memory.hold',{'original_title':'合成心情','categories':['daily'],'text':'合成事件','creation_mode':'contemporaneous','mood':mood},None)
    result=registry.invoke(actor,'emotion.context.get',{},None)['data']
    assert result['mood_tag_counts']['开心']==1
    assert result['mood_text_memories']==1
    assert result['retrieval_enabled'] is False

def test_public_hold_and_query_boundaries_do_not_coerce_or_invent_defaults():
    """Codex 审计 P1 恢复：hold 类型严格性与 query_plan 缺省语义（原函数仅末行
    find_words 退役，其余在用断言曾随整删丢失——按现行载具恢复）。"""
    hold = {'original_title': '合成', 'text': '合成正文', 'categories': ['daily', 'sweet'], 'creation_mode': 'contemporaneous'}
    validate('memory.hold', hold)
    with pytest.raises(Forbidden):
        validate('memory.hold', {**hold, 'creation_mode': 'retrospective'})
    validate('memory.hold', {**hold, 'creation_mode': 'retrospective', 'memory_date': '2026-10-01'})
    for value in ('true', 1, []):
        with pytest.raises(Forbidden):
            validate('memory.hold', {**hold, 'raw_pending': value})
    good = {'original_request': '旧事', 'channels': ['event'], 'explicit_constraints': {'event_date': {'from': '2026-10-01', 'to': '2026-10-02'}}}
    validate('memory.recall.start', {'request_ref': 'synthetic', 'query_plan': good})
    for change in ({'channels': ['raw']}, {'lexical_terms': '旧事'}, {'explicit_constraints': {'event_date': {'from': False}}}):
        with pytest.raises(Forbidden):
            validate('memory.recall.start', {'request_ref': 'synthetic', 'query_plan': {**good, **change}})
    original = {'original_request': '旧事'}
    normalized = validate_query_plan(original)
    assert original == {'original_request': '旧事'}
    assert normalized['channels'] == ['event']
    assert plan_token_groups(normalized) == ([], [['旧', '事']])
    assert validate_query_plan({'original_request': '旧话', 'channels': ['words']})['intent'] == 'find_words'
