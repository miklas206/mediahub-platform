"""Copy reviewed source only; private app repos need no deploy token at install time."""

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path


def sync(source_root, destination):
    manifest = {}
    for kind in ("mediavpn", "mediaseed"):
        root = source_root / kind
        target = destination / kind
        allowed = [
            "Dockerfile",
            "pyproject.toml",
            "LICENSE",
            "compose.yaml",
            "compose.hub.yaml",
            "compose.runtime.yaml",
            "compose.vpn.yaml",
            "hub-proxy.yaml",
        ]
        files = [root / name for name in allowed if (root / name).is_file()]
        files += [
            p
            for p in (root / kind).rglob("*")
            if p.is_file()
            and not p.is_symlink()
            and "__pycache__" not in p.parts
            and p.suffix not in {".pem", ".key", ".sqlite", ".token", ".conf", ".pyc"}
            and not p.name.startswith(".")
            and (
                p.suffix == ".py"
                or "static" in p.relative_to(root).parts
                or (
                    p.suffix == ".txt"
                    and p.parent
                    in (root / kind / "upload_engine/assets", root / kind / "upload_engine/rules")
                )
                or "relay_image" in p.relative_to(root).parts
                or "gateway_image" in p.relative_to(root).parts
            )
        ]
        for path in sorted(files):
            relative = path.relative_to(root)
            if path.resolve() != root.resolve() / relative:
                raise ValueError(f"Unexpected symlink in {kind} app source")

            output = target / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            # First-party bundles use the same brand and motion controls as the Hub.
            static = Path(kind) / "static"
            public = Path(__file__).resolve().parents[1] / "frontend/public"
            pond = public / "themes/duck-pond.js"
            assets = {
                static / "themes/brand-icons.js": public / "brand/brand-icons.js",
                static / "themes/duck-pond.js": pond,
            }
            if relative in assets and assets[relative].is_file():
                path = assets[relative]
            shutil.copyfile(path, output)
            content = output.read_bytes()
            if relative == static / "index.html" and pond.is_file():
                revision = hashlib.sha256(pond.read_bytes()).hexdigest()[:12].encode()
                content = re.sub(rb"(?<=/themes/duck-pond[.]js[?]v=)[a-f0-9]+", revision, content)
                output.write_bytes(content)
            if output.suffix.lower() in {
                ".py",
                ".js",
                ".css",
                ".html",
                ".svg",
                ".json",
                ".toml",
                ".yaml",
                ".yml",
                ".md",
                ".txt",
            } or output.name in {"Dockerfile", "LICENSE"}:
                content = content.replace(b"\r\n", b"\n")
            if output.suffix == ".py" and content.endswith(b"\n\n"):
                content = content.rstrip(b"\n") + b"\n"
                output.write_bytes(content)
            manifest[kind + "/" + relative.as_posix()] = hashlib.sha256(content).hexdigest()
    (destination / "source-manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_root", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    sync(args.source_root, args.destination)
