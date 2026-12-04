"""Auth-only Gemini adapter; probes never call a model or retain account data."""

import json
import os
from pathlib import Path
import shutil
import threading

from orcexe import envfilter, proc
from orcexe.adapters.base import Adapter


_LIMIT = 64 * 1024


class GeminiAdapter(Adapter):
    """Prefer agy, then gemini. Key mode checks only GEMINI_API_KEY membership.

    Subscription readiness requires a successful ``auth status --json`` probe
    with a boolean ``loggedIn: true``. Unsupported or ambiguous output fails
    closed. Execution is unavailable until Gemini has a validated manifest.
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

    def _probe(self, binary):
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
            observed = proc.run([binary, 'auth', 'status', '--json'],
                cwd=os.getcwd(), env=self._environment(), on_line=receive,
                max_line_bytes=_LIMIT, stderr_tail_bytes=0,
                timeout_s=self._probe_timeout_s, stall_s=self._probe_timeout_s,
                kill_grace_s=self._kill_grace_s)
            if (observed.status != 'exited' or observed.returncode != 0 or oversized or
                    observed.pipes_held or observed.truncated_lines or observed.stdout_bytes > _LIMIT):
                return False
            try:
                data = json.loads(stdout.decode('utf-8'))
                return isinstance(data, dict) and data.get('loggedIn') is True
            except (ValueError, RecursionError):
                return False
        finally:
            stdout.clear()

    def auth_status(self):
        result = dict(state='missing', method='api_key' if self._key_mode else 'unknown',
                      plan=None, source='env' if self._key_mode else 'probe')
        binary = self._binary()
        if binary is None:
            return result
        ready = ('GEMINI_API_KEY' in self._env) if self._key_mode else self._probe(binary)
        result['state'] = 'ready' if ready else 'installed_no_auth'
        return result

    def list_models(self):
        return dict(models=None, source='none')

    def quota(self):
        return dict(windows=[], allowed=None, source='none')

    def run(self, req):
        raise NotImplementedError('Gemini execution requires a validated manifest')

    def _classify(self, events_summary, proc_result):
        raise NotImplementedError('Gemini execution requires a validated manifest')

    def _extract(self, events):
        raise NotImplementedError('Gemini execution requires a validated manifest')
