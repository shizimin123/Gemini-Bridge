"""Deliver authenticated command cancellation across stateless MCP requests."""
import json

import anyio
from mcp import types
from mcp.server.auth.middleware.auth_context import get_access_token

MAX_NOTIFICATION = 8192


class CommandCancellation:
    def __init__(self):
        self.calls = {}

    async def track(self, connection, request_id, execute):
        key = (connection, request_id)
        if key in self.calls:
            raise ValueError("A command with this request ID is already running on this connection.")
        with anyio.CancelScope() as job:
            self.calls[key] = job
            try:
                return await execute()
            finally:
                self.calls.pop(key, None)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text="Command request cancelled.")],
            isError=True,
        )

    def install(self, app, path):
        route = next(route for route in app.routes if getattr(route, "path", None) == path)
        original = route.app

        async def endpoint(scope, receive, send):
            token = get_access_token()
            subject = token.subject if token is not None else None
            if scope.get("method") != "POST" or not subject or not self.calls:
                return await original(scope, receive, send)
            body = bytearray()
            complete = False

            async def observe_receive():
                nonlocal body, complete
                message = await receive()
                if body is not None and message["type"] == "http.request":
                    data = message.get("body", b"")
                    if len(body) + len(data) > MAX_NOTIFICATION:
                        body = None
                    else:
                        body.extend(data)
                        complete = not message.get("more_body", False)
                return message

            async def observe_send(message):
                # The original endpoint handles authentication, transport headers and validation.
                if (message["type"] == "http.response.start" and message["status"] == 202
                    and body is not None and complete):
                    self.cancel_notification(subject, body)
                await send(message)

            return await original(scope, observe_receive, observe_send)

        route.app = endpoint

    def cancel_notification(self, connection, body):
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return
        if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
            or payload.get("method") != "notifications/cancelled" or "id" in payload):
            return
        params = payload.get("params")
        request_id = params.get("requestId") if isinstance(params, dict) else None
        if type(request_id) not in (str, int):
            return
        running = self.calls.get((connection, request_id))
        if running is not None:
            running.cancel()
