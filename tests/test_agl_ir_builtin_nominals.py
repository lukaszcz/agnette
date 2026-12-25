"""Builtin-nominal resolution in the agnette.agl.ir package."""

from __future__ import annotations

import pytest

from agnette.agl.ir.builtin_nominals import NO_BUILTIN_DECLARATIONS, BuiltinNominals
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.reserved_nominals import (
    require_reserved_enum_member_id,
    require_reserved_nominal_id,
)


class TestBuiltinNominals:
    def test_declared_name_answers_with_its_own_nominal(self) -> None:
        declared_nominal = NominalId(1)
        table = BuiltinNominals(declared={"Foo": declared_nominal})
        assert table.resolve("Foo") == declared_nominal

    def test_undeclared_name_answers_with_the_shipped_standard_library_identity(self) -> None:
        table = BuiltinNominals(declared={})
        assert table.resolve("RangeError") == NominalId(require_reserved_nominal_id("RangeError"))

    def test_declared_enum_members_override_the_fallback_identity(self) -> None:
        member = NominalId(42)
        table = BuiltinNominals(declared={}, members={("Option", "Some"): member})

        assert table.resolve_member("Option", "Some") == member

    def test_undeclared_enum_member_uses_the_fallback_identity(self) -> None:
        table = BuiltinNominals(declared={})

        assert table.resolve_member("Option", "Some") == NominalId(
            require_reserved_enum_member_id("Option", "Some")
        )

    def test_standard_enum_members_are_selected_independently(self) -> None:
        selected = NominalId(42)
        standard = NominalId(43)
        table = BuiltinNominals(
            declared={},
            members={("Option", "Some"): selected},
            standard_members={("Option", "Some"): standard},
        )

        assert table.resolve_standard_member("Option", "Some") == standard

    def test_reverse_finds_a_declared_name(self) -> None:
        nominal = NominalId(1)
        table = BuiltinNominals(declared={"Foo": nominal})
        assert table.reverse(nominal) == ("Foo", None)

    def test_reverse_finds_a_standard_member(self) -> None:
        nominal = NominalId(2)
        table = BuiltinNominals(
            declared={},
            standard_members={("Option", "Some"): nominal},
        )
        assert table.reverse(nominal) == ("Option", "Some")

    def test_reverse_skips_standard_members_that_do_not_match(self) -> None:
        wanted = NominalId(3)
        table = BuiltinNominals(
            declared={},
            standard_members={
                ("Option", "Some"): NominalId(4),
                ("Result", "Ok"): wanted,
            },
        )
        assert table.reverse(wanted) == ("Result", "Ok")

    def test_reverse_falls_back_to_a_reserved_nominal_id(self) -> None:
        nominal = NominalId(require_reserved_nominal_id("ShellResult"))
        assert NO_BUILTIN_DECLARATIONS.reverse(nominal) == ("ShellResult", None)

    def test_reverse_returns_none_for_an_unrecognized_identity(self) -> None:
        assert NO_BUILTIN_DECLARATIONS.reverse(NominalId(999999999)) is None

    def test_no_builtin_declarations_answers_every_name_with_the_shipped_identity(self) -> None:
        assert NO_BUILTIN_DECLARATIONS.resolve("ShellResult") == NominalId(
            require_reserved_nominal_id("ShellResult")
        )

    @pytest.mark.parametrize(
        "name", ("SessionTransport", "Session", "SessionStats", "SessionError")
    )
    def test_session_nominal_resolves_to_its_reserved_identity(self, name: str) -> None:
        assert NO_BUILTIN_DECLARATIONS.resolve(name) == NominalId(require_reserved_nominal_id(name))
