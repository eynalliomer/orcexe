"""Gemini probes and bounded, noninteractive stream-json execution."""

from collections import deque
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from orcexe import envfilter, gitutil, proc, redact
from orcexe.adapters.base import (Adapter, RunRequest, _ARTIFACTS, _USAGE,
    _collect_final_redaction_warnings, _controls_unchanged, _redact_final, _require, reserve_attempt,
    safe_append_jsonl, safe_write_json, safe_write_text, validate_run_result)


_LIMIT = 64 * 1024


class GeminiAdapter(Adapter):
    """Prefer agy, then gemini. Key mode checks only GEMINI_API_KEY membership.

    Subscription readiness requires a successful ``agy models`` probe
    with at least one tab-separated model ID and display name. Unsupported or ambiguous output fails
    closed. Execution uses the resolved binary and never forwards the API key.
    """

    def __init__(self, *, env=None, key_mode=False, allow_extra=(),
                 detect_timeout_s=5, auth_timeout_s=None, kill_grace_s=0.15):
        # Gemini has no validated manifest yet. Initialize the base bookkeeping
        # without copying the environment: copying could read the API key value.
        self._env = os.environ if env is None else env
        self._allow_extra = tuple(allow_extra)
        self._detect_timeout_s = detect_timeout_s
        self._probe_timeout_s = detect_timeout_s if auth_timeout_s is None else auth_timeout_s
        self._kill_grace_s = kill_grace_s
        self._active = {}
        self._lock = threading.Lock()
        self._finals = {}
        self._key_mode = key_mode

    def _environment(self):
        # Filter the name before fetching values, including with allow_extra.
        source = {name: self._env[name] for name in self._env
                  if name.upper() != 'GEMINI_API_KEY'}
        return envfilter.child_env(source, allow_extra=self._allow_extra)[0]

    def _binary(self):
        path = self._environment().get('PATH', os.defpath)
        for name in ('agy', 'gemini'):
            binary = shutil.which(name, path=path)
            if binary:
                return str(Path(binary).absolute())
        return None

    @staticmethod
    def _is_agy(binary):
        return Path(binary).stem.lower() == "agy"

    def _capture(self, binary, command):
        stdout = bytearray()
        oversized = False

        def receive(line):
            nonlocal oversized
            data = line.encode('utf-8')
            if oversized or len(stdout) + len(data) + bool(stdout) > _LIMIT:
                oversized = True
                stdout.clear()
                return
            if stdout:
                stdout.extend(b'\n')
            stdout.extend(data)

        try:
            # A probe never runs in the caller's directory: agy could load an untrusted
            # repository's workspace configuration from it.
            with tempfile.TemporaryDirectory(prefix='orcexe-agy-probe-') as neutral:
                observed = proc.run([binary, command],
                    cwd=neutral, env=self._environment(), on_line=receive,
                    max_line_bytes=_LIMIT, stderr_tail_bytes=0,
                    timeout_s=self._probe_timeout_s, stall_s=self._probe_timeout_s,
                    kill_grace_s=self._kill_grace_s)
            if (observed.status != 'exited' or observed.returncode != 0 or oversized or
                    observed.pipes_held or observed.truncated_lines or observed.stdout_bytes > _LIMIT):
                return None
            return stdout.decode('utf-8')
        finally:
            stdout.clear()

    def _probe(self, binary):
        if not self._is_agy(binary):
            return None
        output = self._capture(binary, 'models')
        if output is None:
            return None
        models = []
        for line in output.splitlines():
            fields = line.split('\t')
            if (len(fields) == 2 and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]*', fields[0])
                    and fields[1].strip()):
                models.append(fields[0])
        return list(dict.fromkeys(models)) or None

    def auth_status(self):
        result = dict(state='missing', method='api_key' if self._key_mode else 'unknown',
                      plan=None, source='env' if self._key_mode else 'probe')
        binary = self._binary()
        if binary is None:
            return result
        ready = ('GEMINI_API_KEY' in self._env) if self._key_mode else bool(self._probe(binary))
        if not self._key_mode and not self._is_agy(binary):
            result['source'] = 'none'  # Legacy gemini subscription login is unverified.
        result['state'] = 'ready' if ready else 'installed_no_auth'
        return result

    def list_models(self):
        binary = self._binary()
        models = self._probe(binary) if binary else None
        return dict(models=models, source='probe' if models else 'none')

    def quota(self):
        unknown = dict(windows=[], allowed=None, source='none')
        binary = self._binary()
        if not binary or not self._is_agy(binary):
            return unknown
        output = self._capture(binary, 'usage')
        if not output:
            return unknown
        windows = []
        for line in output.splitlines():
            fields = line.split('\t')
            if len(fields) != 4 or fields[0] not in ('Gemini Models', 'Claude and GPT models'):
                return unknown
            group, name, percent, resets = fields
            if name not in ('Weekly Limit Remaining', 'Five Hour Limit Remaining'):
                return unknown
            if not re.fullmatch(r'(?:100|[0-9]{1,2})(?:\.[0-9]+)?%', percent):
                return unknown
            remaining = float(percent[:-1])
            # agy 1.5.29 leaves the reset time empty for a window it has not started.
            if resets:
                try:
                    if not resets.endswith('Z'):
                        return unknown
                    datetime.strptime(resets, '%Y-%m-%dT%H:%M:%SZ')
                except ValueError:
                    return unknown
            if remaining > 100:
                return unknown
            windows.append(dict(name=group + ': ' + name, used_pct=100 - remaining,
                                window_mins=10080 if name.startswith('Weekly') else 300,
                                resets_at=resets or None))
        # A combined multi-family report cannot establish allowance for a requested model.
        return dict(windows=windows, allowed=None, source='probe') if windows else unknown

    def run(self, req):
        if not isinstance(req, RunRequest):
            raise ValueError('run requires RunRequest')
        req.__post_init__()
        _require(req.tool == 'gemini', 'request tool differs from adapter')
        directory = Path(req.run_dir).resolve()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (directory / 'result.json').exists():
            raise FileExistsError('result.json already exists')
        reserve_attempt(directory)
        root = Path(gitutil.toplevel(req.workdir))

        def repository_files(files):
            return [name for name in files if not (
                root / name == directory or directory in (root / name).parents)]

        controls_ok = True
        before_head = gitutil.head(req.workdir)
        before_dirty = repository_files(gitutil.dirty(req.workdir))
        fingerprints = gitutil.fingerprints(req.workdir, before_dirty)
        paths = {field: str(directory / name) for field, name in _ARTIFACTS.items()}
        safe_write_text(directory / 'brief.md', Path(req.brief_path).read_text(encoding='utf-8'))
        safe_write_text(paths['events_path'], '')
        status, warnings, observed, text = 'blocked', [], None, ''
        extracted = dict(usage={}, model_actual=None)
        binary = self._binary()
        if req.profile == 'write' and root == Path(gitutil.main_worktree(req.workdir)):
            warnings.append('main_worktree_write_refused')
        elif req.profile == 'write' and binary is not None and self._is_agy(binary):
            # Decision 041 (measured 2026-12-13, agy 1.5.29): --sandbox wraps only the shell
            # tool. write_file/read_file reached outside the workspace (home included) and
            # search_web reached the network, so the write profile never starts agy.
            warnings.append('agy_write_unsafe')
        elif binary is None:
            status = 'failed'
            warnings.append('binary_missing')
        else:
            self._ensure_brief_readable(req)
            agy = self._is_agy(binary)
            brief_path = directory / 'brief.md'
            if agy:
                # agy denies reads outside its workspace in headless plan mode (observed
                # 2026-12-11), so the brief gets its own directory, added read-only by
                # --add-dir; the run directory with events and results stays outside.
                (directory / 'input').mkdir(mode=0o700, exist_ok=True)
                brief_path = directory / 'input' / 'brief.md'
                safe_write_text(brief_path, (directory / 'brief.md').read_text(encoding='utf-8'))
            prompt = 'Read the task brief at {} and carry it out. Follow its rules exactly.'.format(brief_path)
            _require(len(prompt) <= 600, 'brief pointer too long')
            argv = [binary, '-p', prompt, '--output-format', 'stream-json', '--model', req.model]
            if agy:
                argv.extend(['--add-dir', str(brief_path.parent)])
                argv.extend(['--print-timeout', '{}s'.format(max(1, int(math.ceil(req.timeout_s))))])
                # Only the review profile reaches here (write is refused above). Plan mode
                # denies reads outside the workspace and commands, but search_web stays open.
                argv.extend(['--mode', 'plan'])
            recent = deque(maxlen=32)
            stream_error = False
            result_seen = False

            def receive(line):
                nonlocal text, stream_error, result_seen
                try:
                    event = json.loads(line, parse_constant=lambda _: None)
                except (ValueError, RecursionError):
                    event = {'_raw': line}
                # Assemble before final redaction: a secret may span deltas.
                parsed = self._extract([event])
                extracted['usage'].update(parsed['usage'])
                if parsed['model_actual'] is not None:
                    extracted['model_actual'] = parsed['model_actual']
                part = parsed['final_text']
                if part is not None and not (agy and result_seen and event.get('event') != 'result'):
                    value = text + part if (event.get('delta') is True or event.get('event') == 'step_update') else part
                    encoded = value.encode('utf-8')
                    if len(encoded) > _LIMIT and 'output_capped' not in warnings:
                        warnings.append('output_capped')
                    text = encoded[:_LIMIT].decode('utf-8', errors='ignore')
                if isinstance(event, dict):
                    result_seen |= event.get('event') == 'result'
                    stream_error |= (event.get('event') == 'error' or
                        event.get('event') == 'result' and
                        (not isinstance(event.get('result'), dict) or
                         event['result'].get('status') != 'SUCCESS' or
                         not isinstance(event['result'].get('response'), str)) or
                        event.get('type') == 'error' or
                        event.get('type') == 'result' and event.get('status') == 'error')
                event = redact.redact_obj(event)
                safe_append_jsonl(paths['events_path'], event)
                recent.append(event)

            cancel_event = threading.Event()
            with self._lock:
                _require(req.run_id not in self._active, 'run_id already active')
                self._active[req.run_id] = cancel_event
            try:
                observed = proc.run(argv, cwd=str(req.workdir), env=self._environment(),
                    on_line=receive, max_line_bytes=_LIMIT, timeout_s=req.timeout_s,
                    stall_s=req.stall_s, cancel_event=cancel_event,
                    kill_grace_s=self._kill_grace_s)
                controls_ok = _controls_unchanged(req)
            finally:
                with self._lock:
                    del self._active[req.run_id]
            statuses = {'timeout': 'timeout', 'stalled': 'stalled',
                        'cancelled': 'cancelled', 'spawn_error': 'failed'}
            if observed.status in statuses:
                status = statuses[observed.status]
            else:
                status, extra = self._classify({'events': list(recent)}, observed)
                warnings.extend(extra)
                if agy and not result_seen:
                    status = 'failed'
                    warnings.append('result_missing')
                # A denied tool means the brief was not carried out as asked, even when
                # the model still wrote prose (a review could otherwise pass falsely).
                if agy and ('auto-denied' in observed.stderr_tail or
                        'headless mode cannot prompt' in observed.stderr_tail):
                    status = 'failed'
                    warnings.append('permission_denied')
                if stream_error:
                    status = 'failed'
            if observed.pipes_held:
                warnings.append('pipes_held')
            if observed.truncated_lines:
                warnings.append('output_capped')

        if controls_ok:
            after = gitutil.changed_since(req.workdir, before_head, before_dirty, fingerprints)
        else:
            status = "failed"
            warnings.append("git_controls_changed")
            # HEAD and paths are unobserved: never query the changed checkout.
            after = {"head": None, "diff_files": [], "untracked": []}
        after['diff_files'] = repository_files(after['diff_files'])
        after['untracked'] = repository_files(after['untracked'])
        if before_head != after['head']:
            warnings.append('head_changed')
        if req.profile == 'write' and not after['diff_files']:
            warnings.append('empty_diff')
        if extracted['model_actual'] is not None and extracted['model_actual'] != req.model:
            warnings.append('model_mismatch')
        with _collect_final_redaction_warnings(warnings):
            text = _redact_final(text)
        self._remember_final(req.run_id, text)
        safe_write_text(paths['final_text_path'], text)
        safe_write_text(paths['stderr_tail_path'],
            redact.redact_text(observed.stderr_tail if observed else ''))
        match = re.fullmatch(r'ORCEXE_EXIT: (DONE|DONE_WITH_CONCERNS|BLOCKED|NEEDS_CONTEXT)',
                             text.rstrip('\r\n').split('\n')[-1])
        code = observed.returncode if observed else None
        result = dict(schema='orcexe.run.v1', run_id=req.run_id, task=req.task, tool=req.tool,
            tool_version=None, family='google', model_requested=req.model, model_actual=extracted['model_actual'],
            effort=req.effort, profile=req.profile, context='fresh', status=status,
            exit_code=code if code is not None and code >= 0 else None,
            signal=-code if code is not None and code < 0 else None,
            head_before=before_head, head_after=after['head'], dirty_before=before_dirty,
            diff_files=after['diff_files'], untracked=after['untracked'],
            self_report=dict(exit=match[1] if match else None, needs=[]),
            usage={key: extracted['usage'].get(key) for key in _USAGE}, cost=dict(list_usd=None, basis='unknown'),
            quota_after=dict(windows=[], source='none'),
            duration_ms=int(observed.duration_s * 1000) if observed else 0,
            warnings=list(dict.fromkeys(warnings)), **paths)
        validate_run_result(result, run_dir=directory)
        safe_write_json(directory / 'result.json', result)
        return result

    def _classify(self, events_summary, proc_result):
        for event in events_summary['events']:
            if isinstance(event, dict) and (event.get('event') == 'error' or
                    event.get('event') == 'result' and
                    (not isinstance(event.get('result'), dict) or
                     event['result'].get('status') != 'SUCCESS') or
                    event.get('type') == 'error' or
                    event.get('type') == 'result' and event.get('status') == 'error'):
                return 'failed', []
        return ('completed' if proc_result.returncode == 0 else 'failed'), []

    def _extract(self, events):
        text, usage, model = None, {}, None
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get('event') == 'init':
                data = event.get('init')
                if isinstance(data, dict) and isinstance(data.get('model'), str):
                    model = data['model']
                continue
            if event.get('event') == 'result':
                data = event.get('result')
                if not isinstance(data, dict):
                    continue
                part = data.get('response')
                raw = data.get('usage')
                if isinstance(raw, dict):
                    for target, source in (('input', 'input_tokens'), ('output', 'output_tokens'),
                            ('reasoning', 'thinking_tokens'), ('cached_read', 'cache_read_tokens')):
                        value = raw.get(source)
                        if type(value) is int and value >= 0:
                            usage[target] = value
            elif event.get('event') == 'step_update':
                data = event.get('step_update')
                part = data.get('text_delta') if isinstance(data, dict) and data.get('step_type') == 'agent_response' else None
            elif event.get('type') == 'message' and event.get('role') == 'assistant':
                part = event.get('content')
            elif event.get('type') == 'result':
                part = event.get('result')
            else:
                continue
            if isinstance(part, str):
                text = (text or '') + part if event.get('delta') is True else part
        return dict(final_text=text, usage=usage, model_actual=model)
