"""Evaluate flags from a short-lived cache, with a bounded outage fallback."""
import json
from dataclasses import dataclass
from http.client import HTTPException
from threading import Lock
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flags import DEFAULT_PROJECT, ENVIRONMENTS, KEY, Flag


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class Decision:
    enabled: bool
    source: str
    revision: int | None


class Client:
    def __init__(self, base_url, *, project=DEFAULT_PROJECT, sdk_key='', ttl=2, stale_for=60, timeout=0.5, retry_interval=1,
                 clock=monotonic, fetch=None):
        if not 0 <= ttl <= stale_for or timeout <= 0 or retry_interval < 0:
            raise ValueError('Invalid SDK cache or timeout settings')
        self.base_url = base_url.rstrip('/')
        self.project = project
        self.sdk_key = sdk_key
        self.opener = build_opener(NoRedirects())
        self.ttl = ttl
        self.stale_for = stale_for
        self.timeout = timeout
        self.clock = clock
        self.fetch = fetch if fetch is not None else self._fetch
        self.cache = {}
        self.retry_interval = retry_interval
        self.retry_at = {}
        self.lock = Lock()

    def _fetch(self, environment, key):
        project, name = quote(self.project, safe=''), quote(key, safe='')
        request = Request(f'{self.base_url}/sdk/projects/{project}/environments/{environment}/flags/{name}',
                          headers={'Authorization': f'Bearer {self.sdk_key}'})
        with self.opener.open(request, timeout=self.timeout) as response:
            return json.loads(response.read(8192))

    def fallback(self, cached, subject):
        if cached is not None and self.clock() - cached[1] <= self.stale_for:
            return Decision(cached[0].enabled(subject), 'stale-cache', cached[0].revision)
        return Decision(False, 'default', None)

    def evaluate(self, environment: str, subject: str, *, key: str = KEY) -> Decision:
        if environment not in ENVIRONMENTS:
            raise ValueError('Unknown environment')
        with self.lock:
            scope = (self.project, environment, key)
            cached = self.cache.get(scope)
            if cached is not None and self.clock() - cached[1] < self.ttl:
                return Decision(cached[0].enabled(subject), 'fresh-cache', cached[0].revision)
            if self.clock() < self.retry_at.get(scope, 0):
                return self.fallback(cached, subject)
            try:
                data = self.fetch(environment, key)
                testers = data.get('testers', [])
                if not isinstance(testers, list) or not all(isinstance(item, str) for item in testers):
                    raise ValueError('Invalid test cohort')
                flag = Flag(data['environment'], data['key'], data['rollout'], data['revision'], tuple(testers), data['project'])
                if (flag.project != self.project or flag.environment != environment or flag.key != key or type(flag.rollout) is not int
                        or not 0 <= flag.rollout <= 100 or type(flag.revision) is not int or flag.revision < 1):
                    raise ValueError('Invalid flag snapshot')
            except HTTPError as error:
                with error:
                    if 400 <= error.code < 500 and error.code not in {408, 429}:
                        if error.code in {401, 403}:
                            self.cache.clear()
                        else:
                            self.cache.pop(scope, None)
                        cached = None
                self.retry_at[scope] = self.clock() + self.retry_interval
                return self.fallback(cached, subject)
            except (OSError, URLError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
                self.retry_at[scope] = self.clock() + self.retry_interval
                return self.fallback(cached, subject)
            self.retry_at.pop(scope, None)
            self.cache[scope] = (flag, self.clock())
            return Decision(flag.enabled(subject), 'live', flag.revision)
