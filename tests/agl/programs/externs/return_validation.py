import decimal

import agl
from agl import Base, Coded, Derived, Node, Other, Point, Slot, Unrelated


def text_ok():
    return "fine"


def text_bad():
    return 5


def int_bad():
    return "five"


def int_for_bool():
    return True


def decimal_for_int():
    return 1


def decimal_ok():
    return decimal.Decimal("1.5")


def json_ok():
    return agl.json({"a": 1})


def json_bad():
    return 1


def unit_ok():
    return None


def unit_bad():
    return 5


def none_for_text():
    return None


def point_ok():
    return Point(x=1, y=2)


def point_other():
    return Other(tag="t")


def point_field():
    return Point(x="a", y=2)


def point_dict():
    return agl.dict({"x": 1, "y": 2})


def slot_ok():
    return Slot.Filled(value=3)


def slot_empty():
    return Slot.Empty()


def slot_arg():
    return Slot.Filled(value="three")


def slot_nested():
    return Slot.Filled(value=Point(x=1, y=2))


def slot_as_point():
    return Slot.Empty()


def slot_scalar():
    return 5


def slot_other():
    return Other(tag="t")


def ints_ok():
    return agl.array([1, 2])


def ints_bad():
    return agl.array([1, "two"])


def points_bad():
    return agl.array([Point(x=1, y=2), Other(tag="t")])


def table_ok():
    return agl.dict({"a": 1})


def table_value():
    return agl.dict({"a": "b"})


def table_key():
    return agl.dict({"a": "b"})


def table_not_dict():
    return agl.array([1])


def array_not_array():
    return agl.dict({"a": 1})


def function_ok(f):
    return f


def function_bad():
    return 5


def node_cycle():
    node = Node(kids=agl.array([]))
    node.kids.append(node)
    return node


def node_bad():
    node = Node(kids=agl.array([]))
    node.kids.append(Other(tag="t"))
    return node


def base_ok():
    return Base(message="b")


def derived_ok():
    return Derived(message="d")


def unrelated_bad():
    return Unrelated(message="u")


def exception_for_record():
    return Base(message="b")


def coded_ok():
    return Coded(message="m", code=1)


def coded_field():
    return Coded(message="m", code="x")


def make_array(target):
    return agl.array([1])


def make_slot(target):
    return Slot.Filled(value=1)


def make_one(target):
    return Point(x=1, y=2)


def make_pair(second, first):
    return agl.dict({1: "a"})


def wild(x):
    return agl.array(["anything"])


def as_b(a):
    return a


def keep_a(a):
    return a


def non_trait(a):
    return 5


def wild_bad(x):
    return 1
