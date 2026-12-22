"""Lightweight stdlib-only CodeQL Language Server client for draft.ql diagnostics.

Spawns ``codeql execute language-server --check-errors ON_CHANGE`` lazily once
per CVE run with ``-J-XX:ActiveProcessorCount=<N>`` (from ``thread_limits``),
handles CodeQL 2.23+'s dual publishDiagnostics notifications via a short quiet
settling window, falls back cleanly to ``codeql query compile --check-only`` if
the LSP fails or times out, and terminates the entire process group on close.
"""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time
from typing import Any

from autoql.thread_limits import (
    TRANSIENT_RESOURCE_RETRY_DELAYS,
    with_codeql_jvm_args,
)

_COMPILE_ERROR_RE = re.compile(
    r'^(ERROR|WARNING):\s*(.+?)(?:\s+\(([^():]+):(\d+),(\d+)(?:-\d+(?:,\d+)?)?\))?$'
)


def format_diagnostics(result: dict[str, Any], max_errors: int = 20) -> str:
    """Render structured LSP/compiler diagnostic output concisely for QueryAgent."""
    errors = result.get('errors') or []
    warnings = result.get('warnings') or []
    backend = result.get('backend', 'lsp')
    label = 'LSP check' if backend == 'lsp' else 'Compiler check (LSP fallback)'
    elapsed_ms = result.get('elapsed_ms')
    timing_note = f' ({elapsed_ms}ms)' if isinstance(elapsed_ms, (int, float)) else ''

    if result.get('unavailable'):
        return (
            f'{label} unavailable: {result.get("message", "unknown error")}. '
            'You may reply SUBMIT to run full compilation directly.'
        )

    if not errors:
        lines = [f'{label} passed{timing_note}: 0 errors ({len(warnings)} warning(s)).']
        for w in warnings[:3]:
            loc = _format_loc(w)
            lines.append(f'  - {loc} [Warning]: {w.get("message", "")}')
        if len(warnings) > 3:
            lines.append(f'  ... and {len(warnings) - 3} more warning(s).')
        lines.append('draft.ql is syntactically and type-valid; reply SUBMIT when ready.')
        return '\n'.join(lines)

    lines = [
        f'{label} found {len(errors)} error(s) in draft.ql{timing_note} '
        '(fix with edit_query and re-run check_query before replying SUBMIT):'
    ]
    for err in errors[:max_errors]:
        loc = _format_loc(err)
        lines.append(f'- {loc} [Error]: {err.get("message", "")}')
    if len(errors) > max_errors:
        lines.append(f'... and {len(errors) - max_errors} more error(s) omitted.')
    return '\n'.join(lines)


def _format_loc(diag: dict[str, Any]) -> str:
    line = diag.get('line')
    col = diag.get('col')
    if line is not None and col is not None:
        return f'Line {line}, Col {col}'
    if line is not None:
        return f'Line {line}'
    return 'Location unknown'


def _parse_lsp_diagnostics(raw_diags: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for item in raw_diags:
        if not isinstance(item, dict):
            continue
        severity = item.get('severity', 1)
        start = (item.get('range') or {}).get('start') or {}
        line = int(start['line']) + 1 if isinstance(start.get('line'), int) else None
        col = int(start['character']) + 1 if isinstance(start.get('character'), int) else None
        entry = {
            'line': line,
            'col': col,
            'message': str(item.get('message') or '').strip(),
        }
        if severity == 1:
            errors.append(entry)
        elif severity == 2:
            warnings.append(entry)
    return errors, warnings


def _parse_compiler_output(stdout: str, stderr: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    combined = '\n'.join(part for part in (stderr, stdout) if part)
    for raw in combined.splitlines():
        line = raw.strip()
        m = _COMPILE_ERROR_RE.match(line)
        if not m:
            continue
        level, message, _, ln, col = m.groups()
        entry = {
            'line': int(ln) if ln else None,
            'col': int(col) if col else None,
            'message': message.strip(),
        }
        if level == 'ERROR':
            errors.append(entry)
        else:
            warnings.append(entry)
    if not errors and combined.strip():
        errors.append({'line': None, 'col': None, 'message': combined.strip()[-1500:]})
    return errors, warnings


class CodeQLLspClient:
    """Managed, lazy-started CodeQL LSP client scoped to one CVE's qlpack directory."""

    def __init__(
        self,
        pack_dir: Path | str,
        *,
        codeql_binary: str = 'codeql',
        fallback_compiler: Any = None,
        init_timeout: float = 45.0,
        diag_timeout: float = 30.0,
        quiet_window: float = 0.35,
        max_errors: int = 20,
    ) -> None:
        self.pack_dir = Path(pack_dir).resolve()
        self.codeql_binary = codeql_binary
        self.fallback_compiler = fallback_compiler
        self.init_timeout = float(init_timeout)
        self.diag_timeout = float(diag_timeout)
        self.quiet_window = float(quiet_window)
        self.max_errors = int(max_errors)

        self._op_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._state_cond = threading.Condition()

        self._proc: subprocess.Popen | None = None
        self._alive = False
        self._closed = False
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)

        self._req_id = 0
        self._pending: dict[int, dict[str, Any]] = {}
        self._responses: dict[int, dict[str, Any]] = {}
        self._opened_uris: dict[str, int] = {}
        self._diag_events: list[tuple[float, str, list[dict[str, Any]]]] = []
        self._last_cache: tuple[str, str, dict[str, Any]] | None = None
        self._check_seq = 0

    def _build_command(self) -> list[str]:
        return with_codeql_jvm_args([
            self.codeql_binary,
            'execute',
            'language-server',
            '--check-errors',
            'ON_CHANGE',
        ])

    def _send(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError('CodeQL LSP process is not running')
        body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        frame = f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body
        with self._write_lock:
            proc.stdin.write(frame)
            proc.stdin.flush()

    def _stderr_loop(self, proc: subprocess.Popen) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b''):
                text = raw.decode('utf-8', errors='replace').rstrip()
                if text:
                    self._stderr_tail.append(text)
        except OSError:
            pass

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        stream = proc.stdout
        if stream is None:
            return
        buf = bytearray()
        fd = stream.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    msg = self._pop_message(buf)
                    if msg is None:
                        break
                    self._handle_message(msg)
        except OSError:
            pass
        finally:
            with self._state_cond:
                if self._proc is proc:
                    self._alive = False
                self._state_cond.notify_all()

    @staticmethod
    def _pop_message(buf: bytearray) -> dict[str, Any] | None:
        idx = buf.find(b'Content-Length:')
        if idx < 0:
            if len(buf) > 65536:
                del buf[:-64]
            return None
        if idx > 0:
            del buf[:idx]
        sep = buf.find(b'\r\n\r\n')
        if sep < 0:
            return None
        header = buf[:sep].decode('ascii', errors='replace')
        length = None
        for line in header.split('\r\n'):
            if ':' in line:
                k, v = line.split(':', 1)
                if k.strip().lower() == 'content-length':
                    try:
                        length = int(v.strip())
                    except ValueError:
                        length = None
        if length is None or length < 0:
            del buf[:sep + 4]
            return None
        end = sep + 4 + length
        if len(buf) < end:
            return None
        raw = bytes(buf[sep + 4:end])
        del buf[:end]
        try:
            return json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None

    def _handle_message(self, msg: dict[str, Any]) -> None:
        method = msg.get('method')
        if 'id' in msg and method is None:
            req_id = msg['id']
            with self._state_cond:
                self._responses[req_id] = msg
                self._state_cond.notify_all()
            return
        if 'id' in msg and method is not None:
            # Acknowledge server-initiated requests (e.g. workDoneProgress/create) promptly.
            try:
                self._send({'jsonrpc': '2.0', 'id': msg['id'], 'result': None})
            except OSError:
                pass
            return
        if method == 'textDocument/publishDiagnostics':
            params = msg.get('params') or {}
            uri = params.get('uri')
            diags = params.get('diagnostics')
            if isinstance(uri, str) and isinstance(diags, list):
                with self._state_cond:
                    self._diag_events.append((time.monotonic(), uri, diags))
                    self._state_cond.notify_all()

    def _request(self, method: str, params: Any, timeout: float) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        self._send({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params})
        deadline = time.monotonic() + timeout
        with self._state_cond:
            while True:
                if req_id in self._responses:
                    resp = self._responses.pop(req_id)
                    if 'error' in resp:
                        raise RuntimeError(f'LSP {method} error: {resp["error"]}')
                    return resp.get('result')
                if not self._alive:
                    tail = ' | '.join(list(self._stderr_tail)[-4:])
                    raise RuntimeError(f'CodeQL LSP exited during {method}: {tail}')
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f'CodeQL LSP {method} timed out after {timeout:.1f}s')
                self._state_cond.wait(timeout=rem)

    def _ensure_started(self) -> None:
        if self._alive and self._proc is not None and self._proc.poll() is None:
            return
        self._reset_process()
        self._stderr_tail.clear()
        self._opened_uris.clear()
        self._last_cache = None

        cmd = self._build_command()
        delays = TRANSIENT_RESOURCE_RETRY_DELAYS
        proc = None
        for attempt in range(len(delays) + 1):
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    start_new_session=True,
                )
                break
            except BlockingIOError:
                if attempt < len(delays):
                    time.sleep(delays[attempt])
                    continue
                raise
        assert proc is not None
        with self._state_cond:
            self._proc = proc
            self._alive = True
            self._responses.clear()
            self._diag_events.clear()

        self._stderr_thread = threading.Thread(
            target=self._stderr_loop, args=(proc,), daemon=True, name='codeql-lsp-stderr',
        )
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(proc,), daemon=True, name='codeql-lsp-stdout',
        )
        self._stderr_thread.start()
        self._reader_thread.start()

        root_uri = self.pack_dir.as_uri()
        try:
            self._request(
                'initialize',
                {
                    'processId': os.getpid(),
                    'rootUri': root_uri,
                    'capabilities': {
                        'textDocument': {
                            'synchronization': {
                                'willSave': False,
                                'willSaveWaitUntil': False,
                                'didSave': True,
                            },
                        },
                        'workspace': {'workspaceFolders': True},
                    },
                    'workspaceFolders': [{'uri': root_uri, 'name': 'ql'}],
                },
                timeout=self.init_timeout,
            )
            self._send({'jsonrpc': '2.0', 'method': 'initialized', 'params': {}})
        except Exception:
            self._reset_process()
            raise

    def _check_via_lsp(self, draft_path: Path, code: str) -> dict[str, Any]:
        uri = draft_path.resolve().as_uri()
        if (
            self._alive
            and self._proc is not None
            and self._proc.poll() is None
            and self._last_cache is not None
            and self._last_cache[0] == uri
            and self._last_cache[1] == code
        ):
            cached = dict(self._last_cache[2])
            cached['elapsed_ms'] = 0
            return cached

        t0 = time.perf_counter()
        self._ensure_started()

        with self._state_cond:
            self._diag_events = [e for e in self._diag_events if e[1] != uri]

        if uri not in self._opened_uris:
            version = 1
            self._opened_uris[uri] = version
            self._send({
                'jsonrpc': '2.0',
                'method': 'textDocument/didOpen',
                'params': {
                    'textDocument': {
                        'uri': uri,
                        'languageId': 'ql',
                        'version': version,
                        'text': code,
                    },
                },
            })
            self._send({
                'jsonrpc': '2.0',
                'method': 'textDocument/codeQLDidChangeVisibleFiles',
                'params': {'visibleFiles': [uri]},
            })
        else:
            version = self._opened_uris[uri] + 1
            self._opened_uris[uri] = version
            self._send({
                'jsonrpc': '2.0',
                'method': 'textDocument/didChange',
                'params': {
                    'textDocument': {'uri': uri, 'version': version},
                    'contentChanges': [{'text': code}],
                },
            })

        hard_deadline = time.monotonic() + self.diag_timeout
        latest_diags: list[dict[str, Any]] | None = None
        last_received_at: float | None = None

        with self._state_cond:
            while True:
                matching = [e for e in self._diag_events if e[1] == uri]
                if matching:
                    last_received_at = matching[-1][0]
                    latest_diags = matching[-1][2]
                    self._diag_events = [e for e in self._diag_events if e[1] != uri]

                now = time.monotonic()
                if latest_diags is not None and last_received_at is not None:
                    if not self._alive:
                        tail = ' | '.join(list(self._stderr_tail)[-4:])
                        raise RuntimeError(f'CodeQL LSP exited before diagnostics settled: {tail}')
                    quiet_rem = (last_received_at + self.quiet_window) - now
                    if quiet_rem <= 0:
                        break
                    wait_for = min(quiet_rem, max(0.0, hard_deadline - now))
                else:
                    if not self._alive:
                        tail = ' | '.join(list(self._stderr_tail)[-4:])
                        raise RuntimeError(f'CodeQL LSP exited while diagnosing: {tail}')
                    wait_for = hard_deadline - now
                    if wait_for <= 0:
                        raise TimeoutError(f'CodeQL LSP diagnostics timed out after {self.diag_timeout:.1f}s')

                if wait_for <= 0:
                    break
                self._state_cond.wait(timeout=wait_for)

        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        errors, warnings = _parse_lsp_diagnostics(latest_diags or [])
        result = {
            'ok': len(errors) == 0,
            'backend': 'lsp',
            'errors': errors,
            'warnings': warnings,
            'elapsed_ms': elapsed_ms,
        }
        self._last_cache = (uri, code, dict(result))
        return result

    def _fallback_check(self, draft_path: Path, seq: int, lsp_error: Exception) -> dict[str, Any]:
        compiler = self.fallback_compiler
        if compiler is None or not hasattr(compiler, 'compile') or not draft_path.is_file():
            return {
                'ok': False,
                'unavailable': True,
                'backend': 'lsp',
                'errors': [],
                'warnings': [],
                'message': str(lsp_error),
            }
        t0 = time.perf_counter()
        comp = compiler.compile(draft_path, f'lsp-fallback-{seq}')
        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        if comp.get('returncode', 1) == 0:
            _, warnings = _parse_compiler_output(comp.get('stdout', ''), comp.get('stderr', ''))
            return {
                'ok': True,
                'backend': 'compile_fallback',
                'errors': [],
                'warnings': warnings,
                'elapsed_ms': elapsed_ms,
            }
        errors, warnings = _parse_compiler_output(comp.get('stdout', ''), comp.get('stderr', ''))
        return {
            'ok': False,
            'backend': 'compile_fallback',
            'errors': errors,
            'warnings': warnings,
            'elapsed_ms': elapsed_ms,
        }

    def check(self, draft_path: Path | str, code: str) -> dict[str, Any]:
        """Run syntax & type diagnostics on `code`, falling back to compiler on LSP failure."""
        target = Path(draft_path)
        with self._op_lock:
            self._check_seq += 1
            seq = self._check_seq
            try:
                return self._check_via_lsp(target, code)
            except Exception as exc:
                self._reset_process()
                return self._fallback_check(target, seq, exc)

    def _reset_process(self) -> None:
        proc = self._proc
        with self._state_cond:
            self._proc = None
            self._alive = False
            self._opened_uris.clear()
            self._last_cache = None
            self._state_cond.notify_all()
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                try:
                    body = json.dumps({'jsonrpc': '2.0', 'id': 999999, 'method': 'shutdown', 'params': None}).encode('utf-8')
                    proc.stdin.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
                    body2 = json.dumps({'jsonrpc': '2.0', 'method': 'exit', 'params': None}).encode('utf-8')
                    proc.stdin.write(f'Content-Length: {len(body2)}\r\n\r\n'.encode('ascii') + body2)
                    proc.stdin.flush()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def close(self) -> None:
        """Cleanly shut down the CodeQL LSP subprocess group."""
        with self._op_lock:
            self._closed = True
            self._reset_process()
