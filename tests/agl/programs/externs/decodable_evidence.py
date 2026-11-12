from agl import TypeContract


def pair(first: TypeContract, second: TypeContract) -> str:
    return f"{first.kind}:{first.label},{second.kind}:{second.label}"


def mixed(first: TypeContract, second: TypeContract) -> str:
    return f"{first.label},{second.label}"


def echo(contract: TypeContract, value: object) -> str:
    return f"echo {contract.label}"


def lookup(contract: TypeContract, key: object, table: object) -> str:
    return f"lookup {contract.label}"


def describe(contract: TypeContract) -> str:
    suffix = "" if contract.items is None else f" of {contract.items.label}"
    if contract.values is not None:
        suffix = f" of {contract.keys.label} to {contract.values.label}" if contract.keys else ""
    return f"{contract.kind} {contract.label}{suffix}"
