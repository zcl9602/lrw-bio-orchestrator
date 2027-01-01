"""插件自动检查更新（24h 本地缓存节流、零额度无感提醒）与 `daemon_runner.py update` 一键安全更新。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .core import SCRIPT_ROOT, decode_bytes_safe, now_iso, read_text_utf8, write_text_utf8_lf

if TYPE_CHECKING:
    import argparse


DEFAULT_REPO_SLUG = "zcl9602/lrw-bio-orchestrator"
DEFAULT_UPDATE_CHECK_TTL_SEC = 86400  # 24 小时
DEFAULT_UPDATE_TIMEOUT_SEC = 2.5
_NOTIFY_SUBCMDS = {"workspaces", "init", "run", "resume", "status"}


def _is_update_check_disabled() -> bool:
    raw = os.environ.get("LRW_BIO_NO_UPDATE_CHECK", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _get_cache_ttl_sec() -> int:
    raw = os.environ.get("LRW_BIO_UPDATE_INTERVAL_SEC", "").strip()
    if raw.isdigit():
        return max(60, int(raw))
    return DEFAULT_UPDATE_CHECK_TTL_SEC


def _get_cache_path() -> Path:
    override = os.environ.get("LRW_BIO_UPDATE_CACHE", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".cache" / "lrw-bio-orchestrator" / "update_check.json").resolve()


def find_plugin_root(start_dir: Path | None = None) -> Path | None:
    """从脚本目录向上定位包含 plugin.json（name=lrw-bio-orchestrator）的插件根目录。"""
    base = (start_dir or SCRIPT_ROOT).resolve()
    for cand in (base, *list(base.parents)[:5]):
        pj = cand / "plugin.json"
        if pj.is_file():
            try:
                data = json.loads(read_text_utf8(pj, lossy=True))
                if isinstance(data, dict) and str(data.get("name") or "") == "lrw-bio-orchestrator":
                    return cand
            except Exception:
                continue
    return None


def _parse_repo_slug(repo_url: str) -> str:
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$", (repo_url or "").strip())
    return m.group(1) if m else DEFAULT_REPO_SLUG


def _parse_semver(ver: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", (ver or "").strip())
    return tuple(int(n) for n in nums) if nums else (0,)


def _run_git(plugin_root: Path, git_args: list[str], *, timeout: float = 10.0) -> tuple[int, str, str]:
    res = subprocess.run(
        ["git", "-C", str(plugin_root), *git_args],
        capture_output=True,
        text=False,
        timeout=timeout,
    )
    return res.returncode, decode_bytes_safe(res.stdout).strip(), decode_bytes_safe(res.stderr).strip()


def get_local_plugin_info(plugin_root: Path) -> dict[str, Any]:
    """读取本地 plugin.json 版本、Git HEAD 与分支状态。"""
    version = "0.0.0"
    repo_url = f"https://github.com/{DEFAULT_REPO_SLUG}"
    pj = plugin_root / "plugin.json"
    if pj.is_file():
        try:
            data = json.loads(read_text_utf8(pj, lossy=True))
            if isinstance(data, dict):
                version = str(data.get("version") or version)
                repo_url = str(data.get("repository") or repo_url)
        except Exception:
            pass

    is_git = (plugin_root / ".git").exists()
    local_sha = ""
    branch = ""
    if is_git:
        try:
            rc_sha, out_sha, _ = _run_git(plugin_root, ["rev-parse", "HEAD"], timeout=5.0)
            if rc_sha == 0 and re.fullmatch(r"[0-9a-fA-F]{7,40}", out_sha):
                local_sha = out_sha.lower()
            rc_br, out_br, _ = _run_git(plugin_root, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5.0)
            if rc_br == 0:
                branch = out_br
        except Exception:
            is_git = False

    return {
        "plugin_root": str(plugin_root),
        "version": version,
        "repo_url": repo_url,
        "repo_slug": _parse_repo_slug(repo_url),
        "is_git": is_git,
        "local_sha": local_sha,
        "branch": branch,
    }


def _http_get_json(url: str, *, timeout_sec: float = DEFAULT_UPDATE_TIMEOUT_SEC) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "lrw-bio-orchestrator-updater",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        raw = decode_bytes_safe(resp.read())
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("unexpected JSON root")
    return parsed


def fetch_remote_latest(
    repo_slug: str,
    *,
    is_git: bool,
    timeout_sec: float = DEFAULT_UPDATE_TIMEOUT_SEC,
) -> dict[str, Any]:
    """查询 GitHub 最新提交（Git 安装）或最新 plugin.json 版本（ZIP 安装）。"""
    if is_git:
        data = _http_get_json(
            f"https://api.github.com/repos/{repo_slug}/commits/main",
            timeout_sec=timeout_sec,
        )
        sha = str(data.get("sha") or "").strip().lower()
        commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
        msg_full = str(commit_obj.get("message") or "").strip()
        msg_first = msg_full.splitlines()[0].strip() if msg_full else ""
        committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
        date_str = str(committer.get("date") or "")[:10]
        if not sha:
            raise ValueError("GitHub commits API returned empty sha")
        return {
            "mode": "git",
            "remote_sha": sha,
            "remote_message": msg_first[:90],
            "remote_date": date_str,
        }

    data = _http_get_json(
        f"https://raw.githubusercontent.com/{repo_slug}/main/plugin.json",
        timeout_sec=timeout_sec,
    )
    remote_ver = str(data.get("version") or "").strip()
    if not remote_ver:
        raise ValueError("Remote plugin.json missing version")
    return {
        "mode": "zip",
        "remote_version": remote_ver,
    }


def _load_update_cache(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.is_file():
        return None
    try:
        data = json.loads(read_text_utf8(cache_path, lossy=True))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _save_update_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_utf8_lf(cache_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except Exception:
        pass


def _is_remote_ancestor_of_head(plugin_root: Path, remote_sha: str) -> bool:
    """若远端 commit 已是本地 HEAD 的祖先（开发者本地领先未 push），返回 True 避免误报有更新。"""
    if not remote_sha:
        return False
    try:
        rc, _, _ = _run_git(plugin_root, ["merge-base", "--is-ancestor", remote_sha, "HEAD"], timeout=4.0)
        return rc == 0
    except Exception:
        return False


def check_plugin_update(
    *,
    force: bool = False,
    plugin_root: Path | None = None,
    timeout_sec: float = DEFAULT_UPDATE_TIMEOUT_SEC,
) -> dict[str, Any] | None:
    """
    检查 GitHub 是否有新版本：
    - 默认每 24 小时最多联网 1 次，命中缓存直接返回结果（<1ms）；
    - `force=True` 跳过缓存立即联网检查（供 `update --check` 使用）；
    - 非插件目录（找不到 plugin.json）时返回 None。
    """
    root = plugin_root or find_plugin_root()
    if root is None:
        return None

    local = get_local_plugin_info(root)
    cache_path = _get_cache_path()
    ttl = _get_cache_ttl_sec()
    now_ts = time.time()

    remote: dict[str, Any] | None = None
    from_cache = False
    if not force:
        cached = _load_update_cache(cache_path)
        if (
            cached
            and cached.get("repo_slug") == local["repo_slug"]
            and cached.get("mode") == ("git" if local["is_git"] else "zip")
            and isinstance(cached.get("checked_ts"), (int, float))
            and (now_ts - float(cached["checked_ts"])) < ttl
        ):
            remote = cached
            from_cache = True

    if remote is None:
        try:
            remote = fetch_remote_latest(local["repo_slug"], is_git=local["is_git"], timeout_sec=timeout_sec)
        except Exception as exc:
            if force:
                return {**local, "has_update": False, "error": str(exc), "from_cache": False}
            # 联网失败也写入短时退避时间戳，避免离线环境下每条命令都白等超时
            _save_update_cache(
                cache_path,
                {
                    "repo_slug": local["repo_slug"],
                    "mode": "git" if local["is_git"] else "zip",
                    "checked_ts": now_ts,
                    "checked_at": now_iso(),
                    "offline_error": str(exc)[:200],
                },
            )
            return None
        cache_entry = {
            **remote,
            "repo_slug": local["repo_slug"],
            "checked_ts": now_ts,
            "checked_at": now_iso(),
        }
        _save_update_cache(cache_path, cache_entry)

    has_update = False
    if local["is_git"] and remote.get("remote_sha"):
        r_sha = str(remote["remote_sha"]).lower()
        l_sha = str(local["local_sha"]).lower()
        if l_sha and r_sha and not r_sha.startswith(l_sha) and not l_sha.startswith(r_sha):
            if not _is_remote_ancestor_of_head(root, r_sha):
                has_update = True
    elif (not local["is_git"]) and remote.get("remote_version"):
        if _parse_semver(str(remote["remote_version"])) > _parse_semver(local["version"]):
            has_update = True

    return {
        **local,
        **remote,
        "has_update": has_update,
        "from_cache": from_cache,
    }


def format_update_notice(info: dict[str, Any]) -> str:
    if not info.get("has_update"):
        return ""
    if info.get("is_git"):
        l_short = str(info.get("local_sha") or "?")[:7]
        r_short = str(info.get("remote_sha") or "?")[:7]
        r_date = f" ({info['remote_date']})" if info.get("remote_date") else ""
        r_msg = f": {info['remote_message']}" if info.get("remote_message") else ""
        return (
            f"[插件有更新] 本地 {l_short} → GitHub 最新 {r_short}{r_date}{r_msg}\n"
            "  运行 `python daemon_runner.py update` 一键更新（关闭提醒可设 LRW_BIO_NO_UPDATE_CHECK=1）"
        )
    return (
        f"[插件有更新] 本地 v{info.get('version')} → GitHub 最新 v{info.get('remote_version')}\n"
        f"  请前往 {info.get('repo_url')} 获取最新版（建议改用 git clone 以便一键 update）"
    )


def maybe_notify_plugin_update(subcmd: str, args: argparse.Namespace) -> None:
    """在常用交互子命令中静默执行 24h 节流更新检查；任何异常绝不影响主流程。"""
    if subcmd not in _NOTIFY_SUBCMDS:
        return
    if getattr(args, "json", False) or _is_update_check_disabled():
        return
    try:
        info = check_plugin_update(force=False)
        if info and info.get("has_update"):
            notice = format_update_notice(info)
            if notice:
                print(notice, flush=True)
    except Exception:
        pass


def _read_install_lrw_version(plugin_root: Path) -> str:
    inst = plugin_root / "scripts" / "install_lrw.py"
    if not inst.is_file():
        return ""
    try:
        m = re.search(r'DEFAULT_VERSION\s*=\s*["\']([^"\']+)["\']', read_text_utf8(inst, lossy=True))
        return m.group(1) if m else ""
    except Exception:
        return ""


def cmd_update(args: argparse.Namespace) -> None:
    """手动检查或一键安全更新插件（仅对干净 Git 工作树执行 --ff-only 快进，不覆盖本地改动）。"""
    root = find_plugin_root()
    if root is None:
        print(
            "[提示] 当前运行的不是包含 plugin.json 的 Git 插件仓库（可能是独立目录副本）。\n"
            f"  如需通过插件方式一键更新，请克隆: https://github.com/{DEFAULT_REPO_SLUG}"
        )
        return

    info = check_plugin_update(force=True, plugin_root=root, timeout_sec=8.0)
    if not info:
        print("[更新检查失败] 未定位到有效插件目录。")
        return
    if info.get("error"):
        raise RuntimeError(f"连接 GitHub 检查更新失败: {info['error']}")

    if getattr(args, "check", False):
        if info.get("has_update"):
            print(format_update_notice(info))
        else:
            if info.get("is_git"):
                print(f"[已是最新] 当前提交 {str(info.get('local_sha'))[:7]} (branch={info.get('branch') or 'main'}, v{info.get('version')})")
            else:
                print(f"[已是最新] 当前版本 v{info.get('version')}")
        return

    if not info.get("is_git"):
        if info.get("has_update"):
            print(format_update_notice(info))
        else:
            print(f"[已是最新] 当前为非 Git 目录（v{info.get('version')}），无需更新。")
        return

    if not info.get("has_update"):
        print(f"[已是最新] 当前提交 {str(info.get('local_sha'))[:7]} 已同步 GitHub main，无需更新。")
        return

    rc_st, dirty_out, err_st = _run_git(root, ["status", "--porcelain"], timeout=10.0)
    if rc_st != 0:
        raise RuntimeError(f"检查 Git 状态失败: {err_st}")
    if dirty_out.strip():
        changed_n = len(dirty_out.splitlines())
        raise RuntimeError(
            f"安全拦截：插件目录存在 {changed_n} 处未提交本地改动，已拒绝自动覆盖。\n"
            f"  请先在 {root} 执行 `git status` 检查，或 `git stash` 后再运行 `python daemon_runner.py update`。"
        )

    branch = info.get("branch") or ""
    if branch != "main":
        raise RuntimeError(
            f"当前插件仓库位于分支 `{branch or 'HEAD'}`（非 `main`），为防误操作未自动拉取。\n"
            f"  请手动切换回 `main` 后再执行 `python daemon_runner.py update`。"
        )

    before_lrw_ver = _read_install_lrw_version(root)
    print(f"[正在更新] git -C {root} pull --ff-only origin main ...")
    rc_pull, out_pull, err_pull = _run_git(root, ["pull", "--ff-only", "origin", "main"], timeout=60.0)
    if rc_pull != 0:
        raise RuntimeError(
            f"安全快进拉取失败（可能本地提交与远端分叉，未强制覆盖）:\n{err_pull or out_pull}"
        )

    new_local = get_local_plugin_info(root)
    _save_update_cache(
        _get_cache_path(),
        {
            "mode": "git",
            "repo_slug": new_local["repo_slug"],
            "remote_sha": new_local["local_sha"],
            "remote_date": now_iso()[:10],
            "remote_message": "",
            "checked_ts": time.time(),
            "checked_at": now_iso(),
        },
    )
    print(
        f"[更新完成] {str(info.get('local_sha'))[:7]} → {str(new_local.get('local_sha'))[:7]} "
        f"(v{new_local.get('version')})"
    )
    after_lrw_ver = _read_install_lrw_version(root)
    if after_lrw_ver and after_lrw_ver != before_lrw_ver:
        print(
            f"[提示] 配套 lrworkspace 推荐版本已更新 ({before_lrw_ver or '-'} → {after_lrw_ver})，"
            f"可运行 `python {root / 'scripts' / 'install_lrw.py'}` 升级二进制。"
        )
