"""Launch the local browser interface only after its own server is listening."""

import threading
import webbrowser

import uvicorn
from starlette.responses import PlainTextResponse

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class LocalOrigin:
    """Reject nonlocal Host headers and browser requests from other origins."""

    def __init__(self, app, local: bool):
        self.app = app
        self.local = local

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = scope["headers"]
            hosts = [v.decode("latin1").lower() for k, v in headers if k == b"host"]
            origins = [v.decode("latin1").lower() for k, v in headers if k == b"origin"]
            server = scope.get("server")
            port = server[1] if server else None
            allowed = {"localhost", "127.0.0.1", "[::1]"}
            if port:
                allowed = {f"{host}:{port}" for host in allowed} | (allowed if port == 80 else set())
            if (len(hosts) != 1 or (self.local and hosts[0] not in allowed)
                    or (origins and origins != [f"{scope['scheme']}://{hosts[0]}"])):
                await PlainTextResponse("Unexpected host or origin", status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


class BrowserServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if not self.started or self.should_exit:
            return
        host = self.config.host
        if ":" in host:
            host = f"[{host}]"
        port = self.servers[0].sockets[0].getsockname()[1]
        threading.Thread(target=webbrowser.open, args=(f"http://{host}:{port}",), daemon=True).start()
