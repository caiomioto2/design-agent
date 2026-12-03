"""Docker Cloud Sandboxes (`sbx --cloud`) runner: one cloud microVM per thread."""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deepagents.backends.protocol import ExecuteResponse
from deepagents.backends.sandbox import MAX_OUTPUT_BYTES

from design_agent.runtime.sandbox.docker import (
    AGENT_DIRS,
    AGENT_HOME,
    DEFAULT_TIMEOUT_SECONDS,
    STAGED_DIRS,
    SandboxUnavailableError,
)


@dataclass
class _CloudSandbox:
    name: str
    last_used: float = field(default_factory=time.monotonic)


class SbxSandboxRunner:
    """Creates, reuses and reaps per-thread Docker Cloud Sandboxes via `sbx --cloud`."""

    def __init__(
        self,
        *,
        template: str,
        idle_ttl_seconds: int = 600,
        sbx: str = "sbx",
        prefix: str = "design-agent",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.template = template
        self.idle_ttl_seconds = idle_ttl_seconds
        self._sbx = sbx
        self._prefix = prefix
        self._clock = clock
        self._lock = threading.Lock()
        self._sandboxes: dict[str, _CloudSandbox] = {}

    def _binary(self) -> str:
        resolved = shutil.which(self._sbx)
        if resolved:
            return resolved
        fallback = Path.home() / ".docker/sbx/bin/sbx"
        if self._sbx == "sbx" and fallback.is_file():
            return str(fallback)
        raise SandboxUnavailableError(
            "sbx is not installed or not on PATH; install docker-sbx first"
        )

    def _run(
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = 120,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        binary = self._binary()
        result = subprocess.run(  # noqa: S603 - resolved sbx executable, fixed argv
            [binary, "--cloud", *args],
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if check and result.returncode != 0:
            lines = [
                line
                for line in result.stderr.decode(errors="replace").strip().splitlines()
                if line.strip() and not line.startswith("try:")
            ]
            detail = lines[-1] if lines else ""
            raise SandboxUnavailableError(f"sbx --cloud {args[0]} failed: {detail[:300]}")
        return result

    def _list_json(self, verb: str, *, timeout: float = 30) -> list[dict[str, Any]]:
        result = self._run([verb, "--json"], timeout=timeout)
        parsed = json.loads(result.stdout.decode(errors="replace") or "[]")
        return parsed if isinstance(parsed, list) else []

    def available(self) -> tuple[bool, str]:
        """Whether `sbx --cloud` is authenticated and the configured template exists."""
        try:
            templates = self._templates()
        except (SandboxUnavailableError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            return False, str(error) or "sbx --cloud did not answer"
        if not any(
            t.get("name") == self.template or t.get("id") == self.template for t in templates
        ):
            return False, (
                f"cloud template {self.template!r} not found; save it with `sbx --cloud template save`"
            )
        return True, "ok"

    def _templates(self) -> list[dict[str, Any]]:
        result = self._run(["template", "ls", "--json"], timeout=30)
        parsed = json.loads(result.stdout.decode(errors="replace") or "[]")
        return parsed if isinstance(parsed, list) else []

    def names_for(self, thread_id: str) -> tuple[str, str]:
        digest = hashlib.sha256(thread_id.encode()).hexdigest()[:16]
        name = f"{self._prefix}-{digest}"
        return name, name

    def sandbox_for(self, thread_id: str) -> str:
        """The active cloud sandbox name for `thread_id`, created or settled as needed."""
        with self._lock:
            known = self._sandboxes.get(thread_id)
            if known is None:
                name, _ = self.names_for(thread_id)
                known = _CloudSandbox(name=name)
                self._sandboxes[thread_id] = known
            self._ensure_exists(known)
            known.last_used = self._clock()
            return known.name

    def _find(self, name: str) -> dict[str, Any] | None:
        for entry in self._list_json("ls", timeout=30):
            if entry.get("name") == name or entry.get("id") == name:
                return entry
        return None

    def _ensure_exists(self, sandbox: _CloudSandbox) -> None:
        existing = self._find(sandbox.name)
        if existing is not None:
            # A sandbox mid-hibernation cannot accept exec until it finishes settling.
            deadline = self._clock() + 60
            while existing is not None and existing.get("status") == "hibernating":
                if self._clock() >= deadline:
                    raise SandboxUnavailableError(
                        f"cloud sandbox {sandbox.name} is still hibernating"
                    )
                time.sleep(2)
                existing = self._find(sandbox.name)
            if existing is not None:
                return
        ttl_seconds = max(self.idle_ttl_seconds, 1800)
        self._run(
            [
                "create",
                "--name",
                sandbox.name,
                "--template",
                self.template,
                "--ttl",
                f"{ttl_seconds}s",
                "--on-timeout",
                "stop",
                "--no-progress",
                "--no-input",
            ],
            timeout=180,
        )
        dirs = " ".join(shlex.quote(d) for d in (*AGENT_DIRS, *STAGED_DIRS))
        self._run(
            ["exec", sandbox.name, "sh", "-c", f"mkdir -p {dirs}"],
            timeout=60,
        )

    def reap_idle(self) -> list[str]:
        """Stop cloud sandboxes idle past the TTL."""
        stopped: list[str] = []
        now = self._clock()
        with self._lock:
            for sandbox in self._sandboxes.values():
                if now - sandbox.last_used >= self.idle_ttl_seconds:
                    self._run(["stop", sandbox.name], check=False, timeout=60)
                    stopped.append(sandbox.name)
        return stopped

    def stop_all(self) -> None:
        with self._lock:
            for sandbox in self._sandboxes.values():
                self._run(["stop", sandbox.name], check=False, timeout=60)

    def exec(
        self,
        thread_id: str,
        command: str,
        *,
        timeout: int | None = None,
        root: bool = False,  # noqa: ARG002 - cloud exec runs with template privileges
    ) -> ExecuteResponse:
        name = self.sandbox_for(thread_id)
        seconds = DEFAULT_TIMEOUT_SECONDS if timeout is None or timeout <= 0 else int(timeout)
        wrapped = f"exec 2>&1; timeout --kill-after=10 {seconds} bash -c {shlex.quote(command)}"
        result = self._run(
            [
                "exec",
                "-e",
                f"HOME={AGENT_HOME}",
                "-w",
                "/workspace",
                name,
                "bash",
                "-c",
                wrapped,
            ],
            timeout=seconds + 30,
            check=False,
        )
        output = result.stdout
        truncated = len(output) > MAX_OUTPUT_BYTES
        if truncated:
            output = output[:MAX_OUTPUT_BYTES]
        exit_code = result.returncode
        text = output.decode(errors="replace")
        if exit_code == 124:
            text += f"\n[command timed out after {seconds} s]"
        return ExecuteResponse(output=text, exit_code=exit_code, truncated=truncated)

    def put_archive(self, thread_id: str, archive: bytes, *, root: bool) -> None:  # noqa: ARG002
        """Extract a tar archive at `/` in the thread's cloud sandbox."""
        name = self.sandbox_for(thread_id)
        self._run(
            ["exec", "-i", name, "tar", "-x", "-C", "/", "--no-same-owner", "-f", "-"],
            input_bytes=archive,
            timeout=300,
        )

    def get_file(self, thread_id: str, path: str) -> bytes | None:
        name = self.sandbox_for(thread_id)
        result = self._run(["exec", name, "cat", "--", path], check=False, timeout=300)
        return result.stdout if result.returncode == 0 else None
