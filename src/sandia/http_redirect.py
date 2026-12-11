import re
import threading

import uvicorn

_HOST = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])$")


def make_redirect_app(https_port: int):
    """ASGI app that sends every plain-HTTP request to the same path on HTTPS."""

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        host = dict(scope["headers"]).get(b"host", b"").decode("latin1")
        if host.startswith("["):
            host = host[: host.find("]") + 1]
        else:
            host = host.split(":", 1)[0]
        if not _HOST.match(host):
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"Bad Host header\n"})
            return
        port = "" if https_port == 443 else f":{https_port}"
        target = scope["raw_path"].decode("latin1") or "/"
        if scope["query_string"]:
            target += "?" + scope["query_string"].decode("latin1")
        location = f"https://{host}{port}{target}".encode("latin1")
        await send({"type": "http.response.start", "status": 308, "headers": [(b"location", location), (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    return app


def start_redirect_server(host: str, http_port: int, https_port: int) -> None:
    """Run the redirect listener in a background thread. If the port is taken,
    uvicorn logs the bind error and only the redirect is lost."""
    config = uvicorn.Config(make_redirect_app(https_port), host=host, port=http_port, log_level="warning")
    threading.Thread(target=uvicorn.Server(config).run, name="http-redirect", daemon=True).start()
