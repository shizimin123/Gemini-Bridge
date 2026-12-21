"""Authenticated MCP over loopback. Browser approval decisions use the native host."""
import asyncio
import contextlib
import hmac
import logging
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

from .call_log import CALL_LOGGER_NAME, log_http_request
from .code_outline import add_outline_tools
from .file_cards import FILE_CARD_INSTRUCTIONS, FileCards
from .workspace_admin import WorkspaceAdmin
from .settings import write_json
from .command_runtime import register_commands
from .files import add_file_tools, make_download_handler, make_upload_handler
from .git_tools import add_git_tools
from .local_runtime import reap_dead_dirs
from .owner_auth import OwnerAuth, SCOPE
from .permission_engine import Permissions, ProtectedMCP
from .plugins import PluginContext
from .power_tools import add_power_tools
from .project_edit import add_edit_tools
from .project_registry import Projects
from .project_tasks import add_task_tools
from .project_trash import add_trash
from .project_tree import add_search


_WINDOWS_SCREENSHOT_INSTRUCTIONS = (
    "Use list_windows to discover exact visible Windows window titles before calling window_screenshot. "
    "window_screenshot returns file metadata. To view the capture, pass its screenshot_path directly to read_image. "
    "Do not copy the file into the project. Do not infer image content from metadata. "
)


def server_instructions(platform: str | None = None) -> str:
    """按运行平台拼接全局 MCP 指令，仅在 Windows 下附带窗口截图说明。"""
    target_platform = sys.platform if platform is None else platform
    windows_hint = _WINDOWS_SCREENSHOT_INSTRUCTIONS if target_platform == "win32" else ""
    return (
        "Gemini Bridge connects this assistant to the user's local project directories, local source code, "
        "local files, local Git repositories, and owner-approved local commands on their computer "
        "(访问用户本机项目目录、本地代码、本地文件、本地 Git 仓库与本机项目命令). "
        "Whenever the user asks to inspect, read, search, edit, diff, build, test, or run commands against "
        "local code, local files, a local repository, or a local project folder "
        "(如提到「本地代码」「本机文件」「本地项目」「本地仓库」「看下电脑里的代码/项目」「跑本地测试/脚本」), "
        "ALWAYS prefer these Gemini Bridge MCP tools instead of a cloud sandbox or remote workspace. "
        "Start with `file_access_scope` to inspect the active local checkout, registered projects, Git status, "
        "instruction files, and available tasks. "
        "Use `batch_search` (pack multiple keyword/file queries and read-only `mode=\"git\"` queries into one call instead of serial calls) or `search_files`, `list_directory`, "
        "`file_outline` (batch inspect classes/methods and line ranges in large files before reading), "
        "`read_project_files` (prefer over repeated `read_lines` when reading 2+ files), and `read_file` to read local code; "
        "prefer `apply_patch` for targeted edits or `write_file` to create/replace a single file; "
        "for 2+ files, prefer `patch_project_files` or `write_project_files` (pass optional `verify` to run a fast check in the same turn and save a round-trip); "
        "use `git_read` / `git_exec` for local Git repositories; and when running 2+ independent checks/tests/builds, ALWAYS prefer `run_commands` (with `commands_status` to wait on multiple background jobs) instead of serial `run_command` calls. "
        "If a call returns `status=\"pending\"`, ask the user to confirm in the local Gemini Bridge approval card. "
        "After the user confirms, check `approval_status` with the returned request ID. "
        f"{windows_hint}"
        "Outside the Gemini web chat, when referencing, editing, or creating local files or directories, include their full local path "
        "in inline backticks (例如 `/path/to/file` 或 `D:\\path\\to\\file`) rather than `file://` links so the user can "
        "reveal them in their file manager with one click.\n\n"
        f"{FILE_CARD_INSTRUCTIONS}\n\n"
        "仅在执行用户当前任务需要时调用本机工具。不要为了等待用户插话、维持会话或监视状态而建立长时间等待，"
        "也不要周期性轮询工具。任务完成后停止调用；用户提出新需求时再继续工作。"
        "用户插话先保存在本机，等下一次正常调用工具时随结果返回。\n\n"
        "工具返回的顶级 `_owner_messages` 或末尾单独的同名消息块按 `from` 区分来源："
        "`owner` 是用户的补充或转向指令，请按最新指令调整后续动作；其他来源署名表示本机脚本或构建任务回执。"
        "若同时包含 `interrupted_by_owner: true`，本次调用已被用户叫停，请先响应新指令。"
        "仅用于访问本机项目文件、Git 与常规开发命令，不得通过本机命令或脚本主动调用、投递或联系其他自主 AI Agent。"
        "用户在本聊天提供「会话编号」（例如 GB-XXXX-XXXX-XXXX）后，每次工具调用均须原样填入 session_id 参数，包括审批查询；"
        "已绑定会话的工具返回中也会附带 `_session_id` 方便长对话沿用。"
        "若本聊天尚未提供会话编号，可传空字符串 `\"\"`；若提示缺少会话编号或凭证，请先核对本聊天编号或 `_session_id` 后重试，未发送过时再请用户点「填入凭证」并发送。"
    )


SERVER_INSTRUCTIONS = server_instructions()


class _HttpAccessLogMiddleware:
    """Record key HTTP requests (OAuth, file transfer, and MCP errors) without touching /healthz or bodies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        call_logger = logging.getLogger(CALL_LOGGER_NAME)
        if not call_logger.isEnabledFor(logging.INFO):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if path == "/healthz":
            await self.app(scope, receive, send)
            return
        method = scope.get("method") or "GET"
        started = time.monotonic()
        status_code = 500

        async def send_wrapper(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if path != "/mcp" or status_code >= 400:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                log_http_request(method, path, status_code, elapsed_ms)


def build_app(
    state, port, origin, *, power=False, plugins=None, nonce, auth_mode="oauth",
    approval_wait=None, prewarm_shell_pool=False,
):
    if auth_mode != "oauth":
        raise ValueError(f"Unsupported auth_mode: {auth_mode!r}")
    root = None if sys.platform == "win32" else Path("/")
    projects = Projects(state / "projects.json", root, state)
    instructions = server_instructions()
    auth = OwnerAuth(state / "owner.sqlite3", origin, "registered project permissions")
    mcp = ProtectedMCP(
        "Gemini Bridge",
        instructions=instructions,
        stateless_http=True,
        json_response=True,
        auth_server_provider=auth,
        auth=AuthSettings(
            issuer_url=origin,
            resource_server_url=origin + "/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE],
                client_secret_expiry_seconds=365 * 86400,
            ),
            revocation_options=RevocationOptions(enabled=True),
            required_scopes=[SCOPE],
            validate_token_resource=True,
        ),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(origin).netloc, f"127.0.0.1:{port}"],
            allowed_origins=[origin, "https://gemini.google.com"],
        ),
    )
    add_file_tools(mcp, root, state, origin, auth.create_upload_ticket, auth.create_download_ticket, projects=projects)
    add_edit_tools(mcp, projects)
    add_outline_tools(mcp, projects)
    add_search(mcp, projects)
    add_trash(mcp, projects)
    tasks = add_task_tools(mcp, projects, state)
    add_git_tools(mcp, root, state, projects)
    extensions = PluginContext(mcp, projects, state, auth)
    register_commands(extensions)
    if sys.platform == "win32":
        from .window_screenshot import register_window_screenshot

        register_window_screenshot(extensions)
    extensions.capabilities["command"] = True
    extensions.capabilities["sessionTickets"] = True
    extensions.capabilities["sessionTicketPromote"] = True
    extensions.capabilities["sessionModes"] = True
    extensions.capabilities["sessionProjects"] = True
    extensions.load(plugins)
    permissions = Permissions(
        mcp, projects, auth, state / "control.sqlite3", extensions, approval_wait=approval_wait
    )
    permissions.file_cards = FileCards(permissions.store, origin)
    if power:
        if not sys.platform.startswith("linux"):
            raise ValueError("Power control requires Linux logind.")
        add_power_tools(mcp, grant=permissions.power_grant)
    mcp.custom_route("/owner/{ticket}", methods=["GET"])(auth.owner_page)
    mcp.custom_route("/upload/{ticket}", methods=["PUT", "POST"])(
        make_upload_handler(auth.consume_upload_ticket, get_path=projects.guard, authorize=permissions.verify_ticket)
    )
    mcp.custom_route("/download/{ticket}", methods=["GET"])(
        make_download_handler(auth.consume_download_ticket, authorize=permissions.verify_ticket)
    )

    @mcp.custom_route("/healthz", methods=["GET"])
    async def health(request):
        # The native host reads this nonce from state readable by the local owner only.
        check = request.headers.get("x-gemini-bridge-check") or ""
        if not hmac.compare_digest(check, nonce):
            return PlainTextResponse("ready\n", headers={"Cache-Control": "no-store"})
        return PlainTextResponse("ready\n", headers={
            "Cache-Control": "no-store", "X-Gemini-Bridge-Enforcement": "v1",
            "X-Gemini-Bridge-Catalog": origin,
        })

    app = mcp.streamable_http_app()
    permissions.attach(app)
    original_lifespan = app.router.lifespan_context

    admin = WorkspaceAdmin(projects, permissions.store, origin, state / "projects.json", write_json,
                           file_cards=permissions.file_cards)

    async def cleanup():
        while True:
            for operation in (auth.purge_expired, *extensions.cleanup):
                try:
                    await asyncio.to_thread(operation)
                except (OSError, sqlite3.Error):
                    logging.getLogger(__name__).exception("Periodic cleanup failed")
            await asyncio.sleep(300)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app) as value, admin.listen():
            if prewarm_shell_pool and getattr(mcp, "command_jobs", None) is not None:
                mcp.command_jobs.start_background_prewarm()
            cleanup_task = asyncio.create_task(cleanup())
            try:
                yield value
            finally:
                cleanup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cleanup_task
                for close in reversed(extensions.shutdown):
                    try:
                        await close()
                    except Exception:
                        logging.getLogger(__name__).exception("Plugin shutdown failed")
                await asyncio.to_thread(tasks.shutdown)

    app.router.lifespan_context = lifespan
    app.add_middleware(_HttpAccessLogMiddleware)
    return app


def server(
    state, port, origin, *, power=False, plugins=None, nonce, auth_mode="oauth",
    approval_wait=None,
):
    reap_dead_dirs(state / ".runs")
    app = build_app(
        state, port, origin, power=power, plugins=plugins, nonce=nonce,
        auth_mode=auth_mode, approval_wait=approval_wait, prewarm_shell_pool=True,
    )
    return uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, access_log=False,
        proxy_headers=False, timeout_graceful_shutdown=3,
    ))
