"""P7（四仓合并审计 20261106）：上传暂存目录 TTL 磁盘回收——重启放弃未完成上传。

- 超 TTL 的失主字节（上一进程遗留、内存记录已消失）在 prepare 时被回收；
- 新鲜文件保留（在途上传不受影响）；
- 非 token 文件名/符号链接不删（未知客户端 token 不能拼任意路径删除）。

提交后清理失败（2026-11-30 审计）：finalize 已 COMMIT 正式对象后，暂存
unlink 失败不得把回执变成失败；留下的暂存字节由媒体服务自己的 TTL 回收
收口——空闲期（无后续 prepare、无重启）由随应用生命周期启停的周期 sweep
回收。
"""
import errno
import hashlib
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mariposa.app import app
from mariposa.media import service as media_svc
from tests.conftest import TOKENS


@pytest.fixture()
def staging(monkeypatch, tmp_path):
    monkeypatch.setattr(media_svc.config, "RUNTIME_DIR", tmp_path)
    d = media_svc._staging_dir()
    yield d
    media_svc._staging.clear()


def _write(d: Path, name: str, age_s: float) -> Path:
    p = d / name
    p.write_bytes(b"x" * 8)
    old = time.time() - age_s
    os.utime(p, (old, old))
    return p


def test_expired_orphan_bytes_recycled_on_prepare(staging):
    token = "A" * 32  # 合法 token 形状（_TOKEN_RE 只认服务端签发形状时同样过 mtime 门）
    stale = _write(staging, token, age_s=media_svc._STAGING_TTL_S + 60)
    fresh = _write(staging, "B" * 32, age_s=10)
    media_svc.upload_prepare("jiaming", "image/png", 16)
    assert not stale.exists(), "超 TTL 失主字节被回收"
    assert fresh.exists(), "在途（未超 TTL）上传不受影响"


def test_unknown_names_and_symlinks_not_deleted(staging):
    weird = _write(staging, "../../escape", age_s=media_svc._STAGING_TTL_S + 60)
    link_target = _write(staging, "C" * 32, age_s=10)
    link = staging / ("D" * 32)
    os.symlink(link_target, link)
    os.utime(link, (0, 0), follow_symlinks=False)
    media_svc.upload_prepare("jiaming", "image/png", 16)
    assert weird.exists(), "非 token 文件名不删（客户端不可借清理删任意路径）"
    assert link_target.exists(), "符号链接目标不受影响（链接本身可被安全移除——CB-001 语义）"


_PNG = b"\x89PNG\r\n\x1a\n" + b"u" * 64
_FINALIZE_KEY = "media-finalize-unlink-failure"


def _fail_first_unlink(monkeypatch, target: Path) -> dict:
    """只让 target 的首次 unlink 失败（瞬时清理故障）；其余 unlink 照常。"""
    orig = Path.unlink
    hits = {"n": 0}

    def unlink(self, *args, **kwargs):
        if self == target and not hits["n"]:
            hits["n"] += 1
            raise PermissionError(errno.EACCES, "injected staging unlink failure")
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    return hits


def _upload_with_failing_cleanup(client, monkeypatch) -> dict:
    """真实 HTTP 链 prepare → stage → finalize；finalize 的暂存 unlink 注入失败。"""
    auth = {"Authorization": f"Bearer {TOKENS['jiaming']}"}
    prep = client.post("/api/capability/media.upload.prepare", headers=auth,
                       json={"arguments": {"mime": "image/png", "size": len(_PNG)}})
    assert prep.status_code == 200, prep.text
    data = prep.json()["data"]
    token = data["upload_token"]
    staged = client.put(data["stage_url"], headers=auth, content=_PNG)
    assert staged.status_code == 200, staged.text
    hits = _fail_first_unlink(monkeypatch, media_svc._staging_dir() / token)
    finalized = client.post(
        "/api/capability/media.upload.finalize",
        headers={**auth, "Idempotency-Key": _FINALIZE_KEY},
        json={"arguments": {"upload_token": token}})
    return {"token": token, "auth": auth, "finalized": finalized, "hits": hits}


def test_committed_finalize_succeeds_when_staging_unlink_fails(staging, actors,
                                                                monkeypatch):
    """正式对象提交后暂存清理失败：回执仍是成功，正本可读且逐字节一致。"""
    with TestClient(app, raise_server_exceptions=False) as c:
        up = _upload_with_failing_cleanup(c, monkeypatch)
        assert up["hits"]["n"] == 1, "注入的 unlink 失败须落在 finalize 的清理"
        assert up["finalized"].status_code == 200, up["finalized"].text
        receipt = up["finalized"].json()["data"]
        assert receipt["content_hash"] == hashlib.sha256(_PNG).hexdigest()
        # 同 key 重试返回同一回执（此前清理异常会把幂等记录标 failed，
        # 重试拿到的是"token 已失效"而非已提交的结果）
        replay = c.post(
            "/api/capability/media.upload.finalize",
            headers={**up["auth"], "Idempotency-Key": _FINALIZE_KEY},
            json={"arguments": {"upload_token": up["token"]}})
        assert replay.status_code == 200, replay.text
        assert replay.json()["data"] == receipt
        assert replay.json()["idempotent_replay"] is True
        obj = c.get(f"/api/media/object/{receipt['content_hash']}",
                    headers=up["auth"])
        assert obj.status_code == 200 and obj.content == _PNG, \
            "已提交的正本可读且与上传字节一致"
        assert up["token"] not in media_svc._staging, "token 已作废"
        assert (staging / up["token"]).read_bytes() == _PNG, \
            "清理失败留下的暂存字节（待 TTL 回收）"


def test_committed_leftover_reclaimed_while_idle(staging, actors, monkeypatch):
    """提交后清理失败留下的暂存字节：无后续 prepare、无重启，由随应用
    生命周期启停的周期 sweep 在 TTL 到点后回收。"""
    # TTL 真实流逝；sweep 周期由 TTL 推导
    monkeypatch.setattr(media_svc, "_STAGING_TTL_S", 2)
    with TestClient(app, raise_server_exceptions=False) as c:
        up = _upload_with_failing_cleanup(c, monkeypatch)
        assert up["finalized"].status_code == 200, up["finalized"].text
        leftover = staging / up["token"]
        assert leftover.exists(), "前置：清理失败确实留下了暂存字节"
        deadline = time.time() + 15
        while leftover.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert not leftover.exists(), "空闲期 TTL 到点后暂存字节须被回收"
        assert up["hits"]["n"] == 1, "回收走真实 unlink（注入只失败一次）"
