"""Tests for the option parsers (ADR-059).

``parse_extra_args`` / ``parse_extra_env`` serve the ComfyUI Runtime
page; ``parse_extra_mounts`` serves the configure panel's mount editor.
"""

from __future__ import annotations

from genesis_worker.utils.option_parsers import (
    parse_extra_args,
    parse_extra_env,
    parse_extra_mounts,
)


def test_single_flag_per_line_stays_single_token() -> None:
    """Each line is one argv element when there's no value to split off."""
    assert parse_extra_args("--verbose") == ["--verbose"]
    assert parse_extra_args("--gpu-only") == ["--gpu-only"]


def test_flag_with_value_splits_into_two_tokens() -> None:
    """``--reserve-vram 10`` on one line must become two argv tokens.

    Otherwise docker passes it as one argv element (with a literal
    space) and ComfyUI's argparse either errors or treats the next
    flag as the value of the previous one.
    """
    assert parse_extra_args("--reserve-vram 10") == ["--reserve-vram", "10"]


def test_flag_with_equals_sign_stays_single_token() -> None:
    """``--key=value`` is one argv element per POSIX rules."""
    assert parse_extra_args("--reserve-vram=10") == ["--reserve-vram=10"]


def test_multiple_flags_one_per_line() -> None:
    raw = "--verbose\n--gpu-only\n--disable-metadata"
    assert parse_extra_args(raw) == ["--verbose", "--gpu-only", "--disable-metadata"]


def test_mix_of_one_and_two_token_lines() -> None:
    """Realistic edit: most flags are bare, one or two carry a value."""
    raw = "--verbose\n--reserve-vram 10\n--cache-lru 8\n--gpu-only"
    assert parse_extra_args(raw) == [
        "--verbose",
        "--reserve-vram",
        "10",
        "--cache-lru",
        "8",
        "--gpu-only",
    ]


def test_blank_lines_are_skipped() -> None:
    raw = "--verbose\n\n\n--gpu-only\n   \n"
    assert parse_extra_args(raw) == ["--verbose", "--gpu-only"]


def test_quoted_value_with_spaces() -> None:
    """shlex handles quoted values so flags with embedded spaces still work."""
    raw = '--name "my workflow"'
    assert parse_extra_args(raw) == ["--name", "my workflow"]


def test_empty_input() -> None:
    assert parse_extra_args("") == []
    assert parse_extra_args("\n\n\n") == []


def test_user_reported_repro() -> None:
    """The exact case the user hit: two flags, one with a value."""
    raw = "--verbose\n--reserve-vram 10"
    result = parse_extra_args(raw)
    # The user's container error was on --verbose receiving
    # "--reserve-vram 10" as its value; with the fix, "--reserve-vram"
    # and "10" are separate argv tokens that ComfyUI's argparse
    # consumes correctly.
    assert result == ["--verbose", "--reserve-vram", "10"]
    # Specifically: no element contains a literal space.
    for tok in result:
        assert " " not in tok


# --- parse_extra_env -------------------------------------------------------


def test_env_basic_key_value() -> None:
    assert parse_extra_env("HF_HOME=/cache") == {"HF_HOME": "/cache"}


def test_env_multiple_vars() -> None:
    raw = "HF_HOME=/cache\nHF_TOKEN=hf_abc\nCOMFYUI_PORT=8188"
    assert parse_extra_env(raw) == {
        "HF_HOME": "/cache",
        "HF_TOKEN": "hf_abc",
        "COMFYUI_PORT": "8188",
    }


def test_env_empty_value_preserved() -> None:
    """``FOO=`` is preserved as empty string (clears inherited default)."""
    assert parse_extra_env("FOO=") == {"FOO": ""}


def test_env_quoted_value_with_spaces_strips_quotes() -> None:
    """``FOO=\"hello world\"`` → ``{"FOO": "hello world"}``."""
    assert parse_extra_env('FOO="hello world"') == {"FOO": "hello world"}


def test_env_unquoted_value_with_spaces_preserved() -> None:
    """Unquoted spaces in the value are part of the value, not split."""
    assert parse_extra_env("FOO=hello world") == {"FOO": "hello world"}


def test_env_single_quotes_also_stripped() -> None:
    assert parse_extra_env("FOO='hello world'") == {"FOO": "hello world"}


def test_env_blank_lines_and_comments_skipped() -> None:
    raw = "\n# a comment\nHF_HOME=/cache\n# another\n\nFOO=bar"
    assert parse_extra_env(raw) == {"HF_HOME": "/cache", "FOO": "bar"}


def test_env_lines_without_equals_are_skipped() -> None:
    """A bare key with no value is silently ignored (no implicit empty)."""
    raw = "HF_HOME=/cache\nNOT_A_VALID_LINE\nFOO=bar"
    assert parse_extra_env(raw) == {"HF_HOME": "/cache", "FOO": "bar"}


def test_env_empty_input() -> None:
    assert parse_extra_env("") == {}
    assert parse_extra_env("\n\n# only comments\n") == {}


def test_env_value_with_equals_in_it() -> None:
    """``partition`` on the first ``=`` so a literal ``=`` in the value survives."""
    assert parse_extra_env("CONNECTION=host=db;port=5432") == {"CONNECTION": "host=db;port=5432"}


def test_env_whitespace_around_key_stripped() -> None:
    assert parse_extra_env("  HF_HOME  =/cache") == {"HF_HOME": "/cache"}


# --- parse_extra_mounts ----------------------------------------------------


def test_mount_parses_container_and_host_path() -> None:
    """The container path is the key, the host path the value."""
    assert parse_extra_mounts("/photoprism/cache=/srv/cache") == {"/photoprism/cache": "/srv/cache"}


def test_mount_skips_lines_without_equals() -> None:
    raw = "/photoprism/cache=/srv/cache\nNOT_A_VALID_LINE"
    assert parse_extra_mounts(raw) == {"/photoprism/cache": "/srv/cache"}


def test_mount_skips_blank_and_comment_lines() -> None:
    raw = "\n# a comment\n/photoprism/cache=/srv/cache\n\n# another\n/photos=/srv/photos"
    assert parse_extra_mounts(raw) == {
        "/photoprism/cache": "/srv/cache",
        "/photos": "/srv/photos",
    }


def test_mount_requires_both_sides() -> None:
    """An empty container path or an empty host path is not a mount."""
    raw = "/photoprism/cache=/srv/cache\n=/srv/other\n/photoprism/thumbs="
    assert parse_extra_mounts(raw) == {"/photoprism/cache": "/srv/cache"}


def test_mount_strips_quotes_and_whitespace() -> None:
    """The value's surrounding quotes come off; the whitespace goes too."""
    assert parse_extra_mounts('  /photoprism/cache  =  "/srv/cache"  ') == {
        "/photoprism/cache": "/srv/cache"
    }


def test_mount_value_may_contain_equals() -> None:
    """``partition`` on the first ``=`` so a literal ``=`` in the path survives."""
    assert parse_extra_mounts("/data=/srv/a=b") == {"/data": "/srv/a=b"}


def test_mount_empty_input() -> None:
    assert parse_extra_mounts("") == {}
    assert parse_extra_mounts("\n\n# only comments\n") == {}
