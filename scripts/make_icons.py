"""Generate NetStats application icons for Windows (.ico), Linux (.png), and macOS (.icns)."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from netstats.icon import create_app_icon_image  # noqa: E402


def main() -> None:
    build_dir = ROOT / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    img_256 = create_app_icon_image(256)
    img_256.save(build_dir / "netstats.png", format="PNG")

    ico_img = create_app_icon_image(128)
    ico_img.save(
        build_dir / "netstats.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128)],
    )

    if sys.platform == "darwin" and shutil.which("iconutil"):
        iconset_dir = build_dir / "netstats.iconset"
        iconset_dir.mkdir(parents=True, exist_ok=True)
        specs = (
            ("icon_16x16.png", 16),
            ("icon_16x16@2x.png", 32),
            ("icon_32x32.png", 32),
            ("icon_32x32@2x.png", 64),
            ("icon_128x128.png", 128),
            ("icon_128x128@2x.png", 256),
            ("icon_256x256.png", 256),
            ("icon_256x256@2x.png", 512),
            ("icon_512x512.png", 512),
            ("icon_512x512@2x.png", 1024),
        )
        for filename, size in specs:
            create_app_icon_image(size).save(iconset_dir / filename, format="PNG")
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(build_dir / "netstats.icns")],
            check=True,
        )


if __name__ == "__main__":
    main()
