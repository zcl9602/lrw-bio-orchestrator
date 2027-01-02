#!/usr/bin/env python3
"""Cross-platform helper to check, download prebuilt release binaries, or build lrworkspace-mcp and rw CLI."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
LRW_SUBMODULE_DIR = PLUGIN_ROOT / "lrworkspace"
LRW_REPO = "zcl9602/lrworkspace"
DEFAULT_VERSION = "0.6.7"
IS_WINDOWS = platform.system().lower().startswith("win")
EXE_EXT = ".exe" if IS_WINDOWS else ""


def _target_bin_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path.home() / ".local" / "bin").resolve()


def _detect_release_asset(version: str) -> tuple[str, str]:
    sys_name = platform.system().lower()
    mach = platform.machine().lower()
    if sys_name.startswith("win"):
        plat = "windows"
        arch = "x86_64"
        ext = "zip"
    elif sys_name == "darwin":
        plat = "macos"
        arch = "aarch64" if mach in ("arm64", "aarch64") else "x86_64"
        ext = "tar.gz"
    elif sys_name == "linux":
        plat = "linux"
        if mach not in ("x86_64", "amd64"):
            raise RuntimeError(f"暂未提供 Linux {mach} 预编译包，请改用 --from-source 编译。")
        arch = "x86_64"
        ext = "tar.gz"
    else:
        raise RuntimeError(f"暂不支持的操作系统: {sys_name}，请改用 --from-source 编译。")
    asset = f"lrworkspace-{version}-{plat}-{arch}.{ext}"
    return asset, f"https://github.com/{LRW_REPO}/releases/download/v{version}/{asset}"


def _check_existing(bin_dir: Path | None = None) -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for name in ("lrworkspace-mcp", "lrworkspace", "rw"):
        path = shutil.which(name)
        if not path and bin_dir is not None:
            cand_bin = bin_dir / f"{name}{EXE_EXT}"
            if cand_bin.is_file():
                path = str(cand_bin)
        if not path:
            cand = Path.home() / ".local" / "bin" / f"{name}{EXE_EXT}"
            if cand.is_file():
                path = str(cand)
        if not path:
            continue
        try:
            res = subprocess.run(
                [path, "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            ver = (res.stdout or res.stderr).strip().splitlines()[0] if (res.stdout or res.stderr) else f"exit={res.returncode}"
        except Exception as exc:
            ver = f"error={exc}"
        found.append((name, path, ver))
    return found


def _write_stream_atomic(src: object, dst: Path, executable: bool = False) -> None:
    tmp_dst = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_dst, "wb") as out:
            shutil.copyfileobj(src, out)  # type: ignore[arg-type]
        if executable and not IS_WINDOWS:
            os.chmod(tmp_dst, 0o755)
        os.replace(tmp_dst, dst)
    except PermissionError as exc:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(
            f"写入 {dst} 失败（可能该程序正在运行被占用），请先关闭/停用对应 MCP 进程后重试 --force。"
        ) from exc
    except Exception:
        tmp_dst.unlink(missing_ok=True)
        raise


def _copy_file_atomic(src: Path, dst: Path, executable: bool = False) -> None:
    tmp_dst = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    try:
        shutil.copy2(src, tmp_dst)
        if executable and not IS_WINDOWS:
            os.chmod(tmp_dst, 0o755)
        os.replace(tmp_dst, dst)
    except PermissionError as exc:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(
            f"写入 {dst} 失败（可能该程序正在运行被占用），请先关闭/停用对应 MCP 进程后重试 --force。"
        ) from exc
    except Exception:
        tmp_dst.unlink(missing_ok=True)
        raise


def _download_file(url: str, dst: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "lrw-bio-orchestrator-installer/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dst, "wb") as out:
        shutil.copyfileobj(resp, out)


def _install_from_release(bin_dir: Path, version: str) -> None:
    asset_name, asset_url = _detect_release_asset(version)
    sha_url = asset_url + ".sha256"
    wanted = {f"lrworkspace-mcp{EXE_EXT}", f"lrworkspace{EXE_EXT}", f"rw{EXE_EXT}"}

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        arc_path = tmp / asset_name
        sha_path = tmp / (asset_name + ".sha256")
        print(f"[download] Fetching {asset_url} ...")
        _download_file(asset_url, arc_path)
        _download_file(sha_url, sha_path)

        expected = sha_path.read_text(encoding="utf-8").strip().split()[0].lower()
        actual = hashlib.sha256(arc_path.read_bytes()).hexdigest().lower()
        if expected != actual:
            raise RuntimeError(f"SHA256 校验失败 ({asset_name}): expected={expected}, actual={actual}")
        print(f"[verify] SHA256 OK ({actual[:16]}...)")

        bin_dir.mkdir(parents=True, exist_ok=True)
        installed: set[str] = set()
        if asset_name.endswith(".zip"):
            with zipfile.ZipFile(arc_path) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    fname = Path(info.filename).name
                    if fname in wanted:
                        dst = bin_dir / fname
                        with zf.open(info) as src:
                            _write_stream_atomic(src, dst)
                        installed.add(fname)
                        print(f"[installed] {dst}")
        else:
            with tarfile.open(arc_path, "r:gz") as tf:
                for mem in tf.getmembers():
                    if not mem.isfile():
                        continue
                    fname = Path(mem.name).name
                    if fname in wanted:
                        src = tf.extractfile(mem)
                        if src is None:
                            continue
                        dst = bin_dir / fname
                        with src:
                            _write_stream_atomic(src, dst, executable=True)
                        installed.add(fname)
                        print(f"[installed] {dst}")

        missing = wanted - installed
        if missing:
            raise RuntimeError(f"预编译包中缺少可执行文件: {sorted(missing)}")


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
        raise RuntimeError("未检测到 Rust cargo；请先安装 Rust toolchain (https://rustup.rs) 或直接去掉 --from-source 使用预编译包。")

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
        _copy_file_atomic(src, dst, executable=True)
        print(f"[installed] {dst}")


def main() -> None:
    p = argparse.ArgumentParser(description="Check, download prebuilt release, or build lrworkspace-mcp and rw CLI.")
    p.add_argument("--check", action="store_true", help="Only inspect installed lrworkspace binaries.")
    p.add_argument("--version", default=DEFAULT_VERSION, help=f"lrworkspace release version (default: {DEFAULT_VERSION}).")
    p.add_argument("--bin-dir", default=None, help="Target install directory (default: ~/.local/bin).")
    p.add_argument("--from-source", action="store_true", help="Compile from lrworkspace/ git submodule instead of downloading release.")
    p.add_argument("--init-submodule", action="store_true", help="Initialize lrworkspace git submodule if missing during --from-source.")
    p.add_argument("--force", action="store_true", help="Reinstall even if lrworkspace-mcp is already present.")
    args = p.parse_args()

    bin_dir = _target_bin_dir(args.bin_dir)
    existing = _check_existing(bin_dir)
    if existing:
        print("=== Detected lrworkspace binaries ===")
        for name, path, ver in existing:
            print(f"  {name:<16} {ver:<28} ({path})")
    else:
        print(f"=== No lrworkspace binaries detected in PATH, {bin_dir}, or ~/.local/bin ===")

    if args.check:
        sys.exit(0 if any(n == "lrworkspace-mcp" for n, _, _ in existing) else 1)

    has_mcp = any(n == "lrworkspace-mcp" for n, _, _ in existing)
    if has_mcp and not args.force:
        print("lrworkspace-mcp is already installed. Pass --force to reinstall.")
        return
    if args.from_source:
        _build_from_source(bin_dir, init_submodule=args.init_submodule)
    else:
        _install_from_release(bin_dir, version=args.version)

    # Ensure `python` command is resolvable on minimal Linux distros where only `python3` is installed (for bio_panel MCP server)
    if os.name != "nt" and shutil.which("python") is None and shutil.which("python3") is not None:
        py_shim = bin_dir / "python"
        if not os.path.lexists(py_shim):
            bin_dir.mkdir(parents=True, exist_ok=True)
            py_shim.write_text('#!/usr/bin/env sh\nexec python3 "$@"\n', encoding="utf-8")
            py_shim.chmod(0o755)
            print(f"[installed] {py_shim} (exec python3 shim)")

    path_entries = [os.path.normcase(os.path.normpath(x)) for x in os.environ.get("PATH", "").split(os.pathsep) if x]
    if os.path.normcase(os.path.normpath(str(bin_dir))) not in path_entries:
        print(f"\n[note] Add {bin_dir} to your PATH so Antigravity can launch `lrworkspace-mcp`.")


if __name__ == "__main__":
    main()
