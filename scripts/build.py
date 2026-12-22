"""Build a closed set of local plugin wheels for the WoTBot deployment image."""

import argparse
import re
import subprocess
import tomllib
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "plugins"
NOTICES = (
    "LICENSE",
    "NOTICE.md",
    "THIRD_PARTY_NOTICES.md",
    "licenses/pyyaml.txt",
    "licenses/rdflib.txt",
)


def build(name: str, dest: Path, built: set[str]) -> None:
    if name in built:
        return
    project = PLUGINS / name
    config = tomllib.loads((project / "pyproject.toml").read_text())["project"]
    for dependency in config["dependencies"]:
        if match := re.match(r"wotbot-discovery-([a-z0-9-]+)", dependency):
            build(match[1], dest, built)
    subprocess.run(["uv", "build", "--wheel", "--out-dir", str(dest), str(project)], check=True)
    (wheel,) = dest.glob(f"{config['name'].replace('-', '_')}-*.whl")
    with ZipFile(wheel) as archive:
        (metadata,) = [file for file in archive.namelist() if file.endswith(".dist-info/METADATA")]
        headers = BytesParser().parsebytes(archive.read(metadata))
        if headers["License-Expression"] != "MIT" or set(
            headers.get_all("License-File", [])
        ) != set(NOTICES):
            raise ValueError(f"{name} has incomplete license metadata")
        for path in NOTICES:
            (member,) = [
                file for file in archive.namelist() if file.endswith(".dist-info/licenses/" + path)
            ]
            if archive.read(member) != (ROOT / path).read_bytes():
                raise ValueError(f"{name} has a stale {path}")
    built.add(name)


def main() -> None:
    available = sorted(path.parent.name for path in PLUGINS.glob("*/pyproject.toml"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("providers", nargs="+", choices=[*available, "all"])
    args = parser.parse_args()
    dest = args.out_dir.resolve()
    if any(dest.glob("*.whl")):
        parser.error(f"{dest} already contains wheels. Use an empty wheel directory.")
    built = set()
    for name in available if "all" in args.providers else args.providers:
        build(name, dest, built)


if __name__ == "__main__":
    main()
