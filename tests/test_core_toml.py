"""Tests for agnette.core.toml."""

from __future__ import annotations

import math
from decimal import Decimal
from pathlib import Path

import pytest
import tomlkit

from agnette.config.general import ConfigFileError, load_run_config
from agnette.core.toml import (
    TomlError,
    TomlFileError,
    dumps_toml,
    load_toml_doc,
    load_toml_file,
    parse_toml,
    parse_toml_doc,
    set_toml_table_value,
    toml_dict,
)

DEPS_SIMPLE = '[deps]\nmylib = "main"\n'
DEPS_OLD = '[deps]\nmylib = "old"\n'
DEPS_EXISTING = '[deps]\nexisting = "branch"\n'
SECTION_DEPS = '[section]\nkey = "value"\n\n[deps]\nlib = "branch"\n'
DEPS_COMMENT = '[deps]  # dependencies\nmylib = "main"\n'
SIMPLE_KEY = "key = 42\n"


class TestTomlDict:
    def test_dict_is_returned_as_copy(self) -> None:
        d: dict[str, object] = {"key": "value"}
        result = toml_dict(d)
        assert result == {"key": "value"}
        assert result is not d

    def test_none_returns_empty_dict(self) -> None:
        assert toml_dict(None) == {}

    def test_string_returns_empty_dict(self) -> None:
        assert toml_dict("string") == {}

    def test_int_returns_empty_dict(self) -> None:
        assert toml_dict(42) == {}

    def test_list_returns_empty_dict(self) -> None:
        assert toml_dict([1, 2, 3]) == {}

    def test_empty_dict_returns_empty_dict(self) -> None:
        assert toml_dict({}) == {}

    def test_nested_dict_returned_correctly(self) -> None:
        d: dict[str, object] = {"a": {"b": 1}}
        result = toml_dict(d)
        assert result == {"a": {"b": 1}}


class TestLoadTomlFile:
    def test_loads_simple_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(DEPS_SIMPLE, encoding="utf-8")
        result = load_toml_file(toml_file)
        assert result["deps"] == {"mylib": "main"}

    def test_loads_empty_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("", encoding="utf-8")
        result = load_toml_file(toml_file)
        assert result == {}

    def test_loads_nested_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(SECTION_DEPS, encoding="utf-8")
        result = load_toml_file(toml_file)
        assert result["section"] == {"key": "value"}
        assert result["deps"] == {"lib": "branch"}

    def test_returns_plain_dict(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(SIMPLE_KEY, encoding="utf-8")
        result = load_toml_file(toml_file)
        assert isinstance(result, dict)
        assert result["key"] == 42

    def test_raises_on_malformed_toml(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("not = valid = toml = [", encoding="utf-8")
        with pytest.raises(TomlFileError) as raised:
            load_toml_file(toml_file)
        assert raised.value.path == toml_file
        assert "line 1" in str(raised.value)

    @pytest.mark.parametrize(
        ("text", "location"),
        [
            ("a = 1\na = 2\n", "line 2, column 6"),
            ("a = 1 2\n", "line 1, column 7"),
        ],
    )
    def test_locates_a_syntax_error_by_one_based_line_and_column(
        self, text: str, location: str, tmp_path: Path
    ) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(text, encoding="utf-8")
        with pytest.raises(TomlFileError) as raised:
            load_toml_file(toml_file)
        assert location in str(raised.value)

    def test_reports_the_end_of_the_file(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("key = ", encoding="utf-8")
        with pytest.raises(TomlFileError) as raised:
            load_toml_file(toml_file)
        assert "end of" in str(raised.value)

    def test_names_the_file_holding_invalid_utf8(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_bytes(b"key = \xff\n")
        with pytest.raises(TomlFileError) as raised:
            load_toml_file(toml_file)
        assert raised.value.path == toml_file
        assert "UTF-8" in str(raised.value)

    def test_names_the_file_holding_an_unrepresentable_number(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("key = 1e9999999999999999999\n", encoding="utf-8")
        with pytest.raises(TomlFileError) as raised:
            load_toml_file(toml_file)
        assert raised.value.path == toml_file
        assert "unrepresentable number" in str(raised.value)

    def test_raises_on_missing_file(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "nonexistent.toml"
        with pytest.raises(FileNotFoundError):
            load_toml_file(toml_file)


class TestLoadTomlDoc:
    def test_returns_toml_document(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text(DEPS_SIMPLE, encoding="utf-8")
        doc = load_toml_doc(toml_file)
        assert isinstance(doc, tomlkit.TOMLDocument)
        assert "deps" in doc

    def test_round_trips_preserving_content(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        original = DEPS_COMMENT
        toml_file.write_text(original, encoding="utf-8")
        doc = load_toml_doc(toml_file)
        output = dumps_toml(doc)
        assert output == original


class TestSetTomlTableValue:
    def test_creates_table_and_sets_value(self) -> None:
        doc = tomlkit.document()
        set_toml_table_value(doc, "deps", "mylib", "main")
        assert tomlkit.parse(dumps_toml(doc)).unwrap() == {"deps": {"mylib": "main"}}

    def test_updates_existing_key(self) -> None:
        doc = tomlkit.parse(DEPS_OLD)
        set_toml_table_value(doc, "deps", "mylib", "new")
        assert tomlkit.parse(dumps_toml(doc)).unwrap() == {"deps": {"mylib": "new"}}

    def test_adds_key_to_existing_table(self) -> None:
        doc = tomlkit.parse(DEPS_EXISTING)
        set_toml_table_value(doc, "deps", "newlib", True)
        assert tomlkit.parse(dumps_toml(doc)).unwrap() == {
            "deps": {"existing": "branch", "newlib": True}
        }


class TestParseToml:
    def test_reads_every_float_exactly(self) -> None:
        data = parse_toml("a = 1.00000000000000000001\nb = 1e400\nc = 1_000.5\n")
        assert data == {
            "a": Decimal("1.00000000000000000001"),
            "b": Decimal("1e400"),
            "c": Decimal("1000.5"),
        }

    def test_keeps_non_finite_floats_as_floats(self) -> None:
        data = parse_toml("a = inf\nb = -inf\nc = nan\n")
        assert data["a"] == math.inf
        assert data["b"] == -math.inf
        assert isinstance(data["c"], float)
        assert math.isnan(data["c"])

    def test_rejects_an_unrepresentable_number(self) -> None:
        with pytest.raises(TomlError):
            parse_toml("a = 1e9999999999999999999\n")

    @pytest.mark.parametrize("escape", ["\\uD800", "\\U0000D800"])
    def test_rejects_a_lone_surrogate_escape(self, escape: str) -> None:
        with pytest.raises(TomlError):
            parse_toml(f'a = "{escape}"')

    def test_accepts_eight_digit_non_surrogate_escape(self) -> None:
        assert parse_toml('a = "' + "\\U0001" + 'F600"') == {"a": "\U0001f600"}

    def test_escaped_backslash_before_surrogate_digits_is_literal_text(self) -> None:
        data = parse_toml('a = "\\\\U0000D800 (escaped backslash, literal text)"')
        assert data == {"a": "\\U0000D800 (escaped backslash, literal text)"}


class TestParseTomlDoc:
    def test_parses_clean_toml(self) -> None:
        doc = parse_toml_doc(DEPS_SIMPLE)
        assert doc.unwrap() == {"deps": {"mylib": "main"}}

    def test_rejects_what_parse_toml_rejects(self) -> None:
        with pytest.raises(TomlError):
            parse_toml_doc('a = "' + "\\U0000" + 'D800"')


class TestLoadTomlFileAndDocRejectEightDigitSurrogateEscape:
    def test_load_toml_file_rejects_it(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text('a = "' + "\\U0000" + 'D800"', encoding="utf-8")
        with pytest.raises(TomlFileError):
            load_toml_file(toml_file)

    def test_load_toml_doc_rejects_it(self, tmp_path: Path) -> None:
        toml_file = tmp_path / "config.toml"
        toml_file.write_text('a = "' + "\\U0000" + 'D800"', encoding="utf-8")
        with pytest.raises(TomlFileError):
            load_toml_doc(toml_file)


class TestHigherLevelConfigLoaderErrors:
    def test_load_run_config_names_an_undecodable_config_file(self, tmp_path: Path) -> None:
        agm_dir = tmp_path / "home" / ".agm"
        agm_dir.mkdir(parents=True)
        (agm_dir / "config.toml").write_bytes(b'x = "\xff"\n')
        with pytest.raises(ConfigFileError) as raised:
            load_run_config(home=tmp_path / "home", proj_dir=None, cwd=tmp_path)
        assert str(agm_dir / "config.toml") in str(raised.value)
        cause = raised.value.__cause__
        assert isinstance(cause, TomlFileError)
        assert isinstance(cause.__cause__, UnicodeDecodeError)

    def test_load_run_config_names_an_unreadable_config_file(self, tmp_path: Path) -> None:
        agm_dir = tmp_path / "home" / ".agm"
        agm_dir.mkdir(parents=True)
        config = agm_dir / "config.toml"
        config.write_text("", encoding="utf-8")
        config.chmod(0o000)
        try:
            with pytest.raises(ConfigFileError) as raised:
                load_run_config(home=tmp_path / "home", proj_dir=None, cwd=tmp_path)
        finally:
            config.chmod(0o644)
        assert str(config) in str(raised.value)
        assert isinstance(raised.value.__cause__, OSError)

    def test_load_run_config_names_a_malformed_config_file(self, tmp_path: Path) -> None:
        """load_run_config raises a malformed config file's located parse error, naming the file."""
        home = tmp_path / "home"
        agm_dir = home / ".agm"
        agm_dir.mkdir(parents=True)
        (agm_dir / "config.toml").write_text("not = valid = toml = [", encoding="utf-8")
        with pytest.raises(ConfigFileError) as raised:
            load_run_config(home=home, proj_dir=None, cwd=tmp_path)
        assert str(agm_dir / "config.toml") in str(raised.value)
        cause = raised.value.__cause__
        assert isinstance(cause, TomlFileError)
        assert cause.path == agm_dir / "config.toml"
