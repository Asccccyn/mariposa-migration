"""P7（四仓合并审计 20261106）：上传暂存目录 TTL 磁盘回收——重启放弃未完成上传。

- 超 TTL 的失主字节（上一进程遗留、内存记录已消失）在 prepare 时被回收；
- 新鲜文件保留（在途上传不受影响）；
- 非 token 文件名/符号链接不删（未知客户端 token 不能拼任意路径删除）。
"""
import os
import time
from pathlib import Path

import pytest

from mariposa.media import service as media_svc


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
