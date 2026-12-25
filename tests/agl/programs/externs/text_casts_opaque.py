from agl import Pattern


def compile(source):
    if not source.endswith("+"):
        raise ValueError("not a pattern")
    return Pattern(source=source)
