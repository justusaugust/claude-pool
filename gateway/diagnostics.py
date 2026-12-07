"""Bounded operational metadata, never provider messages or request payloads."""
from collections import deque
import json
import re
import threading
import time

CODES = {
    'service_started': 'Background service started',
    'service_draining': 'Finishing active responses before stopping',
    'backend_unresponsive': 'Backend is not responding',
    'backend_recovered': 'Backend is responding again',
    'backend_exited': 'Backend process exited',
    'backend_restarted': 'Backend restarted',
    'restart_deferred': 'Restart deferred until active responses finish',
    'restart_failed': 'Backend restart failed; backing off',
    'request_rejected': 'Request capacity reached; retry shortly',
    'upstream_unavailable': 'Backend connection failed',
    'upstream_http_error': 'Provider request failed',
    'stream_error': 'Provider reported a stream error',
    'brake_fallback': 'A braked subagent request was refused; sent once more with its own model',
    'cache_fallback': 'A background request with one-hour cache was refused; sent once more as the agent sent it',
    'short_label_fallback': 'A background-agent label request in short form was refused; sent once more as Claude Code sent it',
    'short_label_missed': 'Most background-agent label requests today went in full; Claude Code may have changed its labeler',
    'brake_hold_on': 'Brake on: background sessions wait',
    'brake_hold_off': 'Brake off for 15 minutes: background sessions go again',
    'brake_wait': 'A background request waits for the brake',
    'brake_wait_capped': 'A background request waited three hours and went anyway',
    'brake_wait_full': 'Too many requests wait for the brake; this one went at once',
    'brake_wait_released': 'A person wrote into a waiting session: its requests went at once',
    'stream_interrupted': 'Response ended before completion',
    'client_disconnected': 'Claude connection closed; upstream cancelled',
    'request_idle_timeout': 'Response stalled; connection closed',
    'history_index_rebuilt': 'History index rebuilt from the preserved archive',
    'readings_sync_failed': 'Shared usage readings could not be fetched',
    'registry_sync_failed': 'The device registry could not be synced',
    'reserve_not_applied': 'A reserve from the device registry could not be applied',
    'storage_failed': 'Recovery metadata could not be saved',
    'account_blocked': 'Anthropic refuses this whole account (an organization setting); paused for six hours',
    'account_unblocked': 'A refused account was resumed for its next try',
    'check_refused': "An account refuses auto mode's own check; those requests go to another account for six hours",
    'account_needs_login': 'An account needs a new login on this device',
    'account_login_valid': 'An account that needed a new login is valid again',
    'account_fell_back': 'An account whose login ended now serves its long-lived token',
    'alert_forward_failed': 'An alert line could not be delivered to the Conductor device; tried again later',
}


class Journal:
    def __init__(self, path, writer):
        self.path, self.writer = path, writer
        self.lock = threading.RLock()
        self.rows = deque(maxlen=256)
        self.error = False
        if path:
            try:
                if path.stat().st_size > 256 * 1024: raise ValueError()
                for row in json.loads(path.read_text())[-256:]:
                    clean = self.clean(row)
                    if clean: self.rows.append(clean)
            except FileNotFoundError: pass
            except (OSError, ValueError, TypeError, KeyError): self.error = True

    @staticmethod
    def clean(row):
        if not isinstance(row, dict) or row.get('code') not in CODES: return None
        stamp = row.get('at')
        if not isinstance(stamp, int) or stamp < 0: return None
        result = {'at': stamp, 'code': row['code']}
        for key in ('status', 'restarts', 'requests'):
            value = row.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1000000: result[key] = value
        value = row.get('account')
        if isinstance(value, str) and re.fullmatch(r'[a-z0-9-]{1,80}', value): result['account'] = value
        value = row.get('reason')
        if isinstance(value, str) and re.fullmatch(r'[a-z0-9 :_.-]{1,80}', value): result['reason'] = value
        return result

    def record(self, code, **details):
        row = self.clean({'at': int(time.time() * 1000), 'code': code, **details})
        if not row: return
        with self.lock:
            # Coalesce bursts instead of writing the same outage on every poll.
            if self.rows and {k: v for k, v in self.rows[-1].items() if k != 'at'} == {k: v for k, v in row.items() if k != 'at'} and row['at'] - self.rows[-1]['at'] < 30000: return
            self.rows.append(row)
            if self.path:
                try:
                    self.writer(self.path, json.dumps(list(self.rows)))
                    self.error = False
                except (OSError, ValueError): self.error = True

    def snapshot(self):
        with self.lock:
            return [{**r, 'message': CODES[r['code']]} for r in reversed(self.rows)]
