"""The merged installable records and the installables built from them.

One merge, one sync, validate-then-commit. The validation is pure and
raises before anything is assigned, so a rejected record set leaves the
committed state untouched — there is nothing to restore.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ...contracts import SecretsAccessor, ServiceInstall
from ...utils.installables import (
    DockerImageRecord,
    GithubReleaseRecord,
    InstallableRecord,
    InstallDirs,
    build_installable,
    merge_records,
    parse_installable_record,
)
from .engines.selection import KNOWN_BACKENDS

_NO_DEPLOYMENT = {
    "github_release": "it has no host-binary deployment",
    "docker_image": "it has no container deployment",
}


def validate_records(
    user_records: Sequence[InstallableRecord],
    merged: Sequence[InstallableRecord],
    *,
    engine_types: Mapping[str, Sequence[str]],
) -> None:
    """Validate a user record set against the merged view it produces.

    Pure: raises :class:`ValueError`, mutates nothing.
    """
    names = [record.name for record in user_records]
    if len(names) != len(set(names)):
        raise ValueError("installable record names must be unique")
    variants = [record.variant for record in merged if record.variant]
    if "auto" in variants:
        raise ValueError("installable record variant key 'auto' is reserved")
    if len(variants) != len(set(variants)):
        raise ValueError("installable record variant keys must be unique")
    primaries = [record.name for record in merged if record.enabled and record.primary]
    if len(primaries) > 1:
        raise ValueError("only one installable record can be primary")
    for record in merged:
        if record.backend is not None and record.backend not in KNOWN_BACKENDS:
            known = ", ".join(sorted(KNOWN_BACKENDS))
            raise ValueError(f"unknown backend {record.backend!r}; known backends: {known}")
        if record.engine is None:
            continue
        if record.engine not in engine_types:
            known = ", ".join(sorted(engine_types))
            raise ValueError(f"unknown engine type {record.engine!r}; known types: {known}")
        if record.kind not in engine_types[record.engine]:
            reason = _NO_DEPLOYMENT.get(record.kind, "it accepts no such acquisition kind")
            raise ValueError(
                f"the {record.engine} engine does not accept the {record.kind} "
                f"acquisition kind ({reason})"
            )


def parse_records(raw: object) -> list[InstallableRecord]:
    """Parse a raw record payload into validated records."""
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError("installable records must be a list")
    records: list[InstallableRecord] = []
    for item in raw:
        if isinstance(item, (GithubReleaseRecord, DockerImageRecord)):
            records.append(item)
        else:
            records.append(parse_installable_record(item))
    return records


class RecordStore:
    """The merged installable records and the installables built from them."""

    def __init__(
        self,
        seeds: Sequence[InstallableRecord],
        *,
        dirs: InstallDirs,
        secrets: SecretsAccessor | None = None,
        engine_types: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self._seeds = list(seeds)
        self._dirs = dirs
        self._secrets = secrets
        self._engine_types: Mapping[str, Sequence[str]] = dict(engine_types or {})
        self._records: list[InstallableRecord] = list(self._seeds)
        self._user: list[InstallableRecord] = []
        self._installables: dict[str, ServiceInstall] = {}
        self._error: str | None = None
        self._sync(self._records, self._user)

    @property
    def records(self) -> list[InstallableRecord]:
        """The merged records: the seeds with the user's overrides on top."""
        return list(self._records)

    @property
    def user_records(self) -> list[InstallableRecord]:
        """The user-owned records."""
        return list(self._user)

    @property
    def installables(self) -> dict[str, ServiceInstall]:
        """The installables built from the enabled records."""
        return dict(self._installables)

    @property
    def error(self) -> str | None:
        """The last load failure, if any."""
        return self._error

    def load_user(self, raw: object) -> None:
        """Parse and validate the user's records.

        On failure the committed state is left as it is and the error is
        recorded for the Binaries page.
        """
        try:
            records = parse_records(raw)
            self._commit(records)
        except (TypeError, ValueError) as exc:
            self._error = str(exc)
            return
        self._error = None

    def set_user(self, records: Sequence[InstallableRecord]) -> None:
        """Replace the user records and rebuild the installables.

        Raises :class:`ValueError` on invalid records, leaving the state
        untouched.
        """
        self._commit(records)

    def _commit(self, user_records: Sequence[InstallableRecord]) -> None:
        merged = merge_records(self._seeds, user_records)
        validate_records(user_records, merged, engine_types=self._engine_types)
        self._sync(merged, user_records)

    def _sync(
        self,
        records: Sequence[InstallableRecord],
        user: Sequence[InstallableRecord],
    ) -> None:
        self._records = list(records)
        self._user = list(user)
        self._installables = {
            record.name: build_installable(record, self._dirs, secrets=self._secrets)
            for record in records
            if record.enabled
        }


__all__ = ["RecordStore", "parse_records", "validate_records"]
