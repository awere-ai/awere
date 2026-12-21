"""The refusal of a scenario that cannot be run: what is wrong, where and how to fix it.

A scenario is the author's own file, so its faults are the author's to fix, and a
message that says only "cannot be checked" sends the author searching. A `ScenarioFault`
carries a stable `code`, the JSON `pointer` of the faulty member in the scenario file
(for a request, `/requests/2`, for one of its objects `/requests/2/objects/0`), the
reason and the fix. The command line turns it into a refusal of exit status 2 (S11).
"""

from __future__ import annotations

from awere.package.scenario import ScenarioFault

__all__ = ["CODES", "ScenarioFault"]

CODES = (
    "conformance_unusable",
    "scenario_unreadable",
    "scenario_is_run_spec",
    "version_unsupported",
    "scenario_invalid",
    "scenario_needs_development",
    "scenario_object_unavailable",
    "scenario_package_invalid",
    "scenario_request_value_invalid",
    "component_schema_present",
    "schema_conflict",
    "schema_id_builtin",
    "schema_invalid",
    "release_invalid",
    "release_name_reserved",
    "release_version_invalid",
    "release_entry_unknown",
    "release_index_mismatch",
    "manifest_invalid",
    "schema_file_name_invalid",
    "schema_id_outside_release",
    "schema_duplicate",
    "schema_minor_invalid",
    "schema_vector_failed",
)
"""The codes of the faults, for the documentation and its test: those of a scenario,
then those of the check's schema sources (a component package that carries a schema,
a conflict between two sources, and the refusals of a release as `awere schema check` gives them)."""
