"""Initialize a package directory for ``agm pkg init``."""

from __future__ import annotations

from pathlib import Path

from agnette.agm.cli_support.args import PkgInitArgs
from agnette.agm.cli_support.pkg_store import fail
from agnette.core import dry_run, fs
from agnette.core.toml import dumps_toml, empty_toml_doc, set_toml_table_value
from agnette.packages.discipline import DisciplineError, validate_unreserved_package_name
from agnette.packages.distribution import MANIFEST_NAME
from agnette.packages.layout import MODULE_TREE_DIRNAME
from agnette.packages.manifest import (
    ManifestError,
    parse_package_version,
    validate_package_name,
)

STARTER_MODULE_NAME = "main.agl"
STARTER_MODULE_SOURCE = "program def main() -> unit = ()\n"


def run(args: PkgInitArgs) -> None:
    """Write a manifest and starter module into a new or existing directory."""

    root = Path.cwd() if args.directory is None else Path(args.directory)
    try:
        parse_package_version(args.version, "--version")
        name = root.resolve().name if args.name is None else args.name
        try:
            validate_unreserved_package_name(validate_package_name(name))
        except (DisciplineError, ManifestError) as exc:
            choice = "" if args.name is not None else "; choose another with --name"
            raise ManifestError(f"{exc}{choice}") from exc
        content = render_manifest(name=name, version=args.version)
        manifest_path = root / MANIFEST_NAME
        if fs.exists(manifest_path):
            raise ManifestError(f"{manifest_path} already exists; {root} is already a package")
        module_path = root / MODULE_TREE_DIRNAME / STARTER_MODULE_NAME
        created = (manifest_path,) if fs.exists(module_path) else (manifest_path, module_path)
        if dry_run.enabled():
            for path in created:
                dry_run.print_operation("init-package", str(path))
            return
        fs.mkdir(module_path.parent)
        fs.write_text(manifest_path, content)
        if module_path in created:
            fs.write_text(module_path, STARTER_MODULE_SOURCE)
    except ManifestError as exc:
        fail(exc)
    except OSError as exc:
        fail(exc, doing=f"cannot initialize a package in {root}")
    for path in created:
        print(path)


def render_manifest(*, name: str, version: str) -> str:
    """Render the manifest text of a freshly initialized package."""

    document = empty_toml_doc()
    set_toml_table_value(document, "package", "name", name)
    set_toml_table_value(document, "package", "version", version)
    return dumps_toml(document)
