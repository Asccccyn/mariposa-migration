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
