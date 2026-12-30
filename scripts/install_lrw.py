#!/usr/bin/env python3
"""Cross-platform helper to check, build, or install lrworkspace-mcp and rw CLI."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
LRW_SUBMODULE_DIR = PLUGIN_ROOT / "lrworkspace"
IS_WINDOWS = platform.system().lower().startswith("win")
EXE_EXT = ".exe" if IS_WINDOWS else ""


def _target_bin_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path.home() / ".local" / "bin").resolve()


def _check_existing() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for name in ("lrworkspace-mcp", "lrworkspace", "rw"):
        path = shutil.which(name)
        if not path:
            cand = Path.home() / ".local" / "bin" / f"{name}{EXE_EXT}"
            if cand.is_file():
                path = str(cand)
        if not path:
            continue
        try:
            res = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10)
            ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr) else f"exit={res.returncode}"
        except Exception as exc:
            ver = f"error={exc}"
        found.append((name, path, ver))
    return found


def _build_from_source(bin_dir: Path, init_submodule: bool) -> None:
    if not (LRW_SUBMODULE_DIR / "Cargo.toml").is_file():
        if not init_submodule:
            raise RuntimeError(
                f"未找到 {LRW_SUBMODULE_DIR / 'Cargo.toml'}。"
                "请先执行 `git submodule update --init --recursive`，或加 --init-submodule 参数。"
            )
        subprocess.run(
            ["git", "-C", str(PLUGIN_ROOT), "submodule", "update", "--init", "--recursive"],
            check=True,
        )
    if not shutil.which("cargo"):
        raise RuntimeError("未检测到 Rust cargo；请先安装 Rust toolchain (https://rustup.rs) 或手动下载预编译二进制。")

    print(f"[build] Building lrworkspace-mcp and lrworkspace-cli from {LRW_SUBMODULE_DIR} ...")
    subprocess.run(
        [
            "cargo",
            "build",
            "--release",
            "--locked",
            "-p",
            "lrworkspace-mcp",
            "-p",
            "lrworkspace-cli",
        ],
        cwd=LRW_SUBMODULE_DIR,
        check=True,
    )

    rel_dir = LRW_SUBMODULE_DIR / "target" / "release"
    bin_dir.mkdir(parents=True, exist_ok=True)
    copies = [
        (rel_dir / f"lrworkspace-mcp{EXE_EXT}", bin_dir / f"lrworkspace-mcp{EXE_EXT}"),
        (rel_dir / f"lrworkspace{EXE_EXT}", bin_dir / f"lrworkspace{EXE_EXT}"),
        (rel_dir / f"lrworkspace{EXE_EXT}", bin_dir / f"rw{EXE_EXT}"),
    ]
    for src, dst in copies:
        if not src.is_file():
            raise RuntimeError(f"编译产物缺失: {src}")
        shutil.copy2(src, dst)
        if not IS_WINDOWS:
            os.chmod(dst, 0o755)
        print(f"[installed] {dst}")


def main() -> None:
    p = argparse.ArgumentParser(description="Check or install lrworkspace-mcp and rw CLI for this plugin.")
    p.add_argument("--check", action="store_true", help="Only inspect installed lrworkspace binaries.")
    p.add_argument("--bin-dir", default=None, help="Target install directory (default: ~/.local/bin).")
    p.add_argument("--init-submodule", action="store_true", help="Initialize lrworkspace git submodule if missing.")
    p.add_argument("--force-rebuild", action="store_true", help="Rebuild from lrworkspace/ even if already installed.")
    args = p.parse_args()

    existing = _check_existing()
    if existing:
        print("=== Detected lrworkspace binaries ===")
        for name, path, ver in existing:
            print(f"  {name:<16} {ver:<28} ({path})")
    else:
        print("=== No lrworkspace binaries detected in PATH or ~/.local/bin ===")

    if args.check:
        sys.exit(0 if any(n == "lrworkspace-mcp" for n, _, _ in existing) else 1)

    has_mcp = any(n == "lrworkspace-mcp" for n, _, _ in existing)
    if has_mcp and not args.force_rebuild:
        print("lrworkspace-mcp is already installed. Pass --force-rebuild to compile from submodule.")
        return

    bin_dir = _target_bin_dir(args.bin_dir)
    _build_from_source(bin_dir, init_submodule=args.init_submodule)
    path_entries = [os.path.normcase(os.path.normpath(x)) for x in os.environ.get("PATH", "").split(os.pathsep) if x]
    if os.path.normcase(os.path.normpath(str(bin_dir))) not in path_entries:
        print(f"\n[note] Add {bin_dir} to your PATH so Antigravity can launch `lrworkspace-mcp`.")


if __name__ == "__main__":
    main()
