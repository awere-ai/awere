"""Progress through the CLI and the workers it waits for, without host sockets."""

import io
import json
import shutil
import subprocess
import sys
from itertools import count
from pathlib import Path
from unittest.mock import Mock

import pytest

from awere.base import progress
from awere.cli import entry, main
from awere.image.registry import Client
from awere.sandbox import probe_program, probes
from tests.support.image_fixtures import build_image, file, tar_bytes


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def colour_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("FORCE_COLOR", "1")


def test_image_pull_progress_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    image = build_image([tar_bytes([file("bin/x")])])
    total = sum(map(len, image.blobs.values()))
    by_path = {"manifests/" + image.manifest_digest: image.manifest_raw}
    by_path.update({"blobs/" + digest: raw for digest, raw in image.blobs.items()})
    monkeypatch.setattr(
        Client, "_request", lambda _, path, headers: io.BytesIO(by_path[path])
    )
    monkeypatch.setattr(progress, "monotonic", count().__next__)
    argv = ["install", "python@" + image.manifest_digest]
    terminal = Terminal()
    destination = tmp_path / "images"
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(destination))
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", terminal)
        assert main(argv) == 0
    assert (
        f"pulling docker.io/library/python  {total} / {total} bytes"
        in terminal.getvalue()
    )
    assert terminal.getvalue().endswith("unpacking docker.io/library/python\r\x1b[2K")
    assert image.manifest_digest in capsys.readouterr().out

    shutil.rmtree(destination)
    assert main([*argv, "--json"]) == 0
    redirected = capsys.readouterr()
    assert not redirected.err
    shutil.rmtree(destination)
    terminal = Terminal()
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", terminal)
        assert main([*argv, "--json"]) == 0
    assert terminal.getvalue() == ""
    assert capsys.readouterr().out == redirected.out

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "redirected"))
    assert main(argv) == 0
    assert capsys.readouterr().err == ""


def test_jsonl_disables_progress(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    started = {
        "kind": "started",
        "run_id": "20261218T000000-aaaaaaaa",
        "path": "/study",
        "lock_digest": "sha256:" + "0" * 64,
        "notices": [],
    }

    def run(options, out):
        with progress.progress_line("working") as line:
            assert line is None
        out.line("event", started, None)
        return 0

    terminal = Terminal()
    monkeypatch.setattr(entry, "handler", lambda name: run)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stderr", terminal)
        assert main(["run", "setup.json", "--jsonl"]) == 0
    assert terminal.getvalue() == ""
    assert json.loads(capsys.readouterr().out) == {
        "format": "awere.cli.event",
        "version": 1,
        **started,
    }


@pytest.mark.parametrize("env,value", [("NO_COLOR", "1"), ("TERM", "dumb")])
def test_terminal_conventions(
    monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    terminal = Terminal()
    monkeypatch.setenv(env, value)
    with (
        progress.terminal_progress(terminal, text=True),
        progress.progress_line("working") as line,
    ):
        assert line is None
    assert terminal.getvalue() == ""


def test_probe_progress_observes_counts_and_clears_after_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(progress, "monotonic", iter([0.0, 0.1, 0.5]).__next__)
    terminal = Terminal()
    stderr = tmp_path / "stderr"
    stderr.write_text("before\n\nAWERE-PROGRESS 2 4\n\nAWERE-PROGRESS 3 4\nafter")
    probe = Mock(err=stderr, progress=True)
    probe.process.wait.side_effect = [subprocess.TimeoutExpired("probe", 0.25), 0]
    with (
        pytest.raises(RuntimeError, match="stop"),
        progress.terminal_progress(terminal, text=True),
        progress.progress_line("checking the sandbox") as line,
    ):
        assert line is not None
        line.show("too soon")
        probes.wait_for_probes(probe, 2, line, "checking the sandbox")
        raise RuntimeError("stop")
    assert terminal.getvalue() == (
        "\r\x1b[2Kchecking the sandbox"
        "\r\x1b[2Kchecking the sandbox  3 / 4 probes"
        "\r\x1b[2K"
    )
    assert probes.failure_of(probe) == "before\nafter"


@pytest.mark.parametrize("gpu", [False, True])
def test_planned_probe_total_varies_with_the_profile(
    monkeypatch: pytest.MonkeyPatch,
    gpu: bool,
) -> None:
    program = probe_program
    settings = {
        "groups": ["filesystem", "process", "network", "resources", "routes"],
        "framework_probes": 3,
        "token": "",
        "host": {
            "secret": "",
            "other": "",
            "store": "",
            "credentials": {"x": "x"},
            "tcp6": 12,
        },
        "denied_calls": [("ptrace", 0, 0), ("unknown", 0, 0)],
        "namespace_flags": {"one": 0},
        "namespaces": ["one"],
        "sibling": {"tcp4": 0, "abstract": ""},
        "rlimits": dict.fromkeys(("as", "core", "nofile", "fsize", "nproc"), 0),
        "external": True,
        "mounts": {},
        "routes": dict.fromkeys(
            (
                "proxy",
                "plain",
                "keyed",
                "placeholder",
                "pinned",
                "unnamed",
                "private_address",
                "private_name",
                "private_placeholder",
                "malformed",
                "embedded",
            ),
            "",
        ),
    }
    if gpu:
        settings.update(without_nv=["/"], gpu_covers=["/dev/dri"])
    scheduled = Mock(return_value=lambda _: None)
    monkeypatch.setattr(program, "probe", scheduled)
    monkeypatch.setattr(program, "config", settings)
    monkeypatch.setattr(program, "received_namespaces", lambda: [0])
    monkeypatch.setattr(program, "http", lambda *args: (0, "", b""))
    monkeypatch.setattr(program, "reachable_files", list)
    for group in settings["groups"]:
        program.GROUPS[group]()
    assert program._planned_probes() == scheduled.call_count + 3


@pytest.mark.parametrize("follow", [False, True])
def test_checkpoint_progress_follow_refusal(follow, capsys):
    path = (
        Path(__file__).parents[2] / "spec/vectors/exports/checkpoint-file-1.awere-ckpt"
    )
    options = ["--follow", "--jsonl"] if follow else ["--json"]
    status = main(["read", "progress", "--path", str(path), *options])
    captured = capsys.readouterr()
    if follow:
        assert status == 2
        assert json.loads(captured.out)["refusals"][0]["code"] == "follow_unavailable"
    else:
        assert status == 64
        assert "no history" in captured.err
