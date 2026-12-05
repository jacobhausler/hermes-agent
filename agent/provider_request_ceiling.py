"""Reserve a request permit before sending on a supported provider transport."""
from threading import Lock

REASON = 'provider_request_ceiling_exceeded'


class ProviderRequestCeilingReached(RuntimeError):
    pass


class ProviderRequestCeiling:
    def __init__(self, limit: int):
        if type(limit) is not int or limit < 0:
            raise ValueError('provider request ceiling must be a nonnegative integer')
        self.limit = limit
        self._lock = Lock()
        self._issued = 0
        self._denied_at = None
        self._failure_reason = None

    def reserve(self, site: str) -> None:
        with self._lock:
            if self._issued == self.limit:
                if self._denied_at is None:
                    self._denied_at = site
                    self._failure_reason = REASON
                raise ProviderRequestCeilingReached(REASON)
            self._issued += 1

    def refuse_route(self):
        with self._lock:
            if self._failure_reason is None:
                self._failure_reason = UNSUPPORTED
                self._denied_at = 'unsupported_route'
            reason = self._failure_reason
        raise ProviderRequestCeilingReached(reason)

    @property
    def failure_reason(self):
        with self._lock:
            return self._failure_reason

    @property
    def denied(self) -> bool:
        with self._lock:
            return self._denied_at is not None

    @property
    def issued(self) -> int:
        with self._lock:
            return self._issued


def reserve(agent, site: str) -> None:
    ceiling = getattr(agent, '_provider_request_ceiling', None)
    if ceiling is not None:
        ceiling.reserve(site)


UNSUPPORTED = 'provider_request_ceiling_unsupported_route'


def require_supported_route(agent, *, moa=False):
    ceiling = getattr(agent, '_provider_request_ceiling', None)
    if ceiling is None:
        return
    from urllib.parse import urlsplit
    provider = str(agent.provider or '').lower()
    endpoint = urlsplit(str(agent.base_url or ''))
    if (moa or agent.api_mode != 'chat_completions'
            or not (provider == 'custom' or provider.startswith('custom:'))
            or endpoint.scheme not in ('http', 'https') or not endpoint.hostname):
        ceiling.refuse_route()
