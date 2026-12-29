"""The multilingual query encoder of tier 2 (multilingual-e5-small, int8, ONNX).

Why optional: the model files are 118 MB and need the ``decide`` extra; without
them the layer ranks lexically (Unicode-aware) and defers more often. Known
exports are pinned by hash, so a swapped file is refused rather than trusted.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

from platformdirs import user_cache_dir

log = logging.getLogger(__name__)

DIMENSION = 384
MAX_TOKENS = 256
BATCH = 32
_MODEL_FILES = (  # best measured first: Xenova int8 ranked 13/20 top-1 vs 9/20 on the probe set
    ("Xenova/onnx/model_int8.onnx", "4d24e2bc01a447951524466ef533e52944bf48509e6552810bcee1a2711cb02c"),
    ("intfloat/onnx/model_qint8_avx512_vnni.onnx", "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88"),
)
_TOKENIZER_FILES = (("intfloat/onnx/tokenizer.json",
                     "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"),)


class Encoder(Protocol):
    def embed(self, texts: Sequence[str]) -> Any:
        """A ``(len(texts), dim)`` array of unit vectors."""
        ...


class E5Encoder:
    """ONNX Runtime on CPU; the caller adds e5's ``query:``/``passage:`` prefixes."""

    def __init__(self, model: Path, tokenizer: Path, *, threads: int = 0) -> None:
        self.model_path = model
        self.tokenizer_path = tokenizer
        self.threads = threads or min(4, os.cpu_count() or 1)
        self._session: Any = None
        self._tokenizer: Any = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            import onnxruntime as ort
            from tokenizers import Tokenizer

            options = ort.SessionOptions()
            options.intra_op_num_threads = self.threads
            options.inter_op_num_threads = 1
            tokenizer = Tokenizer.from_file(str(self.tokenizer_path))
            tokenizer.enable_truncation(MAX_TOKENS)
            tokenizer.enable_padding()
            self._tokenizer = tokenizer
            self._session = ort.InferenceSession(str(self.model_path), options, providers=["CPUExecutionProvider"])

    def embed(self, texts: Sequence[str]) -> Any:
        import numpy as np

        self._load()
        if not texts:
            return np.zeros((0, DIMENSION), dtype=np.float32)
        names = {i.name for i in self._session.get_inputs()}
        out = []
        for start in range(0, len(texts), BATCH):
            encoded = self._tokenizer.encode_batch(list(texts[start:start + BATCH]))
            ids = np.array([e.ids for e in encoded], dtype=np.int64)
            mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in names:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, feed)[0]
            weights = mask[..., None].astype(np.float32)
            pooled = (hidden * weights).sum(1) / np.maximum(weights.sum(1), 1e-9)
            out.append(pooled / np.maximum(np.linalg.norm(pooled, axis=1, keepdims=True), 1e-12))
        return np.vstack(out).astype(np.float32)


def model_dirs() -> list[Path]:
    configured = os.environ.get("HYDRA_MODELS_DIR")
    roots = [Path(configured)] if configured else []
    roots += [Path("/root/.cache/hydra-models"), Path(user_cache_dir("hydra")) / "models"]
    return [root / "multilingual-e5-small" for root in roots]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pinned(root: Path, files: tuple[tuple[str, str], ...]) -> Path | None:
    for name, digest in files:
        path = root / name
        if not os.path.isfile(path):  # an unreadable root (/root for another user) has no model
            continue
        if _sha256(path) != digest:
            log.warning("ignoring %s: it does not match its pinned hash", path)
            continue
        return path
    return None


@lru_cache(maxsize=1)
def default_encoder() -> Encoder | None:
    """The pinned e5 model if it and its packages are present, else None (lexical ranking)."""

    try:
        import numpy  # noqa: F401
        import onnxruntime  # noqa: F401
        import tokenizers  # noqa: F401
    except ImportError:
        return None
    for root in model_dirs():
        model, tokenizer = _pinned(root, _MODEL_FILES), _pinned(root, _TOKENIZER_FILES)
        if model and tokenizer:
            return E5Encoder(model, tokenizer)
    return None
