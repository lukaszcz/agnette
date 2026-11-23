"""The name -> trait-method index honours supersession, fork, rewind and merge."""

from __future__ import annotations

from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.semantics.type_table import MethodDef, TraitDef, TraitMember, TypeDef, TypeTable
from agnette.agl.semantics.types import FunctionType, IntType, TextType
from agnette.agl.typecheck.env import FunctionSignature, TypeEnvironment


def _trait(name: str, identity: int, *members: str) -> TraitDef:
    return TraitDef(
        name,
        ENTRY_ID,
        (),
        identity,
        ("A",),
        members=tuple(
            TraitMember(member, identity * 100 + n, False, True) for n, member in enumerate(members)
        ),
    )


def _derived(trait: TraitDef, name: str, identity: int) -> MethodDef:
    return MethodDef(
        module_id=ENTRY_ID,
        scope_path=(trait.name,),
        name=name,
        decl_node_id=identity,
        signature=FunctionType(params=(IntType(),), result=IntType()),
        receiver_type_param_arity=1,
        trait_owner=trait.decl_node_id,
    )


def test_a_trait_is_indexed_by_its_self_members_and_derived_methods() -> None:
    table = TypeTable()
    show = _trait("Show", 1, "show")
    table.register_trait(show)
    table.register_method(show.generic_handle(), _derived(show, "shout", 50))

    assert table.trait_methods_named("show") == (1,)
    assert table.trait_methods_named("shout") == (1,)
    assert table.trait_methods_named("other") == ()


def test_a_static_member_is_not_indexed() -> None:
    table = TypeTable()
    table.register_trait(
        TraitDef("T", ENTRY_ID, (), 1, ("A",), members=(TraitMember("make", 100, False, False),))
    )

    assert table.trait_methods_named("make") == ()


def test_candidates_come_in_trait_registration_order() -> None:
    table = TypeTable()
    for identity in (7, 3, 5):
        table.register_trait(_trait(f"T{identity}", identity, "m"))
    table.register_trait(_trait("T7", 7, "m"))

    assert table.trait_methods_named("m") == (7, 3, 5)


def test_a_superseded_trait_is_not_a_candidate() -> None:
    table = TypeTable()
    old = _trait("Show", 1, "show")
    table.register_trait(old)
    table.register_method(old.generic_handle(), _derived(old, "shout", 50))
    table.register_trait(_trait("Show", 2, "show"))

    assert table.trait_methods_named("show") == (2,)
    assert table.trait_methods_named("shout") == ()


def test_a_fork_indexes_independently_of_its_parent() -> None:
    parent = TypeTable()
    parent.register_trait(_trait("A", 1, "m"))
    fork = parent.fork()
    fork.register_trait(_trait("B", 2, "m", "n"))
    fork.register_method(_trait("A", 1).generic_handle(), _derived(_trait("A", 1), "d", 50))
    parent.register_trait(_trait("C", 3, "m"))

    assert parent.trait_methods_named("m") == (1, 3)
    assert parent.trait_methods_named("n") == ()
    assert parent.trait_methods_named("d") == ()
    assert fork.trait_methods_named("m") == (1, 2)
    assert fork.trait_methods_named("n") == (2,)
    assert fork.trait_methods_named("d") == (1,)


def test_rewinding_a_trait_gives_its_methods_back_to_the_survivor() -> None:
    previous = TypeTable()
    previous.register_trait(_trait("Show", 1, "show"))
    table = previous.fork()
    table.register_trait(_trait("Show", 2, "show", "extra"))
    assert table.trait_methods_named("extra") == (2,)

    table.rewind_trait_from(previous, (ENTRY_ID, (), "Show"))

    assert table.trait_methods_named("show") == (1,)
    assert table.trait_methods_named("extra") == ()


def test_rewinding_a_new_trait_leaves_no_candidates() -> None:
    previous = TypeTable()
    table = previous.fork()
    table.register_trait(_trait("Show", 2, "show"))

    table.rewind_trait_from(previous, (ENTRY_ID, (), "Show"))

    assert table.trait_methods_named("show") == ()


def test_rewinding_a_derived_method_unindexes_it_unless_another_declares_the_name() -> None:
    show = _trait("Show", 1, "show")
    previous = TypeTable()
    previous.register_trait(show)
    previous.register_method(show.generic_handle(), _derived(show, "kept", 50))
    table = previous.fork()
    table.register_method(show.generic_handle(), _derived(show, "shout", 60))
    table.register_method(show.generic_handle(), _derived(show, "kept", 61))
    table.register_method(show.generic_handle(), _derived(show, "show", 62))

    table.rewind_methods_from(previous, {60, 61, 62})

    assert table.trait_methods_named("shout") == ()
    assert table.trait_methods_named("kept") == (1,)
    assert table.trait_methods_named("show") == (1,)
    assert previous.trait_methods_named("shout") == ()


def test_merging_carries_the_index_of_the_other_table() -> None:
    other = TypeTable()
    show = _trait("Show", 1, "show")
    other.register_trait(show)
    other.register_method(show.generic_handle(), _derived(show, "shout", 50))
    table = TypeTable()
    table.register_trait(_trait("Early", 9, "show"))

    table.merge_from(other)

    assert table.trait_methods_named("show") == (9, 1)
    assert table.trait_methods_named("shout") == (1,)


def test_merging_a_record_supersedes_a_trait_at_the_same_path() -> None:
    table = TypeTable()
    table.register_trait(_trait("Show", 2, "show"))
    other = TypeTable()
    other.register(TypeDef("record", "Show", ENTRY_ID, decl_node_id=1))

    table.merge_from(other)

    assert table.trait_methods_named("show") == ()


def test_a_receiver_method_is_built_once_per_member_signature() -> None:
    env = TypeEnvironment()
    member = TraitMember("show", 100, False, True)
    first = FunctionSignature(params=(), result=IntType())
    env.register_function_signature_by_node_id(100, first)
    builds: list[FunctionSignature] = []

    def build(signature: FunctionSignature) -> MethodDef:
        builds.append(signature)
        return _derived(_trait("Show", 1), "show", 100 + len(builds))

    method = env.receiver_method(member, build)

    assert env.receiver_method(member, build) is method
    assert builds == [first]
    second = FunctionSignature(params=(), result=TextType())
    env.register_function_signature_by_node_id(100, second)
    assert env.receiver_method(member, build) is not method
    assert builds == [first, second]


def test_rewinding_a_derived_method_keeps_other_traits_with_the_name() -> None:
    first, second = _trait("First", 1), _trait("Second", 2)
    previous = TypeTable()
    previous.register_trait(first)
    previous.register_trait(second)
    previous.register_method(second.generic_handle(), _derived(second, "shout", 50))
    table = previous.fork()
    table.register_method(first.generic_handle(), _derived(first, "shout", 60))

    table.rewind_methods_from(previous, {60})

    assert table.trait_methods_named("shout") == (2,)
