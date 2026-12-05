"""The node backup subsystem (ADR-050).

One archive per run, built while every service is stopped, rotated by
count, and restorable from the worker's UI or REST API.

The modules:

- ``settings`` — the effective settings (the env layer's scalars plus
  the node-level JSON sidecar's lists).
- ``scope`` — the scope resolution: the enabled services' data /
  config / state roots, narrowed by the settings.
- ``archive`` — the tar builder, the manifest, the file index, the
  verification and the extraction.
- ``rotate`` — the count-based rotation, with the pruning-prefix rule.
- ``quiesce`` — stop-all (reverse order, grace period) and the batched
  restart.
- ``runner`` — the two orchestrations: ``run_backup`` and
  ``run_restore``.
- ``job`` — the background job: thread, cancel event, capped log,
  terminal states, on-disk job state.
"""

from __future__ import annotations

__all__: list[str] = []
