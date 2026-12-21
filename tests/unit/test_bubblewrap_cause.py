"""The bubblewrap refusal names `kernel.apparmor_restrict_unprivileged_userns`."""

from __future__ import annotations

from pathlib import Path

from awere.sandbox.bubblewrap import apparmor_userns_cause


def test_the_sysctl_with_no_profile_for_bwrap_is_named(tmp_path: Path) -> None:
    sysctl, profiles = tmp_path / "sysctl", tmp_path / "apparmor.d"
    profiles.mkdir()
    (profiles / "other").write_text("profile other /usr/bin/other {}\n")
    sysctl.write_text("1\n")
    cause = apparmor_userns_cause("/usr/bin/bwrap", sysctl, profiles)
    assert cause is not None and "apparmor_restrict_unprivileged_userns" in cause
    (profiles / "bwrap").write_text(
        "profile bwrap /usr/bin/bwrap flags=(unconfined) {}\n"
    )
    assert apparmor_userns_cause("/usr/bin/bwrap", sysctl, profiles) is None
    sysctl.write_text("0\n")
    assert apparmor_userns_cause("/usr/bin/other2", sysctl, profiles) is None
