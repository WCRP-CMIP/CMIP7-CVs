#!/usr/bin/env python3
"""
Synchronise Essential-Model-Documentation (EMD) entries into the CVs.

For every ``model`` entry in the EMD source branch this opens:

* a pull request into CMIP7-CVs adding the equivalent ``source`` entry, and
* a pull request into WCRP-universe adding the equivalent ``model`` entry.

For every ``horizontal_grid_cell`` entry in the EMD source branch this opens:

* a pull request into CMIP7-CVs adding the equivalent ``grid_label`` entry, and
* a pull request into WCRP-universe adding the equivalent ``grid`` entry.

Grid cells that span more than one region are skipped: they cannot be used for
model output, so they do not belong in the CVs
(https://github.com/WCRP-CMIP/CMIP7-CVs/issues/503).
Grid cells listed in ``EXCLUDED_GRID_IDS`` are skipped too.

Existing target entries are left untouched, so re-running the script only ever
adds the entries that are still missing. Pass ``--dry-run`` to print the pull
requests (and the exact file content) that *would* be created without touching
any repository.

Repository and branch identifiers are supplied as command-line options so
nothing is hard-coded. Pull requests into CMIP7-CVs are authorised with
``GITHUB_TOKEN`` and pull requests into WCRP-universe with
``UNIVERSE_ACCESS_TOKEN``, mirroring
``.github/workflows/process-registration-forms.yml``.

This reuses the ``github_form_processor`` package (installed from
``.github/form-processor``), so run it from an environment where that package
and its dependencies (``typer``, ``pydantic``) are installed.

Run locally with

```
GITHUB_TOKEN="$(gh auth token)" .github/form-processor/.venv/bin/python .github/scripts/sync_emd_entries.py --dry-run --max-entries 5
```
"""

from __future__ import annotations

import base64
import difflib
import json
import os
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

import typer
from github_form_processor.github_api import GitHubApiError, GitHubClient
from github_form_processor.text import dumps_json
from pydantic import BaseModel, ConfigDict, Field, field_validator

CONTEXT_FILE = "000_context.jsonld"

# EMD grid cells that must never be synchronised into the CVs, with the reason.
# The EMD versions of these grids can't be used as-is, so the CV entries are
# maintained by hand and the sync would otherwise re-propose them on every run
# (https://github.com/WCRP-CMIP/WCRP-universe/pull/465).
EXCLUDED_GRID_IDS: dict[str, str] = {
    "g015": (
        "EMD region '30S-90S' is the region's drs_name, "
        "not its universe id '30s-90s'"
    ),
    "g285": "reverted in WCRP-CMIP/WCRP-universe#465",
}


# --------------------------------------------------------------------------- #
# GitHub client
# --------------------------------------------------------------------------- #


class EmdSyncClient(GitHubClient):
    """``GitHubClient`` extended with the directory/file reads used here."""

    def list_directory(self, path: str, ref: str) -> list[dict[str, Any]]:
        """Return the directory listing for ``path`` on ``ref``."""
        query = urlencode({"ref": ref})
        payload = self._request(
            "GET",
            f"/repos/{self.repository}/contents/{quote(path, safe='/')}?{query}",
        )
        if not isinstance(payload, list):
            raise GitHubApiError(f"Expected `{path}` on `{ref}` to be a directory.")
        return payload

    def get_file_text(self, path: str, ref: str) -> str:
        """Return the decoded UTF-8 content of a file on ``ref``."""
        query = urlencode({"ref": ref})
        payload = self._request(
            "GET",
            f"/repos/{self.repository}/contents/{quote(path, safe='/')}?{query}",
        )
        if isinstance(payload, list):
            raise GitHubApiError(f"Expected `{path}` to be a file, not a directory.")
        return base64.b64decode(payload["content"]).decode("utf-8")

    def existing_filenames(self, directory: str, ref: str) -> set[str]:
        """Return the set of filenames in ``directory`` on ``ref`` (empty if absent)."""
        query = urlencode({"ref": ref})
        payload = self._request(
            "GET",
            f"/repos/{self.repository}/contents/{quote(directory, safe='/')}?{query}",
            allow_404=True,
        )
        if payload is None:
            return set()
        if not isinstance(payload, list):
            raise GitHubApiError(
                f"Expected `{directory}` on `{ref}` to be a directory."
            )
        return {item["name"] for item in payload}

    def open_pull_request_for_branch(self, branch: str) -> dict[str, Any] | None:
        """Return the open pull request whose head is ``branch``, if any."""
        for pull in self.find_pull_requests_for_branch(branch):
            if pull.get("state") == "open":
                return pull
        return None


# --------------------------------------------------------------------------- #
# EMD source models
# --------------------------------------------------------------------------- #


class EmdModel(BaseModel):
    """The subset of an EMD ``model`` entry used to build the CV entries."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str = Field(alias="@id")
    description: str = ""
    validation_key: str = ""
    references: list[str] = Field(default_factory=list)

    @property
    def cv_id(self) -> str:
        """The CV identifier: the EMD id with hyphens replaced by underscores."""
        return self.id.replace("-", "_")


class EmdHorizontalGridCell(BaseModel):
    """The subset of an EMD ``horizontal_grid_cell`` entry used here."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: str = Field(alias="@id")
    ui_label: str = ""
    region: list[str] = Field(default_factory=list)
    grid_type: str | None = None
    # Checked by ``n_cells_int`` when building the entry, so that a bad value
    # only skips this grid instead of stopping the whole sync
    n_cells: int | str | None = None
    grid_mapping: str | None = None

    @field_validator("grid_type", "n_cells", "grid_mapping", mode="before")
    @classmethod
    def _empty_to_none(cls, value: Any) -> Any:
        # EMD uses "" for values which are not applicable
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("grid_type", "grid_mapping")
    @classmethod
    def _to_universe_id(cls, value: str | None) -> str | None:
        # EMD term ids use hyphens, the universe ones use underscores
        if value is None:
            return None
        return value.strip().replace("-", "_")

    @property
    def n_cells_int(self) -> int | None:
        """``n_cells`` as a positive integer (EMD sometimes stores it as a string)."""
        if self.n_cells is None:
            return None
        try:
            n_cells = int(self.n_cells)
        except ValueError:
            raise ValueError(
                f"EMD grid cell {self.id!r} has a non-integer n_cells {self.n_cells!r}"
            ) from None
        if n_cells < 1:
            raise ValueError(f"EMD grid cell {self.id!r} has n_cells {n_cells} < 1")
        return n_cells

    @field_validator("region", mode="before")
    @classmethod
    def _coerce_region(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value]

        clean = []
        for v in list(value):
            # Guard against https://github.com/WCRP-CMIP/Essential-Model-Documentation/issues/1196
            clean.extend(vv.strip() for vv in v.split(","))

        return clean

    @property
    def usable_for_model_output(self) -> bool:
        """Whether this grid can be used for model output, hence belongs in the CVs.

        A grid cell with more than one region cannot be used for model output,
        so it is left out of the CVs rather than treated as an error
        (see https://github.com/WCRP-CMIP/CMIP7-CVs/issues/503).
        """
        return len(self.region) <= 1

    @property
    def region_string(self) -> str:
        """Collapse ``region`` to a single string for the universe CV entry.

        Only meaningful for grids that are usable for model output, i.e. those
        with at most one region.
        """
        if not self.usable_for_model_output:
            raise ValueError(
                f"EMD grid cell {self.id!r} has multiple regions {self.region!r}, "
                "so it is not usable for model output and has no region string "
                "(see https://github.com/WCRP-CMIP/CMIP7-CVs/issues/503)."
            )
        return self.region[0] if self.region else ""


# --------------------------------------------------------------------------- #
# EMD -> CV entry builders
# --------------------------------------------------------------------------- #


def _dumps(entry: dict[str, Any]) -> str:
    """Serialise a CV entry the way the existing entries are stored."""
    return dumps_json(entry, indent=2)


def build_source_entry(model: EmdModel) -> tuple[str, str]:
    """Build the CMIP7-CVs ``source`` entry for an EMD model."""
    entry = {"@context": CONTEXT_FILE, "id": model.cv_id, "type": "model"}
    return f"{model.cv_id}.json", _dumps(entry)


def _build_reference_id(model_cv_id: str, index: int) -> str:
    """Build the reference term ID for a model's Nth reference."""
    return f"{model_cv_id}_ref_{index:03d}"


CITATION_FIXES: dict[str, str] = {
    # Corrupted character in the EMD source data
    "D\N{REPLACEMENT CHARACTER}menil": "D\N{LATIN SMALL LETTER U WITH DIAERESIS}menil",
}
"""Hard-coded fixes applied to citations (substring to replace: replacement)"""


def _fix_citation(citation: str) -> str:
    """Apply [CITATION_FIXES][] to a citation."""
    for old, new in CITATION_FIXES.items():
        citation = citation.replace(old, new)

    return citation


def _build_reference_entry(ref_id: str, ref_value: str) -> dict[str, Any]:
    """Build a single reference term dict from a DOI/URL/text value."""
    if ref_value.startswith("http"):
        try:
            citation = get_citation_for_doi(ref_value)
            doi = ref_value

        except urllib.error.HTTPError as exc:
            print(f"Could not get DOI for {ref_value}. {exc.code=} {exc.reason=}")
            doi = "N/A"
            citation = f"See {ref_value}"

    else:
        doi = "N/A"
        citation = ref_value

    return {
        "@context": CONTEXT_FILE,
        "id": ref_id,
        "type": "reference",
        "citation": _fix_citation(citation),
        "doi": doi,
        "drs_name": ref_id,
    }


def build_universe_reference_entries(
    model: EmdModel,
) -> list[tuple[str, str]]:
    """Build the WCRP-universe ``reference`` entries for an EMD model.

    Returns a list of ``(filename, content)`` tuples, one per reference.
    """
    results = []
    for i, ref_value in enumerate(model.references, 1):
        ref_id = _build_reference_id(model.cv_id, i)
        entry = _build_reference_entry(ref_id, ref_value)
        results.append((f"{ref_id}.json", _dumps(entry)))
    return results


def build_universe_model_entry(model: EmdModel) -> tuple[str, str]:
    """Build the WCRP-universe ``model`` entry for an EMD model."""
    # Use reference term IDs instead of raw DOI strings
    ref_ids = [
        _build_reference_id(model.cv_id, i) for i in range(1, len(model.references) + 1)
    ]
    entry = {
        "@context": CONTEXT_FILE,
        "id": model.cv_id,
        "type": "model",
        "name": "",
        "family": None,
        "dynamic_components": [],
        "prescribed_components": [],
        "omitted_components": [],
        "description": model.description,
        "calendar": [],
        "release_year": None,
        "references": ref_ids,
        "model_components": [],
        "embedded_components": [],
        "coupled_components": [],
        "drs_name": model.validation_key or model.cv_id,
    }
    return f"{model.cv_id}.json", _dumps(entry)


def build_grid_label_entry(grid: EmdHorizontalGridCell) -> tuple[str, str]:
    """Build the CMIP7-CVs ``grid_label`` entry for an EMD grid cell."""
    entry = {"@context": CONTEXT_FILE, "id": grid.id, "type": "grid"}
    return f"{grid.id}.json", _dumps(entry)


def build_universe_grid_entry(grid: EmdHorizontalGridCell) -> tuple[str, str]:
    """Build the WCRP-universe ``grid`` entry for an EMD grid cell."""
    entry = {
        "@context": CONTEXT_FILE,
        "id": grid.id,
        "type": "grid",
        "description": grid.ui_label,
        "drs_name": grid.id,
        "region": grid.region_string,
        # Used by the CV task team: EMD must tell the CV TT before changing these
        "grid_type": grid.grid_type,
        "n_cells": grid.n_cells_int,
        "grid_mapping": grid.grid_mapping,
    }
    return f"{grid.id}.json", _dumps(entry)


# --------------------------------------------------------------------------- #
# Planning and execution
# --------------------------------------------------------------------------- #


@dataclass
class NewFile:
    """A single new file that would be added to a target directory."""

    path: str
    content: str


@dataclass
class ChangedFile:
    """A change to a file."""

    path: str
    new_content: str
    changes: str


@dataclass
class PlannedPullRequest:
    """A pull request the script intends to open in a target repository."""

    client: EmdSyncClient
    repo: str
    base_branch: str
    head_branch: str
    directory: str
    title: str
    body: str
    new_files: list[NewFile] = field(default_factory=list)
    changed: list[ChangedFile] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _is_temp_entry(entry: Any) -> bool:
    """Whether an EMD entry is a temporary placeholder to be ignored.

    Entries whose id starts with ``temp`` (case-insensitively) are scratch or
    placeholder entries in the EMD source and must not be synchronised into the
    CVs.
    """
    return str(getattr(entry, "id", "")).lower().startswith("temp")


def read_emd_entries(
    client: EmdSyncClient,
    directory: str,
    ref: str,
    model_cls: type[BaseModel],
    cap: int | None = None,
) -> list[Any]:
    """Read and validate every ``*.json`` entry in an EMD source directory.

    Entries whose id starts with ``temp`` are ignored (see ``_is_temp_entry``).
    """
    entries = []
    print(f"Getting items in {directory}")
    items = client.list_directory(directory, ref)
    print(f"{len(items)} items to read")
    if cap:
        print(f"Capping at {cap} processed items")

    n_processed = 0
    for i, item in enumerate(items):
        name = item["name"]
        print(f"Processing item {i + 1}: {name}")
        if item["type"] != "file" or not name.endswith(".json"):
            continue
        raw = client.get_file_text(f"{directory}/{name}", ref)
        entry = model_cls.model_validate(json.loads(raw))
        if _is_temp_entry(entry):
            typer.echo(f"  ignoring temporary EMD entry {entry.id!r} in {directory}/")
            continue
        entries.append(entry)
        n_processed += 1
        if cap:
            if n_processed >= cap:
                break

    entries.sort(key=lambda entry: entry.id)
    return entries


@dataclass
class PullRequestTarget:
    """A single directory an EMD entry is synchronised into."""

    client: EmdSyncClient
    repo: str
    base_branch: str
    head_branch: str
    directory: str
    title: str
    body: str
    builder: Callable[[Any], tuple[str, str]]


def get_file_changes(
    filepath: str, client: EmdSyncClient, branch: str, proposed_content: str
) -> str | None:
    print(f"Getting changes made to {filepath} relative to {branch=}")
    current_content = client.get_file_text(filepath, branch)

    diff = "".join(
        difflib.unified_diff(
            current_content.splitlines(keepends=True),
            proposed_content.splitlines(keepends=True),
            fromfile="current",
            tofile="updated",
        )
    )

    return diff


def get_citation_for_doi(doi: str, style: str = "apa") -> str | None:
    print(f"Trying to get citation for {doi=}")
    url = f"https://doi.org/{doi}"
    headers = {"Accept": f"text/x-bibliography; style={style}"}

    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req) as response:
        res = response.read().decode("utf-8")

    return res


def plan_pull_requests(
    *,
    targets: list[PullRequestTarget],
    emd_entries: list[Any],
    strict: bool = False,
) -> list[PlannedPullRequest]:
    """Plan a group of coupled pull requests from the same EMD entries.

    The ``targets`` are coupled: every target's entry for a given EMD entry is
    built together, and if building *any* of them fails the entry is skipped for
    *every* target in the group. That keeps the paired repositories (for example
    CMIP7-CVs ``source`` and WCRP-universe ``model``) in step -- a failure on one
    side never leaves a half-synchronised entry on the other.

    If a builder raises for an entry the behaviour depends on ``strict``: when
    ``strict`` is ``True`` the error propagates and planning stops; otherwise the
    error is collected on the first plan's ``errors`` and the entry is skipped
    for the whole group.
    """
    plans = [
        PlannedPullRequest(
            client=target.client,
            repo=target.repo,
            base_branch=target.base_branch,
            head_branch=target.head_branch,
            directory=target.directory,
            title=target.title,
            body=target.body,
        )
        for target in targets
    ]
    present = [
        target.client.existing_filenames(target.directory, target.base_branch)
        for target in targets
    ]
    for emd in emd_entries:
        try:
            built = [target.builder(emd) for target in targets]
        except Exception as error:
            if strict:
                raise
            repos = " and ".join(target.repo for target in targets)
            plans[0].errors.append(
                f"failed to build entry for {getattr(emd, 'id', emd)!r}; "
                f"skipping it for {repos}: {error}"
            )
            continue

        for plan, target_present, (filename, content) in zip(plans, present, built):
            if filename in target_present:
                changes = get_file_changes(
                    f"{plan.directory}/{filename}",
                    plan.client,
                    plan.base_branch,
                    proposed_content=content,
                )
                if changes:
                    plan.changed.append(
                        ChangedFile(
                            path=f"{plan.directory}/{filename}",
                            new_content=content,
                            changes=changes,
                        )
                    )
                else:
                    plan.unchanged.append(filename)

            else:
                plan.new_files.append(
                    NewFile(path=f"{plan.directory}/{filename}", content=content)
                )
    return plans


def describe_plan(plan: PlannedPullRequest, *, show_content: bool) -> None:
    """Print a human-readable description of a planned pull request."""
    typer.echo(f"\n{'=' * 78}")
    typer.echo(f"PR into {plan.repo} ({plan.base_branch} <- {plan.head_branch})")
    typer.echo(f"  title: {plan.title}")
    typer.echo(f"  directory: {plan.directory}/")
    typer.echo(f"  new entries: {len(plan.new_files)}")
    typer.echo(f"  changed (skipped): {len(plan.changed)}")
    typer.echo(f"  unchanged (skipped): {len(plan.unchanged)}")
    if not (plan.new_files or plan.changed):
        typer.echo("  -> nothing to add or change; no pull request needed.")
        return

    for planned in plan.changed:
        typer.echo(f"    + {planned.path}")
        if show_content:
            for line in planned.changes.splitlines():
                typer.echo(f"        {line}")

    for planned in plan.new_files:
        typer.echo(f"    + {planned.path}")
        if show_content:
            for line in planned.content.splitlines():
                typer.echo(f"        {line}")


def apply_plan(plan: PlannedPullRequest) -> None:
    """Create the branch, commit the new files and open the pull request."""
    client = plan.client
    if not (plan.new_files or plan.changed):
        typer.echo(f"[{plan.repo}] nothing to add or change -- skipping.")
        return

    if not client.branch_exists(plan.head_branch):
        base_sha = client.get_ref_sha(plan.base_branch)
        client.create_branch(plan.head_branch, base_sha)
        typer.echo(f"[{plan.repo}] created branch {plan.head_branch}")
    else:
        typer.echo(f"[{plan.repo}] reusing existing branch {plan.head_branch}")

    for planned in plan.changed:
        client.put_file(
            planned.path,
            plan.head_branch,
            planned.new_content,
            f"Updated {planned.path}",
        )
        typer.echo(f"[{plan.repo}] committed {planned.path}")

    for planned in plan.new_files:
        client.put_file(
            planned.path,
            plan.head_branch,
            planned.content,
            f"Add {plan.directory} entry {os.path.basename(planned.path)}",
        )
        typer.echo(f"[{plan.repo}] committed {planned.path}")

    existing_pr = client.open_pull_request_for_branch(plan.head_branch)
    if existing_pr is not None:
        typer.echo(
            f"[{plan.repo}] pull request already open: {existing_pr['html_url']}"
        )
        return

    pull = client.create_pull_request(
        title=plan.title,
        head=plan.head_branch,
        base=plan.base_branch,
        body=plan.body,
    )
    typer.echo(f"[{plan.repo}] opened pull request: {pull['html_url']}")


PR_BODY = (
    "Automated synchronisation of Essential-Model-Documentation entries.\n\n"
    "This pull request adds the `{directory}` entries derived from the EMD "
    "`{emd_directory}` entries on `{emd_repo}@{emd_branch}`.\n\n"
    "Generated by `.github/scripts/sync_emd_entries.py`."
)


def _env_token(*names: str) -> str | None:
    """Return the first non-empty environment variable among ``names``."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


app = typer.Typer(add_completion=False, help=__doc__)


@app.command()
def sync(
    emd_repo: str = typer.Option(
        "WCRP-CMIP/Essential-Model-Documentation", help="EMD source repository."
    ),
    emd_branch: str = typer.Option("src-data", help="EMD source branch."),
    emd_model_dir: str = typer.Option("model", help="EMD model directory."),
    emd_grid_dir: str = typer.Option(
        "horizontal_grid_cell", help="EMD horizontal grid cell directory."
    ),
    cvs_repo: str = typer.Option("WCRP-CMIP/CMIP7-CVs", help="CMIP7-CVs repository."),
    cvs_base_branch: str = typer.Option("esgvoc_dev", help="CMIP7-CVs PR base branch."),
    cvs_source_dir: str = typer.Option("source", help="CMIP7-CVs source directory."),
    cvs_grid_label_dir: str = typer.Option(
        "grid_label", help="CMIP7-CVs grid_label directory."
    ),
    universe_repo: str = typer.Option(
        "WCRP-CMIP/WCRP-universe", help="WCRP-universe repository."
    ),
    universe_base_branch: str = typer.Option(
        "esgvoc_dev", help="WCRP-universe PR base branch."
    ),
    universe_model_dir: str = typer.Option("model", help="WCRP-universe model dir."),
    universe_reference_dir: str = typer.Option(
        "reference", help="WCRP-universe reference dir."
    ),
    universe_grid_dir: str = typer.Option("grid", help="WCRP-universe grid dir."),
    branch_prefix: str = typer.Option(
        "emd-sync", help="Prefix for the head branches created for the pull requests."
    ),
    max_entries: int | None = typer.Option(
        None, help="Maximum number of entries to retrieve (handy for processing)"
    ),
    dry_run: bool = typer.Option(
        False, help="Print the pull requests that would be made without creating them."
    ),
    strict: bool = typer.Option(
        False,
        help=(
            "Raise on the first error encountered while building an entry. "
            "Without --strict, such errors are collected and printed instead."
        ),
    ),
) -> None:
    """Open the CMIP7-CVs and WCRP-universe pull requests for the EMD entries."""
    # Pull requests into CMIP7-CVs are authorised with GITHUB_TOKEN and pull
    # requests into WCRP-universe with UNIVERSE_ACCESS_TOKEN, matching how
    # `.github/workflows/process-registration-forms.yml` wires its tokens.
    cvs_token = _env_token("GITHUB_TOKEN", "GH_TOKEN")
    universe_token = _env_token("UNIVERSE_ACCESS_TOKEN") or cvs_token

    emd_client = EmdSyncClient(emd_repo, cvs_token)
    cvs_client = EmdSyncClient(cvs_repo, cvs_token)
    universe_client = EmdSyncClient(universe_repo, universe_token)

    typer.echo(f"Reading EMD entries from {emd_repo}@{emd_branch} ...")
    models = read_emd_entries(
        emd_client, emd_model_dir, emd_branch, EmdModel, cap=max_entries
    )
    grids = read_emd_entries(
        emd_client, emd_grid_dir, emd_branch, EmdHorizontalGridCell, cap=max_entries
    )
    typer.echo(f"  {len(models)} model entries, {len(grids)} grid entries.")

    # Grid cells spanning more than one region cannot be used for model output,
    # so they do not belong in the CVs at all -- skip them rather than reporting
    # them as errors (https://github.com/WCRP-CMIP/CMIP7-CVs/issues/503).
    unusable_grids = [grid for grid in grids if not grid.usable_for_model_output]
    grids = [grid for grid in grids if grid.usable_for_model_output]
    if unusable_grids:
        typer.echo(
            f"  skipping {len(unusable_grids)} grid entries that span multiple "
            "regions, hence cannot be used for model output:"
        )
        for grid in unusable_grids:
            typer.echo(f"    {grid.id} (regions: {', '.join(grid.region)})")

    # Grid cells excluded by hand (see EXCLUDED_GRID_IDS). Both the CMIP7-CVs
    # and WCRP-universe pull requests are planned from ``grids``, so filtering
    # here keeps them out of both repositories.
    excluded_grids = [grid for grid in grids if grid.id in EXCLUDED_GRID_IDS]
    grids = [grid for grid in grids if grid.id not in EXCLUDED_GRID_IDS]
    if excluded_grids:
        typer.echo(f"  skipping {len(excluded_grids)} excluded grid entries:")
        for grid in excluded_grids:
            typer.echo(f"    {grid.id} ({EXCLUDED_GRID_IDS[grid.id]})")

    def body(directory: str, emd_directory: str) -> str:
        return PR_BODY.format(
            directory=directory,
            emd_directory=emd_directory,
            emd_repo=emd_repo,
            emd_branch=emd_branch,
        )

    # The CMIP7-CVs and WCRP-universe entries derived from the same EMD entries
    # are planned together so a build failure on one side skips the entry on the
    # other side too -- the paired repositories never drift out of sync.
    model_branch_name_universe = f"{branch_prefix}/source"
    plans = plan_pull_requests(
        targets=[
            PullRequestTarget(
                client=cvs_client,
                repo=cvs_repo,
                base_branch=cvs_base_branch,
                head_branch=f"{branch_prefix}/source",
                directory=cvs_source_dir,
                title="Add EMD model entries to `source`",
                body=body(cvs_source_dir, emd_model_dir),
                builder=build_source_entry,
            ),
            PullRequestTarget(
                client=universe_client,
                repo=universe_repo,
                base_branch=universe_base_branch,
                head_branch=model_branch_name_universe,
                directory=universe_model_dir,
                title="Add EMD model entries to `model`",
                body=body(universe_model_dir, emd_model_dir),
                builder=build_universe_model_entry,
            ),
        ],
        emd_entries=models,
        strict=strict,
    )

    # Plan reference entries.
    # We have to do it like this because one model produces multiple reference
    # files, so we can't use the standard one-builder-per-entry flow.
    for i, plan in enumerate(plans):
        if (plan.repo == universe_repo) and (
            plan.head_branch == model_branch_name_universe
        ):
            universe_source_target_idx = i
            break
    else:
        msg = f"Did not find universe source branch PR plan. {plans=}"
        raise AssertionError(msg)

    ref_present = universe_client.existing_filenames(
        universe_reference_dir, universe_base_branch
    )
    for model in models:
        print(f"Getting references for {model.id=}")
        for filename, content in build_universe_reference_entries(model):
            print(f"  Processing {filename}")
            if filename in ref_present:
                changes = get_file_changes(
                    filepath=f"{universe_reference_dir}/{filename}",
                    client=plans[universe_source_target_idx].client,
                    branch=plans[universe_source_target_idx].base_branch,
                    proposed_content=content,
                )
                if changes:
                    plans[universe_source_target_idx].changed.append(
                        ChangedFile(
                            path=f"{universe_reference_dir}/{filename}",
                            new_content=content,
                            changes=changes,
                        )
                    )

                else:
                    plans[universe_source_target_idx].unchanged.append(filename)

            else:
                plans[universe_source_target_idx].new_files.append(
                    NewFile(
                        path=f"{universe_reference_dir}/{filename}", content=content
                    )
                )

    plans += plan_pull_requests(
        targets=[
            PullRequestTarget(
                client=cvs_client,
                repo=cvs_repo,
                base_branch=cvs_base_branch,
                head_branch=f"{branch_prefix}/grid_label",
                directory=cvs_grid_label_dir,
                title="Add EMD horizontal grid cell entries to `grid_label`",
                body=body(cvs_grid_label_dir, emd_grid_dir),
                builder=build_grid_label_entry,
            ),
            PullRequestTarget(
                client=universe_client,
                repo=universe_repo,
                base_branch=universe_base_branch,
                head_branch=f"{branch_prefix}/grid",
                directory=universe_grid_dir,
                title="Add EMD horizontal grid cell entries to `grid`",
                body=body(universe_grid_dir, emd_grid_dir),
                builder=build_universe_grid_entry,
            ),
        ],
        emd_entries=grids,
        strict=strict,
    )

    # Without --strict, errors raised while building entries are collected on
    # each plan rather than raised; report them before describing the plans.
    errors = [error for plan in plans for error in plan.errors]
    if errors:
        typer.echo(f"\n{len(errors)} error(s) while building entries:")
        for error in errors:
            typer.echo(f"  {error}")

    if dry_run:
        typer.echo(
            "\nDRY RUN -- no branches, commits or pull requests will be created."
        )
        for plan in plans:
            describe_plan(plan, show_content=True)
        total_new = sum(len(plan.new_files) for plan in plans)
        typer.echo(
            f"\n{total_new} entries would be added across {len(plans)} directories."
        )
        return

    for plan in plans:
        describe_plan(plan, show_content=False)
    for plan in plans:
        apply_plan(plan)


if __name__ == "__main__":
    app()
