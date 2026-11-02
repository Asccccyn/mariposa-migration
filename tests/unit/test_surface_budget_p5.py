# 执行包 GLM_EXECUTION_VOICE_RECALL_20261102 P5 §9.2/§9.3：
# 任务级 300s 预算传播——显式 deadline_at 不再被静态短 cap 提前截断；
# JEV 带任务截止时按剩余预算等待（无截止消费者维持 5s 原合同）。
import io
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from backend.mariposa import config
from backend.mariposa.surfacing import service as surfacing_service
from backend.mariposa.surfacing.service import SurfaceBlocked


def test_deadline_explicit_governs_not_capped():
    started = time.monotonic()
    raw = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
    got = surfacing_service._deadline(raw, started, cap_ms=10_000)
    assert 110.0 < (got - started) <= 120.5  # 120s 预算不被 10s cap 截断


def test_deadline_without_raw_uses_cap():
    started = time.monotonic()
    got = surfacing_service._deadline(None, started, cap_ms=4_000)
    assert 3.9 <= (got - started) <= 4.1


def test_deadline_invalid_raises_timeout():
    with pytest.raises(SurfaceBlocked) as ei:
        surfacing_service._deadline("not-a-date", 0.0, cap_ms=1000)
    assert ei.value.code == "SURFACE_TIMEOUT"


def test_jev_timeout_follows_task_deadline(monkeypatch):
    """带 deadline_monotonic 的 JEV 调用：单请求超时=剩余预算（非 5s 上限）。"""
    from backend.mariposa.retrieval.judges import typesafe_jev

    monkeypatch.setenv("MARIPOSA_TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(config, "RECALL_JUDGE_TIMEOUT_MS", 5000)
    judge = typesafe_jev.TypeSafeJevJudge()

    captured = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        captured["timeout_s"] = timeout
        return _Resp(json.dumps({"answers": {}, "model": "m"}).encode())

    monkeypatch.setattr(typesafe_jev.urllib.request, "urlopen", fake_urlopen)
    deadline = time.monotonic() + 30.0
    judge._post_with_limited_retry({"x": 1}, deadline_monotonic=deadline)
    assert captured["timeout_s"] > 25.0  # 按 30s 剩余预算，而非 5s cap


def test_jev_timeout_without_deadline_keeps_default(monkeypatch):
    """无 deadline 的消费者（主动 recall 等）：RECALL_JUDGE_TIMEOUT_MS 合同不变。"""
    from backend.mariposa.retrieval.judges import typesafe_jev

    monkeypatch.setenv("MARIPOSA_TYPESAFE_API_KEY", "test-key")
    monkeypatch.setattr(config, "RECALL_JUDGE_TIMEOUT_MS", 5000)
    judge = typesafe_jev.TypeSafeJevJudge()

    captured = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        captured["timeout_s"] = timeout
        return _Resp(json.dumps({"answers": {}, "model": "m"}).encode())

    monkeypatch.setattr(typesafe_jev.urllib.request, "urlopen", fake_urlopen)
    judge._post_with_limited_retry({"x": 1})
    assert captured["timeout_s"] == 5.0
