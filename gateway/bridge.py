"""Local Cockpit control surface; Shunt owns credentials, quotas and inference."""
import hmac
import http.client
import json
import math
import os
import re
import threading
import time
import select
import socket
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit, parse_qs
from forecast import estimate, renewal_scenario, workload_estimates
from routing import choose, eligible, profile, session_rows, unavailable, REASONS
from validation import archive, HistoryIndex
from diagnostics import Journal
from brake import CLASSES as BACKGROUND, ledger_line, stage as brake_stage, Hold, CHAIN_GAP, MAX_WAIT, braking, exempt, interactive, standstill, wait_line
from agent_cache import FOLLOWS, AgentAccounts, one_hour
import activity
import short_label
import memory
import readings
from native_auth import NativeAuthUnavailable
from telemetry import fable_windows, capacity, wait_text
from private_files import atomic_write, link_replace

from settings import LABELS, CONFIG
HOP = {"host", "connection", "content-length", "transfer-encoding"}
QUEUE_READ = 4 * 1024 * 1024   # bytes of a waiting session's transcript read per look
# A 403 with one of these codes refuses every request of the account, whatever the model (an organization setting, not a
# quota). 5.11.2026: Shunt sent auto mode's classifier calls to such an account (it had no usage reading, so it looked
# free) and Bash stopped in the agents. The account is paused in Shunt for BLOCK_SECONDS, then gets its next try.
BLOCKED_CODES = {'oauth_not_allowed_for_organization'}
BLOCK_SECONDS = 6 * 3600
# A 400 with this code refuses one kind of request on one account: auto mode's own classifier request (class auxiliary).
# 4.-7.12.2026: Anthropic answered it on two of five accounts only (all twelve 400s in the journal; three read in full),
# never on the account that served most requests. Claude Code then stops checking for the whole process: Bash and subagents
# were refused until the session was resumed. The account keeps all its other work; requests of that kind leave it for
# CHECK_SECONDS.
CHECK_CODE = 'auto_mode_gateway_check_retired'
CHECK_SECONDS = 6 * 3600


def error_code(head):
    """The error code of an Anthropic error answer, read from the start of its body; None without one."""
    try: error = json.loads(head).get('error')
    except (ValueError, AttributeError, UnicodeDecodeError): return None
    details = error.get('details') if isinstance(error, dict) else None
    code = details.get('error_code') if isinstance(details, dict) else None
    return code if isinstance(code, str) else None


def blocked_code(head):
    """The code of a 403 that refuses the whole account, read from the start of its body; None for any other 403."""
    code = error_code(head)
    return code if code in BLOCKED_CODES else None


def check_kind(headers, request):
    """What tells one kind of side request from another: its auxiliary type (when Claude Code names it) and its model."""
    model = request.get('model')
    return headers.get('x-claude-code-auxiliary-type', '')[:80], model[:120] if isinstance(model, str) else ''


def refused_cache(head):
    """Whether a 400 names the cache rewrite (cache_control or ttl), read from the start of its body."""
    try: error = json.loads(head).get('error')
    except (ValueError, AttributeError, UnicodeDecodeError): return False
    message = error.get('message') if isinstance(error, dict) else None
    return isinstance(message, str) and ('cache_control' in message or 'ttl' in message.lower())


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def window(value):
    if not isinstance(value, dict) or not number(value.get("pct")) or not 0 <= value["pct"] <= 100: return None
    return {"pct": value["pct"], "resetsAt": value.get("resetsAt") if number(value.get("resetsAt")) else None}


def event(value):
    if not isinstance(value, dict) or not number(value.get("at")): return None
    if not all(isinstance(value.get(k), str) and re.fullmatch(r"[a-z0-9-]{1,80}", value[k]) for k in ["from", "to"]): return None
    if value.get("reason") not in REASONS: return None
    return {k: value[k] for k in ["from", "to", "at", "reason"]} | {
        "cacheReadTokens": value.get("cacheReadTokens", 0) if number(value.get("cacheReadTokens", 0)) else 0,
        "cacheCreationTokens": value.get("cacheCreationTokens", 0) if number(value.get("cacheCreationTokens", 0)) else 0,
        "thinkingDropped": value.get("thinkingDropped") is True}


class PoolBridge(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True
    reading_ttl = 2  # s: one successful Shunt admin reading serves every caller this long

    def __init__(self, address, upstream_port, client_token, admin_token, state_path=None, native_auth=None, shared_readings=None):
        super().__init__(address, Handler)
        self.upstream_port, self.client_token, self.admin_token = upstream_port, client_token, admin_token
        self.native_auth = native_auth
        self.shared_readings = Path(shared_readings) if shared_readings else None
        self.lock = threading.RLock()
        self.sessions, self.observations, self.paused_names = {}, {}, set()
        # name -> {until (ms), code, state}: accounts Anthropic refuses. 'blocked': paused in Shunt until then; 'probing': resumed
        # for the next try, until an answer from it ends the block (note_outcome) or the same 403 blocks it again.
        self.blocked = {}
        self.block_lock = threading.RLock()  # every block and release, its Shunt call included, runs under it
        # Accounts that refuse auto mode's own check (CHECK_CODE): name -> until (epoch s), and the kinds of request refused
        # so far (check_kind). In memory only: after a restart the first check finds them again.
        self.check_refusers, self.check_kinds = {}, set()
        self.traffic = []
        self.outcomes = []  # recent upstream answers: status and answering account (x-shunt-account), in memory only
        self.recovery = {"restarts": 0, "state": "ready"}
        self.persistence_error = False
        self._last_saved = None
        self._wrote_state = False  # the state file on disk is the one this process last wrote (_last_saved)
        self.state_path = Path(state_path) if state_path else None
        self.history_path = self.state_path.parent / 'usage-history' if self.state_path else None
        self.history_error = False
        self.journal = Journal(self.state_path.parent / 'incidents.json' if self.state_path else None, atomic_write)
        self.health = {"backend": "starting", "failures": 0, "checkedAt": None, "supervisor": ("systemd" if sys.platform.startswith("linux") else "launchd") if os.environ.get("POOL_MANAGED") == "1" else "standalone"}
        self.last_accounts, self.accounts_at = [], -math.inf
        # The shared reading (last_accounts): when its admin request started (monotonic) and its forecast, once computed;
        # after a change sent to Shunt only readings started later count (reading_floor).
        self.reading_at, self.reading_forecast, self.reading_floor = -math.inf, None, -math.inf
        self._brake_cache = (-60.0, {'stage': 0, 'ratio': None, 'resetAt': None, 'unmeasured': True})
        self.hold = Hold()
        # Background requests wait in a room of at most max_waiting; they check every brake_check s, at most brake_max_wait s
        # per chain: consecutive waits of one session and class, open brake_chain_gap s after a wait ended without going.
        self.brake_check, self.brake_max_wait, self.max_waiting = 30, MAX_WAIT, 24
        self.brake_chain_gap, self.chains = CHAIN_GAP, {}
        # While a session waits, its transcript (Claude Code's, by session id) is read every queue_check s for queued messages.
        self.transcripts, self.queue_check, self.watches, self.watch_lock = Path.home() / '.claude' / 'projects', 2, {}, threading.Lock()
        self.agents = AgentAccounts()
        self.ledger_dir = self.state_path.parent / 'usage-ledger' if self.state_path else None
        self.waits_dir = self.state_path.parent / 'brake-waits' if self.state_path else None
        self.labels_dir = self.state_path.parent / 'short-labels' if self.state_path else None
        self.label_counts = short_label.Counts(self.labels_dir)
        self.ledger_lock, self._ledger_days = threading.Lock(), {}
        self.draining = False
        self.connections = threading.BoundedSemaphore(64)
        self.requests = {}
        self.body_bytes = 0
        self.max_requests, self.main_reserve = 32, 4
        self.max_body_bytes, self.idle_timeout = 256 * 1024 * 1024, 300
        self.trim_interval, self.trimmed_at = 10, -math.inf
        self.history_index = HistoryIndex(self.history_path) if self.history_path else None
        self.monitor_stop = threading.Event()
        self.monitor = threading.Thread(target=self.monitor_requests, daemon=True)
        self.monitor.start()
        if self.state_path:
            for path in [self.state_path, self.state_path.with_suffix(".bak")]:
                try:
                    if path.stat().st_size > 4 * 1024 * 1024: raise ValueError()
                    stored = json.loads(path.read_text())
                    if not isinstance(stored, dict): raise ValueError()
                    sessions = stored.get("sessions", {}) if stored.get("version") == 1 else stored
                    if not isinstance(sessions, dict): raise ValueError()
                    for key, value in list(sessions.items())[-256:]:
                        if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", key) or not isinstance(value, dict): continue
                        stamp = value.get("at")
                        if not isinstance(stamp, (int, float)) or not math.isfinite(stamp): continue
                        names = {k: value.get(k) if isinstance(value.get(k), str) and re.fullmatch(r"[a-z0-9-]{1,80}", value[k]) else None for k in ["active", "pin"]}
                        state = {**names, "mode": "pinned" if value.get("mode") == "pinned" and names["pin"] else "auto", "wrap": value.get("wrap") is not False, "at": stamp,
                                 "thinkingDropped": value.get("thinkingDropped") is True, "interrupted": bool(value.get("interrupted") or value.get("inFlight") or value.get("serving"))}
                        state["requestAt"] = value.get("requestAt", 0) if number(value.get("requestAt", 0)) else 0
                        state.update({k: value[k] for k in ('ownerAt', 'autoAt') if number(value.get(k))})
                        if isinstance(value.get('connectorIdentity'), str) and re.fullmatch(r'[a-z0-9-]{1,80}', value['connectorIdentity']): state['connectorIdentity'] = value['connectorIdentity']
                        state["profile"] = profile({"model": value.get("profile", {}).get("model"), "output_config": {"effort": value.get("profile", {}).get("effort")}, "thinking": {"type": "enabled" if value.get("profile", {}).get("effort") == "thinking" else "disabled"}}) if isinstance(value.get("profile"), dict) else profile({})
                        if isinstance(value.get("project"), str) and re.fullmatch(r"[\w .-]{1,60}", value["project"]): state["project"] = value["project"]
                        route = value.get("routing")
                        if isinstance(route, dict) and isinstance(route.get("reason"), str) and route["reason"] in REASONS and (route.get("account") is None or isinstance(route.get("account"), str) and re.fullmatch(r"[a-z0-9-]{1,80}", route["account"])):
                            state["routing"] = {"account": route.get("account"), "reason": route["reason"],
                                                "peers": int(route["peers"]) if number(route.get("peers")) and 0 <= route["peers"] <= 255 else 0}
                        history = value.get("history", [value["switch"]] if value.get("switch") else [])
                        state["history"] = [clean for e in history[-50:] if (clean := event(e))] if isinstance(history, list) else []
                        if state["history"]: state["switch"] = state["history"][-1]
                        self.sessions[key] = state
                    if stored.get("version") == 1:
                        observations = stored.get("observations", {})
                        if isinstance(observations, dict):
                            for key, points in list(observations.items())[-100:]:
                                if not isinstance(points, list): continue
                                valid = [{"at": v["at"], "fiveHour": window(v.get("fiveHour")), "sevenDay": window(v.get("sevenDay")), **({"workload": v["workload"]} if isinstance(v.get("workload"), str) and re.fullmatch(r"(opus|sonnet|haiku|other)/(standard|thinking|low|medium|high|max)", v["workload"]) else {})} for v in points[-200:]
                                         if isinstance(v, dict) and number(v.get("at"))]
                                self.observations[key] = valid
                        for row in stored.get("traffic", [])[-300:] if isinstance(stored.get("traffic", []), list) else []:
                            if not isinstance(row, dict) or not number(row.get("at")) or not isinstance(row.get("account"), str) or not re.fullmatch(r"[a-z0-9-]{1,80}", row["account"]) or not isinstance(row.get("workload"), str) or not re.fullmatch(r"(opus|sonnet|haiku|other)/(standard|thinking|low|medium|high|max)", row["workload"]): continue
                            self.traffic.append({"at": row["at"], "account": row["account"], "workload": row["workload"], **{k: row[k] for k in ("inputTokens", "outputTokens", "thinkingTokens", "cacheReadTokens", "cacheCreationTokens", "durationSeconds") if number(row.get(k)) and row[k] >= 0}})
                        self.paused_names = {n for n in (stored.get("paused") if isinstance(stored.get("paused"), list) else []) if isinstance(n, str) and re.fullmatch(r"[a-z0-9-]{1,80}", n)}
                        blocked = stored.get("blocked") if isinstance(stored.get("blocked"), dict) else {}
                        self.blocked = {n: {"until": b["until"], "code": b["code"], "state": "probing" if b.get("state") == "probing" else "blocked"} for n, b in blocked.items() if isinstance(n, str) and re.fullmatch(r"[a-z0-9-]{1,80}", n)
                                        and isinstance(b, dict) and number(b.get("until")) and b.get("code") in BLOCKED_CODES}
                        self.hold = Hold.restore(stored.get("brake"))
                    if path != self.state_path: self.recovery["restoredBackup"] = True
                    self._last_saved = json.dumps(self.stored())
                    break
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError):
                    self.persistence_error = True

    def handle_error(self, request, client_address):
        self.journal.record('stream_interrupted')

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            try: request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\nRetry-After: 1\r\n\r\n")
            except OSError: pass
            self.shutdown_request(request)
            self.journal.record('request_rejected')
            return
        try: super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try: super().process_request_thread(request, client_address)
        finally: self.connections.release()

    def server_close(self):
        # Keep cancellation running while ThreadingHTTPServer drains handlers.
        super().server_close()
        self.monitor_stop.set()
        self.monitor.join(timeout=2)

    def monitor_requests(self):
        previous = time.monotonic()
        while not self.monitor_stop.wait(.25):
            now = time.monotonic()
            with self.lock: requests = list(self.requests.values())
            if now - previous > 5:
                # A suspended Mac or scheduler pause is not an upstream idle interval.
                for row in requests: row['progress'] = now
            previous = now
            for row in requests:
                reason = None
                try:
                    readable, _, _ = select.select([row['client']], [], [], 0)
                    if readable and row['client'].recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b'': reason = 'client_disconnected'
                except BlockingIOError: pass  # The handler may consume readable bytes before this peek.
                except (OSError, ValueError, TypeError): reason = 'client_disconnected'
                if not reason and time.monotonic() - row['progress'] > self.idle_timeout: reason = 'request_idle_timeout'
                if reason and not row.get('cancelled'):
                    row['cancelled'] = reason
                    upstream = row.get('upstream')
                    for connection in (upstream, row['client']):
                        if connection is None: continue
                        try: connection.shutdown(socket.SHUT_RDWR)
                        except OSError: pass

    def active(self):
        """Admitted requests that are not waiting for the brake or for quota (waiting ones take no request slot)."""
        return [r for r in self.requests.values() if not r.get('waiting')]

    def no_slot(self, active, main):
        """Every request slot is taken, or (for a request that is not a main turn) every slot outside the main reserve."""
        return len(active) >= self.max_requests or (not main and sum(not r['main'] for r in active) >= max(0, self.max_requests - self.main_reserve))

    def admit(self, handler, length):
        main = handler.path.split('?', 1)[0] == '/v1/messages' and handler.headers.get('x-claude-code-request-class', 'main') == 'main' and not handler.headers.get('x-claude-code-agent-id')
        with self.lock:
            active = self.active()
            if self.draining or self.health['failures'] >= 3 or self.no_slot(active, main) or self.body_bytes + length > self.max_body_bytes:
                self.journal.record('request_rejected', requests=len(active))
                return None
            row = {'client': handler.connection, 'progress': time.monotonic(), 'bytes': length, 'upstream': None, 'main': main}
            self.requests[id(handler)] = row
            self.body_bytes += length
            return row

    def step_aside(self, lease, kind):
        """A request starts to wait ('brake' or 'quota') and leaves its request slot, if the waiting room has space (at most
        max_waiting, and less than half the body budget held). False: it keeps its slot."""
        with self.lock:
            waiting = sum(bool(r.get('waiting')) for r in self.requests.values())
            if waiting >= self.max_waiting or self.body_bytes > self.max_body_bytes // 2: return False
            lease['waiting'] = kind
            return True

    def readmit(self, lease):
        """A waiting request that may go takes a request slot again, under the same limits as `admit`; False while none is free."""
        with self.lock:
            if lease.get('waiting') and self.no_slot(self.active(), lease['main']): return False
            lease['waiting'] = False
            return True

    def release(self, handler):
        with self.lock:
            row = self.requests.pop(id(handler), None)
            if row: self.body_bytes -= row['bytes']
            # A large body's freed memory stays resident in its thread's malloc arena; return it at most every trim_interval.
            trim = bool(row) and row['bytes'] >= 1024 * 1024 and time.monotonic() - self.trimmed_at >= self.trim_interval
            if trim: self.trimmed_at = time.monotonic()
        if trim: memory.trim()

    def check_backend(self):
        try:
            value = self.admin(timeout=2)
            if not isinstance(value.get('providers'), list): raise ValueError()
        except (OSError, RuntimeError, ValueError, http.client.HTTPException):
            with self.lock:
                self.health.update(backend='unresponsive', failures=self.health['failures'] + 1, checkedAt=int(time.time() * 1000))
            self.journal.record('backend_unresponsive')
            return False
        with self.lock:
            was_failed = self.health['failures'] > 0
            self.health.update(backend='ready', failures=0, checkedAt=int(time.time() * 1000))
        if was_failed: self.journal.record('backend_recovered')
        return True

    def diagnostics(self):
        with self.lock:
            active = self.active()
            return {'health': {**self.health, 'draining': self.draining, 'activeRequests': len(active),
                    'waitingRequests': len(self.requests) - len(active),
                    'requestLimit': self.max_requests, 'bufferedBytes': self.body_bytes,
                    'mainRequests': sum(r['main'] for r in active), 'mainReservedSlots': self.main_reserve,
                    'storageError': self.persistence_error or self.history_error or self.journal.error},
                    'incidents': self.journal.snapshot()[:50]}

    def admin(self, path="/admin/api/pool", body=None, timeout=3):
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream_port, timeout=timeout)
        try:
            conn.request("GET" if body is None else "PATCH", path,
                         None if body is None else json.dumps(body),
                         {"x-shunt-admin-token": self.admin_token, "Content-Type": "application/json"})
            response = conn.getresponse()
            data = json.loads(response.read())
            if response.status != 200 or not isinstance(data, dict):
                raise RuntimeError("Shunt control request failed")
            return data
        finally:
            conn.close()
            if body is not None:
                # A change (pause, resume): the next caller reads Shunt anew, never a reading from before it.
                with self.lock: self.reading_floor = time.monotonic()

    def note_outcome(self, status, account):
        """Keep the last 200 upstream answers (time, status, x-shunt-account) for the long-lived probe; no body, no token."""
        with self.lock:
            self.outcomes.append({'at': int(time.time() * 1000), 'status': status, 'account': account})
            del self.outcomes[:-200]
            if status < 400 and (self.blocked.get(account) or {}).get('state') == 'probing':
                # The probe of a refused account was answered: its block is over.
                del self.blocked[account]
                self.save()

    def outcomes_since(self, at_ms):
        with self.lock: return [dict(row) for row in self.outcomes if row['at'] >= at_ms]

    def accounts(self, since=None):
        """Shunt's accounts. Every caller within reading_ttl s of the last successful reading shares it; `since` (monotonic)
        asks for a reading that started at that moment or later. A failed reading is never kept: the next caller asks again."""
        with self.lock:
            floor = self.reading_floor if since is None else max(since, self.reading_floor)
            if time.monotonic() - self.reading_at < self.reading_ttl and self.reading_at >= floor: return list(self.last_accounts)
        return self.read_accounts()

    def read_accounts(self):
        """A new admin reading; it becomes the shared one unless a later-started reading already did."""
        rows = []
        started = time.monotonic()
        admin = self.admin()
        fable = fable_windows(admin)
        for provider in admin.get("providers", []):
            if provider.get("auth") != "claude_oauth":
                continue
            for source in provider.get("accounts", []):
                def window(suffix):
                    pct = source.get("utilization_" + suffix)
                    reset = source.get("reset_" + suffix)
                    return None if pct is None else {"pct": pct * 100, "resetsAt": reset * 1000 if reset else None}
                status = ("reauthenticate" if source.get("needs_relogin") else
                          "paused" if source.get("paused") or source.get("disabled") else
                          "limited" if source.get("near_quota") or source.get("capped") else
                          "cooling" if source.get("cooldown_secs_remaining") else
                          "unknown" if not source.get("has_state") else "ready")
                rows.append({"id": source["account_ref"], "name": source["name"],
                             "label": LABELS.get(source["name"], source["name"]), "provider": provider["provider"],
                             "quotaLimits": {key: {"status": source.get("status_" + suffix), "resetsAt": source.get("reset_" + suffix) * 1000 if source.get("reset_" + suffix) else None}
                                             for key, suffix in [('fiveHour', '5h'), ('sevenDay', '7d'), ('fableWeekly', '7d_oi')]},
                             "fiveHour": window("5h"), "sevenDay": window("7d"), "fableWeekly": fable.get((provider['provider'], source['name'], source['account_ref'])), "status": status,
                             "plan": source.get("plan"), "seenAt": (source.get("observed_at_5h") or source.get("observed_at_7d") or 0) * 1000,  # an account without a five-hour window is seen by its week
                             "paused": source.get("paused", False), "cooldownSeconds": source.get("cooldown_secs_remaining", 0) or 0,
                             "capped": bool(source.get("capped")), "cappedFable": bool(source.get("capped_fable"))})
        if self.shared_readings: readings.merge(rows, readings.load_shared(self.shared_readings), int(time.time() * 1000))
        from account_metadata import decorate
        decorate({'accounts': rows}, CONFIG)
        with self.lock:
            if started >= self.reading_at:
                self.last_accounts, self.accounts_at, self.reading_at, self.reading_forecast = rows, time.monotonic(), started, None
            changed = False
            for row in rows:
                points = self.observations.setdefault(row["id"], [])
                if row["seenAt"] > 0 and (not points or row["seenAt"] > points[-1]["at"]):
                    groups = {r["workload"] for r in self.traffic if r["account"] == row["name"] and (points[-1]["at"] if points else row["seenAt"]) < r["at"] <= row["seenAt"]}
                    groups.update(v.get("profile", {}).get("workload") for v in self.sessions.values() if v.get("inFlight") and (v.get("serving") or v.get("reserved")) == row["name"])
                    tagged = {"workload": next(iter(groups))} if len(groups) == 1 and None not in groups else {}
                    points.append({"at": row["seenAt"], "fiveHour": row["fiveHour"], "sevenDay": row["sevenDay"], **tagged})
                    self.observations[row["id"]] = points[-200:]
                    changed = True
            if changed:
                self.save()
                if self.history_path:
                    try:
                        now = int(time.time() * 1000)
                        forecast = self.forecast(rows, now)
                        if self.last_accounts is rows: self.reading_forecast = forecast
                        archive(self.history_path, rows, forecast, now)
                        self.history_error = False
                    except (OSError, ValueError): self.history_error = True
        return rows

    def recent_accounts(self):
        """The last account sample while it is under a minute old, else a new one (or the last one if Shunt does not answer)."""
        if time.monotonic() - self.accounts_at >= 60:
            try: return self.accounts()
            except (OSError, ValueError, RuntimeError, http.client.HTTPException): pass
        with self.lock: return list(self.last_accounts)

    def agent_account(self, agent):
        """The account a subagent or workflow agent keeps (its labeler follows it) while that account is ready; None lets Shunt choose."""
        with self.lock:
            if agent not in self.agents.rows: return None
        accounts = self.recent_accounts()
        with self.lock: return self.agents.preferred(agent, accounts)

    def check_refused(self, account, kind):
        """An account refused auto mode's own check: requests of this kind leave it for CHECK_SECONDS."""
        now = time.time()
        with self.lock:
            fresh = self.check_refusers.get(account, 0) <= now
            self.check_refusers[account] = now + CHECK_SECONDS
            if len(self.check_kinds) >= 64: self.check_kinds.clear()
            self.check_kinds.add(kind)
        if fresh: self.journal.record('check_refused', account=account)

    def check_account(self, kind, steer, tried=(), first=None):
        """The account a request of a refused kind goes to, or None to leave it as it is: none refuses this kind now, its
        steer already names an account that answers it, or no ready account is left. `first` (the session's own login)
        comes before the others; `tried` already refused this very request."""
        now = time.time()
        with self.lock:
            refusers = {name for name, until in self.check_refusers.items() if until > now} | set(tried)
            if kind not in self.check_kinds or not refusers or steer and steer not in refusers: return None
        accounts = self.recent_accounts()
        ready = [a['name'] for a in accounts if a.get('name') not in refusers and eligible(a)]
        return first if first in ready else ready[0] if ready else None

    def validation(self):
        self.accounts()
        report = self.history_index.report() if self.history_index else {}
        if report.get('indexRebuilt'): self.journal.record('history_index_rebuilt')
        return {**report, 'historyError': self.history_error}

    def restore_pauses(self):
        for account in self.accounts():
            if account["name"] in self.paused_names or account["name"] in self.blocked and self.blocked[account["name"]].get("state") != "probing":
                self.admin(f"/admin/api/pool/{account['provider']}/accounts/{account['id']}", {"paused": True})

    def block_account(self, name, code):
        """Pause an account Anthropic refuses (blocked_code) in Shunt for BLOCK_SECONDS, so neither the pool nor Shunt picks it,
        and with it every pool account of the same organization (organization UUIDs of the account stores). False when the
        refused account cannot be paused; then the 403 goes to Claude Code as before."""
        with self.block_lock:
            try: accounts = {a['name']: a for a in self.accounts()}
            except (OSError, ValueError, RuntimeError, http.client.HTTPException): return False
            if name not in accounts: return False
            orgs = {n: org for (_, org), n in (getattr(self.native_auth, 'identities', None) or {}).items()}
            for each in [name] + sorted(n for n in accounts if n != name and orgs.get(n) and orgs.get(n) == orgs.get(name)):
                try: self.admin(f"/admin/api/pool/{accounts[each]['provider']}/accounts/{accounts[each]['id']}", {"paused": True})
                except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                    if each == name: return False
                    continue
                with self.lock:
                    fresh = each not in self.blocked
                    self.blocked[each] = {'until': int((time.time() + BLOCK_SECONDS) * 1000), 'code': code, 'state': 'blocked'}
                    self.save()
                if fresh: self.journal.record('account_blocked', account=each, reason=code)
            return True

    def release_blocks(self, now=None):
        """A refused account whose time is up gets its next try: resumed in Shunt unless it was paused by hand, and kept as
        probing. Its first answer ends the block (note_outcome); the same 403 pauses it again, silently (block_account)."""
        now = int(time.time() * 1000) if now is None else now
        with self.block_lock:
            with self.lock: due = [name for name, b in self.blocked.items() if b.get('state') != 'probing' and b['until'] <= now]
            for name in due:
                account = None
                if name not in self.paused_names:
                    try:
                        account = next((a for a in self.accounts() if a['name'] == name), None)
                        if account: self.admin(f"/admin/api/pool/{account['provider']}/accounts/{account['id']}", {"paused": False})
                    except (OSError, ValueError, RuntimeError, http.client.HTTPException): continue
                with self.lock:
                    if account and name in self.blocked: self.blocked[name] = {**self.blocked[name], 'state': 'probing'}
                    else: self.blocked.pop(name, None)
                    self.save()
                self.journal.record('account_unblocked', account=name)

    def display_accounts(self):
        try: return self.accounts()
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            with self.lock:
                self.health['backend'] = 'unresponsive'
                return [{**a, 'status': 'unknown'} for a in self.last_accounts]

    def overview(self):
        accounts = self.display_accounts()
        now = int(time.time() * 1000)
        with self.lock:
            histories = [{**e, "session": key} for key, state in self.sessions.items() for e in state.get("history", [])]
            return {"version": "0.8.0", "accounts": accounts, "updatedAt": now, "ready": sum(a["status"] == "ready" for a in accounts),
                    "forecast": self.shared_forecast(accounts, now), "sessions": session_rows(self.sessions, now / 1000), "history": sorted(histories, key=lambda e: e["at"], reverse=True)[:50],
                    "brake": self.brake_state(), "recovery": dict(self.recovery), "persistenceError": self.persistence_error or self.history_error, **self.diagnostics()}

    def brake_state(self):
        """The hold for usage views and the Conductor snapshot: on, since when calm (ms) and how many requests wait."""
        with self.lock:
            return {'hold': self.hold.on, 'calmSince': int(self.hold.calm * 1000) if self.hold.calm is not None else None,
                    'waiting': sum(r.get('waiting') == 'brake' for r in self.requests.values())}

    def session(self, session_id):
        with self.lock:
            self.sessions = {k: v for k, v in self.sessions.items() if v.get("inFlight") or v.get("brakeWaiting") or time.time() - v.get("at", 0) < 86400}
            if session_id not in self.sessions and len(self.sessions) >= 256:
                idle = [k for k, v in self.sessions.items() if not v.get("inFlight") and not v.get("brakeWaiting")]
                if not idle: raise RuntimeError("All session slots are in use; retry after a response finishes")
                oldest = min(idle, key=lambda k: self.sessions[k].get("at", 0))
                self.sessions.pop(oldest)
            return self.sessions.setdefault(session_id, {"mode": "auto", "active": None, "wrap": True, "at": time.time()})

    def snapshot(self, session_id):
        accounts = self.display_accounts()
        with self.lock:
            self.session(session_id).update(uiAt=time.time(), at=time.time())
            state = dict(self.session(session_id))
        now = int(time.time() * 1000)
        return {**state, "active": state.get("serving") or state.get("active"), "session": session_id, "accounts": accounts,
                "updatedAt": now, "ready": sum(a["status"] == "ready" for a in accounts),
                "forecast": self.shared_forecast(accounts, now), "sessions": session_rows(self.sessions, now / 1000), "history": list(reversed(state.get("history", []))),
                "recovery": dict(self.recovery), "persistenceError": self.persistence_error or self.history_error, **self.diagnostics()}

    def shared_forecast(self, accounts, now):
        """The forecast of the shared reading, computed once per reading; other rows (the fallback while Shunt does not
        answer) get their own."""
        with self.lock:
            rows, cached = self.last_accounts, self.reading_forecast
        shared = len(accounts) == len(rows) and all(a is b for a, b in zip(accounts, rows))
        if shared and cached is not None: return cached
        result = self.forecast(accounts, now)
        if shared:
            with self.lock:
                if self.last_accounts is rows and self.reading_forecast is None: self.reading_forecast = result
        return result

    def forecast(self, accounts, now):
        result = estimate(accounts, self.observations, now)
        result["renewals"] = renewal_scenario(accounts, result, now)
        result["brake"] = brake_stage(result, accounts, now)
        result["workloads"] = workload_estimates(accounts, self.observations, self.traffic, now)
        return result

    def brake_info(self):
        """Brake stage at most once a minute: the pooled forecast against the next usable five-hour reset, and whether the
        pool stands still. A sample that failed reads stage 0 and is marked unmeasured."""
        at, info = self._brake_cache
        if time.monotonic() - at < 60: return info
        try:
            accounts, now = self.accounts(), int(time.time() * 1000)
            with self.lock: info = {**brake_stage(estimate(accounts, self.observations, now), accounts, now), 'standstill': standstill(accounts, now)}
        except (OSError, ValueError, RuntimeError, KeyError, TypeError): info = {'stage': 0, 'ratio': None, 'resetAt': None, 'unmeasured': True}
        self._brake_cache = (time.monotonic(), info)
        return info

    def brake_hold(self):
        """Whether background work waits, and why: (on, reason). Every call is a sample of the hold; an unmeasured one is not."""
        info = self.brake_info() or {}
        with self.lock:
            change = None if info.get('unmeasured') else self.hold.update(braking(info), time.time())
            on = self.hold.on
            if change: self.save()
        stage = info.get('stage') or 0
        reason = f'stage {stage}' if stage else 'no ready account' if info.get('standstill') else 'settling'
        if change: self.journal.record('brake_hold_' + change, reason=reason)
        return on, reason

    def brake_reason(self, session_id):
        """Why a request of this session waits now, or None: the session is interactive (or never classified), its project
        is exempt (the Conductor, claude-pool conductor urgent), or the hold is off. Subagents share their main session's id."""
        with self.lock:
            state = self.sessions.get(session_id)
            calm, project = interactive(state, time.time()), (state or {}).get('project', '')
        if calm or exempt(project, self.urgent()): return None
        on, reason = self.brake_hold()
        return reason if on else None

    def note_turn(self, session_id, request):
        """Remembers when the owner or an automatic sender last started a turn of this main session; never its text."""
        found = activity.classify(request)
        if not found: return
        with self.lock:
            try: self.session(session_id)['ownerAt' if found == activity.OWNER else 'autoAt'] = time.time()
            except RuntimeError: pass

    def brake_started(self, lease, session_id, cls, reason):
        """A request starts to wait: it leaves its request slot, and its session shows brakeWaiting {since, reason, requests}.
        It joins the chain of its session and class (Claude Code gives up on a wait after about 600 s and sends the request
        again); the chain's start, which brake_max_wait counts from, is returned. None when the waiting room is full: then
        it goes at once."""
        with self.lock:
            if not self.step_aside(lease, 'brake'):
                waiting = sum(bool(r.get('waiting')) for r in self.requests.values())
                full = True
            else:
                full, now = False, time.time()
                self.chains = {key: c for key, c in self.chains.items() if c['waits'] or c['until'] > now}
                chain = self.chains.get((session_id, cls))
                new = chain is None
                if new: chain = self.chains[(session_id, cls)] = {'since': now, 'waits': 0, 'until': 0}
                chain['waits'] += 1
                try:
                    state = self.session(session_id)
                    mark = state.get('brakeWaiting') if isinstance(state.get('brakeWaiting'), dict) else {'since': int(chain['since'] * 1000), 'requests': 0}
                    state.update(brakeWaiting={**mark, 'reason': reason, 'requests': mark['requests'] + 1}, at=now)
                except RuntimeError: pass
                self.save()
        if full:
            self.journal.record('brake_wait_full', requests=waiting)
            return None
        if new: self.journal.record('brake_wait', reason=reason)
        return chain['since']

    def watch_start(self, session_id):
        """A message typed or relayed into a session lands in its transcript at once, as a queue "enqueue" line; Claude Code
        sends it only after the current request. While requests of the session wait, one watch reads what is appended to
        that transcript after the first of them began."""
        with self.watch_lock:
            watch = self.watches.setdefault(session_id, {'waits': 0, 'path': None, 'offset': 0, 'rest': b''})
            watch['waits'] += 1
            if watch['waits'] == 1: self.locate(watch, session_id)

    def watch_end(self, session_id):
        with self.watch_lock:
            watch = self.watches.get(session_id)
            if watch:
                watch['waits'] -= 1
                if watch['waits'] <= 0: del self.watches[session_id]

    def locate(self, watch, session_id):
        """The session's transcript (~/.claude/projects/<folder>/<session id>.jsonl), from its end; none is harmless."""
        try:
            path = next(iter(sorted(self.transcripts.glob('*/' + session_id + '.jsonl'))), None)
            if path: watch.update(path=path, offset=path.stat().st_size)
        except OSError: pass

    def owner_typed(self, session_id, since):
        """True once a person's message reached the waiting session: queued into its transcript since the wait began (its
        text is classified and dropped, never kept), or a person's turn the gateway saw since `since`."""
        found = False
        with self.watch_lock:
            watch = self.watches.get(session_id)
            if watch and watch['path'] is None: self.locate(watch, session_id)
            if watch and watch['path'] is not None:
                try:
                    with open(watch['path'], 'rb') as f:
                        if os.fstat(f.fileno()).st_size < watch['offset']: watch['offset'], watch['rest'] = 0, b''
                        f.seek(watch['offset'])
                        data = f.read(QUEUE_READ)
                except OSError: data = b''
                watch['offset'] += len(data)
                lines = (watch['rest'] + data).split(b'\n')
                watch['rest'] = lines.pop()[-QUEUE_READ:]   # a line still being written waits for its end
                for line in lines:
                    if b'"queue-operation"' not in line or b'"enqueue"' not in line: continue
                    try: row = json.loads(line)
                    except ValueError: continue
                    if not isinstance(row, dict) or row.get('type') != 'queue-operation' or row.get('operation') != 'enqueue': continue
                    if row.get('sessionId', session_id) != session_id or not isinstance(row.get('content'), (str, list)): continue
                    found = found or activity.classify({'messages': [{'role': 'user', 'content': row['content']}]}) == activity.OWNER
        with self.lock:
            state = self.sessions.get(session_id)
            if found and state is not None:
                state['ownerAt'] = time.time()
                self.save()
            seen = number((state or {}).get('ownerAt')) and state['ownerAt'] >= since
        if found: self.journal.record('brake_wait_released', reason='owner_message')
        return bool(found or seen)

    def brake_ended(self, session_id, since, chain_since, project, cls, reason, end):
        """The wait is over (released, owner_message or capped once readmitted; cancelled, draining or failed): one row in
        today's brake-waits ledger. A wait that did not go keeps its chain open for brake_chain_gap s."""
        with self.lock:
            chain = self.chains.get((session_id, cls))
            if chain and chain['since'] == chain_since:
                chain['waits'] -= 1
                if end in ('released', 'owner_message', 'capped'):
                    if chain['waits'] <= 0: del self.chains[(session_id, cls)]
                else: chain['until'] = time.time() + self.brake_chain_gap
            state = self.sessions.get(session_id)
            mark = state.get('brakeWaiting') if state else None
            if isinstance(mark, dict) and mark.get('requests', 1) > 1: state['brakeWaiting'] = {**mark, 'requests': mark['requests'] - 1}
            elif state: state.pop('brakeWaiting', None)
            self.save()
        self.append_day(self.waits_dir, wait_line(int(time.time() * 1000), int(since * 1000), session_id, project, cls, reason, end, int(chain_since * 1000)))

    def urgent(self):
        """Projects Conductor marked urgent (claude-pool conductor urgent): never braked while their time runs."""
        try: value = json.loads((self.state_path.parent / 'brake.json').read_text()) if self.state_path else {}
        except (OSError, ValueError): return set()
        rows = value.get('urgent') if isinstance(value, dict) else None
        return {p for p, until in rows.items() if isinstance(until, (int, float)) and until > time.time()} if isinstance(rows, dict) else set()

    def record_usage(self, row):
        """Appends one answered request to today's ledger."""
        self.append_day(self.ledger_dir, row)

    def label_counted(self, result, form=None):
        """One auxiliary request of a background agent, counted by result (short_label.RESULTS), never content; an unmatched one
        with its form (short_label.form). Once a day a journal warning when most labeler requests went upstream in full: Claude
        Code may have changed its labeler."""
        with self.lock: warn = self.label_counts.add(result)
        self.append_day(self.labels_dir, short_label.count_line(int(time.time() * 1000), result, form))
        if warn: self.journal.record('short_label_missed')

    def append_day(self, folder, row):
        """Appends a row to today's file in `folder`; files older than 31 days are removed."""
        if not folder: return
        day = time.strftime('%Y-%m-%d')
        try:
            with self.ledger_lock:
                folder.mkdir(parents=True, exist_ok=True)
                if day != self._ledger_days.get(folder):
                    self._ledger_days[folder] = day
                    limit = time.time() - 31 * 86400
                    for old in folder.glob('*.jsonl'):
                        if old.stat().st_mtime < limit: old.unlink()
                with open(folder / (day + '.jsonl'), 'a') as f: f.write(json.dumps(row) + '\n')
        except OSError: self.journal.record('storage_failed')

    def reserve(self, session_id, request):
        accounts = self.accounts()
        with self.lock:
            now = time.time()
            state = self.session(session_id)
            request_profile = profile(request)
            capacity = estimate(accounts, self.observations, int(now * 1000))
            learned = next((w for w in workload_estimates(accounts, self.observations, self.traffic, int(now * 1000)) if w["workload"] == request_profile["workload"]), None)
            calibrated = set()
            if learned:
                for row in capacity["accounts"]:
                    account = next(a for a in accounts if a["name"] == row["name"])
                    times = []
                    for w in learned["windows"]:
                        key = "fiveHour" if w["window"] == "5h" else "sevenDay"
                        current = account.get(key)
                        if w["account"] == row["name"] and current and w["ratePerHour"] > 0:
                            times.append(max(0, 95 - current["pct"]) * 3600 / w["ratePerHour"])
                    if times:
                        row["seconds"] = min(times)
                        calibrated.add(row["name"])
            decision = choose(accounts, self.sessions, session_id, capacity, now)
            decision["basis"] = request_profile["workload"] + " quota pace" if decision["account"] in calibrated else "recent account pace"
            context = {"profile": request_profile, "routing": decision, "startedAt": now}
            state.update(profile=context["profile"], routing=decision, requestAt=now, reserved=decision["account"], inFlight=int(state.get("inFlight", 0)) + 1)
            self.save()
            return context

    def stored(self):
        return {"version": 1, "sessions": self.sessions, "observations": self.observations, "paused": sorted(self.paused_names), "traffic": self.traffic,
                "brake": self.hold.state(), "blocked": self.blocked}

    def save(self):
        if not self.state_path: return
        try:
            # The backup is the state as last saved. Once this process wrote the state file, the backup becomes that file
            # itself by hard link; the first save after start writes it in full from what was loaded, so a damaged file on
            # disk never becomes the backup. Without hard links it is written in full, as before.
            backup = self.state_path.with_suffix(".bak")
            if self._last_saved is not None and not (self._wrote_state and link_replace(self.state_path, backup)):
                atomic_write(backup, self._last_saved)
            data = json.dumps(self.stored())
            atomic_write(self.state_path, data)
            self._last_saved, self._wrote_state = data, True
            self.persistence_error = False
        except (OSError, ValueError):
            self.persistence_error = True
            self.journal.record('storage_failed')

    def served(self, session_id, account, usage, transformations, context=None):
        """Records a completed answer in memory; the end of its request (proxy's finally) saves it."""
        if not session_id or not account:
            return
        with self.lock:
            state = self.session(session_id)
            previous = state.get("active")
            route = (context or {}).get("routing", state.get("routing", {}))
            reason = route.get("reason", "manual selection" if state.get("pin") == account else "quota or upstream failover")
            if route.get("account") and route["account"] != account: reason = "upstream failover"
            state["routing"] = {**route, "account": account, "reason": reason}
            if context:
                state["profile"] = context["profile"]
                details = usage.get("output_tokens_details")
                self.traffic.append({"at": int(time.time() * 1000), "account": account, "workload": context["profile"]["workload"],
                    "durationSeconds": max(0, time.time() - context["startedAt"]),
                    "thinkingTokens": details["thinking_tokens"] if isinstance(details, dict) and number(details.get("thinking_tokens")) else None,
                    **{target: usage.get(source, 0) if number(usage.get(source, 0)) else 0 for source, target in [("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"), ("cache_read_input_tokens", "cacheReadTokens"), ("cache_creation_input_tokens", "cacheCreationTokens")]}})
                self.traffic = self.traffic[-300:]
            if previous and previous != account:
                state["switch"] = {"from": previous, "to": account, "at": int(time.time() * 1000),
                                   "reason": reason,
                                   "cacheReadTokens": usage.get("cache_read_input_tokens", 0),
                                   "cacheCreationTokens": usage.get("cache_creation_input_tokens", 0),
                                   "thinkingDropped": any(t.get("type") == "thinking_dropped" for t in transformations)}
                state["history"] = (state.get("history", []) + [dict(state["switch"])])[-50:]
            dropped = any(t.get("type") == "thinking_dropped" for t in transformations)
            state.pop("serving", None)
            state.update(interrupted=False, active=account, at=time.time(), usage={k: v for k, v in usage.items() if k in {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"} and number(v)},
                         thinkingDropped=dropped or (previous == account and state.get("thinkingDropped", False)))
            if isinstance(usage.get("output_tokens_details"), dict) and number(usage["output_tokens_details"].get("thinking_tokens")):
                state["usage"]["output_tokens_details"] = {"thinking_tokens": usage["output_tokens_details"]["thinking_tokens"]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15

    def log_message(self, *args):
        pass

    def authorized(self):
        self.native_identity = None
        if len(self.headers.get_all('Authorization', [])) != 1: return False
        authorization = self.headers.get('Authorization', '')
        if hmac.compare_digest(authorization.encode(), ('Bearer ' + self.server.client_token).encode()): return True
        if self.server.native_auth:
            self.native_identity = self.server.native_auth.authenticate(authorization)
            if self.native_identity:
                # Shunt receives only its local client credential, never the connector login.
                self.headers.replace_header('Authorization', 'Bearer ' + self.server.client_token)
                return True
        return False

    def answer(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        self.wfile.write(body)

    def control(self):
        session_id = self.path.removeprefix("/cockpit/")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,80}", session_id):
            self.answer(400, {"error": "Invalid session"})
            return
        try:
            project = unquote(self.headers.get("x-cockpit-project", ""))
            if re.fullmatch(r"[\w .-]{1,60}", project):
                with self.server.lock: self.server.session(session_id)["project"] = project
            if self.command == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    self.answer(400, {"error": "Invalid control body"})
                    return
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict): raise ValueError()
                action = body.get("action")
                account = next((a for a in self.server.accounts() if a["name"] == body.get("account")), None)
                if action in {"pin", "pause", "resume"} and account is None:
                    self.answer(400, {"error": "Select a configured account"})
                    return
                if action in {"pause", "resume"}:
                    with self.server.block_lock:
                        self.server.admin(f"/admin/api/pool/{account['provider']}/accounts/{account['id']}", {"paused": action == "pause"})
                        with self.server.lock:
                            if action == "pause": self.server.paused_names.add(account["name"])
                            else:
                                self.server.paused_names.discard(account["name"])
                                # A refused account resumed by hand gets its next try now, as release_blocks gives it.
                                if account["name"] in self.server.blocked:
                                    self.server.blocked[account["name"]] = {**self.server.blocked[account["name"]], 'state': 'probing'}
                            self.server.save()
                elif action == "wrap":
                    if not isinstance(body.get("enabled"), bool):
                        self.answer(400, {"error": "Wrap requires a boolean"})
                        return
                    with self.server.lock:
                        self.server.session(session_id)["wrap"] = body["enabled"]
                        self.server.save()
                elif action in {"pin", "unpin"}:
                    with self.server.lock:
                        state = self.server.session(session_id)
                        state.update(mode="pinned" if action == "pin" else "auto", pin=body.get("account") if action == "pin" else None)
                        self.server.save()
                else:
                    self.answer(400, {"error": "Unknown control action"})
                    return
            self.answer(200, self.server.snapshot(session_id))
        except (OSError, ValueError, RuntimeError):
            self.answer(503, {"error": "Unable to confirm pool state; refresh before retrying"})

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        try: authorized = self.authorized()
        except NativeAuthUnavailable:
            self.answer(503, {'error':'Native login validation temporarily unavailable; retry shortly'})
            return
        if not authorized:
            self.answer(401, {"error": "Authentication required"})
            return
        if self.command == "GET" and self.path == "/pool/status":
            self.answer(200, {"version": "0.8.0", "streamRecovery": "framed-api-error-v1", "modelReporting": "completed-request-v1", "quotaRecovery": "quota-wait-v1", "recovery": self.server.recovery, **self.server.diagnostics()})
            return
        if self.command == "GET" and self.path == "/pool/overview":
            try: self.answer(200, self.server.overview())
            except (OSError, ValueError, RuntimeError): self.answer(503, {"error": "Pool recovering; retry shortly"})
            return
        if self.command == "GET" and self.path == "/pool/validation":
            try: self.answer(200, self.server.validation())
            except (OSError, ValueError, RuntimeError, sqlite3.Error): self.answer(503, {"error": "History unavailable; retry shortly"})
            return
        if self.command == 'GET' and urlsplit(self.path).path == '/pool/capacity':
            model = parse_qs(urlsplit(self.path).query).get('model', ['unknown'])[0]
            if not re.fullmatch(r'[A-Za-z0-9._:\[\]/-]{1,160}', model):
                self.answer(400, {'error': 'Invalid model'}); return
            try:
                state = capacity(self.server.accounts(), model, int(time.time() * 1000))
                if state['state'] == 'quota_wait' and parse_qs(urlsplit(self.path).query).get('wait') == ['1']:
                    delay = min(20, max(.25, (state['nextResetAt'] - state['checkedAt']) / 1000)) if state['nextResetAt'] else 20
                    # Long polling uses no inference admission slot or model traffic.
                    self.server.monitor_stop.wait(delay)
                    state = capacity(self.server.accounts(since=time.monotonic()), model, int(time.time() * 1000))
                if state['state'] == 'quota_wait':
                    # The text is an extra: a reading it cannot print never turns a confirmed wait into an error.
                    try: state['message'] = wait_text(state, model, state['checkedAt'])
                    except (ValueError, OverflowError, OSError, KeyError, TypeError): pass
                self.answer(200, state)
            except (OSError, ValueError, RuntimeError, http.client.HTTPException):
                self.answer(503, {'error': 'Quota availability could not be confirmed'})
            return
        if self.command == 'GET' and self.path == '/pool/diagnostics':
            self.answer(200, self.server.diagnostics())
            return
        if self.command == "POST" and self.path == "/pool/shutdown":
            self.server.draining = True
            self.server.journal.record('service_draining', requests=len(self.server.requests))
            self.answer(200, {"status": "stopping"})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if self.path.startswith("/cockpit/"):
            self.control()
            return
        path = self.path.split("?", 1)[0]
        if path not in {"/v1/messages", "/v1/messages/count_tokens", "/v1/models", "/protocol", "/health", "/usage", "/api/oauth/usage"}:
            self.answer(404, {"error": "Unknown endpoint"})
            return
        try: length = int(self.headers.get("Content-Length", "0")) if self.command == "POST" else 0
        except ValueError:
            self.answer(400, {"error": "Invalid request body"}); return
        if self.command == "POST" and not 0 < length <= 128 * 1024 * 1024:
            self.answer(400, {"error": "Invalid request body"}); return
        lease = self.server.admit(self, length)
        if lease is None:
            reason = 'Pool draining' if self.server.draining else 'Pool backend recovering' if self.server.health['failures'] >= 3 else 'Pool request capacity reached'
            self.answer(503, {"error": reason + '; retry shortly'}); return
        try: self.proxy(path, length, lease)
        finally: self.server.release(self)

    def stream_failed(self, message):
        """Ends a committed event stream with a framed API error, so Native retries; never a replay."""
        try:
            self.wfile.write(b'event: error\ndata: ' + json.dumps({'type': 'error', 'error': {'type': 'api_error', 'message': message}}).encode() + b'\n\n')
            self.wfile.flush()
        except OSError: pass
        self.close_connection = True

    def brake_wait(self, lease, session_id, project, cls, reason):
        """Holds a background streaming request before anything goes upstream, like the quota wait: a committed 200 event
        stream with a ping every ten seconds, a check every brake_check seconds, at most brake_max_wait seconds from the start
        of its chain. Once it may go it waits on (with pings) for a request slot. True: it took a slot and goes now (the stream
        is committed). False: the wait ended the response (cancelled, draining, the client went away). None: the waiting room
        is full and the request goes at once."""
        server = self.server
        chain = server.brake_started(lease, session_id, cls, reason)
        if chain is None: return None
        since, end, go = time.time(), 'released', False
        server.watch_start(session_id)
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            next_ping = next_check = next_queue = 0
            while True:
                if server.draining or lease.get('cancelled') or server.monitor_stop.is_set(): raise ConnectionError()
                now = time.monotonic()
                if now >= next_ping:
                    self.wfile.write(b'event: ping\ndata: {"type":"ping"}\n\n'); self.wfile.flush()
                    lease['progress'], next_ping = now, now + 10
                if not go and now >= next_queue:
                    next_queue = now + server.queue_check
                    if server.owner_typed(session_id, since): end, go = 'owner_message', True
                if not go and now >= next_check:
                    next_check = now + server.brake_check
                    if time.time() - chain >= server.brake_max_wait:
                        end, go = 'capped', True
                        server.journal.record('brake_wait_capped', reason=reason)
                    elif server.brake_reason(session_id) is None: go = True
                if go and server.readmit(lease): return True
                server.monitor_stop.wait(.25)
        except (OSError, ConnectionError, ValueError, RuntimeError, http.client.HTTPException):
            end = 'cancelled' if lease.get('cancelled') else 'draining' if server.draining or server.monitor_stop.is_set() else 'failed'
            if lease.get('cancelled'): self.close_connection = True
            else: self.stream_failed('The pool stopped before this request was sent; retry this request')
            return False
        finally:
            server.watch_end(session_id)
            server.brake_ended(session_id, since, chain, project, cls, reason, end)

    def proxy(self, path, length, lease):
        body, request = None, {}
        session_id = self.headers.get("x-claude-code-session-id", "")
        if session_id and not re.fullmatch(r"[A-Za-z0-9-]{1,80}", session_id):
            self.answer(400, {"error": "Invalid session"})
            return
        headers = {k.lower(): v for k, v in self.headers.items() if k.lower() not in HOP | {"x-shunt-session-account", "x-cockpit-project"}}
        headers["accept-encoding"] = "identity"
        if self.command == "POST":
            try:
                body = self.rfile.read(length)
                if len(body) != length: raise ValueError()
                request = json.loads(body)
                if not isinstance(request, dict):
                    raise ValueError()
            except ValueError:
                self.answer(400, {"error": "Invalid request body"})
                return
        main = lease['main']
        tracked = main and bool(session_id)
        cls, project = headers.get('x-claude-code-request-class', 'main'), ''
        messages = self.command == 'POST' and path == '/v1/messages'
        if main and messages and session_id: self.server.note_turn(session_id, request)
        if session_id:
            with self.server.lock: project = (self.server.sessions.get(session_id) or {}).get('project', '')
        committed, sse, waited = False, False, 0
        if messages and session_id and request.get('stream') is True:
            # Background sessions wait while the brake holds, before anything goes upstream.
            reason = self.server.brake_reason(session_id)
            if reason:
                since = time.time()
                held = self.brake_wait(lease, session_id, project, cls, reason)
                if held is False: return
                if held: committed, sse, waited = True, True, time.time() - since
        original, hour_cache, agent, short = body, False, '', False
        if self.command == 'POST' and path == '/v1/messages' and (cls in BACKGROUND or cls in FOLLOWS):
            # Background agents keep their prompt cache: one-hour writes, and the account that answered them while it is ready.
            # Their auxiliary requests (with the agent's id) go to the agent's account and never pin it. The labeler among them
            # goes in Claude Code's own short form (notes, not the whole transcript); anything else passes as sent.
            if cls in BACKGROUND and one_hour(request): body, hour_cache = json.dumps(request, separators=(',', ':')).encode(), True
            owner = headers.get('x-claude-code-agent-id', '')
            if cls in FOLLOWS and owner:
                result, label = short_label.apply(headers, request)
                if label: body, short = json.dumps(label, separators=(',', ':')).encode(), True
                if result: self.server.label_counted(result, short_label.form(headers, request) if result == 'unmatched' else None)
            preferred = self.server.agent_account(owner) if owner else None
            if preferred: headers['x-shunt-session-account'] = preferred
            if cls in BACKGROUND: agent = owner    # only the agent's own answers decide its account
        kind = check_kind(headers, request) if messages and cls in FOLLOWS else None
        if kind:
            # Auto mode's own check goes past the accounts that refused it, to the session's own login first.
            target = self.server.check_account(kind, headers.get('x-shunt-session-account'), first=self.native_identity)
            if target: headers['x-shunt-session-account'] = target
        context = None
        if tracked:
            try: context = self.server.reserve(session_id, request or {})
            except (OSError, ValueError, RuntimeError):
                if committed: self.stream_failed('Unable to confirm pool accounts; retry this request')
                else: self.answer(503, {"error": "Unable to confirm pool accounts; retry shortly"})
                return
            preferred = context["routing"]["account"]
            if self.native_identity:
                with self.server.lock: self.server.session(session_id)['connectorIdentity'] = self.native_identity
            if preferred: headers["x-shunt-session-account"] = preferred
            beta = headers.get("anthropic-beta", "")
            headers["anthropic-beta"] = ",".join(dict.fromkeys([v for v in beta.split(",") if v] + ["thinking-binding-controls-2026-08-01"]))
        complete = False
        conn = http.client.HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=300)
        stream_error, account = False, None
        response = None
        try:
            conn.connect()
            lease['upstream'] = conn.sock
            if lease.get('cancelled'): raise ConnectionError()
            conn.request(self.command, self.path, body, headers)
            response = conn.getresponse()
            lease['progress'] = time.monotonic()
            account = response.getheader('x-shunt-account')
            self.server.note_outcome(response.status, account)
            if response.status == 400 and (short or (hour_cache and refused_cache(response.peek(4096)))):
                # Refused before any output: send it once more exactly as the agent sent it. Any other 400 goes up as it is.
                response.read(); response.close(); conn.close()
                self.server.journal.record('cache_fallback' if hour_cache else 'short_label_fallback', account=account)
                if short: self.server.label_counted('refused')
                hour_cache, short, body = False, False, original
                conn.connect(); lease['upstream'] = conn.sock
                conn.request(self.command, self.path, body, headers)
                response = conn.getresponse()
                lease['progress'] = time.monotonic()
                account = response.getheader('x-shunt-account')
                self.server.note_outcome(response.status, account)
            tried = set()
            while (response.status == 403 and account and account not in tried and (code := blocked_code(response.peek(4096)))
                   and self.server.block_account(account, code)):
                # Anthropic refuses this whole account, before any output: it is paused now, so the request goes once more
                # and Shunt answers it from another account; a steer to the refused account is dropped. Each refused account
                # is tried once; one that also refuses (an organization the pool could not match) is paused in turn.
                tried.add(account)
                response.read(); response.close(); conn.close()
                if headers.get('x-shunt-session-account') == account: del headers['x-shunt-session-account']
                conn.connect(); lease['upstream'] = conn.sock
                conn.request(self.command, self.path, body, headers)
                response = conn.getresponse()
                lease['progress'] = time.monotonic()
                account = response.getheader('x-shunt-account')
                self.server.note_outcome(response.status, account)
            tried = set()
            while kind and response.status == 400 and account and account not in tried and error_code(response.peek(4096)) == CHECK_CODE:
                # This account refuses auto mode's own check, before any output: the same bytes go to the next ready account,
                # each once. With none left Claude Code gets Anthropic's answer as it came.
                tried.add(account)
                self.server.check_refused(account, kind)
                target = self.server.check_account(kind, account, tried, self.native_identity)
                if not target: break
                response.read(); response.close(); conn.close()
                headers['x-shunt-session-account'] = target
                conn.connect(); lease['upstream'] = conn.sock
                conn.request(self.command, self.path, body, headers)
                response = conn.getresponse()
                lease['progress'] = time.monotonic()
                account = response.getheader('x-shunt-account')
                self.server.note_outcome(response.status, account)
            if response.status >= 400: self.server.journal.record('upstream_http_error', status=response.status, account=account)
            while response.status == 429 and path == '/v1/messages' and request.get('stream') is True and isinstance(request.get('model'), str):
                # Quota checks read Shunt after the 429 and anew at every check, never the shared reading from before.
                quota = capacity(self.server.accounts(since=time.monotonic()), request.get('model', ''), int(time.time() * 1000))
                if quota['state'] != 'quota_wait': break
                # This request was rejected before any model output or tool call.
                response.close(); conn.close(); lease['upstream'] = None
                if not committed:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    committed, sse = True, True
                if tracked:
                    with self.server.lock:
                        self.server.session(session_id)['quotaWaiting'] = {'since': int(time.time() * 1000), 'resetsAt': quota['nextResetAt']}
                        self.server.save()
                # The wait leaves its request slot (when the waiting room has space) and takes one again before it resends.
                self.server.step_aside(lease, 'quota')
                next_check, next_ping = time.monotonic(), 0
                while True:
                    if self.server.draining or lease.get('cancelled'): raise ConnectionError()
                    now = time.monotonic()
                    if now >= next_ping:
                        self.wfile.write(b'event: ping\ndata: {"type":"ping"}\n\n'); self.wfile.flush()
                        lease['progress'] = now
                        next_ping = now + 10
                    if quota['state'] == 'quota_wait' and now >= next_check:
                        quota = capacity(self.server.accounts(since=now), request.get('model', ''), int(time.time() * 1000))
                        delay = min(20, max(.25, (quota['nextResetAt'] - quota['checkedAt']) / 1000)) if quota['nextResetAt'] else 20
                        next_check = now + delay
                    if quota['state'] != 'quota_wait' and self.server.readmit(lease): break
                    self.server.monitor_stop.wait(.25)
                if tracked:
                    with self.server.lock:
                        self.server.session(session_id).pop('quotaWaiting', None)
                        self.server.save()
                if lease.get('cancelled') or self.server.draining: raise ConnectionError()
                if context: context['startedAt'] = time.time()
                conn.connect(); lease['upstream'] = conn.sock
                conn.request(self.command, self.path, body, headers)
                response = conn.getresponse()
                lease['progress'] = time.monotonic()
                account = response.getheader('x-shunt-account')
                self.server.note_outcome(response.status, account)
            if committed and (response.status != 200 or 'text/event-stream' not in response.getheader('Content-Type', '')):
                raise ConnectionError()
            if not committed:
                self.send_response(response.status)
                for k, v in response.getheaders():
                    if k.lower() not in HOP:
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                committed = True
            if agent and response.status == 200:
                with self.server.lock: self.server.agents.served(agent, account)
            unsaved = False
            if main and response.status == 200 and session_id:
                with self.server.lock:
                    state = self.server.session(session_id)
                    actual = response.getheader("x-shunt-account")
                    state["serving"] = actual
                    if actual and state.get("routing", {}).get("account") != actual:
                        state["routing"].update(account=actual, reason="upstream failover")
                # Saved once the first bytes are relayed, never between the upstream's headers and those bytes; until then
                # the state file holds the reservation reserve() saved, which recovery marks interrupted.
                unsaved = True
            sse = "text/event-stream" in response.getheader("Content-Type", "") and response.status == 200
            pending, usage, transformations, complete, logged, served_model, relayed = b"", {}, [], False, False, None, False
            while chunk := response.read1(65536):
                lease['progress'] = time.monotonic()
                if not sse:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if unsaved:
                        with self.server.lock: self.server.save()
                        unsaved = False
                    continue
                pending += chunk
                # Hold an incomplete SSE frame so a transport error remains valid JSON.
                while match := re.search(br"\r?\n\r?\n", pending):
                    frame, pending = pending[:match.end()], pending[match.end():]
                    if len(frame) > 1024 * 1024: raise ValueError('SSE frame too large')
                    for line in frame.splitlines():
                        if not line.startswith(b"data: "):
                            continue
                        try: event = json.loads(line[6:])
                        except ValueError: continue
                        if not isinstance(event, dict): continue
                        if event.get('type') == 'error':
                            stream_error = True
                            self.server.journal.record('stream_error', account=account)
                        if event.get("type") == "message_start":
                            message = event.get("message", {})
                            usage.update(message.get("usage", {}))
                            transformations = message.get("input_transformations", [])
                            if isinstance(message.get("model"), str): served_model = message["model"]
                        if event.get("type") == "message_delta":
                            usage.update(event.get("usage", {}))
                            transformations += event.get("input_transformations", [])
                        if event.get("type") == "message_stop": complete = True
                    self.wfile.write(frame)
                    self.wfile.flush()
                    relayed = True
                    if complete and not stream_error and session_id and not logged and path == '/v1/messages':
                        logged = True
                        self.server.record_usage(ledger_line(int(time.time() * 1000), session_id, project, cls, served_model or request.get('model'), account, usage, waited=waited, short_label=short))
                    if main and complete and not stream_error and session_id:
                        self.server.served(session_id, account, usage, transformations, context)
                        main = False
                    if complete or stream_error: break
                if len(pending) > 1024 * 1024: raise ValueError('SSE frame too large')
                # Terminal events release the slot even if upstream leaves its socket open.
                if complete or stream_error: break
                if unsaved and relayed:
                    with self.server.lock: self.server.save()
                    unsaved = False
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            if not lease.get('cancelled'):
                self.server.journal.record('stream_interrupted' if committed else 'upstream_unavailable', account=account)
            # A cancelled request's client socket is being shut down by the monitor; a late 502 would
            # race that shutdown and reach the client whole or cut off, so cancellation stays a bare close.
            if not committed and not lease.get('cancelled'):
                try: self.answer(502, {"type":"error", "error":{"type":"api_error", "message":"Upstream unavailable; retry shortly"}})
                except OSError: pass
        finally:
            if committed and sse and not complete and not stream_error and not lease.get('cancelled'):
                # Native owns retries; never replay a partial response or synthesize success.
                error = {'type':'error', 'error':{'type':'api_error', 'message':'Upstream response interrupted before completion; retry this request'}}
                try:
                    self.wfile.write(b'event: error\ndata: ' + json.dumps(error).encode() + b'\n\n')
                    self.wfile.flush()
                except OSError: pass
            if lease.get('cancelled'): self.server.journal.record(lease['cancelled'], account=account)
            elif tracked and not complete: self.server.journal.record('stream_interrupted', account=account)
            if tracked:
                with self.server.lock:
                    state = self.server.session(session_id)
                    state["inFlight"] = max(0, int(state.get("inFlight", 1)) - 1)
                    if not state["inFlight"]:
                        state.pop("inFlight", None)
                        state.pop("serving", None)
                        state.pop("reserved", None)
                        state.pop("quotaWaiting", None)
                    if not complete or stream_error or lease.get('cancelled'): state["interrupted"] = True
                    self.server.save()
            if response is not None: response.close()
            conn.close()
            self.close_connection = True
