"""Process cleanup probes retain owned leaks without counting peer worktrees."""

from pathlib import Path

from tests.support.processes import _owned_hosts


def test_process_scope_includes_descendants_and_orphans_but_excludes_peers(tmp_path):
    own = Path("/optimizer/src/awere/runtime/hosting/_host_bootstrap.py")
    peer = Path("/migration/site-packages/awere/runtime/hosting/_host_bootstrap.py")

    def process(pid, parent, command, uid=1000):
        path = tmp_path / str(pid)
        path.mkdir()
        (path / "status").write_text(f"Uid:\t{uid}\t{uid}\nPPid:\t{parent}\n")
        (path / "cmdline").write_bytes(b"python\0" + str(command).encode() + b"\0")

    process(100, 1, "pytest")
    process(101, 100, own)  # direct owned host
    process(102, 100, "clean-copy-launcher")
    process(103, 102, peer)  # descendant with a different installed bootstrap
    process(104, 1, own)  # orphaned owned host must still fail cleanup
    process(105, 1, peer)  # unrelated concurrent installation
    process(106, 1, own, uid=2000)  # different user
    process(107, 1, str(own) + ".backup")  # not a bootstrap invocation
    assert _owned_hosts(tmp_path, 100, 1000, own) == (101, 103, 104)
    for pid in (101, 103, 104):
        (tmp_path / str(pid) / "cmdline").write_bytes(b"")
    assert _owned_hosts(tmp_path, 100, 1000, own) == ()
