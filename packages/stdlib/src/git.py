"""Git completion byte decoding."""

import base64

from agl import array

__all__ = ["ref_names"]


def ref_names(output: str) -> object:
    """List valid UTF-8 ref names without inventing replacements for invalid bytes."""
    data, _, status = base64.b64decode(output).rstrip(b"\n").rpartition(b"\n")
    if status != b"0":
        return array([])
    names = ["HEAD"]
    for line in data.split(b"\n"):
        if line:
            try:
                full, _, short = line.decode("utf-8").partition("\t")
                if not short:
                    continue
                # Full-length hexadecimal names are interpreted as object IDs by git.
                names.append(
                    full
                    if len(short) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in short)
                    else short
                )
            except UnicodeDecodeError:
                continue
    return array(names)
