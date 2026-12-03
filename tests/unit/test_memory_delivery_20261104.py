"""Authored evidence, final delivery receipts and the existing detail reader."""
import copy
import json
import uuid

import pytest

from mariposa import config, db
from mariposa.capabilities import registry
from mariposa.errors import Forbidden
from mariposa.memory import service as memory
from mariposa.memory.extras import update_text
from mariposa.recall import judge_policy, paging, store
from mariposa.retrieval import candidate_service, projection
from mariposa.retrieval.judges import typesafe_jev


def invoke(actor, name, args):
    return registry.invoke(actor, name, args, None)["data"]


def start(actor, query="后部锚点", **plan):
    return invoke(actor, "memory.recall.start", {"conversation_scope": "room",
        "query_plan": {"request_ref": "test-" + uuid.uuid4().hex, "original_request": query, "lexical_terms": [query], **plan}})


def hold(actor, body):
    return memory.hold(actor, body, original_title="合成正文", categories=["daily"],
                       creation_mode="contemporaneous")


def detail(actor, ref, **args):
    return invoke(actor, "memory.detail.read", {"detail_ref": ref,
        "conversation_scope": "room", "section": "memory", **args})


@pytest.mark.parametrize("enabled", [True, False])
def test_authored_body_and_delivered_detail(actors, enabled):
    actor = actors["jiaming"]
    body = '  中文，AbC  += "原生  空格";\n' + ('前文  段落。\n' * 150) + '后部锚点 TailCASE  "引号"\n结束。  '
    saved = hold(actor, body)
    policy = judge_policy.get_policy()
    if not enabled:
        judge_policy.update_policy("qiaosheng", expected_revision=policy["revision"], enabled=False)
    result = start(actor)
    card = result["candidates"][0]
    snippet = card["evidence"][0]["snippet"]
    assert snippet in body
    assert "后部锚点 TailCASE" in snippet
    assert "后 部 锚 点" not in snippet
    assert card["memory_ref"] != card["resource_ref"]
    opened = detail(actor, card["memory_ref"])
    assert opened["sections"]["memory"]["text"] == body
    assert opened["changed_since_surface"] is False
    with db.formal() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_view_receipts").fetchone()[0] == 0
    assert len(store.list_receipts(result["recall_session_id"])) >= 1
    with pytest.raises(Forbidden):
        detail(actors["qiaosheng"], card["memory_ref"])
    with pytest.raises(Forbidden):
        detail(actor, card["memory_ref"], conversation_scope="other")
    update_text("jiaming", saved["memory_id"], saved["version"], text=body + "新版本")
    changed = detail(actor, card["memory_ref"])
    assert changed["changed_since_surface"] is True
    assert changed["sections"]["memory"]["text"] == body + "新版本"


def test_jev_uses_formal_row_and_matched_body_and_invalidates_old_cache(actors, monkeypatch):
    actor = actors["jiaming"]
    body = ('前文  空格。\n' * 150) + '后部锚点 AbC  "代码"\n尾行'
    hold(actor, body)
    plan = {"original_request": "后部锚点", "lexical_terms": ["后部锚点"], "channels": ["event"]}
    with db.formal() as conn:
        cards = candidate_service.event_candidates(conn, plan, set(), {}, [])
        candidate_service.attach_event_evidence(conn, cards, plan)
    card = cards[0]
    assert card["_row"]["event_text"] == body
    assert "whitelist_body" not in card["_row"]
    assert card["_matched"]["event_text"] in body
    assert "后部锚点 AbC" in card["_matched"]["event_text"]
    monkeypatch.setenv("MARIPOSA_TYPESAFE_API_KEY", "synthetic")
    monkeypatch.setenv("MARIPOSA_RECALL_JUDGE_ALLOWED_DATA", "event_excerpt_only")
    calls = []

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def read(self):
            return json.dumps({"model": config.RECALL_JUDGE_MODEL_ID,
                "answers": {"candidate_0": {"type": "noul", "noul": 0.2}},
                "usage": {"input_tokens": 1, "output_tokens": 1}}).encode()

    def send(request, timeout):
        calls.append(json.loads(request.data))
        return Response()

    monkeypatch.setattr(typesafe_jev.urllib.request, "urlopen", send)
    judge = typesafe_jev.TypeSafeJevJudge()
    old = copy.deepcopy(card)
    old["_row"]["event_text"] = projection.normalize_search_text(body)
    old["_matched"]["event_text"] = projection.normalize_search_text(card["_matched"]["event_text"])
    old["evidence"][0]["snippet"] = old["_matched"]["event_text"]
    judge.judge(plan, [old], {})
    current = judge.judge(plan, [card], {})
    assert len(calls) == 2 and current.cache_hits == 0
    segments = calls[-1]["state"]["candidates"][0]["segments"]
    assert all(s["text"] in body for s in segments)
    assert any("后部锚点 AbC" in s["text"] for s in segments)
    assert judge.judge(plan, [card], {}).cache_hits == 1


def test_only_delivered_page_refs_readable_and_detail_pages_go_stale(actors, monkeypatch):
    actor = actors["jiaming"]
    for i in range(12): hold(actor, f"后部锚点 合成{i}")
    policy = judge_policy.get_policy()
    judge_policy.update_policy("qiaosheng", expected_revision=policy["revision"], enabled=False)
    result = start(actor)
    pset = paging.load_set(result["pagination"]["result_set_id"])
    delivered = {c["memory_ref"] for c in result["candidates"]}
    unseen = next(c["memory_ref"] for c in pset["candidates"] if c["memory_ref"] not in delivered)
    with pytest.raises(Forbidden) as denied: detail(actor, unseen)
    assert denied.value.code == "DETAIL_REF_NOT_SEEN"
    next_page = invoke(actor, "memory.recall.page", {"result_set_id": pset["result_set_id"],
        "cursor": result["pagination"]["next_cursor"], "conversation_scope": "room"})
    assert detail(actor, next_page["candidates"][0]["memory_ref"])["sections"]["memory"]["text"].startswith("后部锚点")
    saved = hold(actor, "长正文锚点 " + "中AbC  文。\n" * 1000)
    first = start(actor, "长正文锚点")
    ref = first["candidates"][0]["memory_ref"]
    monkeypatch.setattr(config, "SURFACE_DETAIL_PAGE_BYTES", 1500)
    page = detail(actor, ref)
    assert page["next_cursor"]
    update_text("jiaming", saved["memory_id"], saved["version"], text="已变版本")
    with pytest.raises(Forbidden) as stale: detail(actor, ref, cursor=page["next_cursor"])
    assert stale.value.code == "DETAIL_SNAPSHOT_STALE"


def test_judged_budget_pages_hold_only_actually_delivered_receipts(actors, monkeypatch):
    actor = actors['jiaming']
    for i in range(3): hold(actor, '预算锚点' + ('合成正文' * 150) + str(i))
    monkeypatch.setattr(paging, 'PAGE_ENVELOPE_MAX_BYTES', 2400)
    result = start(actor, '预算锚点')
    assert result['judge_mode'] == 'on'
    assert result['pagination']['has_more'] is True
    assert result.get('budget_truncated') is not True
    refs = {c['resource_ref'] for c in result['candidates']}
    receipts = {r['resource_ref'] for r in store.list_receipts(result['recall_session_id']) if r['resource_ref'].startswith('memory:')}
    assert receipts == refs
    assert result['continuation'].get('action') != 'round2_raw'
    frozen = paging.load_set(result['pagination']['result_set_id'])
    assert frozen['judge_mode'] == 'on'
    cursor = result['pagination']['next_cursor']
    while cursor:
        page = invoke(actor, 'memory.recall.page', {
            'result_set_id': frozen['result_set_id'], 'cursor': cursor, 'conversation_scope':'room'})
        assert page['judge_mode'] == 'on'
        for c in page['candidates']:
            assert c['resource_ref'] not in refs and 'fragment' not in c
            refs.add(c['resource_ref'])
        cursor = page['pagination'].get('next_cursor')
    assert refs == {c['resource_ref'] for c in frozen['candidates']}
    assert refs == {r['resource_ref'] for r in store.list_receipts(result['recall_session_id']) if r['resource_ref'].startswith('memory:')}


def test_actual_round2_advice_and_raw_continuation_survive_frozen_pages(actors, tmp_path):
    from mariposa.source import importer
    actor = actors['jiaming']
    file = tmp_path / 'sources.json'
    file.write_text(json.dumps([{'uuid':'synthetic-raw-conversation','chat_messages':[
        {'uuid':f'synthetic-source-{i}', 'sender':'human', 'created_at':f'2026-09-20T10:{i:02d}:00Z',
         'content':[{'type':'text','text':f'原文锚点 AbC  合成{i}'}]} for i in range(25)]}],ensure_ascii=False))
    importer.import_file('jiaming', str(file))
    policy = judge_policy.get_policy()
    judge_policy.update_policy('qiaosheng', expected_revision=policy['revision'], enabled=False)
    first = start(actor, '原文锚点')
    continuation = first['continuation']
    assert continuation['action'] == 'round2_raw'
    assert continuation['reason'] == 'NO_DELIVERABLE_CANDIDATE'
    assert continuation['query'] == '原文锚点'
    deep = invoke(actor, 'memory.recall.round2', {'session_id':first['recall_session_id'],
        'conversation_scope':'room','reason':continuation['reason'],'operation_id':'raw-first'})
    assert deep['candidates'] and deep['pagination']['has_more']
    page = invoke(actor, 'memory.recall.page', {'conversation_scope':'room',
        'result_set_id':deep['pagination']['result_set_id'], 'cursor':deep['pagination']['next_cursor']})
    assert not page['pagination']['has_more']
    continuation = page['continuation']
    assert continuation['action'] == 'round2_raw_continue'
    more = invoke(actor, 'memory.recall.round2', {'session_id':first['recall_session_id'],
        'conversation_scope':'room','reason':continuation['reason'],'operation_id':'raw-more',
        'continuation_token':continuation['continuation_token']})
    assert len(more['candidates']) == 5
    assert len({c['resource_ref'] for c in deep['candidates'] + page['candidates'] + more['candidates']}) == 25
    assert detail(actor, more['candidates'][0]['memory_ref'])['kind'] == 'source'


def test_rank_only_delivers_valid_negative_scores_without_deep_upgrade(actors, monkeypatch):
    from mariposa.retrieval.judges import base, factory
    class Judge(base.JudgeProvider):
        name = 'synthetic_rank_only'
        def outbound_grants(self): return frozenset({'event_excerpt','word_excerpt','source_excerpt'})
        def judge(self, plan, candidates, context):
            return base.JudgeBatchResult(items=[base.JudgeItem(
                candidate_ref=c['candidate_ref'], candidate_version=str(c['content_version']),
                relevance_signal=-0.8 if i==0 else 0.001, evaluation_status='evaluated',
                confidence_kind='not_applicable', model_id=self.name,
                input_projection_version=c.get('projection_version','')) for i,c in enumerate(candidates)],
                provider_status='evaluated',degraded_reason=None,cache_hits=0,cache_misses=len(candidates),request_count=1)
    factory.register_for_tests('synthetic_rank_only',Judge())
    monkeypatch.setattr(config,'RECALL_JUDGE_PROVIDER','synthetic_rank_only')
    for i in range(2): hold(actors['jiaming'],f'低分锚点 合成{i}')
    result=start(actors['jiaming'],'低分锚点')
    assert len(result['candidates'])==2
    assert result['judgement_status']=='evaluated'
    assert result['judged_count']==2
    assert result['continuation'].get('action')!='round2_raw'
