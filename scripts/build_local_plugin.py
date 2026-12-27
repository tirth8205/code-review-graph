"""Build the local desktop plugin for each AI app, for Macs with Apple silicon.

Every package holds the same three things: a Python runtime, this checkout's
engine with the exact dependency versions in ``uv.lock``, and ``launch.py``. Only
the manifest around them differs from app to app; those are in
``local_plugin/apps``. Nothing is written into the checkout; the output folder must
be somewhere else.

    uv run python scripts/build_local_plugin.py --out ~/crg-plugin

Needs ``uv`` and Apple's command line tools. The runtime and the dependencies are
downloaded, and checked against the hashes in ``uv.lock``, on the first run.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from local_plugin.app import LOGO, NAME, PYTHON_COMMAND, SITE, TITLE, App, load_apps

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = Path(__file__).resolve().parent / "local_plugin"
#: The website's logo, drawn from icon.svg.
ICON = TEMPLATES / "icon.png"

#: The plugin's own version. The engine reports the version last published to
#: PyPI, which says nothing about what is in this package.
PLUGIN_VERSION = "0.1.0"
PYTHON = "3.12.13"
APPS = load_apps()

#: Parts of the standard library that a server without a window never loads.
_UNUSED_STDLIB = (
    "ensurepip", "idlelib", "lib2to3", "pydoc_data", "site-packages", "test", "tkinter",
    "turtledemo", "turtle.py", "config-3.12-darwin",
)
#: What Claude accepts as an uploaded plugin.
MAX_FILES = 5_000
MAX_BYTES = 200 * 1024 * 1024


def run(*command: str | Path, cwd: Path = ROOT) -> str:
    """Run a build tool and return what it printed, or stop with its error."""
    done = subprocess.run(
        [str(part) for part in command], cwd=cwd, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        sys.exit(f"{command[0]} failed:\n{done.stderr or done.stdout}")
    return done.stdout.strip()


def grammars() -> set[str]:
    """The Tree-sitter grammars the engine asks for."""
    from code_review_graph import parser

    source = Path(parser.__file__).read_text(encoding="utf-8")
    return {
        *parser.EXTENSION_TO_LANGUAGE.values(),
        *parser.SHEBANG_INTERPRETER_TO_LANGUAGE.values(),
        *re.findall(r'_get_parser\(\s*"(\w+)"', source),
    }


def is_native(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return handle.read(4) in (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


def thin(path: Path) -> None:
    """Drop the Intel half of a universal binary. Each half has its own signature."""
    archs = run("lipo", "-archs", path).split()
    if "arm64" not in archs:
        sys.exit(f"{path} has no Apple silicon code.")
    if len(archs) > 1:
        run("lipo", path, "-thin", "arm64", "-output", path)


def build_runtime(runtime: Path, work: Path, identity: str | None) -> None:
    """Python, the engine and its dependencies, for one processor type."""
    run("uv", "python", "install", PYTHON, "--install-dir", work / "python", "--no-bin")
    base = work / "python" / f"cpython-{PYTHON}-macos-aarch64-none"
    (runtime / "bin").mkdir(parents=True)
    shutil.copy2(base / PYTHON_COMMAND.removeprefix("runtime/"), runtime / "bin")
    library = runtime / "lib" / "python3.12"
    shutil.copytree(
        base / "lib" / "python3.12", library, symlinks=True,
        ignore=lambda folder, names: {
            name for name in names
            if name == "__pycache__" or name.startswith("_tkinter")
            or (Path(folder) == base / "lib" / "python3.12" and name in _UNUSED_STDLIB)
        },
    )
    shutil.copy2(base / "lib" / "libpython3.12.dylib", runtime / "lib")

    packages = library / "site-packages"
    packages.mkdir()
    pinned = work / "requirements.txt"
    run("uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--no-header",
        "--format", "requirements-txt", "--output-file", pinned)
    run("uv", "build", "--wheel", "--out-dir", work / "wheel")
    (wheel,) = (work / "wheel").glob("*.whl")
    # Copies, because thinning a file that is linked to uv's cache would damage the cache.
    install = ("uv", "pip", "install", "--python", base / "bin" / "python3.12", "--target",
               packages, "--link-mode", "copy", "--no-compile-bytecode", "--no-deps")
    run(*install, "--require-hashes", "--only-binary", ":all:", "-r", pinned)
    run(*install, wheel)

    wanted = grammars()
    for binding in (packages / "tree_sitter_language_pack" / "bindings").iterdir():
        if binding.name.split(".")[0] not in wanted:
            binding.unlink()
    for unused in ("bin", ".lock"):
        path = packages / unused
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    for folder in [p for p in packages.glob("**/tests") if p.is_dir()]:
        shutil.rmtree(folder)

    native = [path for path in runtime.rglob("*") if is_native(path)]
    with concurrent.futures.ThreadPoolExecutor() as pool:
        list(pool.map(thin, native))
        if identity:
            list(pool.map(lambda path: sign(path, identity), native))
        list(pool.map(lambda path: run("codesign", "--verify", path), native))


def sign(path: Path, identity: str) -> None:
    stamp = "--timestamp=none" if identity == "-" else "--timestamp"
    run("codesign", "--force", "--options", "runtime", stamp, "--sign", identity, path)


def notices(runtime: Path) -> str:
    """Names, versions and licences of everything in the package."""
    rows = []
    for item in importlib.metadata.distributions(
        path=[str(runtime / "lib" / "python3.12" / "site-packages")]
    ):
        meta = item.metadata
        licence = meta.get("License-Expression") or meta.get("License") or ""
        if not licence or "\n" in licence:
            kinds = [c for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
            licence = kinds[0].split(" :: ")[-1] if kinds else "see the package's own files"
        rows.append(f"{meta['Name']} {item.version}: {licence}")
    return "\n".join([
        f"{TITLE} includes these packages. Their licence texts are in",
        "runtime/lib/python3.12/site-packages, in each package's .dist-info folder.", "",
        f"Python {PYTHON}: PSF-2.0 (runtime/lib/python3.12/LICENSE.txt)",
        *sorted(rows, key=str.lower), "",
    ])


def fill(template: Path, **values: str) -> str:
    text = template.read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace(f"@{key}@", value)
    left = re.search(r"@[A-Z]+@", text)
    if left:
        sys.exit(f"{template.name} still has {left.group()}.")
    return text


def assemble(app: App, folder: Path, runtime: Path, version: str, build: dict) -> None:
    """One app's package as a plain folder."""
    shutil.copytree(runtime, folder / "runtime", symlinks=True)
    texts = {
        "launch.py": fill(TEMPLATES / "launch.py", VERSION=version),
        "README.md": fill(
            TEMPLATES / "readme.md.tmpl", APP=app.name, COMPANY=app.company, CLIENT=app.client,
            VERSION=version,
        ),
        "THIRD_PARTY_NOTICES.txt": notices(runtime),
        "build.json": json.dumps({**build, "client": app.client}, indent=2) + "\n",
    }
    for name, content in app.manifests(version).items():
        texts[name] = json.dumps(content, indent=2) + "\n"
    if app.skill:
        texts[f"skills/{NAME}/SKILL.md"] = fill(TEMPLATES / "skill.md.tmpl")
    for name, text in texts.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    shutil.copy2(ROOT / "LICENSE", folder / "LICENSE")
    (folder / LOGO).parent.mkdir()
    shutil.copy2(ICON, folder / LOGO)


def check(folder: Path) -> dict[str, int]:
    """Refuse a package an AI app would reject, or one that points outside itself."""
    files = [path for path in folder.rglob("*") if not path.is_dir()]
    links = [path for path in files if path.is_symlink()]
    size = sum(path.lstat().st_size for path in files)
    if links:
        sys.exit(f"{folder.name} holds links: {links[:3]}")
    if (folder / "bin").exists():
        sys.exit("Claude refuses a plugin with a top-level bin folder.")
    if len(files) > MAX_FILES or size > MAX_BYTES:
        sys.exit(f"{folder.name} is too big: {len(files)} files, {size / 1e6:.0f} MB.")
    return {"files": len(files), "unpacked_bytes": size}


def pack(folder: Path, archive: Path) -> str:
    """Zip *folder*'s contents, the same bytes each time, and return the SHA-256."""
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            entry = zipfile.ZipInfo(path.relative_to(folder).as_posix(), (2026, 1, 1, 0, 0, 0))
            executable = path.stat().st_mode & stat.S_IXUSR
            entry.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(entry, path.read_bytes(), compresslevel=9)
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def website(out: Path, version: str, apps: tuple[App, ...], report: dict[str, dict]) -> None:
    """The pages and downloads for the project's website, ready to upload."""
    folder = out / "site" / "plugin"
    (folder / "privacy").mkdir(parents=True)
    sections = []
    for app in apps:
        item = report[app.client]
        shutil.copy2(out / "packages" / item["archive"], folder)
        sections.append(fill(
            app.section, FILE=item["archive"], SUM=item["sha256"],
            SIZE=f"{item['archive_bytes'] / 1e6:.0f}",
        ))
        url = f"{SITE}/plugin/{item['archive']}"
        for name, listing in app.listings(version, url, item["sha256"]).items():
            (folder / name).write_text(json.dumps(listing, indent=2) + "\n", encoding="utf-8")
    values = {"VERSION": version, "STYLE": fill(TEMPLATES / "site_style.css.tmpl")}
    pages = {
        "index.html": fill(
            TEMPLATES / "site_index.html.tmpl", SECTIONS="\n".join(sections), **values
        ),
        "privacy/index.html": fill(TEMPLATES / "site_privacy.html.tmpl", **values),
    }
    for page, text in pages.items():
        (folder / page).write_text(text, encoding="utf-8")
    shutil.copy2(ICON, folder / "icon.png")


def archive_name(app: App, version: str) -> str:
    return f"{NAME}-{app.client}-{version}-macos-arm64.{app.suffix}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the local desktop plugin packages.")
    parser.add_argument("--out", type=Path, required=True, help="a new or empty output folder")
    parser.add_argument("--version", default=PLUGIN_VERSION)
    parser.add_argument(
        "--sign", metavar="IDENTITY", help="a Developer ID Application certificate, or - to test"
    )
    parser.add_argument("--only", choices=[app.client for app in APPS], action="append")
    args = parser.parse_args()

    if sys.platform != "darwin" or os.uname().machine != "arm64":
        sys.exit("Build this on a Mac with Apple silicon.")
    if not re.fullmatch(r"\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?", args.version):
        sys.exit("--version must look like 0.1.0 or 0.1.0-rc.1.")
    chosen = tuple(app for app in APPS if not args.only or app.client in args.only)
    if not chosen:
        sys.exit("There is no app to build for in scripts/local_plugin/apps.")
    out = args.out.expanduser().resolve()
    if out == ROOT or ROOT in out.parents:
        sys.exit("Choose an output folder outside the checkout.")
    if out.exists() and any(out.iterdir()):
        sys.exit(f"{out} is not empty.")
    out.mkdir(parents=True, exist_ok=True)

    import code_review_graph

    build = {
        "plugin_version": args.version,
        "engine_version": code_review_graph.__version__,
        "commit": run("git", "rev-parse", "HEAD"),
        "uncommitted_changes": bool(run("git", "status", "--porcelain", "--", "code_review_graph",
                                        "scripts/local_plugin", "scripts/build_local_plugin.py",
                                        "uv.lock", "pyproject.toml")),
        "python": PYTHON, "platform": "macos-arm64",
        "signed": bool(args.sign and args.sign != "-"),
    }
    report: dict[str, dict] = {}
    with tempfile.TemporaryDirectory(prefix="crg-plugin-") as scratch:
        work = Path(scratch)
        build_runtime(work / "runtime", work, args.sign)
        (out / "packages").mkdir()

        def make(app: App) -> None:
            folder = out / "folders" / app.client / NAME
            assemble(app, folder, work / "runtime", args.version, build)
            size = check(folder)
            archive = out / "packages" / archive_name(app, args.version)
            digest = pack(folder, archive)
            report[app.client] = {
                "archive": archive.name, "sha256": digest,
                "archive_bytes": archive.stat().st_size, **size,
            }

        with concurrent.futures.ThreadPoolExecutor() as pool:
            list(pool.map(make, chosen))
    if chosen == APPS:
        website(out, args.version, APPS, report)
    summary = {**build, "packages": report}
    (out / "packages" / "build.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
