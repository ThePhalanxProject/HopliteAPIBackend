"""One wall-clock budget and factual native-agent call accounting per price job."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from threading import Lock
from time import monotonic
import re

PRICE_SEARCH_SECONDS = 150
_context = ContextVar('pilot_price_agent_context', default=None)


class PriceSearchDeadlineExceeded(TimeoutError):
    pass


class AgentCallAudit:
    def __init__(self):
        self.lock = Lock()
        self.calls = []

    def start(self, phase, prompt_chars):
        entry = {'phase': phase, 'started_at': datetime.now(timezone.utc).isoformat(),
                 'prompt_characters': prompt_chars, 'outcome': 'running', 'usage_reported': False,
                 '_started': monotonic()}
        with self.lock:
            self.calls.append(entry)
        return entry

    def finish(self, entry, response, data):
        with self.lock:
            entry['elapsed_seconds'] = round(monotonic() - entry['_started'], 3)
            status = getattr(response, 'status_code', None)
            if isinstance(status, int):
                entry['http_status'] = status
            entry['outcome'] = 'response_received' if isinstance(status, int) else 'no_response'
            if isinstance(data, dict):
                request_id = data.get('response_id') or data.get('id')
                if isinstance(request_id, str) and re.fullmatch(r'[0-9a-fA-F-]{36}', request_id):
                    entry['request_id'] = request_id
                usage = data.get('usage')
                if isinstance(usage, dict):
                    fields = ('prompt_tokens', 'completion_tokens', 'input_tokens', 'output_tokens', 'total_tokens')
                    actual = {k: usage[k] for k in fields if isinstance(usage.get(k), int)
                              and not isinstance(usage[k], bool) and 0 <= usage[k] <= 10**12}
                    if actual:
                        entry.update(usage_reported=True, usage=actual)

    def snapshot(self):
        with self.lock:
            return [{**{k: v for k, v in call.items() if not k.startswith('_')},
                     'elapsed_seconds': call.get('elapsed_seconds', round(monotonic() - call['_started'], 3))}
                    for call in self.calls]


@contextmanager
def price_agent_budget(deadline, phase, audit):
    token = _context.set((deadline, phase, audit))
    try:
        yield
    finally:
        _context.reset(token)


def agent_request_timeout(default_read):
    context = _context.get()
    if context is None:
        return (5, default_read)
    remaining = context[0] - monotonic()
    if remaining <= 0.1:
        raise PriceSearchDeadlineExceeded('Price search deadline reached')
    connect = min(5, remaining / 2)
    return (connect, max(0.05, min(default_read, remaining - connect)))


def start_agent_call(prompt):
    context = _context.get()
    return (context[2], context[2].start(context[1], len(prompt))) if context else None


def finish_agent_call(handle, response, data):
    if handle is not None:
        handle[0].finish(handle[1], response, data)


def current_price_agent_budget():
    """Share the enclosing deadline and audit with bounded retailer workers."""
    return _context.get()
