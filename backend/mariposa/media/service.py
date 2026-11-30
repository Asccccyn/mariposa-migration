"""媒体对象最小版（§16.2）：hash 去重、本地对象目录、鉴权读取。

上传两步（prepare/finalize）：主模型经 MCP 拿 upload token 与引用，
字节经专用 HTTP 端点进入，不把大文件 base64 塞进工具参数。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import audit, config, db
from ..errors import Forbidden, NotFound

_MAX_SIZE = 20 * 1024 * 1024
# 相册重构 P2（GLM_ALBUM_REFACTOR_EXECUTION 20261108，R10）：作品源文件进 M 唯一正本
# ——E 的 creation_icon/creation_work 用途接受 image/svg+xml 与 text/html，M 白名单
# 此前只有位图/音视频/pdf，SVG/互动作品源码无法落正。扩展仅新增两项，不动既有类别。
_ALLOWED_MIME = re.compile(
    r"^(image/(png|jpeg|gif|webp|svg\+xml)|audio/(mpeg|wav|ogg|mp4|webm)|video/mp4|"
    r"application/pdf|text/html)$")

# upload token 的服务端字符集（token_urlsafe 输出：字母数字 _ -）。
# 不含 / . \ : 等任何路径元字符——通过校验的 token 拼进 staging 目录
# 后不可能逃出该目录（CB-001）。
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

_staging: dict[str, dict] = {}  # upload_token -> 元数据（进程内；重启丢弃未完成上传）
_STAGING_TTL_S = 600


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def upload_prepare(principal_id: str, mime: str, size: int) -> dict:
    if not _ALLOWED_MIME.match(mime):
        raise Forbidden(f"mime not allowed: {mime}")
    if size <= 0 or size > _MAX_SIZE:
        raise Forbidden(f"size out of range 1..{_MAX_SIZE}")
    token = secrets.token_urlsafe(24)
    # P3（2026-10-05 审计）：此前过期项只在同 token 再被触碰时删除，
    # 被放弃的 prepare 永不回收（有界字典慢速泄漏）；prepare 顺手全扫
    from datetime import datetime as _dt, timezone as _tz
    cutoff = (_dt.now(_tz.utc).timestamp() - _STAGING_TTL_S)
    for k in [k for k, v in _staging.items()
              if _dt.fromisoformat(v["created"]).timestamp() < cutoff]:
        _drop_token(k, _staging.get(k))
    # P7（四仓审计 20261106）：重启放弃未完成上传——上一进程遗留的**已暂存字节**
    #（内存记录已随重启消失）在暂存目录按 TTL 回收失主文件；复用 _drop_token 的
    # 可信清理（token 名校验、不跟随符号链接、目录跳过——未知客户端 token 不能
    # 拼任意路径删除；合法 objects/Source 母本不在此目录）。
    _sweep_staging_disk()
    _staging[token] = {"mime": mime, "size": size, "owner": principal_id,
                       "created": _now(), "staged": False}
    return {"upload_token": token, "stage_url": f"/api/media/stage/{token}",
            "expires_in_s": _STAGING_TTL_S}


def _staging_dir() -> Path:
    d = config.RUNTIME_DIR / "staging"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _meta_expired(meta: dict) -> bool:
    """全量审计 P1-07：expires_in_s 此前只是返回值——TTL 现在真执行。"""
    created = datetime.fromisoformat(meta["created"])
    return (datetime.now(timezone.utc)
            - created).total_seconds() > _STAGING_TTL_S


def _drop_token(token: str, meta: dict | None = None) -> None:
    """作废 token 并清理其暂存文件（CB-001，2026-10-02 审计 P0）。

    清理只能由服务端可信记录驱动：格式不合法、或 staging 记录不存在
    的 token 一律不做任何文件系统副作用。此前未知 token 也直接
    `staging_dir / token` 后 unlink——绝对路径会丢弃基目录（Path /
    absolute）、`..` 直接逃逸，客户端可在收到 NOT_FOUND 之前删掉
    staging 外任意服务可写文件。

    通过格式校验的 token 不含路径元字符，路径被约束在 staging 目录
    内；unlink 不跟随符号链接（删除链接本身，目标无害），目录则跳过。

    文件删除尽力而为：OSError 不抛——作废 token 是主结果；finalize 在
    COMMIT 之后才清理，清理失败不得把已提交的上传报成失败（2026-11-30
    审计）。删不掉的暂存字节超 TTL 后由 sweep（下一次 prepare / 周期
    回收）接管。
    """
    _staging.pop(token, None)
    if meta is None or not _TOKEN_RE.fullmatch(token):
        return
    try:
        target = _staging_dir() / token
        if target.is_symlink() or target.is_file():
            target.unlink(missing_ok=True)
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "media staging file left behind until the TTL sweep: %r", exc)


def _sweep_staging_disk(min_age_seconds: float | None = None) -> None:
    """P7：暂存目录 TTL 磁盘回收——只删 token 文件名、mtime 超 TTL 的失主字节。"""
    import time as _time
    cutoff = _time.time() - (min_age_seconds if min_age_seconds is not None else _STAGING_TTL_S)
    try:
        entries = list(_staging_dir().iterdir())
    except OSError:
        return
    for p in entries:
        try:
            if p.is_symlink() or (p.is_file() and p.stat().st_mtime < cutoff):
                _drop_token(p.name, {"trusted_sweep": True})
        except OSError:
            continue


def sweep_staging_on_startup() -> None:
    """MT-05（复审 20261106）：启动生命周期出口消费失主暂存字节——"重启放弃
    未完成上传"合同落地。重启后内存 token 记录已不存在：暂存目录里的任何字节
    都没有在途 owner，立即可回收（不等 600 秒 TTL——TTL 只保护**本进程**仍在
    记忆中的在途上传）。此前唯一消费者是下一次 upload_prepare：不再上传时
    放弃字节无人收口（复审 stage→SIGKILL→新进程孤立文件反例）。复用
    _sweep_staging_disk 的可信清理（token 名校验/不跟随链接）；运行期的
    空闲回收见 start_staging_sweep。"""
    _sweep_staging_disk(min_age_seconds=0)


def start_staging_sweep():
    """空闲期 TTL 回收：随应用生命周期启停的后台 sweep（lifespan 持有）。

    prepare 顺手扫与启动回收只覆盖"有新上传 / 有重启"的时刻：finalize
    已提交但暂存 unlink 失败留下的字节，既无后续 prepare 也无重启时会
    超过 TTL 一直留着（2026-11-30 审计）。周期 = TTL/2，失主字节最晚在
    过期后半个 TTL 内回收；mtime 门保证在途上传（token 未过期）不被误删。

    返回 (stop, thread)：置位 stop 后线程在一个周期内退出。
    """
    stop = threading.Event()

    def run():
        while not stop.wait(max(1, _STAGING_TTL_S // 2)):
            _sweep_staging_disk()

    thread = threading.Thread(target=run, name="staging-sweep", daemon=True)
    thread.start()
    return stop, thread


def stage_bytes(principal_id: str, token: str, data: bytes) -> dict:
    """P1-07：字节在此真正落盘暂存（此前只算 hash 就回"已暂存"）；
    owner / TTL / 精确字节数都在此校验。"""
    meta = _staging.get(token)
    if meta is None or _meta_expired(meta):
        _drop_token(token, meta)
        raise NotFound("upload token unknown or expired")
    if meta["owner"] != principal_id:
        raise Forbidden("upload token belongs to another principal")
    if len(data) != meta["size"]:
        raise Forbidden(f"byte count {len(data)} != declared {meta['size']}")
    (_staging_dir() / token).write_bytes(data)
    meta["content_hash"] = hashlib.sha256(data).hexdigest()
    meta["staged"] = True
    return {"content_hash": meta["content_hash"], "staged": True,
            "size": len(data)}


def upload_finalize(principal_id: str, token: str) -> dict:
    """P1-07：finalize 只收 token——字节已由 stage 端点落盘，不再接受
    data_b64 整文件进工具参数（与 §16.2 合同相反的旧实现废除）。"""
    meta = _staging.get(token)
    if meta is not None and not _meta_expired(meta):
        # owner 检查先于 staged 状态（MEDIA-02：他人 token 是 403，
        # 不是"未暂存"的 404）
        if meta["owner"] != principal_id:
            raise Forbidden("upload token belongs to another principal")
    if (meta is None or _meta_expired(meta) or not meta.get("staged")):
        _drop_token(token, meta)
        raise NotFound("upload token unknown, expired or not staged")
    path = _staging_dir() / token
    data = path.read_bytes()
    content_hash = hashlib.sha256(data).hexdigest()
    if len(data) != meta["size"] or content_hash != meta["content_hash"]:
        # 暂存文件被改（size/hash 不一致）→ 拒绝并作废 token
        _drop_token(token, meta)
        raise Forbidden("staged bytes fail size/hash recheck",
                        code="MEDIA_STAGED_MISMATCH")
    obj_dir = config.RUNTIME_DIR / "objects"
    obj_dir.mkdir(parents=True, exist_ok=True)
    key = f"{content_hash}{_ext_for(meta['mime'])}"

    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # RA-028（2026-10-02 复审 P2）：hash 身份在写锁内原子认领
            # ——并发首次同 hash 双方此前都在锁外读到 existing=None，
            # 各自"新建"并留下无引用 object；锁内认领后输家重读胜者
            # canonical 行并以其为准
            existing = conn.execute(
                "SELECT content_hash, storage_key, mime, size FROM"
                " media_objects WHERE content_hash=?",
                (content_hash,)).fetchone()
            if existing is not None:
                # CB-019（2026-10-02 审计 P2）：同 hash 异 MIME 重传——
                # canonical 路径以 DB 行为准（首见身份），不按本次 MIME
                # 另写一个无 DB 引用的 object；自愈修复的也是行所指
                # 文件。返回 mime 用行上首见值，扩展名身份不漂移。
                key = existing["storage_key"]
            path = obj_dir / key

            def _publish() -> None:
                """P1-07 复审：原子发布——临时文件 + 回读校验 +
                os.replace。直接 write_bytes 留下的半截文件会被后续
                exists() 信任（crash window）；已存在的 object 同样
                必须通过 size/hash 验证，不符则原子重写。"""
                if path.exists():
                    try:
                        if (path.stat().st_size == len(data)
                                and hashlib.sha256(
                                    path.read_bytes()).hexdigest()
                                == content_hash):
                            return  # 完整复用
                    except OSError:
                        pass
                tmp = obj_dir / f".{key}.tmp-{uuid.uuid4().hex[:8]}"
                tmp.write_bytes(data)
                if (tmp.stat().st_size != len(data)
                        or hashlib.sha256(tmp.read_bytes()).hexdigest()
                        != content_hash):
                    tmp.unlink(missing_ok=True)
                    raise Forbidden("object write failed verification",
                                    code="MEDIA_WRITE_UNVERIFIED")
                os.replace(tmp, path)

            # 复审（2026-10-01）：已有 DB 行也必须验证磁盘 object——
            # 损坏（半截/被改）则用本次 staging 内容原子修复；
            # deduplicated=True 不等于文件健康
            _publish()
            if existing is None:
                conn.execute(
                    "INSERT OR IGNORE INTO media_objects(content_hash, mime,"
                    " size, storage_key, owned_by, created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (content_hash, meta["mime"], len(data), key,
                     principal_id, _now()))
                audit.record(conn, "media.stored", principal_id,
                             resource_id=content_hash[:16],
                             payload={"mime": meta["mime"], "size": len(data)})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    _drop_token(token, meta)
    return {"content_hash": content_hash,
            "mime": existing["mime"] if existing is not None
            else meta["mime"],
            "deduplicated": bool(existing)}


def _ext_for(mime: str) -> str:
    return {
        "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
        "image/webp": ".webp", "image/svg+xml": ".svg", "text/html": ".html",
        "audio/mpeg": ".mp3", "audio/wav": ".wav",
        "audio/ogg": ".ogg", "audio/mp4": ".m4a", "video/mp4": ".mp4",
        "application/pdf": ".pdf",
    }.get(mime, ".bin")


def get_media(principal_id: str, content_hash: str) -> tuple[dict, Path]:
    # A03 修复：字节端点与 Registry media.get 同一授权（owners 专用）；
    # 已知 hash 不等于读取许可
    if principal_id not in ("qiaosheng", "jiaming"):
        from ..errors import Forbidden as _F
        raise _F("media bytes require owner principal",
                 principal=principal_id)
    with db.formal() as conn:
        row = conn.execute("SELECT * FROM media_objects WHERE content_hash=?",
                           (content_hash,)).fetchone()
    if row is None:
        raise NotFound("media not found")
    path = config.RUNTIME_DIR / "objects" / row["storage_key"]
    if not path.exists():
        raise NotFound("media object file missing", storage_key=row["storage_key"])
    return dict(row), path


def list_media(limit: int = 50) -> list[dict]:
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT content_hash, mime, size, owned_by, created_at FROM media_objects"
            " ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
