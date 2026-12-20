#!/usr/bin/env python3
"""Pack what Frame Control's server needs to run on the Frame itself (the files the
desktop app ships, plus ui/local-bin) into one reproducible .tar.gz. That includes
KDE Connect for the keyboard and trackpad (frame/kdeconnect), downloaded first and
checked against its pinned SHA-256s.

The iPhone app copies it to ~/.cache/frame-control/<version> on the Frame and
starts ui/server.py there. <version> is the SHA-256 of the archive, so a new
build replaces an old one and an unchanged one isn't copied again.

Usage: make_frame_bundle.py OUT.tar.gz   (prints the version)
"""
import gzip
import hashlib
import io
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PATTERNS = ["ui/*.py", "ui/*.html", "ui/*.js", "ui/*.css",
            "ui/vendor/hls-1.6.13.light.min.js", "ui/vendor/hls-LICENSE",
            "ui/vendor/react-18.3.1.min.js", "ui/vendor/REACT-LICENSE.txt",
            "ui/vendor/react-dom-18.3.1.min.js", "ui/vendor/REACT-DOM-LICENSE.txt",
            "ui/vendor/deckyfileserver-1.2.0/aarch64.gz", "ui/vendor/deckyfileserver-1.2.0/x86_64.gz",
            "ui/vendor/deckyfileserver-1.2.0/source.tar.gz", "ui/vendor/deckyfileserver-1.2.0/LICENSE.txt",
            "ui/vendor/deckyfileserver-1.2.0/GO-LICENSE.txt", "ui/vendor/deckyfileserver-1.2.0/README.md",
            "ui/vendor/emuchievements-2.0.5/aarch64.gz", "ui/vendor/emuchievements-2.0.5/x86_64.gz",
            "ui/vendor/emuchievements-2.0.5/main.py.gz", "ui/vendor/emuchievements-2.0.5/source.tar.gz",
            "ui/vendor/emuchievements-2.0.5/LICENSE.txt", "ui/vendor/emuchievements-2.0.5/README.md",
            "ui/vendor/wine-cellar-0.2.1/aarch64.gz", "ui/vendor/wine-cellar-0.2.1/main.py.gz",
            "ui/vendor/wine-cellar-0.2.1/main.py", "ui/vendor/wine-cellar-0.2.1/LICENSE.txt",
            "ui/vendor/wine-cellar-0.2.1/README.md",
            "ui/vendor/localsend-0.4.5/aarch64.gz", "ui/vendor/localsend-0.4.5/source.tar.gz",
            "ui/vendor/localsend-0.4.5/LICENSE.txt", "ui/vendor/localsend-0.4.5/GO-LICENSE.txt",
            "ui/vendor/localsend-0.4.5/README.md",
            "ui/vendor/psutil-7.2.2/aarch64.whl", "ui/vendor/psutil-7.2.2/x86_64.whl",
            "ui/vendor/psutil-7.2.2/LICENSE.txt", "ui/vendor/psutil-7.2.2/README.md",
            "ui/local-bin/ssh", "ui/framey-compatibility.json",
            "ui/apk_sources/*.py", "ui/apk_sources/github_curated.json",
            "scripts/*.sh", "scripts/build-framey-fileserver.py",
            "scripts/build-framey-localsend.py", "scripts/build-framey-emuchievements.py",
            "frame/android/*.sh", "frame/android/*.py", "frame/android/*.js",
            "frame/nxnative/*.py", "frame/nxnative/*.patch", "frame/nxnative/README.md", "frame/nxnative/LICENSE.nxnative",
            "frame/nxnative/profiles/**/*.tsv", "frame/nxnative/profiles/**/*.h", "frame/nxnative/profiles/**/*.md",
            "frame/love/*.py", "frame/love/*.java", "frame/love/README.md", "frame/love/LICENSE.SDL.txt",
            "frame/openxr-compat/XrApiLayer_FRAME_compat.json", "frame/openxr-compat/prebuilt/arm64-v8a/*.so.gz",
            "frame/devkit-utils/LICENSE", "frame/devkit-utils/README.md", "frame/devkit-utils/VALVE-README.md",
            "frame/devkit-utils/deckard-capture", "frame/devkit-utils/devkit_utils/*.py",
            "frame/devkit-utils/steam-client-create-shortcut", "frame/devkit-utils/steam-devkit-rpc",
            "frame/devkit-utils/steamos-delete", "frame/devkit-utils/steamos-dump-controller-config",
            "frame/devkit-utils/steamos-get-status", "frame/devkit-utils/steamos-list-games",
            "frame/devkit-utils/steamos-prepare-upload", "frame/devkit-utils/steamos-set-password.sh",
            "frame/devkit-utils/steamos-set-steam-client",
            "apk-catalog/*.py", "apk-catalog/pins.json", "apk-catalog/site/apps.js",
            "frame/kdeconnect/packages.json", "frame/kdeconnect/NOTICE.md", "frame/kdeconnect/LICENSES/*/*",
            "frame/kdeconnect/packages/*.pkg.tar.zst", "LICENSE", "THIRD_PARTY_NOTICES.md"]


def files():
    found = set()
    for pattern in PATTERNS:
        for p in ROOT.glob(pattern):
            rel = p.relative_to(ROOT)
            if (p.is_file() and "__pycache__" not in rel.parts and not p.is_symlink()
                    and not any((ROOT / parent).is_symlink() for parent in rel.parents)):
                found.add(p)
    return sorted(found)


def build():
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        required = {
            "ui/frame_phone.py", "ui/frame_travel.py", "ui/frame_input_agent.py", "ui/phone-ui.js", "ui/travel-ui.js",
            "ui/local-bin/ssh", "ui/server.py", "ui/server_ssh.py",
            "ui/frame_backup_private.py", "ui/frame_existing.py",
            "ui/framey_compatibility.py", "ui/framey-compatibility.json",
            "ui/vendor/deckyfileserver-1.2.0/aarch64.gz", "ui/vendor/deckyfileserver-1.2.0/x86_64.gz",
            "ui/vendor/deckyfileserver-1.2.0/source.tar.gz", "ui/vendor/deckyfileserver-1.2.0/LICENSE.txt",
            "ui/vendor/deckyfileserver-1.2.0/GO-LICENSE.txt", "ui/vendor/deckyfileserver-1.2.0/README.md",
            "scripts/build-framey-fileserver.py",
            "ui/vendor/emuchievements-2.0.5/aarch64.gz", "ui/vendor/emuchievements-2.0.5/x86_64.gz",
            "ui/vendor/emuchievements-2.0.5/main.py.gz", "ui/vendor/emuchievements-2.0.5/source.tar.gz",
            "ui/vendor/emuchievements-2.0.5/LICENSE.txt", "ui/vendor/emuchievements-2.0.5/README.md",
            "scripts/build-framey-emuchievements.py",
            "ui/vendor/wine-cellar-0.2.1/aarch64.gz", "ui/vendor/wine-cellar-0.2.1/main.py.gz",
            "ui/vendor/wine-cellar-0.2.1/main.py", "ui/vendor/wine-cellar-0.2.1/LICENSE.txt",
            "ui/vendor/wine-cellar-0.2.1/README.md",
            "ui/vendor/localsend-0.4.5/aarch64.gz", "ui/vendor/localsend-0.4.5/source.tar.gz",
            "ui/vendor/localsend-0.4.5/LICENSE.txt", "ui/vendor/localsend-0.4.5/GO-LICENSE.txt",
            "ui/vendor/localsend-0.4.5/README.md", "scripts/build-framey-localsend.py",
            "ui/vendor/psutil-7.2.2/aarch64.whl", "ui/vendor/psutil-7.2.2/x86_64.whl",
            "ui/vendor/psutil-7.2.2/LICENSE.txt", "ui/vendor/psutil-7.2.2/README.md",
        }
        for p in files():
            name = p.relative_to(ROOT).as_posix()
            info = tarfile.TarInfo(name)
            data = p.read_bytes()
            if name == "ui/local-bin/ssh":
                data = data.replace(b"\r\n", b"\n")
            if data:
                required.discard(name)
            info.size, info.mtime, info.uid, info.gid, info.uname, info.gname = len(data), 0, 0, 0, "", ""
            info.mode = 0o755 if name == "ui/local-bin/ssh" or p.stat().st_mode & 0o111 else 0o644
            tar.addfile(info, io.BytesIO(data))
        if required:
            raise ValueError("Missing phone resources " + ", ".join(sorted(required)))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    sys.path.insert(0, str(ROOT / "frame" / "kdeconnect"))
    import fetch
    fetch.fetch()
    data = build()
    Path(sys.argv[1]).write_bytes(data)
    print(hashlib.sha256(data).hexdigest()[:16])
