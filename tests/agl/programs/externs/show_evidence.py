def lines(show, values):
    return ",".join(show(value) for value in values)


def pair(show_key, show_value, decoded, key, value):
    return f"{show_key(key)}={show_value(value)}"


def plain(value):
    return 1


def labelled(value, label):
    return label


def both(show_b, a, b, label):
    return f"{label}+{show_b(b)}"


def named(show, value, label):
    return label


def tagged(show, self, value, label):
    return label


def keep(value):
    return value
