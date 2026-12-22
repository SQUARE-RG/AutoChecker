"""Centralized thread & JVM processor limits and transient EAGAIN retry policy.

Edit the default constants below (or override via environment variables before
launching AutoQL) to tune AutoQL's thread footprint on high-core-count hosts.

Recommended profile ("8/4 + JVM 8"):
- Python retrieval (NumPy/PyTorch/BGE + ChromaDB Rust): ~43 threads (vs ~580 default)
- CodeQL / javac / Maven JVMs: ~30-36 threads (vs ~107 default)
- Combined peak: ~79 threads (vs ~687 default, -88.5%) with faster search_docs.

Keep this module stdlib-only so it can be imported safely before numpy/torch/chromadb.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import MutableMapping, Sequence

# ---------------------------------------------------------------------------
# Tunable defaults (override via env vars without editing code)
# ---------------------------------------------------------------------------

# Intra-op threads for OpenMP / OpenBLAS / MKL / NumExpr / PyTorch CPU kernels.
COMPUTE_NUM_THREADS: int = 8

# PyTorch inter-op thread pool size (set via AUTOQL_TORCH_INTEROP_THREADS).
TORCH_INTEROP_THREADS: int = 2

# Worker threads for ChromaDB / HNSWlib Rust Rayon & Tokio runtimes.
RUST_WORKER_THREADS: int = 4

# HuggingFace Rust tokenizers thread-pool toggle ('false' avoids fork deadlocks & extra threads).
TOKENIZERS_PARALLELISM: str = 'false'

# Logical processor count exposed to CodeQL / javac / Maven JVMs (-XX:ActiveProcessorCount=<N>).
# Override with AUTOQL_CODEQL_JVM_CPUS=<N> (set to 0 to disable injection).
CODEQL_JVM_PROCESSOR_COUNT: int = 8

# Backoff delays (seconds) when fork()/pthread_create() hits transient OS EAGAIN exhaustion.
TRANSIENT_RESOURCE_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0)


# ---------------------------------------------------------------------------
# Environment & JVM argument helpers
# ---------------------------------------------------------------------------

_TRANSIENT_RESOURCE_RE = re.compile(
    r'pthread_create failed \(EAGAIN\)'
    r'|Cannot create VM thread'
    r'|Out of system resources'
    r'|Cannot fork'
    r'|Resource temporarily unavailable',
    re.IGNORECASE,
)


def _positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def build_thread_env_defaults() -> dict[str, str]:
    """Return the default thread-limiting environment variables as strings."""
    compute = str(COMPUTE_NUM_THREADS)
    rust = str(RUST_WORKER_THREADS)
    return {
        'OMP_NUM_THREADS': compute,
        'OPENBLAS_NUM_THREADS': compute,
        'MKL_NUM_THREADS': compute,
        'NUMEXPR_NUM_THREADS': compute,
        'VECLIB_MAXIMUM_THREADS': compute,
        'TOKENIZERS_PARALLELISM': TOKENIZERS_PARALLELISM,
        'RAYON_NUM_THREADS': rust,
        'TOKIO_WORKER_THREADS': rust,
        'AUTOQL_TORCH_INTEROP_THREADS': str(TORCH_INTEROP_THREADS),
        'AUTOQL_CODEQL_JVM_CPUS': str(CODEQL_JVM_PROCESSOR_COUNT),
    }


def configure_process_thread_limits(
    env: MutableMapping[str, str] | None = None,
) -> dict[str, str]:
    """Populate thread-limiting env vars via setdefault so explicit user overrides win.

    Must be called BEFORE importing numpy, torch, sentence_transformers, or chromadb.
    """
    target: MutableMapping[str, str] = os.environ if env is None else env
    applied: dict[str, str] = {}
    for key, value in build_thread_env_defaults().items():
        target.setdefault(key, value)
        applied[key] = target[key]
    return applied


def configure_torch_threads() -> None:
    """Apply configured PyTorch CPU intra-op / inter-op thread limits safely."""
    import torch

    intra = _positive_int_env('OMP_NUM_THREADS', COMPUTE_NUM_THREADS)
    interop = _positive_int_env('AUTOQL_TORCH_INTEROP_THREADS', TORCH_INTEROP_THREADS)
    try:
        torch.set_num_threads(intra)
    except RuntimeError:
        pass
    try:
        if torch.get_num_interop_threads() != interop:
            torch.set_num_interop_threads(interop)
    except RuntimeError:
        # PyTorch forbids changing interop threads after parallel work has already started.
        pass


def codeql_jvm_processor_count() -> int:
    """Return configured JVM ActiveProcessorCount (0 disables injection)."""
    raw = os.environ.get('AUTOQL_CODEQL_JVM_CPUS')
    if raw is not None and raw.strip():
        try:
            value = int(raw.strip())
            return max(0, value)
        except ValueError:
            pass
    return max(0, CODEQL_JVM_PROCESSOR_COUNT)


def with_codeql_jvm_args(args: Sequence[str]) -> list[str]:
    """Inject -J-XX:ActiveProcessorCount=<N> into a CodeQL CLI command (before any '--')."""
    cmd = list(args)
    if not cmd:
        return cmd
    exe = Path(cmd[0]).name.lower()
    if exe not in ('codeql', 'codeql.exe'):
        return cmd
    cpus = codeql_jvm_processor_count()
    if cpus <= 0:
        return cmd
    if any('ActiveProcessorCount' in str(a) for a in cmd):
        return cmd
    flag = f'-J-XX:ActiveProcessorCount={cpus}'
    try:
        sep = cmd.index('--')
    except ValueError:
        cmd.append(flag)
    else:
        cmd.insert(sep, flag)
    return cmd


def with_javac_jvm_args(args: Sequence[str]) -> list[str]:
    """Inject -J-XX:ActiveProcessorCount=<N> right after the javac executable."""
    cmd = list(args)
    if not cmd:
        return cmd
    exe = Path(cmd[0]).name.lower()
    if exe not in ('javac', 'javac.exe'):
        return cmd
    cpus = codeql_jvm_processor_count()
    if cpus <= 0:
        return cmd
    if any('ActiveProcessorCount' in str(a) for a in cmd):
        return cmd
    cmd.insert(1, f'-J-XX:ActiveProcessorCount={cpus}')
    return cmd


def with_maven_jvm_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of env with -XX:ActiveProcessorCount=<N> added to MAVEN_OPTS."""
    result = dict(os.environ if env is None else env)
    cpus = codeql_jvm_processor_count()
    if cpus <= 0:
        return result
    existing = result.get('MAVEN_OPTS', '').strip()
    if 'ActiveProcessorCount' not in existing:
        flag = f'-XX:ActiveProcessorCount={cpus}'
        result['MAVEN_OPTS'] = f'{existing} {flag}'.strip() if existing else flag
    return result


def is_transient_resource_error(text: str | None) -> bool:
    """Return True when subprocess output indicates OS EAGAIN / fork / VM thread exhaustion."""
    if not text:
        return False
    return bool(_TRANSIENT_RESOURCE_RE.search(text))
