from agl import Pattern, array


def compile(source):
    if not source.endswith("+"):
        raise ValueError("not a pattern")
    return Pattern(source=source)


def read_all(read, sources):
    return array([read(source) for source in sources])
