"""
Write tools for reMarkable tablet via cloud, SSH, or USB web interface.

The local-directory transport is always read-only and never registers these tools.

These tools are enabled by default. Disable them (expose a read-only server) via:
- CLI flag: remarkable-mcp --read-only  (works in any transport)
- Environment variable: REMARKABLE_READ_ONLY=1

The legacy --write flag and REMARKABLE_ENABLE_WRITE variable are still accepted
for backward compatibility but are now no-ops (write is the default). --write and
--read-only are mutually exclusive.

Write support by transport:
- Cloud mode: upload, mkdir, move, rename, delete (-> trash), author (all methods)
- SSH mode:   upload, mkdir, move, rename, delete, author (all methods)
- USB web mode: upload only (via POST /upload endpoint)

Inspired by PR #70 from @McSchnizzle. SSH operations use the tablet filesystem,
USB uses the web upload endpoint, and cloud uses the sync v3/v4 blob protocol —
no external Go binary required.
"""

import asyncio
import json
import logging
import os
import shlex
import socket
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Annotated, Optional

from mcp.server.mcpserver import Context, Elicit, ElicitationResult, Resolve
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from remarkable_mcp.api import (
    get_item_path,
    get_items_by_id,
    get_rmapi,
    is_cloud_fallback_active,
)
from remarkable_mcp.capabilities import client_supports_elicitation
from remarkable_mcp.responses import make_error, make_response
from remarkable_mcp.ssh import XOCHITL_PATH, Document, SSHClient
from remarkable_mcp.ssh_reliability import (
    SSHExecutionUnknownError,
    SSHPreExecutionError,
    SSHReliabilityError,
)

logger = logging.getLogger(__name__)
_write_context = threading.local()

# Tool annotations for write operations
WRITE_ANNOTATIONS = ToolAnnotations(read_only_hint=False)
UPLOAD_ANNOTATIONS = WRITE_ANNOTATIONS
MKDIR_ANNOTATIONS = WRITE_ANNOTATIONS
MOVE_ANNOTATIONS = WRITE_ANNOTATIONS
RENAME_ANNOTATIONS = WRITE_ANNOTATIONS
DELETE_ANNOTATIONS = ToolAnnotations(read_only_hint=False, destructive_hint=True)


def read_only_enabled() -> bool:
    """Check if read-only mode is enabled via the --read-only flag / env var."""
    return os.environ.get("REMARKABLE_READ_ONLY", "").lower() in (
        "1",
        "true",
        "yes",
    )


def write_enabled() -> bool:
    """Write tools are enabled by default; disabled only in read-only mode.

    The local-directory transport is unconditionally read-only: the directory
    is the desktop app's private sync cache, and writing to it directly would
    bypass sync and could corrupt the app's state.
    """
    if _is_local_dir_mode():
        return False
    return not read_only_enabled()


def _require_write_transport() -> Optional[str]:
    """Return an error string if writes are disabled, else None.

    Upload works in the three write-capable transports (cloud, SSH, USB web).
    Write tools are not registered in read-only or local-directory mode, so this
    is mostly a defensive check that returns a clear error if writes are somehow
    disabled.
    """
    if not write_enabled():
        return make_error(
            error_type="write_disabled",
            message="Write operations are disabled (read-only mode)",
            suggestion=(
                "Write tools are enabled by default. Remove the --read-only flag "
                "(or unset REMARKABLE_READ_ONLY) and restart the server to enable "
                "upload, mkdir, move, rename, and delete."
            ),
        )
    return None


def _is_ssh_mode() -> bool:
    """Check if SSH transport is active.

    get_rmapi() prefers the local directory, then USB web, over SSH, so SSH is
    only active when neither of those is selected as well.
    """
    ssh_selected = os.environ.get("REMARKABLE_USE_SSH", "").lower() in (
        "1",
        "true",
        "yes",
    )
    return ssh_selected and not _is_usb_web_mode() and not _is_local_dir_mode()


def _is_usb_web_mode() -> bool:
    """Check if USB web transport is active."""
    return os.environ.get("REMARKABLE_USE_USB_WEB", "").lower() in (
        "1",
        "true",
        "yes",
    )


def _is_local_dir_mode() -> bool:
    """Check if the local-directory transport is active."""
    return os.environ.get("REMARKABLE_USE_LOCAL_DIR", "").lower() in (
        "1",
        "true",
        "yes",
    ) or bool(os.environ.get("REMARKABLE_LOCAL_DIR"))


def _is_cloud_mode() -> bool:
    """Check if cloud transport is active (the default when other modes are off)."""
    return not _is_ssh_mode() and not _is_usb_web_mode() and not _is_local_dir_mode()


def _require_managed_write_mode() -> Optional[str]:
    """Return an error string unless in a mode that supports folder operations.

    mkdir, move, rename and delete work in cloud and SSH modes. USB web only
    supports uploads, while local-directory mode is read-only.
    """
    if _is_cloud_mode() or _is_ssh_mode():
        return None
    return make_error(
        error_type="unsupported_in_usb_web",
        message="This operation isn't available in USB web mode",
        suggestion=(
            "mkdir, move, rename and delete work in cloud mode (the "
            "default) and SSH mode. USB web supports upload only.\n"
            "Run with: remarkable-mcp  (cloud)  or  remarkable-mcp --ssh"
        ),
    )


def _get_ssh_client():
    """Get the current API client (expected to be SSHClient in SSH mode)."""
    return get_rmapi()


def _write_metadata(ssh_client: SSHClient, doc_uuid: str, metadata: dict) -> None:
    """Write a metadata JSON file to the tablet."""
    content = json.dumps(metadata, indent=2)
    remote_path = f"{XOCHITL_PATH}/{doc_uuid}.metadata"
    ssh_client._ssh_command(f"cat > '{remote_path}' << 'REMARKABLE_EOF'\n{content}\nREMARKABLE_EOF")
    ssh_client.mark_operation_dirty()


def _write_content_file(ssh_client: SSHClient, doc_uuid: str, content_data: dict) -> None:
    """Write a .content JSON file to the tablet."""
    content = json.dumps(content_data, indent=2)
    remote_path = f"{XOCHITL_PATH}/{doc_uuid}.content"
    ssh_client._ssh_command(f"cat > '{remote_path}' << 'REMARKABLE_EOF'\n{content}\nREMARKABLE_EOF")
    ssh_client.mark_operation_dirty()


def _permanently_delete_ssh_entry(ssh_client: SSHClient, doc_uuid: str) -> None:
    """Remove one resolved UUID and all of its sidecar files from the tablet."""
    entry = shlex.quote(f"{XOCHITL_PATH}/{doc_uuid}")
    sidecar_prefix = shlex.quote(f"{XOCHITL_PATH}/{doc_uuid}.")
    ssh_client._ssh_command(f"rm -rf {entry} {sidecar_prefix}*")
    ssh_client.mark_operation_dirty()


def _upload_file_bytes(ssh_client: SSHClient, local_path: str, remote_path: str) -> None:
    """Upload a local file to the tablet via SSH stdin pipe."""
    ssh_client._upload_file(local_path, remote_path)
    ssh_client.mark_operation_dirty()


# Tunables for the post-restart readiness wait (see _restart_xochitl). All are
# overridable by env var so the wait can be tightened or relaxed per device
# without code changes.
_RESTART_READY_TIMEOUT = float(os.environ.get("REMARKABLE_RESTART_TIMEOUT", "60"))
_RESTART_POLL_INTERVAL = float(os.environ.get("REMARKABLE_RESTART_POLL_INTERVAL", "1"))
_RESTART_SETTLE_SECONDS = float(os.environ.get("REMARKABLE_RESTART_SETTLE", "3"))
_RESTART_WEB_PORT = 80
_RESTART_WEB_PROBE_TIMEOUT = 1.0


def _tcp_port_open(host: str, port: int, timeout: float) -> bool:
    """Return whether a fresh TCP connection reaches ``host:port``."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_xochitl_ready(
    ssh_client: SSHClient,
    expected_boot_id: str,
    require_web: bool,
    web_host: str,
) -> tuple[bool, str]:
    """Probe xochitl through a fresh SSH session and optional USB web socket."""
    try:
        boot_id = ssh_client.probe_fresh_session(
            "cat /proc/sys/kernel/random/boot_id",
            timeout=10,
        ).strip()
    except RuntimeError as exc:
        return False, f"fresh SSH boot-ID probe failed: {exc}"
    if boot_id != expected_boot_id:
        raise RuntimeError(
            "Tablet boot ID changed after the xochitl restart "
            f"({expected_boot_id} -> {boot_id or 'unknown'}). The firmware emergency "
            "target rebooted the device, commonly after xochitl start-limit-hit. "
            "Do not repeat writes; wake and unlock the tablet before recovery."
        )

    try:
        state = ssh_client.probe_fresh_session(
            "systemctl is-active xochitl",
            timeout=10,
        ).strip()
    except RuntimeError as exc:
        return False, f"xochitl status probe failed in a fresh SSH session: {exc}"
    if state != "active":
        return False, f"xochitl state is {state or 'unknown'}"
    if require_web and not _tcp_port_open(
        web_host,
        _RESTART_WEB_PORT,
        _RESTART_WEB_PROBE_TIMEOUT,
    ):
        return False, f"USB web port {_RESTART_WEB_PORT} is not accepting connections"
    return True, "fresh SSH session and xochitl are ready"


def _restart_xochitl(ssh_client: SSHClient, wait_ready: bool = True) -> None:
    """Restart the xochitl UI service so it picks up metadata changes.

    The entire sequence runs under the serialized SSH dispatcher. It verifies
    xochitl is healthy, records the tablet boot ID, clears only xochitl's
    systemd start counter, and then restarts it. Readiness requires two fresh
    SSH sessions separated by a settle interval, an unchanged boot ID, and
    port 80 recovery when USB web was reachable before the restart.

    This prevents Paper Pro firmware's four-starts-per-ten-minutes limit from
    escalating a controlled restart into emergency.target and a device reboot.
    Pass ``wait_ready=False`` only for bounded shutdown cleanup.
    """
    runner = getattr(ssh_client, "run_operation", None)
    in_dispatcher = getattr(ssh_client, "in_dispatcher_thread", lambda: False)
    if callable(runner) and not in_dispatcher():
        runner(
            "xochitl-refresh",
            lambda: _restart_xochitl_locked(ssh_client, wait_ready),
        )
        return
    _restart_xochitl_locked(ssh_client, wait_ready)


def _restart_xochitl_locked(ssh_client: SSHClient, wait_ready: bool) -> None:
    """Run restart/readiness/settle while excluding every other SSH operation."""
    try:
        initial_state = ssh_client._ssh_command(
            "systemctl is-active xochitl",
            timeout=10,
        ).strip()
    except RuntimeError as exc:
        raise RuntimeError(f"xochitl pre-restart status probe failed: {exc}") from exc
    if initial_state != "active":
        raise RuntimeError(
            "Refusing to restart xochitl because it is not currently active "
            f"(state: {initial_state or 'unknown'})."
        )

    try:
        boot_id = ssh_client._ssh_command(
            "cat /proc/sys/kernel/random/boot_id",
            timeout=10,
        ).strip()
    except RuntimeError as exc:
        raise RuntimeError(f"xochitl pre-restart boot-ID probe failed: {exc}") from exc
    if not boot_id:
        raise RuntimeError("xochitl pre-restart boot-ID probe returned an empty value")

    web_host = ssh_client.host
    require_web = False
    if wait_ready:
        try:
            web_host = ssh_client.effective_host()
        except RuntimeError as exc:
            raise RuntimeError(f"xochitl pre-restart host resolution failed: {exc}") from exc
        require_web = _tcp_port_open(
            web_host,
            _RESTART_WEB_PORT,
            _RESTART_WEB_PROBE_TIMEOUT,
        )
    logger.info("Restarting xochitl; require_web=%s", require_web)

    # Stock Paper Pro firmware limits xochitl to four starts per ten minutes and
    # maps start-limit failure to emergency.target, whose handler reboots the
    # tablet. Clear only xochitl's manual-start counter before our controlled
    # restart so repeated write batches cannot cross that firmware tripwire.
    try:
        ssh_client._ssh_command("systemctl reset-failed xochitl", timeout=10)
    except RuntimeError as exc:
        raise RuntimeError(
            f"Failed to clear xochitl's systemd start limiter before restart: {exc}"
        ) from exc
    try:
        ssh_client._ssh_command("systemctl restart xochitl", timeout=30)
    except RuntimeError as exc:
        detail = str(exc)
        if any(
            marker in detail.lower()
            for marker in ("start-limit-hit", "start request repeated", "attempted too often")
        ):
            raise RuntimeError(
                "xochitl restart was rejected with start-limit-hit. Stock firmware "
                "routes this failure to emergency.target and may reboot the tablet. "
                "Do not repeat writes; wake and unlock the tablet before recovery."
            ) from exc
        raise RuntimeError(f"xochitl restart command failed: {detail}") from exc
    if not wait_ready:
        return

    deadline = time.monotonic() + _RESTART_READY_TIMEOUT
    last_detail = "restart command completed"
    while time.monotonic() < deadline:
        ready, last_detail = _probe_xochitl_ready(
            ssh_client,
            boot_id,
            require_web,
            web_host,
        )
        if ready:
            remaining = deadline - time.monotonic()
            if _RESTART_SETTLE_SECONDS > remaining:
                break
            if _RESTART_SETTLE_SECONDS > 0:
                time.sleep(_RESTART_SETTLE_SECONDS)
            confirmed, last_detail = _probe_xochitl_ready(
                ssh_client,
                boot_id,
                require_web,
                web_host,
            )
            if confirmed:
                logger.info("xochitl restart readiness confirmed; require_web=%s", require_web)
                return

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_RESTART_POLL_INTERVAL, remaining))

    required_state = "fresh SSH sessions and active xochitl"
    if require_web:
        required_state += f", plus recovered USB web port {_RESTART_WEB_PORT}"
    raise RuntimeError(
        f"xochitl did not sustain {required_state} within "
        f"{_RESTART_READY_TIMEOUT:g}s after restart ({last_detail}). "
        "Do not repeat writes; wake and unlock the tablet before recovery."
    )


def _defer_restart_enabled() -> bool:
    """Whether xochitl restarts should be deferred by default (env override).

    Set REMARKABLE_DEFER_RESTART=1 to make every write skip its own restart, so
    a batch of writes pays the restart cost (and its race surface) exactly once
    via remarkable_refresh instead of once per write.
    """
    return os.environ.get("REMARKABLE_DEFER_RESTART", "").lower() in (
        "1",
        "true",
        "yes",
    )


def _maybe_restart_xochitl(ssh_client: SSHClient, defer_restart: bool = False) -> bool:
    """Restart xochitl unless deferral is requested (per-call arg or env).

    Returns True if a restart was performed, False if it was deferred. When
    deferred the on-disk metadata has changed but xochitl has not yet rescanned,
    so the caller must run remarkable_refresh once the batch is complete for the
    changes to become visible in the UI.
    """
    if (
        defer_restart
        or _defer_restart_enabled()
        or getattr(_write_context, "suppress_restart", False)
    ):
        return False
    _restart_xochitl(ssh_client)
    return True


@contextmanager
def _suppress_automatic_restart():
    previous = getattr(_write_context, "suppress_restart", False)
    _write_context.suppress_restart = True
    try:
        yield
    finally:
        _write_context.suppress_restart = previous


def _response_persisted(response: str) -> bool:
    try:
        data = json.loads(response)
    except (TypeError, json.JSONDecodeError):
        return False
    return "_error" not in data


def _validate_author_request(
    method: str,
    document: Optional[str],
    page: Optional[int],
    strokes: Optional[list],
    name: Optional[str],
    text: Optional[str],
) -> Optional[str]:
    """Return transport-free validation errors before resolving an SSH client."""
    if method == "draw":
        if not document or page is None:
            return make_error(
                error_type="missing_parameter",
                message="draw requires 'document' and 'page'.",
                suggestion=(
                    'Call remarkable_author(method="draw", document=..., page=1, strokes=[...]).'
                ),
            )
        if not strokes:
            return make_error(
                error_type="no_strokes",
                message="No strokes provided to write.",
                suggestion=(
                    "Pass a non-empty list of stroke dicts, e.g. "
                    '[{"points": [[0.1,0.2],[0.8,0.2]], '
                    '"tool": "fineliner", "color": "black"}].'
                ),
            )
        return None
    if method == "add_page":
        if not document:
            return make_error(
                error_type="missing_parameter",
                message="add_page requires 'document'.",
                suggestion='Call remarkable_author(method="add_page", document=...).',
            )
        return None
    if method == "erase":
        if not document or page is None:
            return make_error(
                error_type="missing_parameter",
                message="erase requires 'document' and 'page'.",
                suggestion='Call remarkable_author(method="erase", document=..., page=1).',
            )
        return None
    if method == "set_text":
        if not document or page is None or text is None:
            return make_error(
                error_type="missing_parameter",
                message="set_text requires 'document', 'page' and 'text'.",
                suggestion=(
                    'Call remarkable_author(method="set_text", document=..., page=1, '
                    'text="..."); pass text="" to remove the typed text.'
                ),
            )
        return None
    if method == "create_document":
        if not name:
            return make_error(
                error_type="missing_parameter",
                message="create_document requires 'name'.",
                suggestion=('Call remarkable_author(method="create_document", name="My notes").'),
            )
        return None
    return make_error(
        error_type="unknown_method",
        message=f"Unknown method: '{method}'.",
        suggestion='Use method="draw", "erase", "set_text", "add_page", or "create_document".',
        did_you_mean=["draw", "erase", "set_text", "add_page", "create_document"],
    )


def _mark_response_refreshed(response: str) -> str:
    try:
        data = json.loads(response)
    except (TypeError, json.JSONDecodeError):
        return response
    data["refresh_pending"] = False
    hint = data.get("_hint", "")
    deferred_text = "Restart deferred — call remarkable_refresh() once your batch is done."
    if deferred_text in hint:
        hint = hint.replace(
            deferred_text,
            "Concurrent writes were applied with one completed xochitl refresh.",
        )
    data["_hint"] = hint
    return json.dumps(data, indent=2)


def _mark_response_pending(response: str) -> str:
    try:
        data = json.loads(response)
    except (TypeError, json.JSONDecodeError):
        return response
    data["refresh_pending"] = True
    hint = data.get("_hint", "")
    if "remarkable_refresh" not in hint:
        hint = f"{hint} Restart deferred — call remarkable_refresh() once your batch is done."
    data["_hint"] = hint.strip()
    return json.dumps(data, indent=2)


def _pending_refresh_error(error_type: str, message: str, suggestion: str) -> str:
    data = json.loads(make_error(error_type, message, suggestion))
    data["refresh_pending"] = True
    return json.dumps(data, indent=2)


def _partial_write_error(
    message: str,
    *,
    refresh_pending: bool,
    cause_type: Optional[str] = None,
) -> str:
    if refresh_pending:
        recovery = (
            "Restore a fresh SSH connection and call remarkable_refresh(), then "
            "browse the tablet to inspect the result."
        )
    else:
        recovery = "The safety refresh completed; browse the tablet to inspect the result."
    data = json.loads(
        make_error(
            error_type="write_partially_persisted",
            message=f"{message} One or more mutation steps may already be on disk.",
            suggestion=f"Do not repeat the write. {recovery}",
        )
    )
    if cause_type:
        data["_error"]["cause_type"] = cause_type
    data["refresh_pending"] = refresh_pending
    return json.dumps(data, indent=2)


def _partial_response_error(response: str, *, refresh_pending: bool) -> str:
    try:
        data = json.loads(response)
    except (TypeError, json.JSONDecodeError):
        return _partial_write_error(
            "The write returned an unreadable error after a mutation step completed.",
            refresh_pending=refresh_pending,
        )
    error = data.get("_error")
    if not isinstance(error, dict):
        return response
    return _partial_write_error(
        error.get("message", "The write failed after a mutation step completed."),
        refresh_pending=refresh_pending,
        cause_type=error.get("type"),
    )


async def _refresh_ssh_client(ssh_client: SSHClient) -> None:
    try:
        await ssh_client.run_refresh_operation_async(
            "xochitl-refresh",
            lambda: _restart_xochitl(ssh_client, wait_ready=not ssh_client.is_closing()),
        )
    except BaseException:
        _invalidate_client_cache(ssh_client)
        raise
    _invalidate_client_cache(ssh_client)


async def _run_ssh_tool_operation(
    ssh_client: SSHClient,
    operation: str,
    implementation,
    *,
    defer_restart: bool = False,
) -> str:
    deferred = defer_restart or _defer_restart_enabled()
    operation_dirty = False

    def observe_dirty(dirty: bool) -> None:
        nonlocal operation_dirty
        operation_dirty = dirty

    def mutation() -> str:
        with _suppress_automatic_restart():
            return implementation()

    try:
        response, refreshed = await ssh_client._refresh_coordinator.run_write(
            lambda: ssh_client.run_operation_async(operation, mutation),
            lambda: _refresh_ssh_client(ssh_client),
            deferred=deferred,
            persisted=_response_persisted,
            observe_dirty=observe_dirty,
        )
    except Exception as e:
        _invalidate_client_cache(ssh_client)
        refresh_pending = ssh_client._refresh_coordinator.diagnostics()["deferred_dirty"]
        if getattr(e, "_remarkable_refresh_failed", False):
            return _pending_refresh_error(
                error_type="write_persisted_refresh_failed",
                message=f"Write persisted but the shared refresh failed: {e}",
                suggestion=(
                    "Do not repeat the write. Restore the SSH connection and call "
                    "remarkable_refresh() to make the pending change visible."
                ),
            )
        if operation_dirty:
            return _partial_write_error(
                str(e),
                refresh_pending=refresh_pending,
                cause_type=(
                    "ssh_unavailable" if isinstance(e, SSHPreExecutionError) else type(e).__name__
                ),
            )
        if isinstance(e, SSHPreExecutionError):
            response = make_error(
                error_type="ssh_unavailable",
                message=str(e),
                suggestion="Wake and unlock the tablet, verify the USB cable, then try again.",
            )
        elif isinstance(e, SSHExecutionUnknownError):
            response = make_error(
                error_type="write_execution_unknown",
                message=str(e),
                suggestion=(
                    "Do not repeat the write automatically. Run remarkable_refresh(), "
                    "then browse the tablet to determine whether the change was applied."
                ),
            )
        elif isinstance(e, SSHReliabilityError):
            response = make_error(
                error_type="ssh_operation_failed",
                message=str(e),
                suggestion="Check the SSH connection and inspect the tablet before retrying.",
            )
        else:
            response = make_error(
                error_type="write_failed",
                message=f"Write failed before any mutation was confirmed: {e}",
                suggestion="Check the tablet state and try again.",
            )
        return (
            _mark_response_pending(response)
            if refresh_pending
            else _mark_response_refreshed(response)
        )
    refresh_pending = ssh_client._refresh_coordinator.diagnostics()["deferred_dirty"]
    if operation_dirty and not _response_persisted(response):
        return _partial_response_error(response, refresh_pending=refresh_pending)
    if refreshed:
        if refresh_pending:
            return _mark_response_pending(response)
        return _mark_response_refreshed(response)
    return (
        _mark_response_pending(response) if refresh_pending else _mark_response_refreshed(response)
    )


def _write_result_message(
    restarted: bool,
    done: str,
    verify: str = "Use remarkable_browse() to verify.",
) -> str:
    """Build a write tool's success message, accounting for restart deferral.

    ``done`` is the past-tense summary of what happened (e.g. "Document
    moved."). When the restart ran, ``verify`` tells the user how to confirm the
    change; when it was deferred, the user is instead reminded to call
    remarkable_refresh once their batch is complete.
    """
    if restarted:
        return f"{done} {verify}"
    return f"{done} Restart deferred — call remarkable_refresh() once your batch is done."


def _read_remote_bytes(ssh_client: SSHClient, remote_path: str) -> Optional[bytes]:
    """Download a remote file's bytes, or None if it does not exist / fails."""
    try:
        return ssh_client._scp_download(remote_path)
    except SSHReliabilityError:
        raise
    except Exception as e:
        logger.debug(f"Remote read failed for {remote_path}: {e}")
        return None


def _remote_file_exists(ssh_client: SSHClient, remote_path: str) -> bool:
    """Return True if a file exists on the tablet."""
    out = ssh_client._ssh_command(f"test -f '{remote_path}' && echo yes || echo no")
    return out.strip().endswith("yes")


def _write_remote_bytes(ssh_client: SSHClient, remote_path: str, data: bytes) -> None:
    """Write bytes to a remote path by staging a local temp file and uploading."""
    import tempfile

    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        _upload_file_bytes(ssh_client, tmp_path, remote_path)
    finally:
        os.unlink(tmp_path)


def _upload_filename(local_path: str, document_name: Optional[str] = None) -> str:
    """Return the multipart filename used by USB web uploads."""
    local_filename = os.path.basename(local_path)
    if not document_name or not document_name.strip():
        return local_filename

    requested = os.path.basename(document_name.strip().replace("\\", "/"))
    if not requested:
        return local_filename
    extension = os.path.splitext(local_filename)[1]
    if extension and not requested.lower().endswith(extension.lower()):
        requested += extension
    return requested


def _upload_via_usb_web(local_path: str, document_name: Optional[str] = None) -> dict:
    """Upload a file to the tablet via USB web interface POST /upload.

    Returns dict with upload result info.
    """
    import requests

    from remarkable_mcp.usb_web import DEFAULT_USB_HOST

    host = os.environ.get("REMARKABLE_USB_HOST", DEFAULT_USB_HOST).rstrip("/")
    url = f"{host}/upload"

    with open(local_path, "rb") as f:
        filename = _upload_filename(local_path, document_name)
        files = {"file": (filename, f)}
        try:
            response = requests.post(url, files=files, timeout=120)
            response.raise_for_status()
            return {"status": response.status_code, "ok": True}
        except requests.Timeout:
            raise RuntimeError("USB web upload timed out. Check USB connection.")
        except requests.ConnectionError:
            raise RuntimeError(
                f"Cannot connect to USB web interface at {host}. "
                "Make sure USB cable is connected and web interface is enabled."
            )
        except requests.HTTPError as e:
            raise RuntimeError(f"USB web upload failed: {e}")


def _root_path() -> str:
    # Imported lazily: tools imports the server module, which imports this one.
    from remarkable_mcp.tools import _get_root_path

    return _get_root_path()


def _resolve_root_id(collection: list) -> Optional[str]:
    """Resolve the configured root through folder IDs, not joined display names."""
    from remarkable_mcp.tools import _is_cloud_archived

    root = _root_path()
    if root == "/":
        return ""
    parent_id = ""
    for component in root.strip("/").split("/"):
        matches = [
            item
            for item in collection
            if item.is_folder
            and getattr(item, "Parent", "") == parent_id
            and item.VissibleName.lower() == component.lower()
            and not _is_cloud_archived(item)
        ]
        if len(matches) != 1:
            return None
        parent_id = matches[0].ID
    return parent_id


def _in_root_scope(item, root_id: str, items_by_id: dict) -> bool:
    """Only descendants of the root UUID are writable, never the root itself."""
    if item.ID == root_id:
        return False
    seen = {item.ID}
    parent_id = getattr(item, "Parent", "")
    while parent_id and parent_id not in seen:
        if parent_id == root_id:
            return True
        seen.add(parent_id)
        parent = items_by_id.get(parent_id)
        if parent is None or not parent.is_folder:
            return False
        parent_id = getattr(parent, "Parent", "")
    return False


def _device_path(path: str) -> str:
    """Translate a root-relative path (leading slash optional) to a tablet path."""
    from remarkable_mcp.tools import _resolve_root_path

    relative = path.strip("/") if path else ""
    return _resolve_root_path("/" + relative if relative else "/")


def _display_path(path: str) -> str:
    """Show a tablet path relative to the root, matching the read tools."""
    from remarkable_mcp.tools import _apply_root_filter

    return _apply_root_filter(path)


def _scoped_items(collection: list, items_by_id: dict) -> list:
    """Items that write tools may target under REMARKABLE_ROOT_PATH."""
    root_id = _resolve_root_id(collection)
    if root_id is None:
        return []
    if root_id == "":
        return list(collection)
    return [item for item in collection if _in_root_scope(item, root_id, items_by_id)]


def _scoped_suggestion(suggestion: str) -> str:
    root = _root_path()
    if root == "/":
        return suggestion
    return (
        f"{suggestion} Paths are relative to REMARKABLE_ROOT_PATH ('{root}'); "
        "items outside it cannot be changed. "
        "Check that the configured root exists and identifies a single folder."
    )


def _document_not_found(document: str, collection: list, items_by_id: dict) -> str:
    from remarkable_mcp.extract import find_similar_documents
    from remarkable_mcp.tools import _is_cloud_archived

    candidates = [
        item
        for item in _scoped_items(collection, items_by_id)
        if not _is_cloud_archived(item, items_by_id)
    ]
    similar = find_similar_documents(document, candidates)
    return make_error(
        error_type="document_not_found",
        message=f"Document not found: '{document}'",
        suggestion=_scoped_suggestion("Use remarkable_browse() to find the correct name."),
        did_you_mean=similar or None,
    )


def _folder_suggestions(collection: list, items_by_id: dict) -> Optional[list]:
    from remarkable_mcp.tools import _is_cloud_archived

    folders = [
        _display_path(get_item_path(item, items_by_id))
        for item in _scoped_items(collection, items_by_id)
        if item.is_folder and not _is_cloud_archived(item, items_by_id)
    ]
    return folders[:5] or None


def _resolve_parent_id(parent_path: str, items_by_id: dict, collection: list) -> Optional[str]:
    """Resolve a folder path to its UUID.

    Paths are relative to REMARKABLE_ROOT_PATH when it is set, so "/" is the
    root folder and folders outside the root never resolve.

    Args:
        parent_path: Path like "/" or "/Folder/Subfolder"
        items_by_id: Dict mapping item IDs to items
        collection: Full list of items

    Returns:
        The UUID of the folder, "" for the tablet's top level, or None if not found
    """
    if not parent_path or not parent_path.strip("/"):
        return _resolve_root_id(collection)

    from remarkable_mcp.tools import _is_cloud_archived

    target = _device_path(parent_path).strip("/").lower()
    for item in _scoped_items(collection, items_by_id):
        if not item.is_folder or _is_cloud_archived(item, items_by_id):
            continue
        item_path = get_item_path(item, items_by_id).strip("/")
        if item_path.lower() == target:
            return item.ID

    return None


def _resolve_document(
    name_or_path: str, collection: list, items_by_id: dict, folders_only: bool = False
) -> Optional[object]:
    """Find a document or folder by name or path.

    Only items inside REMARKABLE_ROOT_PATH can match, and paths are relative to
    it. An exact path match wins over a display-name match.

    Args:
        name_or_path: Document name or full path
        collection: Full list of items
        items_by_id: Dict mapping item IDs to items
        folders_only: If True, only match folders

    Live items win. A trashed item is only matched by its explicit
    ``/trash/...`` path (e.g. to permanently delete it over SSH), never by a
    bare name that a live item could also carry.

    Returns:
        The matching item, or None
    """
    from remarkable_mcp.tools import _is_cloud_archived

    target_path = _device_path(name_or_path).strip("/").lower()
    target_name = name_or_path.strip("/").lower()
    name_match = None
    trashed = []

    for item in _scoped_items(collection, items_by_id):
        if folders_only and not item.is_folder:
            continue
        if _is_cloud_archived(item, items_by_id):
            trashed.append(item)
            continue
        item_path = get_item_path(item, items_by_id)
        if item_path.strip("/").lower() == target_path:
            return item
        if name_match is None and item.VissibleName.lower() == target_name:
            name_match = item

    if name_match is not None:
        return name_match
    # Trash is outside any configured root and requires an absolute path.
    if _root_path() == "/" and name_or_path.lower().startswith("/trash/"):
        for item in trashed:
            if get_item_path(item, items_by_id).strip("/").lower() == target_path:
                return item
    return None


def _invalidate_client_cache(client) -> None:
    """Drop the in-memory document cache so the next read reflects the write."""
    client_state = getattr(client, "__dict__", {})
    invalidate_metadata = getattr(type(client), "invalidate_metadata_cache", None)
    if callable(invalidate_metadata):
        invalidate_metadata(client)
    else:
        metadata_lock = client_state.get("_metadata_lock")
        context = metadata_lock if metadata_lock is not None else nullcontext()
        with context:
            client._documents = []
            client._documents_by_id = {}
            if "_metadata_loaded_all" in client_state:
                client._metadata_loaded_all = False
            if "_metadata_generation" in client_state:
                client._metadata_generation += 1

    file_type_lock = client_state.get("_file_type_lock")
    context = file_type_lock if file_type_lock is not None else nullcontext()
    with context:
        from remarkable_mcp.local_dir import LocalDirClient

        if isinstance(client, (SSHClient, LocalDirClient)):
            client._file_type_cache = None
        elif "_file_type_cache" in client_state:
            client._file_type_cache = {}
        if "_file_type_generation" in client_state:
            client._file_type_generation += 1


def _clear_document_extraction_cache(doc_id: str) -> None:
    from remarkable_mcp.extract import clear_extraction_cache

    clear_extraction_cache(doc_id)


def _update_deferred_ssh_cache(
    client: SSHClient,
    restarted: bool,
    *,
    document: Optional[Document] = None,
    remove_id: Optional[str] = None,
    file_type: Optional[str] = None,
) -> None:
    """Keep a deferred batch resolvable without rescanning the whole library."""
    if restarted:
        _invalidate_client_cache(client)
        return

    lock = getattr(client, "_metadata_lock", None)
    context = lock if lock is not None else nullcontext()
    with context:
        documents = getattr(client, "_documents", None)
        if not isinstance(documents, list):
            return
        if remove_id is not None:
            client._documents = [item for item in documents if item.ID != remove_id]
            client._documents_by_id.pop(remove_id, None)
        elif document is not None:
            existing = client._documents_by_id.get(document.ID)
            if existing is None:
                client._documents.append(document)
            elif existing is not document:
                client._documents = [
                    document if item.ID == document.ID else item for item in client._documents
                ]
            client._documents_by_id[document.ID] = document

    file_type_lock = getattr(client, "_file_type_lock", None)
    context = file_type_lock if file_type_lock is not None else nullcontext()
    with context:
        file_type_cache = getattr(client, "_file_type_cache", None)
        if remove_id is not None and file_type_cache is not None:
            file_type_cache.pop(remove_id, None)
        elif document is not None and file_type is not None and file_type_cache is not None:
            file_type_cache[document.ID] = file_type


def _cloud_mkdir(folder_name: str, parent: str) -> str:
    """Create a folder in the reMarkable cloud."""
    client = get_rmapi()
    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)
    parent_id = _resolve_parent_id(parent, items_by_id, collection)
    if parent_id is None:
        return make_error(
            error_type="folder_not_found",
            message=f"Parent folder not found: '{parent}'",
            suggestion=_scoped_suggestion("Use remarkable_browse('/') to see available folders."),
            did_you_mean=_folder_suggestions(collection, items_by_id),
        )
    doc = client.create_folder(folder_name, parent_id)
    _invalidate_client_cache(client)
    return make_response(
        {
            "created": True,
            "folder_name": folder_name,
            "uuid": doc.id,
            "parent": parent,
            "transport": "cloud",
        },
        "Folder created in the reMarkable cloud. Use remarkable_browse() to verify.",
    )


def _cloud_move(document: str, dest_folder: str) -> str:
    """Move a document or folder to another folder in the cloud."""
    client = get_rmapi()
    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)

    target = _resolve_document(document, collection, items_by_id)
    if not target:
        return _document_not_found(document, collection, items_by_id)

    dest_id = _resolve_parent_id(dest_folder, items_by_id, collection)
    if dest_id is None:
        return make_error(
            error_type="folder_not_found",
            message=f"Destination folder not found: '{dest_folder}'",
            suggestion=_scoped_suggestion("Use remarkable_browse('/') to see available folders."),
            did_you_mean=_folder_suggestions(collection, items_by_id),
        )

    # Prevent moving a folder into itself or one of its descendants
    if target.is_folder:
        if dest_id == target.ID:
            return make_error(
                error_type="invalid_move",
                message="Cannot move a folder into itself",
                suggestion="Choose a different destination folder.",
            )
        check_id = dest_id
        while check_id and check_id in items_by_id:
            if check_id == target.ID:
                return make_error(
                    error_type="invalid_move",
                    message="Cannot move a folder into one of its subfolders",
                    suggestion="Choose a destination that is not inside the folder being moved.",
                )
            check_id = getattr(items_by_id[check_id], "Parent", "")

    old_path = _display_path(get_item_path(target, items_by_id))
    client.move(target.ID, dest_id)
    _invalidate_client_cache(client)
    return make_response(
        {
            "moved": True,
            "name": target.VissibleName,
            "from": old_path,
            "to": dest_folder,
            "transport": "cloud",
        },
        "Document moved in the reMarkable cloud. Use remarkable_browse() to verify.",
    )


def _cloud_rename(document: str, new_name: str) -> str:
    """Rename a document or folder in the cloud."""
    client = get_rmapi()
    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)

    target = _resolve_document(document, collection, items_by_id)
    if not target:
        return _document_not_found(document, collection, items_by_id)

    old_name = target.VissibleName
    client.rename(target.ID, new_name)
    _invalidate_client_cache(client)
    return make_response(
        {
            "renamed": True,
            "old_name": old_name,
            "new_name": new_name,
            "transport": "cloud",
        },
        "Document renamed in the reMarkable cloud. Use remarkable_browse() to verify.",
    )


def _cloud_delete(document: str) -> str:
    """Move a document or folder to the cloud trash (recoverable on-device)."""
    client = get_rmapi()
    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)

    target = _resolve_document(document, collection, items_by_id)
    if not target:
        return _document_not_found(document, collection, items_by_id)

    doc_path = _display_path(get_item_path(target, items_by_id))
    client.delete(target.ID)
    _invalidate_client_cache(client)
    return make_response(
        {
            "deleted": True,
            "name": target.VissibleName,
            "path": doc_path,
            "type": "folder" if target.is_folder else "document",
            "transport": "cloud",
        },
        "Moved to the trash on your reMarkable (recoverable from the device's Trash).",
    )


class _DeleteConfirmation(BaseModel):
    """Schema for confirming a destructive delete via elicitation."""

    confirm: bool = Field(
        default=False,
        description="Set to true to confirm this destructive delete operation.",
    )


def _delete_confirmation_available(ctx: Context) -> bool:
    """Return whether deletion may proceed via elicitation or explicit bypass."""
    if os.environ.get("REMARKABLE_SKIP_CONFIRM", "").lower() in ("1", "true", "yes"):
        return True
    return client_supports_elicitation(ctx)


def _resolve_delete_confirmation(
    document: str,
    permanent: bool,
    confirmation_available: Annotated[bool, Resolve(_delete_confirmation_available)],
) -> _DeleteConfirmation | Elicit[_DeleteConfirmation]:
    """Resolve confirmation over a legacy back-channel or a modern input round."""
    skip = os.environ.get("REMARKABLE_SKIP_CONFIRM", "").lower() in (
        "1",
        "true",
        "yes",
    )
    if skip:
        return _DeleteConfirmation(confirm=True)
    if not confirmation_available:
        return _DeleteConfirmation(confirm=False)
    if permanent:
        message = (
            f"Permanently delete '{document}' from your reMarkable? "
            "This is irreversible and cannot be recovered from Trash."
        )
    else:
        message = f"Delete '{document}' from your reMarkable? This moves it to the trash."
    return Elicit(
        message,
        _DeleteConfirmation,
    )


def _delete_confirmation_abort(
    confirmation: ElicitationResult[_DeleteConfirmation],
    confirmation_available: bool,
    document: str,
) -> Optional[str]:
    """Return an abort response unless a destructive delete was confirmed.

    Returns None to proceed with the delete, or a response string (a
    cancellation or a refusal) to abort.

    Delete is destructive, so confirmation is required. It is bypassed only when
    REMARKABLE_SKIP_CONFIRM=1 (for headless automation). When the client cannot
    show a confirmation prompt — no elicitation support, or elicitation fails at
    runtime — the delete is REFUSED rather than performed silently, so a client
    that can't prompt the user cannot delete documents unattended. Write tools
    are on by default, and most MCP clients don't support elicitation yet, so
    this refusal path is the common case for unattended setups.
    """
    if not confirmation_available:
        return make_error(
            "confirmation_unavailable",
            (
                f"Refused to delete '{document}': this client cannot show a "
                "confirmation prompt (no MCP elicitation support) and delete is "
                "a destructive operation."
            ),
            (
                "Confirm the delete from a client that supports elicitation, or "
                "set REMARKABLE_SKIP_CONFIRM=1 to allow deletes without a prompt "
                "(e.g. for headless automation)."
            ),
        )
    if confirmation.action != "accept" or not getattr(confirmation.data, "confirm", False):
        return make_response(
            {"deleted": False, "cancelled": True, "document": document},
            "Delete cancelled — nothing was changed.",
        )
    return None


def _find_author_target(client, document: str) -> tuple:
    """Return ``(target, None)`` for a document name or path, else ``(None, error)``."""
    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)
    target = _resolve_document(document, collection, items_by_id)
    if target:
        return target, None
    return None, _document_not_found(document, collection, items_by_id)


def _parse_content(content_raw: Optional[bytes]) -> dict:
    """Parse ``.content`` bytes, or return ``{}`` when they are missing or unreadable."""
    try:
        content_data = json.loads(content_raw) if content_raw else {}
    except (ValueError, TypeError):
        return {}
    return content_data if isinstance(content_data, dict) else {}


def _draw_page_ids(content_data: dict, page: int, doc_name: str) -> tuple:
    """Return ``(page_ids, None)`` when ``page`` exists, else ``(None, error)``."""
    from remarkable_mcp import notebooks as nb

    page_ids = nb.page_ids_from_content(content_data)
    if not page_ids:
        return None, make_error(
            error_type="no_pages",
            message=f"Could not read the page list for '{doc_name}'.",
            suggestion="The document may have no pages, or an unexpected .content format.",
        )
    if page < 1 or page > len(page_ids):
        return None, make_error(
            error_type="page_out_of_range",
            message=f"Page {page} does not exist. Document has {len(page_ids)} page(s).",
            suggestion=f"Use page=1 to {len(page_ids)}.",
        )
    return page_ids, None


def _draw_result(
    doc_name: str,
    page: int,
    page_ids: list,
    strokes: list,
    paper_size: list,
    file_type: str,
    *,
    created_overlay: bool,
    transport: str,
    ui_submitted: bool,
    refresh_pending: bool,
) -> dict:
    """Build the ``draw`` response payload shared by the SSH and cloud paths."""
    result = {
        "written": True,
        "document": doc_name,
        "page": page,
        "total_pages": len(page_ids),
        "strokes_added": len(strokes),
        "paper_size": paper_size,
        "file_type": file_type or "notebook",
        "created_overlay": created_overlay,
        "writable": True,
        "transport": transport,
        "ui_submitted": bool(ui_submitted),
        "refresh_pending": refresh_pending,
    }
    if file_type.lower() == "epub":
        result["caveat"] = (
            "This is a reflowable EPUB; annotations are anchored to the "
            "current layout and may shift if the font size or layout changes."
        )
    return result


def _not_a_notebook_error(error: Exception) -> str:
    return make_error(
        error_type="not_a_notebook",
        message=str(error),
        suggestion=(
            "Only native notebooks take new pages or typed text. PDF/EPUB "
            "pages already exist; draw on them or erase their ink directly."
        ),
    )


def _author_draw(
    document: str,
    page: int,
    strokes: list,
    ui_submitted: bool,
    defer_restart: bool = False,
) -> str:
    """Append strokes to a page, auto-creating a blank drawable layer if absent."""
    if not document or page is None:
        return make_error(
            error_type="missing_parameter",
            message="draw requires 'document' and 'page'.",
            suggestion=(
                'Call remarkable_author(method="draw", document=..., page=1, strokes=[...]).'
            ),
        )
    if not strokes:
        return make_error(
            error_type="no_strokes",
            message="No strokes provided to write.",
            suggestion=(
                "Pass a non-empty list of stroke dicts, e.g. "
                '[{"points": [[0.1,0.2],[0.8,0.2]], "tool": "fineliner", "color": "black"}].'
            ),
        )

    from remarkable_mcp import notebooks as nb
    from remarkable_mcp import strokes as strokes_mod

    ssh_client = _get_ssh_client()
    target, error = _find_author_target(ssh_client, document)
    if error:
        return error

    doc_uuid = target.ID
    content_raw = _read_remote_bytes(ssh_client, f"{XOCHITL_PATH}/{doc_uuid}.content")
    content_data = _parse_content(content_raw)
    page_ids, error = _draw_page_ids(content_data, page, target.VissibleName)
    if error:
        return error

    page_id = page_ids[page - 1]
    file_type = str(content_data.get("fileType", "") or "")
    rm_path = f"{XOCHITL_PATH}/{doc_uuid}/{page_id}.rm"
    original = _read_remote_bytes(ssh_client, rm_path)
    # A native notebook page that has never been drawn on (or a PDF/EPUB page
    # with no annotation overlay yet) has no .rm file. Seed a blank drawable
    # layer so the strokes have somewhere to land.
    page_existed = original is not None
    if not page_existed:
        original = nb.blank_page_rm_bytes()

    try:
        geom = strokes_mod.page_geometry(original)
        new_bytes = strokes_mod.append_strokes(original, strokes)
    except strokes_mod.StrokeError as e:
        return make_error(
            error_type="stroke_write_failed",
            message=str(e),
            suggestion=(
                "Check the stroke format (points normalized [0,1]) and that "
                "the page has a drawable layer."
            ),
        )
    except Exception as e:  # noqa: BLE001 - surface as structured guidance
        return make_error(
            error_type="stroke_write_failed",
            message=f"Failed to build strokes for page {page}: {e}",
            suggestion="Verify the stroke payload and retry.",
        )

    # Preserve the pristine original once (only if the page pre-existed), then
    # write the appended bytes.
    if page_existed:
        bak_path = rm_path + ".bak"
        if not _remote_file_exists(ssh_client, bak_path):
            _write_remote_bytes(ssh_client, bak_path, original)
    _write_remote_bytes(ssh_client, rm_path, new_bytes)
    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)
    _update_deferred_ssh_cache(ssh_client, restarted)
    _clear_document_extraction_cache(doc_uuid)

    result = _draw_result(
        target.VissibleName,
        page,
        page_ids,
        strokes,
        [geom["paper_width"], geom["paper_height"]],
        file_type,
        created_overlay=not page_existed,
        transport="ssh",
        ui_submitted=ui_submitted,
        refresh_pending=not restarted,
    )
    hint = _write_result_message(
        restarted,
        (f"Appended {len(strokes)} stroke(s) to page {page} of '{target.VissibleName}'."),
        "Call remarkable_canvas(document, page) to view the updated page.",
    )
    return make_response(result, hint)


def _author_add_page(document: str, defer_restart: bool = False) -> str:
    """Append a blank, drawable page to the end of a native notebook."""
    if not document:
        return make_error(
            error_type="missing_parameter",
            message="add_page requires 'document'.",
            suggestion='Call remarkable_author(method="add_page", document=...).',
        )

    from remarkable_mcp import notebooks as nb

    ssh_client = _get_ssh_client()
    target, error = _find_author_target(ssh_client, document)
    if error:
        return error

    doc_uuid = target.ID
    content_raw = _read_remote_bytes(ssh_client, f"{XOCHITL_PATH}/{doc_uuid}.content")
    content_data = _parse_content(content_raw)
    if not content_data:
        return make_error(
            error_type="no_content",
            message=f"Could not read the .content file for '{target.VissibleName}'.",
            suggestion="The document may be missing or have an unexpected format.",
        )

    new_page_id = nb.new_uuid()
    try:
        updated = nb.append_page_to_content(content_data, new_page_id)
    except ValueError as e:
        return _not_a_notebook_error(e)

    page_bytes = nb.blank_page_rm_bytes(author_uuid=nb.content_author_uuid(content_data))

    _write_remote_bytes(ssh_client, f"{XOCHITL_PATH}/{doc_uuid}/{new_page_id}.rm", page_bytes)
    _write_content_file(ssh_client, doc_uuid, updated["content"])
    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)
    _update_deferred_ssh_cache(ssh_client, restarted)
    _clear_document_extraction_cache(doc_uuid)

    result = {
        "added": True,
        "document": target.VissibleName,
        "page_added": updated["page_index"],
        "total_pages": updated["total_pages"],
        "paper_size": list(nb.DEFAULT_PAPER),
        "transport": "ssh",
        "refresh_pending": not restarted,
    }
    hint = _write_result_message(
        restarted,
        (f"Added a blank page (now page {updated['page_index']} of {updated['total_pages']})."),
        (
            f"Call remarkable_canvas('{target.VissibleName}', "
            f"{updated['page_index']}) to draw on it."
        ),
    )
    return make_response(result, hint)


def _author_create_document(
    name: str,
    text: Optional[str],
    folder: Optional[str],
    defer_restart: bool = False,
) -> str:
    """Create a new native notebook (blank, or seeded with typed text)."""
    if not name:
        return make_error(
            error_type="missing_parameter",
            message="create_document requires 'name'.",
            suggestion='Call remarkable_author(method="create_document", name="My notes").',
        )

    from remarkable_mcp import notebooks as nb

    ssh_client = _get_ssh_client()
    collection = ssh_client.get_meta_items()
    items_by_id = get_items_by_id(collection)
    parent_id = _resolve_parent_id(folder or "/", items_by_id, collection)
    if parent_id is None:
        return make_error(
            error_type="folder_not_found",
            message=f"Folder not found: '{folder}'",
            suggestion=_scoped_suggestion("Use remarkable_browse('/') to see available folders."),
            did_you_mean=_folder_suggestions(collection, items_by_id),
        )

    doc_uuid = nb.new_uuid()
    page_id = nb.new_uuid()
    author_uuid = nb.new_uuid()
    page_bytes = nb.page_rm_bytes(text or "", author_uuid=author_uuid)
    content_data = nb.new_notebook_content([page_id], author_uuid)
    metadata = nb.new_document_metadata(name, parent=parent_id)

    ssh_client._ssh_command(f"mkdir -p '{XOCHITL_PATH}/{doc_uuid}'")
    ssh_client.mark_operation_dirty()
    _write_remote_bytes(ssh_client, f"{XOCHITL_PATH}/{doc_uuid}/{page_id}.rm", page_bytes)
    _write_content_file(ssh_client, doc_uuid, content_data)
    _write_metadata(ssh_client, doc_uuid, metadata)
    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)
    cached_doc = Document(
        id=doc_uuid,
        hash=doc_uuid,
        name=name,
        doc_type="DocumentType",
        parent=parent_id,
        synced=False,
        last_modified=datetime.now(),
        local_path=f"{XOCHITL_PATH}/{doc_uuid}",
    )
    _update_deferred_ssh_cache(ssh_client, restarted, document=cached_doc, file_type="notebook")

    result = {
        "created": True,
        "document": name,
        "document_id": doc_uuid,
        "page_id": page_id,
        "total_pages": 1,
        "paper_size": list(nb.DEFAULT_PAPER),
        "has_text": bool(text),
        "folder": folder or "/",
        "transport": "ssh",
        "refresh_pending": not restarted,
    }
    hint = _write_result_message(
        restarted,
        f"Created notebook '{name}'.",
        f"Call remarkable_canvas('{name}', 1) to view or draw on it.",
    )
    return make_response(result, hint)


def _cloud_author_create_document(
    client,
    name: str,
    text: Optional[str],
    folder: Optional[str],
) -> str:
    """Create a new native notebook in the reMarkable cloud."""
    from remarkable_mcp import notebooks as nb

    collection = client.get_meta_items()
    items_by_id = get_items_by_id(collection)
    parent_id = _resolve_parent_id(folder or "/", items_by_id, collection)
    if parent_id is None:
        folders = [get_item_path(i, items_by_id) for i in collection if i.is_folder]
        return make_error(
            error_type="folder_not_found",
            message=f"Folder not found: '{folder}'",
            suggestion="Use remarkable_browse('/') to see available folders.",
            did_you_mean=folders[:5] if folders else None,
        )

    from requests import RequestException

    from remarkable_mcp.sync import CloudWriteError

    try:
        created = client.create_notebook(name, parent_id, text or "")
    except (CloudWriteError, RequestException) as e:
        return make_error(
            error_type="create_document_failed",
            message=f"Failed to create notebook '{name}': {e}",
            suggestion="Use remarkable_browse('/') to check the destination folder, then retry.",
        )
    _invalidate_client_cache(client)
    result = {
        "created": True,
        "document": name,
        "document_id": created["document"].id,
        "page_id": created["page_id"],
        "total_pages": 1,
        "paper_size": list(nb.DEFAULT_PAPER),
        "has_text": bool(text),
        "folder": folder or "/",
        "transport": "cloud",
        "refresh_pending": False,
    }
    return make_response(
        result,
        f"Created notebook '{name}' in the reMarkable cloud; the tablet picks it up "
        f"on its next sync. Call remarkable_read('{name}') to verify.",
    )


def _cloud_author_draw(
    client,
    document: str,
    page: int,
    strokes: list,
    ui_submitted: bool,
) -> str:
    """Append strokes to a page of a cloud document."""
    from requests import RequestException

    from remarkable_mcp.sync import CloudWriteError

    target, error = _find_author_target(client, document)
    if error:
        return error
    content_data = _parse_content(client.download_raw_file(target, "content"))
    page_ids, error = _draw_page_ids(content_data, page, target.VissibleName)
    if error:
        return error

    try:
        drawn = client.append_page_strokes(target.ID, page_ids[page - 1], strokes)
    # ValueError covers StrokeError and pages rmscene cannot read.
    except (CloudWriteError, RequestException, ValueError) as e:
        return make_error(
            error_type="stroke_write_failed",
            message=f"Failed to write strokes to page {page} of '{target.VissibleName}': {e}",
            suggestion=(
                "Check the stroke format (points normalized [0,1]) and use "
                "remarkable_browse() to check the document, then retry."
            ),
        )
    _invalidate_client_cache(client)
    _clear_document_extraction_cache(target.ID)

    result = _draw_result(
        target.VissibleName,
        page,
        page_ids,
        strokes,
        drawn["paper_size"],
        str(content_data.get("fileType", "") or ""),
        created_overlay=drawn["created_overlay"],
        transport="cloud",
        ui_submitted=ui_submitted,
        refresh_pending=False,
    )
    return make_response(
        result,
        f"Appended {len(strokes)} stroke(s) to page {page} of '{target.VissibleName}' in "
        "the reMarkable cloud; the tablet picks them up on its next sync. Call "
        "remarkable_canvas(document, page) to view the updated page.",
    )


def _cloud_author_add_page(client, document: str) -> str:
    """Append a blank, drawable page to the end of a cloud notebook."""
    from requests import RequestException

    from remarkable_mcp import notebooks as nb
    from remarkable_mcp.sync import CloudWriteError, NotANotebookError

    target, error = _find_author_target(client, document)
    if error:
        return error

    try:
        added = client.add_notebook_page(target.ID)
    except NotANotebookError as e:
        return _not_a_notebook_error(e)
    # ValueError covers blob indexes and pages that cannot be parsed.
    except (CloudWriteError, RequestException, ValueError) as e:
        return make_error(
            error_type="add_page_failed",
            message=f"Failed to add a page to '{target.VissibleName}': {e}",
            suggestion="Use remarkable_browse() to check the document, then retry.",
        )
    _invalidate_client_cache(client)
    _clear_document_extraction_cache(target.ID)

    result = {
        "added": True,
        "document": target.VissibleName,
        "page_added": added["page_index"],
        "total_pages": added["total_pages"],
        "paper_size": list(nb.DEFAULT_PAPER),
        "transport": "cloud",
        "refresh_pending": False,
    }
    return make_response(
        result,
        f"Added a blank page (now page {added['page_index']} of {added['total_pages']}) "
        "in the reMarkable cloud; the tablet picks it up on its next sync. Call "
        f"remarkable_canvas('{target.VissibleName}', {added['page_index']}) to draw on it.",
    )


def _page_edit_error(error: Exception, page: int, doc_name: str) -> str:
    return make_error(
        error_type="page_edit_failed",
        message=f"Failed to edit page {page} of '{doc_name}': {error}",
        suggestion="Use remarkable_canvas(document, page) to check the page, then retry.",
    )


def _erase_hint(erased: int, page: int, doc_name: str, region: Optional[list]) -> str:
    scope = "inside the region" if region is not None else "on the page"
    if not erased:
        return f"No stroke {scope}; page {page} of '{doc_name}' is unchanged."
    return f"Erased {erased} stroke(s) {scope} from page {page} of '{doc_name}'."


def _text_hint(text: str, page: int, doc_name: str, detached: int) -> str:
    verb = "Replaced" if text else "Removed"
    hint = f"{verb} the typed text of page {page} of '{doc_name}'."
    if detached:
        hint += (
            f" {detached} handwritten annotation(s) were anchored to deleted text; "
            "they now sit where that text was. Check them with remarkable_canvas."
        )
    return hint


def _ssh_edit_page(
    document: str,
    page: int,
    defer_restart: bool,
    rewrite,
    *,
    notebook_only: bool,
) -> tuple:
    """Rewrite one page over SSH; return ``(response_fields, None)`` or ``(None, error)``.

    ``rewrite(original, content_data)`` returns ``(new_bytes, fields)``, with
    ``new_bytes`` None to leave the page alone. The pristine page is backed up
    to ``{pageId}.rm.bak`` once, as ``draw`` does. ``refresh_pending`` in the
    fields is true only when a write left its restart deferred.
    """
    from remarkable_mcp.page_edit import PageEditError

    ssh_client = _get_ssh_client()
    target, error = _find_author_target(ssh_client, document)
    if error:
        return None, error

    doc_uuid = target.ID
    content_raw = _read_remote_bytes(ssh_client, f"{XOCHITL_PATH}/{doc_uuid}.content")
    content_data = _parse_content(content_raw)
    page_ids, error = _draw_page_ids(content_data, page, target.VissibleName)
    if error:
        return None, error
    if notebook_only and content_data.get("fileType") != "notebook":
        return None, _not_a_notebook_error(
            ValueError(f"'{target.VissibleName}' is not a native notebook.")
        )

    rm_path = f"{XOCHITL_PATH}/{doc_uuid}/{page_ids[page - 1]}.rm"
    original = _read_remote_bytes(ssh_client, rm_path)
    try:
        new_bytes, fields = rewrite(original, content_data)
    except PageEditError as e:
        return None, _page_edit_error(e, page, target.VissibleName)

    fields["refresh_pending"] = False
    if new_bytes is not None and new_bytes != original:
        if original is not None:
            bak_path = rm_path + ".bak"
            if not _remote_file_exists(ssh_client, bak_path):
                _write_remote_bytes(ssh_client, bak_path, original)
        _write_remote_bytes(ssh_client, rm_path, new_bytes)
        restarted = _maybe_restart_xochitl(ssh_client, defer_restart)
        _update_deferred_ssh_cache(ssh_client, restarted)
        _clear_document_extraction_cache(doc_uuid)
        fields["refresh_pending"] = not restarted
    fields.update(
        document=target.VissibleName,
        page=page,
        total_pages=len(page_ids),
        transport="ssh",
    )
    return fields, None


def _author_erase(
    document: str, page: int, region: Optional[list], defer_restart: bool = False
) -> str:
    """Erase strokes from a page over SSH, all of them or those crossing ``region``."""
    from remarkable_mcp import page_edit

    def rewrite(original, _content):
        if original is None:
            return None, {"erased": 0}
        new_bytes, erased = page_edit.erase_strokes(original, region)
        return new_bytes, {"erased": erased}

    fields, error = _ssh_edit_page(document, page, defer_restart, rewrite, notebook_only=False)
    if error:
        return error
    hint = _write_result_message(
        not fields["refresh_pending"],
        _erase_hint(fields["erased"], page, fields["document"], region),
        "Call remarkable_canvas(document, page) to view the updated page.",
    )
    return make_response(fields, hint)


def _author_set_text(document: str, page: int, text: str, defer_restart: bool = False) -> str:
    """Replace the typed text of a notebook page over SSH."""
    from remarkable_mcp import notebooks as nb
    from remarkable_mcp import page_edit

    def rewrite(original, content):
        base = original
        if base is None:
            base = nb.blank_page_rm_bytes(author_uuid=nb.content_author_uuid(content))
        new_bytes, detached = page_edit.set_page_text(base, text)
        return new_bytes, {"created_page": original is None, "detached_annotations": detached}

    fields, error = _ssh_edit_page(document, page, defer_restart, rewrite, notebook_only=True)
    if error:
        return error
    hint = _write_result_message(
        not fields["refresh_pending"],
        _text_hint(text, page, fields["document"], fields["detached_annotations"]),
        "Call remarkable_read(document) to check the text.",
    )
    return make_response(fields, hint)


def _cloud_author_edit_page(client, document: str, page: int, edit) -> tuple:
    """Run a cloud page edit; return ``(response_fields, None)`` or ``(None, error)``.

    ``edit(target, page_id)`` calls the client and returns its result dict.
    """
    from requests import RequestException

    from remarkable_mcp.sync import CloudWriteError, NotANotebookError

    target, error = _find_author_target(client, document)
    if error:
        return None, error
    content_data = _parse_content(client.download_raw_file(target, "content"))
    page_ids, error = _draw_page_ids(content_data, page, target.VissibleName)
    if error:
        return None, error

    try:
        fields = edit(target, page_ids[page - 1])
    except NotANotebookError as e:
        return None, _not_a_notebook_error(e)
    # ValueError covers PageEditError, blob indexes and pages rmscene cannot read.
    except (CloudWriteError, RequestException, ValueError) as e:
        return None, _page_edit_error(e, page, target.VissibleName)
    _invalidate_client_cache(client)
    _clear_document_extraction_cache(target.ID)
    fields = dict(fields)
    fields.update(
        document=target.VissibleName,
        page=page,
        total_pages=len(page_ids),
        transport="cloud",
        refresh_pending=False,
    )
    return fields, None


def _cloud_author_erase(client, document: str, page: int, region: Optional[list]) -> str:
    """Erase strokes from a page of a cloud document."""
    fields, error = _cloud_author_edit_page(
        client,
        document,
        page,
        lambda target, page_id: client.erase_page_strokes(target.ID, page_id, region),
    )
    if error:
        return error
    return make_response(
        fields,
        f"{_erase_hint(fields['erased'], page, fields['document'], region)} The tablet "
        "picks the change up on its next sync. Call remarkable_canvas(document, page) "
        "to view the updated page.",
    )


def _cloud_author_set_text(client, document: str, page: int, text: str) -> str:
    """Replace the typed text of a page of a cloud notebook."""
    fields, error = _cloud_author_edit_page(
        client,
        document,
        page,
        lambda target, page_id: client.set_page_text(target.ID, page_id, text),
    )
    if error:
        return error
    return make_response(
        fields,
        f"{_text_hint(text, page, fields['document'], fields['detached_annotations'])} "
        "The tablet picks the change up "
        "on its next sync. Call remarkable_read(document) to check the text.",
    )


def register_write_tools():
    """Register all write tools with the MCP server."""
    # Imported lazily to break a circular import: server.py imports this module
    # at load time and immediately calls register_write_tools(), so importing
    # `mcp` at module top would re-enter a partially-initialized server module.
    from remarkable_mcp.server import mcp

    async def remarkable_author(
        method: str,
        document: Optional[str] = None,
        page: Optional[int] = None,
        strokes: Optional[list] = None,
        region: Optional[list] = None,
        name: Optional[str] = None,
        text: Optional[str] = None,
        folder: Optional[str] = None,
        defer_restart: bool = False,
        ui_submitted: bool = False,
        ctx: Context = None,
    ) -> str:
        """
        <usecase>Author and edit native reMarkable ink and notebooks. ONE compound
        write primitive with five methods: "draw" appends pen/highlighter strokes
        to a page, "erase" removes strokes from a page, "set_text" replaces or
        removes the typed text of a notebook page, "add_page" appends a blank
        drawable page to a notebook, and "create_document" creates a new notebook
        (optionally seeded with typed text). This is the single tool behind the
        interactive canvas (Save → draw, ＋Page → add_page, new notebook →
        create_document) AND model-driven markup and edits (highlighting,
        underlining, marking, erasing, rewriting text) — the model composes the
        strokes.</usecase>
        <instructions>
        Requires write mode (the default; disabled with --read-only). Support by
        transport:
        - SSH: all five methods.
        - Cloud: all five methods, also when an SSH configuration fell back to
          the cloud because the tablet was unreachable. The tablet picks the
          change up on its next sync. Every method re-reads the document on each
          commit attempt and rewrites only the page it targets, so ink, text or
          pages another device already synced to the cloud are kept (erase also
          erases synced strokes crossing its region). Edits a tablet has not
          synced yet are outside this guarantee.
        - USB web: not available (the tool is not registered).
        draw, add_page and create_document only add. erase and set_text remove
        content, the way the device eraser and keyboard do: erased strokes and
        replaced characters stay in the page as CRDT deletions, and every other
        block of the page is kept byte for byte. Over SSH every method that
        changes a page backs it up to {pageId}.rm.bak the first time. No
        confirmation prompt is shown, so only erase or replace what the user
        asked for.

        Pick the method, then pass only that method's parameters:

        - method="draw": requires `document` + `page` + `strokes`. Strokes are
          APPENDED to the page's ink. If the page has no ink layer yet (a fresh
          notebook page, or a PDF/EPUB page never annotated), a blank drawable
          layer is created automatically. Coordinates: each point is [nx, ny] or
          [nx, ny, pressure] with nx, ny in [0,1] from the page's TOP-LEFT; the
          tool maps them to the page's own paper_size so the same payload works on
          any device. (PDF-backed pages currently use the same map; precise PDF
          overlay placement is a follow-up.)

        - method="erase": requires `document` + `page`. Without `region` it
          erases EVERY stroke on the page; with `region` = [x0, y0, x1, y1]
          (normalized, top-left origin, like draw) it erases each stroke with a
          point inside that rectangle. Typed text is left alone. Works on
          notebooks and PDF/EPUB annotation layers.

        - method="set_text": requires `document` + `page` + `text`. Replaces the
          page's whole typed text with `text` (same line prefixes as
          create_document); text="" removes it. Only the characters that differ
          are deleted or inserted, like the device keyboard, so handwriting
          anchored to unchanged text follows its line when lines are added or
          removed above it. Ink anchored to deleted text stays where that text
          was; the response counts it in detached_annotations. Ink drawn freely on the
          page never moves. To change one line, read the page with
          remarkable_read first (its typed text carries the same line
          prefixes) and send the full text back with that line edited. Native
          notebooks only.

        - method="add_page": requires `document`. Appends one blank page to the END
          of a native notebook and returns its 1-based page number. Only native
          notebooks support this (PDF/EPUB pages already exist).

        - method="create_document": requires `name`. Creates a new native notebook
          in `folder` (default root). Leave `text` EMPTY for a blank notebook —
          that is the default and the correct choice. Only pass `text` when the
          user EXPLICITLY asks for specific typed content; never invent a title,
          placeholder, or "created by" line. Returns the new document id and
          first-page geometry.

        The interactive canvas calls this exact tool via the MCP Apps bridge,
        passing ui_submitted=true for draw (the human already chose Save). A model
        calling it directly should omit ui_submitted.
        </instructions>
        <parameters>
        - method: "draw" | "erase" | "set_text" | "add_page" | "create_document".
        - document: Target document name/path/id (draw, erase, set_text, add_page).
        - page: 1-based page number (draw, erase, set_text).
        - strokes: List of stroke dicts (draw). Each:
            {"points": [[nx, ny], [nx, ny, pressure], ...],
             "tool": "fineliner" | "highlighter" | int,
             "color": "black" | "yellow" | ...,
             "width": <optional float>, "thickness_scale": <optional float>}
        - region: Optional [x0, y0, x1, y1] rectangle in [0,1] (erase). Omit it
            to erase the whole page's ink.
        - name: Title of the new notebook (create_document).
        - text: Typed text for the first page (create_document, optional) or the
            page's new text (set_text, required; "" removes it). For
            create_document omit it unless the user explicitly requested specific
            content; never fabricate placeholder text. Paragraphs split on
            newlines; a line prefix sets the native paragraph style: "# " title,
            "## " heading, "### " subheading, "- " or "* " bullet, "  - "
            second-level bullet, "1. " numbered item (the device renumbers),
            "- [ ] " checkbox, "- [x] " checked checkbox.
            Other lines are body text. Inline bold/italic is not supported.
        - folder: Destination folder path (create_document; default "/").
        - ui_submitted: Set by the canvas app when the user clicked Save. Models omit it.
        - defer_restart: SSH only. Skip the xochitl restart for this write. Call
          remarkable_refresh() once after the batch. The response sets
          refresh_pending=true while a refresh is owed. Ignored in cloud mode
          (no xochitl; the tablet picks the change up on its next sync).
        </parameters>
        <examples>
        - remarkable_author(method="draw", document="Ideas", page=1,
            strokes=[{"points": [[0.1,0.2],[0.8,0.2]], "tool": "highlighter", "color": "yellow"}])
        - remarkable_author(method="erase", document="Ideas", page=1,
            region=[0.0, 0.0, 1.0, 0.25])  # strokes in the top quarter
        - remarkable_author(method="erase", document="Ideas", page=2)  # all ink
        - remarkable_author(method="set_text", document="Ideas", page=1,
            text="# Ideas\n- First\n- Second")
        - remarkable_author(method="set_text", document="Ideas", page=1, text="")
        - remarkable_author(method="add_page", document="Ideas")
        - remarkable_author(method="create_document", name="Sketches")
        - remarkable_author(method="create_document", name="Meeting notes",
            text="Agenda\nFollow-ups")  # only when the user supplied that text
        - remarkable_author(method="create_document", name="Sprint",
            text="# Sprint 12\n- Ship export\n- [ ] Review PR\n- [x] Fix CI")
        </examples>
        """

        validation_error = _validate_author_request(
            method,
            document,
            page,
            strokes,
            name,
            text,
        )
        if validation_error:
            return validation_error

        def _impl() -> str:
            error = _require_write_transport()
            if error:
                return error

            # An SSH config whose tablet was unreachable has fallen back to the
            # cloud client by now (_get_ssh_client() below resolves it first),
            # so the SSH methods must not run against it.
            if _is_cloud_mode() or is_cloud_fallback_active():
                client = _get_ssh_client()
                if method == "draw":
                    return _cloud_author_draw(client, document, page, strokes, ui_submitted)
                if method == "erase":
                    return _cloud_author_erase(client, document, page, region)
                if method == "set_text":
                    return _cloud_author_set_text(client, document, page, text)
                if method == "add_page":
                    return _cloud_author_add_page(client, document)
                return _cloud_author_create_document(client, name, text, folder)

            if method == "draw":
                return _author_draw(document, page, strokes, ui_submitted, defer_restart)
            if method == "erase":
                return _author_erase(document, page, region, defer_restart)
            if method == "set_text":
                return _author_set_text(document, page, text, defer_restart)
            if method == "add_page":
                return _author_add_page(document, defer_restart)
            if method == "create_document":
                return _author_create_document(name, text, folder, defer_restart)
            raise AssertionError(f"Validated author method is unsupported: {method}")

        ssh_client = _get_ssh_client()
        if isinstance(ssh_client, SSHClient):
            return await _run_ssh_tool_operation(
                ssh_client,
                f"author-{method}",
                _impl,
                defer_restart=defer_restart,
            )
        return await asyncio.to_thread(_impl)

    # USB web has no write-back path for native notebooks, so the tool is only
    # exposed over SSH and cloud. Clients on USB web don't see a tool they
    # couldn't use.
    if _is_ssh_mode() or _is_cloud_mode():
        mcp.tool(annotations=WRITE_ANNOTATIONS)(remarkable_author)

    @mcp.tool(annotations=UPLOAD_ANNOTATIONS)
    async def remarkable_upload(
        file_path: str,
        parent_folder: str = "/",
        document_name: Optional[str] = None,
        defer_restart: bool = False,
    ) -> str:
        """
        <usecase>Upload a PDF or EPUB file to the reMarkable tablet.</usecase>
        <instructions>
        Uploads a local file to the tablet. Only PDF and EPUB formats
        are supported. Works in all three transports:
        - Cloud: uploaded via the sync protocol; supports parent_folder + document_name
        - SSH: transferred over SSH, metadata created; supports parent_folder + document_name
        - USB web: uploaded via POST /upload. The multipart filename carries
          document_name, parent_folder is ignored, and the tablet web service
          chooses the destination folder.

        Requires write mode (the default; disabled with --read-only).
        </instructions>
        <parameters>
        - file_path: Absolute path to the local PDF or EPUB file
        - parent_folder: Destination folder path on tablet (default: root "/").
          Honored in cloud and SSH modes; ignored by the USB web interface.
        - document_name: Display name on tablet (default: filename without
          extension). Honored in every mode; USB web uses it as the uploaded filename.
        - defer_restart: SSH only. When True, skip the xochitl restart that
          normally makes the upload visible. Use this for every upload in a
          batch, then call remarkable_refresh() ONCE at the end. Each restart
          forces a full document-store rescan that briefly destabilises the SSH
          link, so deferring turns N restarts (and N races) into one. The
          response sets "refresh_pending": true while a refresh is owed. Ignored
          in cloud/USB modes (no xochitl).
        </parameters>
        <examples>
        - remarkable_upload("/tmp/paper.pdf")
        - remarkable_upload("/tmp/book.epub", parent_folder="/Books")
        - remarkable_upload("/tmp/report.pdf", document_name="Q4 Report")
        - # batch import: defer every upload, refresh once at the end
          remarkable_upload("/tmp/a.pdf", defer_restart=True)
          remarkable_upload("/tmp/b.pdf", defer_restart=True)
          remarkable_refresh()
        </examples>
        """

        def _impl() -> str:
            error = _require_write_transport()
            if error:
                return error

            try:
                # Validate file
                if not os.path.isfile(file_path):
                    return make_error(
                        error_type="file_not_found",
                        message=f"File not found: '{file_path}'",
                        suggestion="Provide an absolute path to an existing PDF or EPUB file.",
                    )

                ext = os.path.splitext(file_path)[1].lower().lstrip(".")
                if ext not in ("pdf", "epub"):
                    return make_error(
                        error_type="unsupported_format",
                        message=f"Unsupported file format: '.{ext}'",
                        suggestion="Only PDF and EPUB files can be uploaded to reMarkable.",
                    )

                # Cloud mode: upload via the sync v3/v4 blob protocol
                if _is_cloud_mode():
                    client = get_rmapi()
                    collection = client.get_meta_items()
                    items_by_id = get_items_by_id(collection)
                    parent_id = _resolve_parent_id(parent_folder, items_by_id, collection)
                    if parent_id is None:
                        return make_error(
                            error_type="folder_not_found",
                            message=f"Folder not found: '{parent_folder}'",
                            suggestion=_scoped_suggestion(
                                "Use remarkable_browse('/') to see available folders."
                            ),
                            did_you_mean=_folder_suggestions(collection, items_by_id),
                        )

                    name = document_name or os.path.splitext(os.path.basename(file_path))[0]
                    with open(file_path, "rb") as f:
                        data = f.read()
                    doc = client.upload_document(data, name, ext, parent_id)
                    return make_response(
                        {
                            "uploaded": True,
                            "name": name,
                            "uuid": doc.id,
                            "format": ext,
                            "parent_folder": parent_folder,
                            "transport": "cloud",
                        },
                        "Document uploaded to the reMarkable cloud. "
                        "Use remarkable_browse() to verify it appears.",
                    )

                # USB web mode: simple HTTP upload
                if _is_usb_web_mode():
                    root = _root_path()
                    if root != "/":
                        return make_error(
                            error_type="root_path_unsupported",
                            message=(
                                "USB web uploads cannot be kept inside "
                                f"REMARKABLE_ROOT_PATH ('{root}')."
                            ),
                            suggestion=(
                                "The USB web interface has no folder argument, so the "
                                "tablet chooses the destination. Use SSH or cloud mode "
                                "to upload while REMARKABLE_ROOT_PATH is set."
                            ),
                        )

                    _upload_via_usb_web(file_path, document_name)

                    name = document_name or os.path.splitext(os.path.basename(file_path))[0]

                    # Clear cached documents
                    client = get_rmapi()
                    _invalidate_client_cache(client)

                    result = {
                        "uploaded": True,
                        "name": name,
                        "format": ext,
                        "transport": "usb-web",
                    }
                    if parent_folder != "/":
                        result["note"] = (
                            "USB web ignores parent_folder. The tablet web "
                            "service chooses the destination folder. Use SSH or "
                            "cloud mode for explicit folder placement."
                        )
                    return make_response(
                        result,
                        "Document uploaded via USB web interface. "
                        "Use remarkable_browse() to verify.",
                    )

                # SSH mode: full upload with metadata
                ssh_client = _get_ssh_client()
                collection = ssh_client.get_meta_items()
                items_by_id = get_items_by_id(collection)

                # Resolve parent folder
                parent_id = _resolve_parent_id(parent_folder, items_by_id, collection)
                if parent_id is None:
                    return make_error(
                        error_type="folder_not_found",
                        message=f"Folder not found: '{parent_folder}'",
                        suggestion=_scoped_suggestion(
                            "Use remarkable_browse('/') to see available folders."
                        ),
                        did_you_mean=_folder_suggestions(collection, items_by_id),
                    )

                # Generate UUID and set name
                doc_uuid = str(uuid.uuid4())
                name = document_name or os.path.splitext(os.path.basename(file_path))[0]
                timestamp_ms = str(int(time.time() * 1000))

                # Upload the file
                remote_file = f"{XOCHITL_PATH}/{doc_uuid}.{ext}"
                _upload_file_bytes(ssh_client, file_path, remote_file)

                # Create metadata
                metadata = {
                    "visibleName": name,
                    "type": "DocumentType",
                    "parent": parent_id,
                    "deleted": False,
                    "pinned": False,
                    "lastModified": timestamp_ms,
                    "metadatamodified": True,
                    "modified": True,
                    "synced": False,
                    "version": 0,
                }
                _write_metadata(ssh_client, doc_uuid, metadata)

                # Create content file
                content_data = {
                    "fileType": ext,
                }
                _write_content_file(ssh_client, doc_uuid, content_data)

                # Create the document directory (required by xochitl)
                ssh_client._ssh_command(f"mkdir -p '{XOCHITL_PATH}/{doc_uuid}'")
                ssh_client.mark_operation_dirty()

                # Restart xochitl to pick up changes (unless deferred for a batch)
                restarted = _maybe_restart_xochitl(ssh_client, defer_restart)

                cached_doc = Document(
                    id=doc_uuid,
                    hash=doc_uuid,
                    name=name,
                    doc_type="DocumentType",
                    parent=parent_id,
                    synced=False,
                    last_modified=datetime.now(),
                    local_path=f"{XOCHITL_PATH}/{doc_uuid}",
                )
                _update_deferred_ssh_cache(
                    ssh_client, restarted, document=cached_doc, file_type=ext
                )

                return make_response(
                    {
                        "uploaded": True,
                        "name": name,
                        "uuid": doc_uuid,
                        "format": ext,
                        "parent_folder": parent_folder,
                        "remote_path": remote_file,
                        "transport": "ssh",
                        "refresh_pending": not restarted,
                    },
                    _write_result_message(
                        restarted,
                        "Document uploaded successfully.",
                        "Use remarkable_browse() to verify it appears.",
                    ),
                )

            except SSHReliabilityError:
                raise
            except Exception as e:
                transport = "USB web" if _is_usb_web_mode() else "SSH"
                return make_error(
                    error_type="upload_failed",
                    message=f"Upload failed: {e}",
                    suggestion=f"Check {transport} connection and try again.",
                )

        if _is_ssh_mode():
            ssh_client = _get_ssh_client()
            if isinstance(ssh_client, SSHClient):
                return await _run_ssh_tool_operation(
                    ssh_client,
                    "upload",
                    _impl,
                    defer_restart=defer_restart,
                )
        if _is_usb_web_mode():
            usb_client = get_rmapi()
            run_operation = getattr(type(usb_client), "run_operation_async", None)
            if callable(run_operation):
                return await run_operation(usb_client, "upload", _impl)
        return await asyncio.to_thread(_impl)

    @mcp.tool(annotations=UPLOAD_ANNOTATIONS)
    async def remarkable_markdown_to_pdf(
        markdown: str,
        document_name: str = "Markdown",
        parent_folder: str = "/",
        defer_restart: bool = False,
    ) -> str:
        """
        <usecase>Render Markdown text as a PDF and upload it to the reMarkable tablet.</usecase>
        <instructions>
        Use this when the user wants notes, reports, summaries, or other Markdown
        content written back to the tablet without first creating a local file.
        Headings, lists, tables, links, blockquotes, and code blocks are rendered
        into a paginated A4 PDF. Raw HTML is escaped and image assets are omitted
        so rendering never reads local files or fetches remote content.

        Works in all three transports:
        - Cloud: sync upload with parent_folder and document_name
        - SSH: filesystem upload with parent_folder and document_name
        - USB web: upload whose multipart filename is document_name + ".pdf";
          parent_folder is ignored and the tablet web service chooses the folder.

        Requires write mode (the default; disabled with --read-only).
        </instructions>
        <parameters>
        - markdown: Markdown source text. Must not be empty.
        - document_name: Display name on the tablet (default: "Markdown").
        - parent_folder: Destination folder (default: root "/"). USB web ignores
          this parameter because its upload endpoint has no folder argument.
        - defer_restart: SSH only. When True, skip the xochitl restart and call
          remarkable_refresh() once after the batch. Forwarded exactly like
          remarkable_upload; ignored in cloud and USB web modes.
        </parameters>
        <examples>
        - remarkable_markdown_to_pdf("# Meeting Notes\\n\\n- Follow up with Sam")
        - remarkable_markdown_to_pdf(
            "# Q4 Report\\n\\nRevenue increased **20%**.",
            document_name="Q4 Report",
            parent_folder="/Reports",
          )
        - remarkable_markdown_to_pdf(
            "# Batch item", document_name="Item 1", defer_restart=True
          )
          remarkable_refresh()
        </examples>
        """
        from remarkable_mcp.markdown_pdf import render_markdown_pdf

        try:
            pdf_bytes = await asyncio.to_thread(render_markdown_pdf, markdown)
        except Exception as e:
            return make_error(
                error_type="render_failed",
                message=f"Failed to render Markdown as PDF: {e}",
                suggestion="Provide non-empty Markdown text and try again.",
            )

        import tempfile

        with tempfile.TemporaryDirectory() as temp_dir:
            pdf_path = os.path.join(temp_dir, "document.pdf")
            with open(pdf_path, "wb") as pdf_file:
                pdf_file.write(pdf_bytes)
            return await remarkable_upload(
                pdf_path,
                parent_folder=parent_folder,
                document_name=document_name,
                defer_restart=defer_restart,
            )

    if _is_ssh_mode() or _is_cloud_mode():

        @mcp.tool(annotations=MKDIR_ANNOTATIONS)
        async def remarkable_mkdir(
            folder_name: str,
            parent: str = "/",
            defer_restart: bool = False,
        ) -> str:
            """
            <usecase>Create a new folder on the reMarkable tablet.</usecase>
            <instructions>
            Creates a folder in the tablet's document hierarchy. In SSH mode the
            folder appears after xochitl restarts; in cloud mode it syncs to all
            your devices.

            Works in cloud and SSH modes (default; --read-only disables). Not available over the
            USB web interface (the firmware exposes no folder-create endpoint).
            </instructions>
            <parameters>
            - folder_name: Name of the new folder
            - parent: Parent folder path (default: root "/")
            - defer_restart: SSH only. Skip the xochitl restart so a batch of
              writes can refresh once via remarkable_refresh() instead of once
              per write. Sets "refresh_pending": true. Ignored in cloud mode.
            </parameters>
            <examples>
            - remarkable_mkdir("Projects")
            - remarkable_mkdir("2024", parent="/Archive")
            </examples>
            """

            def _impl() -> str:
                error = _require_managed_write_mode()
                if error:
                    return error

                if _is_cloud_mode():
                    return _cloud_mkdir(folder_name, parent)

                try:
                    ssh_client = _get_ssh_client()
                    collection = ssh_client.get_meta_items()
                    items_by_id = get_items_by_id(collection)

                    # Resolve parent
                    parent_id = _resolve_parent_id(parent, items_by_id, collection)
                    if parent_id is None:
                        return make_error(
                            error_type="folder_not_found",
                            message=f"Parent folder not found: '{parent}'",
                            suggestion=_scoped_suggestion(
                                "Use remarkable_browse('/') to see available folders."
                            ),
                            did_you_mean=_folder_suggestions(collection, items_by_id),
                        )

                    # Generate UUID
                    doc_uuid = str(uuid.uuid4())
                    timestamp_ms = str(int(time.time() * 1000))

                    # Create metadata for folder
                    metadata = {
                        "visibleName": folder_name,
                        "type": "CollectionType",
                        "parent": parent_id,
                        "deleted": False,
                        "pinned": False,
                        "lastModified": timestamp_ms,
                        "metadatamodified": True,
                        "modified": True,
                        "synced": False,
                        "version": 0,
                    }
                    _write_metadata(ssh_client, doc_uuid, metadata)

                    # Restart xochitl (unless deferred for a batch)
                    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)

                    cached_folder = Document(
                        id=doc_uuid,
                        hash=doc_uuid,
                        name=folder_name,
                        doc_type="CollectionType",
                        parent=parent_id,
                        synced=False,
                        last_modified=datetime.now(),
                        local_path=f"{XOCHITL_PATH}/{doc_uuid}",
                    )
                    _update_deferred_ssh_cache(ssh_client, restarted, document=cached_folder)

                    return make_response(
                        {
                            "created": True,
                            "folder_name": folder_name,
                            "uuid": doc_uuid,
                            "parent": parent,
                            "refresh_pending": not restarted,
                        },
                        _write_result_message(restarted, "Folder created."),
                    )

                except SSHReliabilityError:
                    raise
                except Exception as e:
                    return make_error(
                        error_type="mkdir_failed",
                        message=f"Failed to create folder: {e}",
                        suggestion="Check SSH connection and try again.",
                    )

            if _is_ssh_mode():
                ssh_client = _get_ssh_client()
                if isinstance(ssh_client, SSHClient):
                    return await _run_ssh_tool_operation(
                        ssh_client,
                        "mkdir",
                        _impl,
                        defer_restart=defer_restart,
                    )
            return await asyncio.to_thread(_impl)

        @mcp.tool(annotations=MOVE_ANNOTATIONS)
        async def remarkable_move(
            document: str,
            dest_folder: str,
            defer_restart: bool = False,
        ) -> str:
            """
            <usecase>Move a document or folder to a different location.</usecase>
            <instructions>
            Moves a document or folder by updating its parent reference in the metadata.
            Find the document name with remarkable_browse() first.

            Works in cloud and SSH modes (default; --read-only disables). Not available over the
            USB web interface.
            </instructions>
            <parameters>
            - document: Name or path of the document/folder to move
            - dest_folder: Destination folder path (use "/" for root)
            - defer_restart: SSH only. Skip the xochitl restart so a batch of
              writes can refresh once via remarkable_refresh() instead of once
              per write. Sets "refresh_pending": true. Ignored in cloud mode.
            </parameters>
            <examples>
            - remarkable_move("Meeting Notes", "/Archive")
            - remarkable_move("Old Project", "/Archive/2023")
            </examples>
            """

            def _impl() -> str:
                error = _require_managed_write_mode()
                if error:
                    return error

                if _is_cloud_mode():
                    return _cloud_move(document, dest_folder)

                try:
                    ssh_client = _get_ssh_client()
                    collection = ssh_client.get_meta_items()
                    items_by_id = get_items_by_id(collection)

                    # Find the document
                    target = _resolve_document(document, collection, items_by_id)
                    if not target:
                        return _document_not_found(document, collection, items_by_id)

                    # Find the destination folder
                    dest_id = _resolve_parent_id(dest_folder, items_by_id, collection)
                    if dest_id is None:
                        return make_error(
                            error_type="folder_not_found",
                            message=f"Destination folder not found: '{dest_folder}'",
                            suggestion=_scoped_suggestion(
                                "Use remarkable_browse('/') to see available folders."
                            ),
                            did_you_mean=_folder_suggestions(collection, items_by_id),
                        )

                    # Prevent moving a folder into itself or a descendant
                    if target.is_folder:
                        if dest_id == target.ID:
                            return make_error(
                                error_type="invalid_move",
                                message="Cannot move a folder into itself",
                                suggestion="Choose a different destination folder.",
                            )
                        # Walk up from dest to check for cycles
                        check_id = dest_id
                        while check_id and check_id in items_by_id:
                            if check_id == target.ID:
                                return make_error(
                                    error_type="invalid_move",
                                    message="Cannot move a folder into one of its subfolders",
                                    suggestion=(
                                        "Choose a destination that is not inside the folder "
                                        "being moved."
                                    ),
                                )
                            parent_item = items_by_id[check_id]
                            check_id = parent_item.Parent if hasattr(parent_item, "Parent") else ""

                    # Read existing metadata
                    meta_content = ssh_client._scp_download(f"{XOCHITL_PATH}/{target.ID}.metadata")
                    metadata = json.loads(meta_content.decode("utf-8"))

                    old_path = _display_path(get_item_path(target, items_by_id))

                    # Update parent
                    metadata["parent"] = dest_id
                    metadata["lastModified"] = str(int(time.time() * 1000))
                    metadata["metadatamodified"] = True
                    _write_metadata(ssh_client, target.ID, metadata)

                    # Restart xochitl (unless deferred for a batch)
                    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)

                    target.parent = dest_id
                    target.last_modified = datetime.now()
                    _update_deferred_ssh_cache(ssh_client, restarted, document=target)

                    return make_response(
                        {
                            "moved": True,
                            "name": target.VissibleName,
                            "from": old_path,
                            "to": dest_folder,
                            "refresh_pending": not restarted,
                        },
                        _write_result_message(restarted, "Document moved."),
                    )

                except SSHReliabilityError:
                    raise
                except Exception as e:
                    return make_error(
                        error_type="move_failed",
                        message=f"Failed to move document: {e}",
                        suggestion="Check SSH connection and try again.",
                    )

            if _is_ssh_mode():
                ssh_client = _get_ssh_client()
                if isinstance(ssh_client, SSHClient):
                    return await _run_ssh_tool_operation(
                        ssh_client,
                        "move",
                        _impl,
                        defer_restart=defer_restart,
                    )
            return await asyncio.to_thread(_impl)

        @mcp.tool(annotations=RENAME_ANNOTATIONS)
        async def remarkable_rename(
            document: str,
            new_name: str,
            defer_restart: bool = False,
        ) -> str:
            """
            <usecase>Rename a document or folder on the reMarkable tablet.</usecase>
            <instructions>
            Changes the display name of a document or folder by updating its metadata.
            Find the document name with remarkable_browse() first.

            Works in cloud and SSH modes (default; --read-only disables). Not available over the
            USB web interface.
            </instructions>
            <parameters>
            - document: Current name or path of the document/folder
            - new_name: New display name
            - defer_restart: SSH only. Skip the xochitl restart so a batch of
              writes can refresh once via remarkable_refresh() instead of once
              per write. Sets "refresh_pending": true. Ignored in cloud mode.
            </parameters>
            <examples>
            - remarkable_rename("Untitled", "Meeting Notes 2024-01-15")
            - remarkable_rename("/Work/Draft", "Final Report")
            </examples>
            """

            def _impl() -> str:
                error = _require_managed_write_mode()
                if error:
                    return error

                if _is_cloud_mode():
                    return _cloud_rename(document, new_name)

                try:
                    ssh_client = _get_ssh_client()
                    collection = ssh_client.get_meta_items()
                    items_by_id = get_items_by_id(collection)

                    # Find the document
                    target = _resolve_document(document, collection, items_by_id)
                    if not target:
                        return _document_not_found(document, collection, items_by_id)

                    # Read existing metadata
                    meta_content = ssh_client._scp_download(f"{XOCHITL_PATH}/{target.ID}.metadata")
                    metadata = json.loads(meta_content.decode("utf-8"))

                    old_name = metadata.get("visibleName", target.VissibleName)

                    # Update name
                    metadata["visibleName"] = new_name
                    metadata["lastModified"] = str(int(time.time() * 1000))
                    metadata["metadatamodified"] = True
                    _write_metadata(ssh_client, target.ID, metadata)

                    # Restart xochitl (unless deferred for a batch)
                    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)

                    target.name = new_name
                    target.last_modified = datetime.now()
                    _update_deferred_ssh_cache(ssh_client, restarted, document=target)

                    return make_response(
                        {
                            "renamed": True,
                            "old_name": old_name,
                            "new_name": new_name,
                            "refresh_pending": not restarted,
                        },
                        _write_result_message(restarted, "Document renamed."),
                    )

                except SSHReliabilityError:
                    raise
                except Exception as e:
                    return make_error(
                        error_type="rename_failed",
                        message=f"Failed to rename document: {e}",
                        suggestion="Check SSH connection and try again.",
                    )

            if _is_ssh_mode():
                ssh_client = _get_ssh_client()
                if isinstance(ssh_client, SSHClient):
                    return await _run_ssh_tool_operation(
                        ssh_client,
                        "rename",
                        _impl,
                        defer_restart=defer_restart,
                    )
            return await asyncio.to_thread(_impl)

        @mcp.tool(annotations=DELETE_ANNOTATIONS)
        async def remarkable_delete(
            document: str,
            defer_restart: bool = False,
            permanent: bool = False,
            *,
            confirmation: Annotated[
                ElicitationResult[_DeleteConfirmation],
                Resolve(_resolve_delete_confirmation),
            ],
            confirmation_available: Annotated[bool, Resolve(_delete_confirmation_available)],
        ) -> str:
            """
            <usecase>Delete a document or folder on the reMarkable tablet.</usecase>
            <instructions>
            DESTRUCTIVE operation. By default the item is moved to the tablet's
            Trash and remains recoverable. In SSH mode only, permanent=True removes
            the resolved UUID and all sidecar files instead; use that only when the
            user explicitly asked for permanent deletion.

            Works in cloud and SSH modes (default; --read-only disables). Not available over the
            USB web interface.

            If the client supports elicitation, this tool asks the user to confirm
            before deleting. If the client cannot show a confirmation prompt, the
            delete is refused unless REMARKABLE_SKIP_CONFIRM=1 is set (for headless
            automation).
            </instructions>
            <parameters>
            - document: Name or path of the document/folder to delete
            - defer_restart: SSH only. Skip the xochitl restart so a batch of
              deletes can refresh once via remarkable_refresh() instead of once
              per delete. Sets "refresh_pending": true. Ignored in cloud mode.
            - permanent: SSH only. Permanently remove the resolved document/folder
              files instead of moving the item to Trash (default: False).
            </parameters>
            <examples>
            - remarkable_delete("Old Notes")
            - remarkable_delete("/Books/Archive/Old Draft")
            </examples>
            """
            error = _require_managed_write_mode()
            if error:
                return error

            abort = _delete_confirmation_abort(confirmation, confirmation_available, document)
            if abort:
                return abort

            if _is_cloud_mode():
                if permanent:
                    return make_error(
                        error_type="permanent_delete_unsupported",
                        message="Permanent deletion is not supported in cloud mode.",
                        suggestion=(
                            "Delete normally to move the item to Trash, then empty "
                            "Trash from a reMarkable app or tablet."
                        ),
                    )
                return await asyncio.to_thread(_cloud_delete, document)

            def _impl() -> str:
                try:
                    ssh_client = _get_ssh_client()
                    collection = ssh_client.get_meta_items()
                    items_by_id = get_items_by_id(collection)

                    # Find the document
                    target = _resolve_document(document, collection, items_by_id)
                    if not target:
                        return _document_not_found(document, collection, items_by_id)

                    doc_path = _display_path(get_item_path(target, items_by_id))

                    if permanent:
                        if target.is_folder and any(
                            item.Parent == target.ID for item in collection
                        ):
                            return make_error(
                                error_type="folder_not_empty",
                                message=(
                                    f"Cannot permanently delete non-empty folder "
                                    f"'{target.VissibleName}'."
                                ),
                                suggestion=(
                                    "Permanently delete its child documents and "
                                    "folders first, or omit permanent=True to move "
                                    "the whole folder to Trash."
                                ),
                            )
                        _permanently_delete_ssh_entry(ssh_client, target.ID)
                    else:
                        meta_content = ssh_client._scp_download(
                            f"{XOCHITL_PATH}/{target.ID}.metadata"
                        )
                        metadata = json.loads(meta_content.decode("utf-8"))
                        metadata["parent"] = "trash"
                        metadata["deleted"] = False
                        metadata["lastModified"] = str(int(time.time() * 1000))
                        metadata["metadatamodified"] = True
                        try:
                            metadata["version"] = int(metadata.get("version", 0)) + 1
                        except (TypeError, ValueError):
                            metadata["version"] = 1
                        _write_metadata(ssh_client, target.ID, metadata)

                    # Restart xochitl (unless deferred for a batch)
                    restarted = _maybe_restart_xochitl(ssh_client, defer_restart)

                    _update_deferred_ssh_cache(ssh_client, restarted, remove_id=target.ID)
                    _clear_document_extraction_cache(target.ID)

                    return make_response(
                        {
                            "deleted": True,
                            "name": target.VissibleName,
                            "path": doc_path,
                            "type": "folder" if target.is_folder else "document",
                            "permanent": permanent,
                            "refresh_pending": not restarted,
                        },
                        _write_result_message(
                            restarted,
                            (
                                "Document permanently deleted."
                                if permanent
                                else "Document moved to Trash."
                            ),
                            "It will no longer appear in the active library.",
                        ),
                    )

                except SSHReliabilityError:
                    raise
                except Exception as e:
                    return make_error(
                        error_type="delete_failed",
                        message=f"Failed to delete document: {e}",
                        suggestion="Check SSH connection and try again.",
                    )

            ssh_client = _get_ssh_client()
            if isinstance(ssh_client, SSHClient):
                return await _run_ssh_tool_operation(
                    ssh_client,
                    "delete",
                    _impl,
                    defer_restart=defer_restart,
                )
            return await asyncio.to_thread(_impl)

    async def remarkable_refresh() -> str:
        """
        <usecase>Restart xochitl once to apply writes made with
        defer_restart=True (or with REMARKABLE_DEFER_RESTART set).</usecase>
        <instructions>
        SSH only. Each write normally restarts xochitl so the change becomes
        visible, but every restart forces a full document-store rescan that
        briefly destabilises the SSH link. For a batch of writes, pass
        defer_restart=True to each one and then call this tool ONCE at the end:
        it pays the restart cost a single time instead of once per write,
        eliminating the per-write race and the redundant rescans.

        Once this server process has confirmed a clean refresh state, calling it
        again with nothing pending is a no-op. The first explicit refresh in a
        new process still restarts xochitl because pending work from an earlier
        process cannot be inferred safely from memory.
        Requires write mode (the default; disabled with --read-only).
        </instructions>
        <parameters>(none)</parameters>
        <examples>
        - remarkable_upload("/tmp/a.pdf", defer_restart=True)
          remarkable_upload("/tmp/b.pdf", defer_restart=True)
          remarkable_refresh()
        </examples>
        """

        error = _require_write_transport()
        if error:
            return error

        ssh_client = None
        try:
            ssh_client = _get_ssh_client()
            did_refresh = True
            refresh_pending = False
            if isinstance(ssh_client, SSHClient):
                did_refresh = await ssh_client._refresh_coordinator.refresh_explicit(
                    lambda: _refresh_ssh_client(ssh_client)
                )
                refresh_pending = ssh_client._refresh_coordinator.diagnostics()["deferred_dirty"]
            else:
                await asyncio.to_thread(_restart_xochitl, ssh_client)
                _invalidate_client_cache(ssh_client)
            if not did_refresh:
                return make_response(
                    {"refreshed": False, "transport": "ssh", "refresh_pending": False},
                    "No deferred SSH writes were pending, so xochitl was not restarted.",
                )
            if refresh_pending:
                return make_response(
                    {"refreshed": True, "transport": "ssh", "refresh_pending": True},
                    "xochitl restarted successfully, but a concurrent deferred write "
                    "finished outside that refresh barrier. Do not repeat the write; "
                    "call remarkable_refresh() once more.",
                )
            return make_response(
                {"refreshed": True, "transport": "ssh", "refresh_pending": False},
                "xochitl restarted and fresh SSH readiness was confirmed; "
                "any deferred changes are now visible. "
                "Use remarkable_browse() to verify.",
            )
        except Exception as e:
            if ssh_client is not None:
                _invalidate_client_cache(ssh_client)
            return _pending_refresh_error(
                error_type="refresh_failed",
                message=f"Failed to refresh tablet UI: {e}",
                suggestion=(
                    "Do not repeat any writes. Wake and unlock the tablet, verify a "
                    "fresh SSH connection, then retry only the refresh."
                ),
            )

    # Refreshing is meaningful only for the SSH transport's xochitl restart;
    # cloud/USB clients have no equivalent, so the tool is hidden there.
    if _is_ssh_mode():
        mcp.tool(annotations=WRITE_ANNOTATIONS)(remarkable_refresh)
