# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""Paths for same-directory transfer artifacts, including full-length filenames."""

import errno
import hashlib
from pathlib import Path

from hsync_common.path_validation import MAX_PATH_COMPONENT_BYTES


def needs_compact_name(name: str, suffix: str = "") -> bool:
    return (
        len(name.encode("utf-8", "surrogateescape")) + len(suffix.encode("utf-8"))
        > MAX_PATH_COMPONENT_BYTES
    )


def transfer_sidecar(destination: str | Path, suffix: str) -> str:
    """Keep existing sidecars usable and derive a bounded sibling for long names."""
    path = Path(destination)
    legacy = str(path) + suffix
    if not needs_compact_name(path.name, suffix):
        return legacy

    # Some filesystems can store a multibyte legacy name beyond the UTF-8 cap.
    # Reuse any such in-flight artifact after an upgrade.
    try:
        Path(legacy).lstat()
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
            raise
    else:
        return legacy

    digest = hashlib.sha256(path.name.encode("utf-8", "surrogateescape")).hexdigest()
    # Two .part suffixes cannot be produced by a normal resumable upload:
    # its user-visible name would itself end in the reserved .part suffix.
    return str(path.with_name(f".hsync-{digest}{suffix}.part.part"))
