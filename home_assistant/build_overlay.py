"""Build the version-pinned Home Assistant GoodWe override from a verified wheel."""

import argparse
from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZIP_STORED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[1]
CORE_VERSION = "2026.11.3"
OVERLAY_VERSION = f"{CORE_VERSION}.2"
CORE_WHEEL_SHA256 = "1812e29d14ae255441427abdbbb14941e753689f7add6c967f9d6075fd97348d"
LIBRARY_BASE = "66dfcdd9cd947bfd799f2bddb40b4e05ba9db6f6"
COMPONENT = PurePosixPath("homeassistant/components/goodwe")
OUTPUT = ROOT / "dist" / f"goodwe-ha-{OVERLAY_VERSION}.zip"
MODIFIED_NOTICE = "# Modified for the GoodWe DT meter recovery overlay.\n"


def build(wheel: Path) -> Path:
    """Return a byte-reproducible ZIP of the override and its private dependency."""
    # ZipFile verifies each member's CRC as it is read. The release hash verifies the input.
    with wheel.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != CORE_WHEEL_SHA256:
            raise ValueError(f"Expected the published Home Assistant {CORE_VERSION} wheel")

    with ZipFile(wheel) as source:
        members = {}
        for name in source.namelist():
            path = PurePosixPath(name)
            if not path.is_relative_to(COMPONENT):
                continue
            relative = path.relative_to(COMPONENT)
            if relative.suffix == ".py" or relative.name == "icons.json" or (
                relative.parent == PurePosixPath("translations") and relative.suffix == ".json"
            ):
                members[relative.as_posix()] = source.read(name)

        manifest = json.loads(source.read(str(COMPONENT / "manifest.json")))
        if manifest["domain"] != "goodwe" or manifest["requirements"] != ["goodwe==0.4.10"]:
            raise ValueError("Unexpected upstream GoodWe manifest")
        manifest.update(
            version=OVERLAY_VERSION,
            requirements=[],
            loggers=["custom_components.goodwe._vendor.goodwe"],
        )
        members["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
        members["LICENSE.md"] = source.read(f"homeassistant-{CORE_VERSION}.dist-info/licenses/LICENSE.md")

    for name, content in list(members.items()):
        if not name.endswith(".py"):
            continue
        modified_source = ROOT / "home_assistant/component" / name
        original = content.decode("utf-8")
        text = modified_source.read_text(encoding="utf-8") if modified_source.is_file() else original
        text = re.sub(r"(?m)^from goodwe(?=[. ])", "from ._vendor.goodwe", text)
        if text != original and not text.startswith(MODIFIED_NOTICE):
            text = MODIFIED_NOTICE + text
        members[name] = text.encode()

    members["UPSTREAM.txt"] = (
        f"Home Assistant Core {CORE_VERSION}\npython-goodwe 0.4.10 ({LIBRARY_BASE})\n"
        "Includes the DT meter polling and Home Assistant availability patches.\n"
    ).encode()
    members["_vendor/__init__.py"] = b'"""Dependencies scoped to this integration."""\n'
    for python_source in (ROOT / "goodwe").glob("*.py"):
        members[f"_vendor/goodwe/{python_source.name}"] = python_source.read_text(encoding="utf-8").encode()
    members["_vendor/goodwe/LICENSE"] = (ROOT / "LICENSE").read_text(encoding="utf-8").encode()

    OUTPUT.parent.mkdir(exist_ok=True)
    with ZipFile(OUTPUT, "w", compression=ZIP_STORED) as archive:
        for name, content in sorted(members.items()):
            info = ZipInfo(f"custom_components/goodwe/{name}", (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content)

    checksum = sha256(OUTPUT.read_bytes()).hexdigest()
    OUTPUT.with_suffix(".zip.sha256").write_bytes(f"{checksum}  {OUTPUT.name}\n".encode())
    return OUTPUT


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path, help="Path to the Home Assistant 2026.11.3 wheel")
    print(build(parser.parse_args().wheel))
