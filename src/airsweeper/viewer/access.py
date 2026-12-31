"""Check viewer grants and count expensive requests before reading bodies or opening streams."""

from math import ceil
from time import monotonic

from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket

from airsweeper.viewer import api
from airsweeper.viewer.auth import Action, Policy, Role, permits
from airsweeper.viewer.errors import Problem
from airsweeper.web.app import _same_machine


def _token(headers: Headers) -> str | None:
    # A cookie mapping would silently choose one of several cookies of the same name.
    cookies = []
    for line in headers.getlist("cookie"):
        for part in line.split(";"):
            name, _, value = part.strip().partition("=")
            if name.strip() == "viewer_token":
                cookies.append(value)
    auth = headers.getlist("authorization")
    if len(auth) + len(cookies) != 1:
        return None
    if cookies:
        return cookies[0]
    scheme, _, token = auth[0].partition(" ")
    return token if scheme.lower() == "bearer" else None


def _grant(request: Request, policy: Policy | None) -> tuple[Role | None, str]:
    peer = request.client.host if request.client else ""
    if policy is None:
        return Role.OWNER, peer
    if policy.identity_header:
        values = request.headers.getlist(policy.identity_header)
        if len(values) != 1:
            return None, ""
        return policy.role(peer, identity=values[0]), values[0]
    return policy.role(peer, token=_token(request.headers)), peer


def _group(path: str) -> str:
    match path.split("/"):
        case ["live" | "pictures" | "redecode" as group, *_]:
            return group
        case ["operations", "decoders"]:
            return "decoder_inventory"
        case ["rules" | "alerts" as group, "preview"]:
            return group
        case ["meaning", "query"]:
            return "meaning"
        case ["recordings", _, "read-clip"]:
            return "redecode"
        case ["items", _, "conversation", "audio"] | ["listening", _, "benchmark"]:
            return "audio"
        case ["listening", _, _, "audio", _] | ["items", _, "audio", *_]:
            return "audio"
    return ""


def _action(method: str, group: str) -> Action:
    if group == "live":
        return Action.LIVE
    if group == "meaning":
        return Action.EMBED
    if group == "decoder_inventory" or method not in ("GET", "HEAD"):
        return Action.WRITE
    return Action.PLAY if group == "audio" else Action.BROWSE


class Access:
    """One fixed minute per client and group, on the viewer's single event loop."""

    def __init__(
        self,
        app: ASGIApp,
        policy: Policy | None,
        limits: dict[str, int],
        *,
        mcp_enabled: bool = False,
        live_streams: bool = False,
    ) -> None:
        self.live_streams = live_streams
        self.app = app
        self.mcp_enabled = mcp_enabled
        self.policy = policy
        self.limits = limits
        self.windows: dict[tuple[str, str], tuple[float, int]] = {}

    def _retry(self, client: str, group: str) -> int:
        limit = self.limits.get(group)
        if limit is None:
            return 0
        now = monotonic()
        # Insertion order is expiry order. Never evict an unexpired client's count.
        while self.windows:
            oldest = next(iter(self.windows))
            end, _ = self.windows[oldest]
            if end > now:
                break
            del self.windows[oldest]
        key = client, group
        if key not in self.windows and len(self.windows) >= 8192:
            return ceil(self.windows[next(iter(self.windows))][0] - now)
        end, count = self.windows.get(key, (now + 60, 0))
        if count >= limit:
            return ceil(end - now)
        self.windows[key] = end, count + 1
        return 0

    def _check(self, request: Request) -> Response | None:
        path = request.scope["path"].removeprefix(request.scope.get("root_path", ""))
        if path == "/healthz" and request.method in ("GET", "HEAD"):
            return None  # The container liveness probe carries no secrets.
        # Only the exact read-only transport may use POST for a browse operation.
        mcp = request.scope["path"] == "/mcp"
        if mcp:
            if not self.mcp_enabled:
                return Problem("not_found", "There is nothing at this address.", 404).reply()
            if self.policy and self.policy.identity_header:
                # MCP requires a direct peer, so never trust a proxy identity here.
                return Problem("direct_only", "MCP is unavailable with proxy access.", 403).reply()
        role, client = _grant(request, self.policy)
        if role is None:
            reply = Problem("unauthenticated", "Sign in to use the viewer.", 401).reply()
            if self.policy and not self.policy.identity_header:
                reply.headers["WWW-Authenticate"] = "Bearer"
            return reply
        prefix = api.PREFIX + "/"
        group = _group(path[len(prefix) :]) if path.startswith(prefix) else ""
        action = (
            Action.BROWSE if mcp and request.method == "POST" else _action(request.method, group)
        )
        if not permits(role, action):
            return Problem("owner_required", "Only the owner can do that.", 403).reply()
        if seconds := self._retry(client, group):
            reply = Problem("rate_limited", "Try again later.", 429, retry=True).reply()
            reply.headers["Retry-After"] = str(seconds)
            return reply
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            # A handshake is a read, but not a public one. Share the HTTP grant and quota.
            request = Request({**scope, "type": "http", "method": "GET"})
            headers = request.headers
            scheme = "https" if scope.get("scheme") == "wss" else "http"
            if (
                not self.live_streams
                or not request.url.path.startswith(api.PREFIX + "/live/radios/")
                or len(headers.getlist("host")) != 1
                or not _same_machine(request)
                or headers.getlist("origin") != [f"{scheme}://{headers['host']}"]
                or self._check(request) is not None
            ):
                await WebSocket(scope, receive, send).close()
                return
        if scope["type"] == "http" and (reply := self._check(Request(scope))):
            await reply(scope, receive, send)
            return
        await self.app(scope, receive, send)
