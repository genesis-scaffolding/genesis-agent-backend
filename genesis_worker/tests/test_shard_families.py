"""The shard grouping: one family per variant, one file set per family.

A split GGUF is one model with N files. The grouping is what the
generator, the engine and the UI all read: the family names the
variant, the shards are its files, and the first shard is the file the
engine loads.
"""

from __future__ import annotations

from pathlib import Path

from genesis_worker.contracts.catalog import ModelEntry, ModelPiece
from genesis_worker.services.llama_swap.generate_config import (
    detect_families,
    detect_file_sets,
)
from genesis_worker.utils.shards import ShardCandidate, group_shards


def _piece(filename: str, *, role: str = "main", bytes: int = 1_000) -> ModelPiece:
    return ModelPiece(
        role=role,
        filename=filename,
        path=Path("/blobs") / Path(filename).name,
        bytes=bytes,
    )


def _entry(*filenames: str, name: str = "org/model") -> ModelEntry:
    return ModelEntry(
        name=name,
        source="huggingface",
        pieces=[_piece(filename) for filename in filenames],
        total_bytes=0,
        directory="/vault/org/model",
    )


def _candidate(filename: str, *, path: str = "", bytes: int = 1_000) -> ShardCandidate:
    return ShardCandidate(
        path=Path(path or f"/blobs/{Path(filename).name}"),
        name=filename,
        bytes=bytes,
    )


# ---------------------------------------------------------------------------
# One file, one family
# ---------------------------------------------------------------------------


def test_one_weight_file_is_one_family() -> None:
    detection = detect_families(_entry("Model-Q4_K_M.gguf"))

    assert len(detection.file_sets) == 1
    files = detection.file_sets[0]
    assert files.family == "Model-Q4_K_M"
    assert files.main == Path("/blobs/Model-Q4_K_M.gguf")
    assert files.filename == "Model-Q4_K_M.gguf"
    assert files.weight_bytes == 1_000
    assert len(files.shards) == 1
    assert files.shards[0].name == "Model-Q4_K_M.gguf"
    assert detection.skipped == ()


def test_a_non_shard_file_is_a_family_of_one() -> None:
    grouping = group_shards([_candidate("Model-Q4_K_M.gguf")])

    assert len(grouping.families) == 1
    family = grouping.families[0]
    assert family.stem == "Model-Q4_K_M"
    assert family.count == 1
    assert family.complete
    assert family.error is None


# ---------------------------------------------------------------------------
# A split model is one family
# ---------------------------------------------------------------------------


def test_two_shards_of_one_variant_are_one_file_set() -> None:
    detection = detect_families(
        _entry(
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf",
        )
    )

    assert len(detection.file_sets) == 1
    files = detection.file_sets[0]
    assert files.family == "Qwen4-35B-A3B-UD-Q4_K_M"
    assert [shard.name for shard in files.shards] == [
        "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
        "Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf",
    ]
    # The engine loads the first shard; its siblings sit beside it.
    assert files.main == files.shards[0].path
    assert files.shards[0].number == 1


def test_two_variants_are_two_families() -> None:
    detection = detect_families(
        _entry(
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf",
            "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00001-of-00002.gguf",
            "UD-Q5_K_M/Qwen4-35B-A3B-UD-Q5_K_M-00002-of-00002.gguf",
        )
    )

    assert [files.family for files in detection.file_sets] == [
        "Qwen4-35B-A3B-UD-Q4_K_M",
        "Qwen4-35B-A3B-UD-Q5_K_M",
    ]
    assert all(len(files.shards) == 2 for files in detection.file_sets)


def test_the_family_weight_is_the_sum_of_its_shards() -> None:
    detection = detect_families(
        _entry(
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
            "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf",
        )
    )

    files = detection.file_sets[0]
    assert files.weight_bytes == 2_000
    assert files.shards[0].bytes == 1_000


def test_the_shards_are_ordered_by_number_not_by_catalog_order() -> None:
    grouping = group_shards(
        [
            _candidate("X-00002-of-00002.gguf"),
            _candidate("X-00001-of-00002.gguf"),
        ]
    )

    family = grouping.families[0]
    assert [shard.number for shard in family.shards] == [1, 2]
    assert family.shards[0].name == "X-00001-of-00002.gguf"


# ---------------------------------------------------------------------------
# The families that cannot be served
# ---------------------------------------------------------------------------


def test_an_incomplete_family_is_skipped_with_a_named_error() -> None:
    detection = detect_families(_entry("X-00001-of-00002.gguf"))

    assert detection.file_sets == ()
    assert len(detection.skipped) == 1
    assert detection.skipped[0].stem == "X"
    assert "shard 2 of 2 is missing" in detection.skipped[0].message


def test_a_duplicate_name_keeps_the_first_and_warns() -> None:
    grouping = group_shards(
        [
            _candidate("Model-Q4_K_M.gguf", path="/blobs/first"),
            _candidate("Model-Q4_K_M.gguf", path="/blobs/second"),
        ]
    )

    family = grouping.families[0]
    assert len(family.shards) == 1
    assert family.shards[0].path == Path("/blobs/first")
    assert family.complete
    assert len(grouping.warnings) == 1
    assert "Model-Q4_K_M.gguf" in grouping.warnings[0]


def test_the_file_sets_are_the_servable_families() -> None:
    entry = _entry(
        "X-00001-of-00002.gguf",
        "Y-00001-of-00002.gguf",
        "Y-00002-of-00002.gguf",
    )

    file_sets = detect_file_sets(entry)

    assert [files.family for files in file_sets] == ["Y"]
