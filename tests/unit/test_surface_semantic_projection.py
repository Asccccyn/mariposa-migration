import json
import pytest
from mariposa.surfacing import judge, contract
from mariposa.surfacing.models import surface_policy_snapshot
from tests.unit.test_surface_selection_judge import _pool_entry
from tests.conftest import reset_all
from tests.unit.test_surface_v5_purpose import _policy_on

_PLAN = {'purpose':'找用户当前提到的往事证据','route':'event','breadth':'single',
        'queries':[{'semantic':'那件事呢','keywords':[]}],'time_hint':None,'speaker':None}

@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    reset_all();judge.clear_transport_override()
    _policy_on(monkeypatch)
    yield
    judge.clear_transport_override()

def test_one_semantic_target_no_ids_hashes_hypotheses_or_domain_vectors():
    current={'message_id':'private-message','revision':7,'sequence':42,'body_hash':'private-hash','text':'你还记得2026年7月9日我们把记忆库建成那件事吗？','occurred_at':'2026-10-21T12:00:00+00:00'}
    state=judge._state(current,[{'message_id':'private-neighbor','role':'owner','text':'unneeded-neighbor'}],_PLAN,current,[_pool_entry('memory:private')])
    # v5：近文总是随 state 出站（旧 _needs_context 词表退役）；purpose 同行
    assert state['context']==['用户：unneeded-neighbor']
    assert state['purpose']==_PLAN['purpose']
    assert state['candidates']==[{'id':0,'date':'2026-07-09','text':'事件正文'}]
    wire=json.dumps(state,ensure_ascii=False)
    for private in ('private-message','private-hash','private-neighbor','memory:private','event_hypotheses','revision','domain_versions'):
        assert private not in wire

def test_context_only_for_ellipsis_and_relative_dates_use_frozen_basis():
    context=[{'role':'owner','text':'我们说起图书馆的小橘猫'},{'role':'assistant','text':'那次送去医院的事情？'}]
    source={'text':'那后来呢？','body_hash':'h'}
    assert judge._state(source,context,_PLAN,None)['context']==['用户：我们说起图书馆的小橘猫','助手：那次送去医院的事情？']
    source={'text':'你还记得昨天做饭吗？','body_hash':'h','occurred_at':'2026-10-21T12:00:00+00:00'}
    assert judge._state(source,[],_PLAN,None)['time_basis']=={'at':source['occurred_at'],'timezone':'Asia/Shanghai'}
    changed={**source,'occurred_at':'2026-10-22T12:00:00+00:00'}
    assert judge._context_hash('prepare',source,[])!=judge._context_hash('prepare',changed,[])
    assert 'time_basis' not in judge._state({**source,'occurred_at':None},[],_PLAN,None)

def test_short_question_ids_still_bind_cache_to_real_candidate():
    calls=[]
    def transport(payload):
        calls.append(payload)
        return {'model':'jev-test','answers':{k:{'type':'noul','noul':0.95 if len(calls)==1 else 0.01} for k in payload['questions']}}
    judge.set_transport_for_tests(transport)
    j=judge.SurfaceJudge('typesafe_jev',surface_policy_snapshot())
    src={'text':'那件事呢','body_hash':'h'}
    a=j.judge_prepare(src,[],_PLAN,[_pool_entry('memory:a')]).assessments[0]
    b=j.judge_prepare(src,[],_PLAN,[_pool_entry('memory:b')]).assessments[0]
    assert a.candidate_ref=='memory:a' and a.strictly_confirmed()
    assert b.candidate_ref=='memory:b' and b.outcome==contract.NOT_SAME
    assert len(calls)==2
    assert all(set(c['questions'])=={'c0_serves_purpose','c0_same_occurrence'} for c in calls)
    assert j.judge_prepare(src,[],_PLAN,[_pool_entry('memory:a')]).assessments[0].strictly_confirmed()
    assert len(calls)==2


def test_changed_semantic_date_does_not_reuse_previous_judgement():
    calls=[]
    def transport(payload):
        calls.append(payload)
        return {'model':'jev-test','answers':{k:{'type':'noul','noul':0.95} for k in payload['questions']}}
    judge.set_transport_for_tests(transport)
    j=judge.SurfaceJudge('typesafe_jev',surface_policy_snapshot())
    src={'text':'那件事呢','body_hash':'h'}
    c=_pool_entry('memory:date-test')
    c['memory_date']='2026-07-09'; c['date_confidence']='unknown'
    j.judge_prepare(src,[],_PLAN,[c])
    c['memory_date']='2026-07-10'
    j.judge_prepare(src,[],_PLAN,[c])
    assert len(calls)==2
    assert [x['state']['candidates'][0]['date'] for x in calls]==['2026-07-09','2026-07-10']


def test_unchanged_exact_date_preserves_existing_cache_identity():
    j=judge.SurfaceJudge('typesafe_jev',surface_policy_snapshot())
    captured=[]
    def ask(phase, task_prompt, state, questions, fingerprints, context_hash):
        captured.extend(fingerprints.values())
        return {key:0.95 for key in questions}
    j._ask=ask
    c=_pool_entry('memory:exact-date-cache')
    c['memory_date']='2026-07-09';c['date_confidence']='exact'
    j.judge_prepare({'text':'那件事呢','body_hash':'h'},[],_PLAN,[c])
    from mariposa.surfacing.judge import _plan_key
    base_fp = f"{c['resource_ref']}@{c.get('content_version') or ''}:{_plan_key(_PLAN)}"
    assert captured and set(captured)=={base_fp}
