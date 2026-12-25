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
                names.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                continue
    return array(names)
