"""Tests for ModuleId in src/agnette/agl/modules/ids.py."""

from __future__ import annotations

import os
import pickle
import subprocess
import sys

import pytest

from agnette.agl.modules.ids import (
    ENTRY_ID,
    RESERVED_ID,
    STD_CONFIG_ID,
    STD_PRELUDE_ID,
    ModuleId,
    Reader,
    render_route_member,
    spell_declaration,
)


class TestModuleIdConstruction:
    def test_from_path_simple(self) -> None:
        mid = ModuleId.from_path("foo")
        assert mid.segments == ("foo",)

    def test_from_path_nested(self) -> None:
        mid = ModuleId.from_path("foo/bar/baz")
        assert mid.segments == ("foo", "bar", "baz")

    def test_equality_and_hash(self) -> None:
        a = ModuleId.from_path("foo/bar")
        b = ModuleId.from_path("foo/bar")
        assert a == b
        assert hash(a) == hash(b)

    def test_serialized_identity_is_hashable_with_another_process_seed(self) -> None:
        mid = ModuleId.from_path("std/option")
        payload = pickle.dumps({mid: "library"})
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import pickle, sys; from agnette.agl.modules.ids import ModuleId; "
                "values = pickle.loads(sys.stdin.buffer.read()); "
                "assert values[ModuleId.from_path('std/option')] == 'library'",
            ],
            input=payload,
            capture_output=True,
            env=dict(os.environ, PYTHONHASHSEED="19"),
            check=False,
        )
        assert result.returncode == 0

    def test_inequality(self) -> None:
        a = ModuleId.from_path("foo/bar")
        b = ModuleId.from_path("foo/baz")
        assert a != b


class TestModuleIdPathStr:
    def test_single_segment(self) -> None:
        assert ModuleId(segments=("foo",)).path_str() == "foo"

    def test_multiple_segments(self) -> None:
        assert ModuleId(segments=("foo", "bar", "baz")).path_str() == "foo/bar/baz"


class TestModuleIdRelpath:
    def test_single_segment(self) -> None:
        assert ModuleId(segments=("foo",)).relpath() == "foo.agl"

    def test_nested_segments(self) -> None:
        assert ModuleId(segments=("foo", "bar", "baz")).relpath() == "foo/bar/baz.agl"


class TestModuleIdFromPathValidation:
    @pytest.mark.parametrize(
        "path",
        ["", "/foo", "foo/", "foo//bar", "1foo", "-foo", "foo bar", "foo.bar", "café", "a/1b"],
    )
    def test_an_unspellable_path_is_rejected(self, path: str) -> None:
        with pytest.raises(ValueError):
            ModuleId.from_path(path)

    @pytest.mark.parametrize(
        ("path", "segments"),
        [
            ("foo-bar", ("foo-bar",)),
            ("foo_bar", ("foo_bar",)),
            ("Foo/bar_baz/Qux2", ("Foo", "bar_baz", "Qux2")),
            ("x", ("x",)),
            ("_", ("_",)),
            ("_private/module", ("_private", "module")),
        ],
    )
    def test_a_valid_path_round_trips(self, path: str, segments: tuple[str, ...]) -> None:
        mid = ModuleId.from_path(path)
        assert mid.segments == segments
        assert mid.path_str() == path


class TestStandardLibraryIds:
    def test_standard_library_ids_use_slash_paths(self) -> None:
        assert STD_PRELUDE_ID.path_str() == "std/prelude"
        assert STD_CONFIG_ID.path_str() == "std/config"


class TestSentinelIds:
    def test_entry_id_is_entry(self) -> None:
        assert ENTRY_ID.is_entry

    def test_non_entry_is_not_entry(self) -> None:
        mid = ModuleId.from_path("foo")
        assert not mid.is_entry

    def test_sentinel_display_hides_its_reserved_segment(self) -> None:
        assert "\x00" not in ENTRY_ID.display()

    def test_reserved_sentinel_never_shows_a_module_path(self) -> None:
        """The host's own identities belong to no file, so they name none."""
        assert RESERVED_ID.is_reserved
        assert not RESERVED_ID.is_entry
        assert not RESERVED_ID.is_standard_library
        assert RESERVED_ID.owns_standard_builtins
        assert "\x00" not in RESERVED_ID.display()
        assert RESERVED_ID != ENTRY_ID

    def test_entry_id_not_equal_to_user_module(self) -> None:
        mid = ModuleId.from_path("main")
        assert ENTRY_ID != mid

    def test_sentinel_path_is_not_round_trippable(self) -> None:
        with pytest.raises(ValueError):
            ModuleId.from_path(ENTRY_ID.path_str())


class TestSpellings:
    @pytest.mark.parametrize(
        ("route", "member_path", "anchored", "expected"),
        [
            (("lib",), ("f",), False, "lib::f"),
            (("x", "lib"), ("S", "f"), False, "x/lib::S::f"),
            (("x", "lib"), ("f",), True, "/x/lib::f"),
            ((), ("S", "f"), False, "::S::f"),
            (("x", "lib"), (), True, "/x/lib"),
        ],
    )
    def test_route_member_is_spelled_as_written(
        self, route: tuple[str, ...], member_path: tuple[str, ...], anchored: bool, expected: str
    ) -> None:
        assert render_route_member(route, member_path, anchored=anchored) == expected

    def test_empty_declaration_path_spells_the_module_alone(self) -> None:
        assert spell_declaration(ModuleId.from_path("alpha/beta"), ()) == "alpha/beta"

    def test_declaration_in_the_reading_module_is_spelled_by_its_path(self) -> None:
        alpha = ModuleId.from_path("alpha")
        assert spell_declaration(alpha, ("S", "f"), reader=Reader(alpha)) == "S::f"
        assert spell_declaration(alpha, ("S", "f")) == "alpha::S::f"

    def test_a_route_the_reader_also_declares_is_anchored(self) -> None:
        lib = ModuleId.from_path("lib")
        reader = Reader(ENTRY_ID, frozenset({"S", "lib"}))
        assert spell_declaration(lib, ("Color", "Red"), reader=reader) == "/lib::Color::Red"
        assert spell_declaration(lib, (), reader=reader) == "/lib"
        assert spell_declaration(lib, ("f",), reader=Reader(ENTRY_ID, frozenset({"f"}))) == "lib::f"
