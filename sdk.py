"""Evaluate flags from a short-lived cache, with a bounded outage fallback."""
import json
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.error import URLError
from urllib.request import urlopen

from flags import ENVIRONMENTS, KEY, Flag


@dataclass(frozen=True)
class Decision:
    enabled: bool
    source: str
    revision: int | None


class Client:
    def __init__(self, base_url, *, ttl=2, stale_for=60, timeout=0.5, clock=monotonic, fetch=None):
        if not 0 <= ttl <= stale_for or timeout <= 0:
            raise ValueError('Require 0 <= ttl <= stale_for and a positive timeout')
        self.base_url = base_url.rstrip('/')
        self.ttl = ttl
        self.stale_for = stale_for
        self.timeout = timeout
        self.clock = clock
        self.fetch = fetch if fetch is not None else self._fetch
        self.cache = {}
        self.lock = Lock()

    def _fetch(self, environment):
        with urlopen(f'{self.base_url}/api/{environment}/flag', timeout=self.timeout) as response:
            return json.loads(response.read(4096))

    def evaluate(self, environment: str, subject: str) -> Decision:
        if environment not in ENVIRONMENTS:
            raise ValueError('Unknown environment')
        with self.lock:
            cached = self.cache.get(environment)
            if cached is not None and self.clock() - cached[1] < self.ttl:
                return Decision(cached[0].enabled(subject), 'fresh-cache', cached[0].revision)
            try:
                data = self.fetch(environment)
                flag = Flag(data['environment'], data['key'], data['rollout'], data['revision'])
                if (flag.environment != environment or flag.key != KEY or type(flag.rollout) is not int
                        or not 0 <= flag.rollout <= 100 or type(flag.revision) is not int or flag.revision < 1):
                    raise ValueError('Invalid flag snapshot')
            except (OSError, URLError, HTTPException, ValueError, KeyError, TypeError):
                if cached is not None and self.clock() - cached[1] <= self.stale_for:
                    return Decision(cached[0].enabled(subject), 'stale-cache', cached[0].revision)
                return Decision(False, 'default', None)
            self.cache[environment] = (flag, self.clock())
            return Decision(flag.enabled(subject), 'live', flag.revision)
