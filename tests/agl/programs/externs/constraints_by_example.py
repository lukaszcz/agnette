from agl import Regex


def compile(source):
    if not source.endswith("+"):
        raise ValueError("not a pattern")
    return Regex(source=source)
