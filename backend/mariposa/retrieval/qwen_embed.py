"""Qwen3-Embedding-4B（MLX 4bit-DWQ）本地语义 provider。

2026-09-30 宿主用户批准部署 4B；2026-11-16（包3 SOL_R31）定为唯一
文字语义模型并补启动就绪/单实例互斥/增量索引接线。

- 权重：mlx-community/Qwen3-Embedding-4B-4bit-DWQ（约 2.5GB）
- 查询侧带官方 instruct 检索模板；文档（语料）侧原样编码
- 输出 2560 维全维 + L2 归一化（余弦=点积）
- last-token 池化（官方语义）；批量编码控峰值内存
- 加载：进程内单实例互斥（D02：并发初始化共享锁与结果，只加载一次）；
  状态机 idle/loading/ready/failed 供 readiness 只读探测（不冷加载）
"""
from __future__ import annotations

import os
import threading

MODEL_DIRNAME = "qwen3-embedding-4b-4bit"
DIM = 2560
MAX_LENGTH = 2048
BATCH = 8

#: Qwen3-Embedding 官方检索任务指令（查询侧）
INSTRUCT = ("Given a web search query, retrieve relevant passages "
            "that answer the query")

#: 进程内单实例状态（LOCK 互斥；status 只读不触发加载）
_state = {"model": None, "tokenizer": None, "model_root": None,
          "status": "idle", "error": None}
_LOCK = threading.RLock()


def status() -> str:
    """只读就绪状态：idle / loading / ready / failed（不触发加载）。"""
    with _LOCK:
        if _state["model"] is not None and _state["status"] != "failed":
            # 已加载且目录一致才是 ready；目录变化视为未就绪
            if _state["model_root"] == model_root():
                return "ready"
        return _state["status"]


def last_error() -> str | None:
    with _LOCK:
        return _state["error"]


def is_resident() -> bool:
    """**只读**：本进程是否已加载模型，且加载目录与当前配置一致（P2，
    她 1020：仅 _state['model'] 非空不代表身份一致）。不触发加载。"""
    return status() == "ready"


def model_root() -> str:
    """权重位置：默认代码仓库 runtime/models/（与 gitignore 布局一致），
    可用 MARIPOSA_QWEN_EMBED_MODEL_DIR 显式覆盖（生产数据根独立时）。"""
    env = os.environ.get("MARIPOSA_QWEN_EMBED_MODEL_DIR")
    if env:
        return env
    repo = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))  # .../mariposa
    return os.path.join(repo, "runtime", "models", MODEL_DIRNAME)


def available() -> bool:
    return (os.path.isfile(os.path.join(model_root(),
                                        "model.safetensors"))
            and os.path.isfile(os.path.join(model_root(),
                                            "tokenizer.json")))


def _load():
    # RLock：_encode 嵌套调用安全；真正加载只发生一次，重复调用直接返回
    with _LOCK:
        if (_state["model"] is not None
                and _state["model_root"] == model_root()
                and _state["status"] != "failed"):
            return
        _state["status"] = "loading"
        _state["error"] = None
        try:
            import mlx.core as mx
            from mlx_lm import load
            model, tokenizer = load(model_root())
            model.eval()
            _state["model"] = model
            _state["tokenizer"] = tokenizer
            _state["model_root"] = model_root()
            _state["status"] = "ready"
        except BaseException as exc:  # 含 KeyboardInterrupt：不留半载状态
            _state["model"] = None
            _state["tokenizer"] = None
            _state["model_root"] = None
            _state["status"] = "failed"
            _state["error"] = f"{type(exc).__name__}: {exc}"[:200]
            raise


def warmup() -> dict:
    """真实就绪校验（D03）：加载后消费一条极小无私人信息的合成文本，
    核对非空/有限/维度。只下载、只建 generator、CLI 加载后退出都不算。"""
    import numpy as np
    _load()
    vec = embed(["就绪探测"])
    arr = vec[0]
    ok = (arr.shape == (DIM,)
          and bool(np.isfinite(arr).all())
          and float(np.abs(arr).max()) > 0.0)
    if not ok:
        raise RuntimeError("qwen warmup vector invalid")
    return {"status": "ready", "dim": DIM}


def wait_ready(timeout_s: float = 0.0) -> bool:
    """只读等待（不触发加载）：另一线程预热期间的状态同步。"""
    import time
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if status() in ("ready", "failed", "idle"):
            return status() == "ready"
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _last_token_pool(hidden, attention_mask):
    """官方池化：每序列最后一个有效 token 的 hidden。"""
    import mlx.core as mx
    # (B, L)；每个序列右侧 padding，最后有效位 = mask 和 - 1
    idx = attention_mask.sum(axis=1) - 1  # (B,)
    rows = hidden.shape[0]
    return hidden[mx.arange(rows), idx]


def _encode(texts: list[str]) -> "list":
    import mlx.core as mx
    _load()
    tok = _state["tokenizer"]
    model = _state["model"]
    out = []
    for i in range(0, len(texts), BATCH):
        batch = [t if t.strip() else " " for t in texts[i:i + BATCH]]
        inner = getattr(tok, "_tokenizer", None) or tok
        enc = inner(batch, padding=True, truncation=True,
                    max_length=MAX_LENGTH, return_tensors="np")
        ids = mx.array(enc["input_ids"].tolist())
        mask = mx.array(enc["attention_mask"].tolist())
        # 主干 forward：hidden states（过 lm_head 之前）
        hidden = model.model(ids)
        pooled = _last_token_pool(hidden, mask)
        # L2 归一化：余弦相似度=点积
        normed = pooled / mx.sqrt((pooled * pooled).sum(-1,
                                                        keepdims=True))
        normed = normed.astype(mx.float32)  # bf16 → f32（numpy 可转）
        out.extend([mx.reshape(v, (-1,)) for v in normed])
    return out


def embed(texts: list[str]):
    """文档/语料侧编码（不加 instruct）。返回 mlx 数组列表。"""
    import numpy as np
    return [np.asarray(v, dtype=np.float32) for v in _encode(texts)]


def embed_query(query: str):
    """查询侧编码（官方 instruct 模板）。"""
    import numpy as np
    q = f"Instruct: {INSTRUCT}\nQuery: {query}"
    return [np.asarray(v, dtype=np.float32) for v in _encode([q])][0]

