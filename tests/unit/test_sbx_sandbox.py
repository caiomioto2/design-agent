"""The Docker Cloud Sandboxes (`sbx --cloud`) runner tests (sbx calls are recorded, not run)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from design_agent.config import Settings
from design_agent.runtime.sandbox import SandboxSelectionError, select_binding
from design_agent.runtime.sandbox.docker import DockerSandboxBackend, SandboxUnavailableError
from design_agent.runtime.sandbox.sbx import SbxSandboxRunner


class RecordingSbxRunner(SbxSandboxRunner):
    def __init__(self, *, templates: list[dict[str, Any]] | None = None, **kwargs: Any) -> None:
        super().__init__(template="design-agent-sandbox", **kwargs)
        self.calls: list[list[str]] = []
        self.sandboxes: dict[str, dict[str, Any]] = {}
        self.templates = (
            [{"id": "tmpl_1", "name": "design-agent-sandbox"}] if templates is None else templates
        )

    def _run(
        self,
        args: Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = 120,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(list(args))
        if args[:2] == ["template", "ls"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(self.templates).encode(), b"")
        if args[0] == "ls":
            return subprocess.CompletedProcess(
                args, 0, json.dumps(list(self.sandboxes.values())).encode(), b""
            )
        if args[0] == "create":
            name = args[args.index("--name") + 1]
            self.sandboxes[name] = {"name": name, "id": f"sbx_{name}", "status": "running"}
            return subprocess.CompletedProcess(args, 0, f"sbx_{name}\n".encode(), b"")
        if args[0] == "exec" and "cat" in args:
            return subprocess.CompletedProcess(args, 0, b"cloud-file", b"")
        if args[0] == "stop":
            name = args[1]
            if name in self.sandboxes:
                self.sandboxes[name]["status"] = "stopped"
        return subprocess.CompletedProcess(args, 0, b"ok", b"")


def test_available_checks_cloud_template() -> None:
    ok, reason = RecordingSbxRunner().available()
    assert (ok, reason) == (True, "ok")

    missing_ok, missing_reason = RecordingSbxRunner(templates=[]).available()
    assert not missing_ok
    assert "design-agent-sandbox" in missing_reason


def test_creates_reuses_and_stops_cloud_sandbox() -> None:
    runner = RecordingSbxRunner()
    name = runner.sandbox_for("thread-1")
    assert name.startswith("design-agent-")
    assert any(c[0] == "create" and "--template" in c for c in runner.calls)

    calls_before = len(runner.calls)
    assert runner.sandbox_for("thread-1") == name
    assert not any(c[0] == "create" for c in runner.calls[calls_before:])

    backend = DockerSandboxBackend(runner, thread_id=lambda: "thread-1")
    result = backend.execute("echo hi")
    assert result.exit_code == 0
    assert any(c[0] == "exec" and "-w" in c for c in runner.calls)

    assert runner.get_file("thread-1", "/workspace/a.txt") == b"cloud-file"
    runner.stop_all()
    assert runner.sandboxes[name]["status"] == "stopped"


def test_select_binding_raises_when_sbx_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(SbxSandboxRunner, "available", lambda _self: (False, "not signed in"))
    settings = Settings(_env_file=None, sandbox="sbx")
    with pytest.raises(SandboxSelectionError, match="not signed in"):
        select_binding(settings, tmp_path)


def test_available_handles_missing_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(_self: SbxSandboxRunner) -> str:
        raise SandboxUnavailableError("sbx missing")

    monkeypatch.setattr(SbxSandboxRunner, "_binary", missing)
    ok, reason = SbxSandboxRunner(template="design-agent-sandbox").available()
    assert not ok
    assert "sbx missing" in reason
