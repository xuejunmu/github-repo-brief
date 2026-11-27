#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
repo_digest.py — 读懂一个 GitHub 仓库的底座。

它不猜、不评价，只做三件事：
  1. 把仓库的公开事实抓下来（元信息 / 语言 / 文件树 / README / 发布 / 提交 / 贡献者 / 依赖清单）
  2. 算出可核对的结构信号（有没有测试、有没有 CI、最近一次提交、文档在哪、能跑的命令在哪）
  3. 输出一份给人（和模型）看的 digest.md + 一份 data.json

用法:
    python repo_digest.py https://github.com/chalk/chalk
    python repo_digest.py owner/repo --out .repo-brief/owner__repo

登录（把限流从 60 次/小时提到 5000 次/小时，私有库也需要）:
    python repo_digest.py login           # 弹浏览器 → 你复制 → 自动读剪贴板
    python repo_digest.py status          # 看当前是否已登录、剩余配额
    python repo_digest.py logout          # 删除本地保存的 token

token 解析顺序：--token > GITHUB_TOKEN > GH_TOKEN > 本地登录 > gh CLI。
只用标准库，无第三方依赖。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from collections import Counter
from datetime import datetime, timezone

API = "https://api.github.com"

# 这些目录只统计规模，不做信号判断（避免 vendor 噪音淹没真实结构）
VENDORED = {
    "node_modules", "vendor", "bower_components", "dist", "build", "target",
    "out", ".next", "coverage", "__pycache__", ".venv", "venv", "site-packages",
}

MANIFESTS = [
    "package.json", "pyproject.toml", "setup.py", "requirements.txt", "go.mod",
    "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "composer.json",
    "Gemfile", "CMakeLists.txt", "Makefile", "mix.exs", "pubspec.yaml",
]

TEST_DIRS = {"test", "tests", "spec", "specs", "__tests__", "t", "e2e", "cypress"}
DOC_DIRS = {"docs", "doc", "documentation", "wiki", "website", "site"}

CMD_RE = re.compile(
    r"(?:^|\n)\s*(?:npm|pnpm|yarn|bun|pip|pip3|python|python3|go|git|cargo|mvn|gradle|"
    r"dotnet|make|docker|composer|bundle|rake|poetry|uv|conda|curl|wget|npx|brew|"
    r"apt|apt-get|sudo|node|java|javac|ruby|php|erl|elixir|mix|flutter|deno)\b"
)


def die(msg: str) -> None:
    print(f"[repo_digest] {msg}", file=sys.stderr)
    sys.exit(1)


def parse_slug(raw: str) -> str:
    """接受 https://github.com/a/b(.git)?、git@github.com:a/b.git、a/b 三种写法。"""
    s = raw.strip()
    s = re.sub(r"^git@github\.com:", "", s)
    s = re.sub(r"^https?://(www\.)?github\.com/", "", s)
    s = re.sub(r"\.git$", "", s)
    s = s.split("?")[0].split("#")[0].strip("/")
    s = "/".join(s.split("/")[:2])
    if s.count("/") != 1 or not all(s.split("/")):
        die(f"看不懂这个仓库地址: {raw}\n例: https://github.com/chalk/chalk 或 chalk/chalk")
    return s


class ApiError(Exception):
    pass


def _read_all(resp) -> bytes:
    """GitHub 对大响应常常分块传输，偶发 IncompleteRead，这里逐块读到底。"""
    buf = bytearray()
    while True:
        try:
            chunk = resp.read(65536)
        except http.client.IncompleteRead as e:  # 已收到的部分仍然有用
            buf += e.partial
            break
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def api_get(path: str, token: str | None, allow_404: bool = False, retries: int = 3):
    url = path if path.startswith("http") else API + path
    last_error: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url)
        req.add_header("User-Agent", "repo-brief")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Accept-Encoding", "identity")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                raw = _read_all(r)
                try:
                    return json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    last_error = ApiError(f"响应不完整（{len(raw)} 字节），可能被截断")
                    time.sleep(1 + attempt)
                    continue
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code == 404 and allow_404:
                return None
            if e.code in (403, 429):
                die(
                    "被 GitHub 限流了（未登录每小时只有 60 次）。\n"
                    "解决（任选其一，推荐第一个）：\n"
                    "  python scripts/repo_digest.py login    # 登录一次，之后 5000 次/小时\n"
                    "  set GITHUB_TOKEN=<你的 token>          # 仅当前终端生效\n"
                    f"原始响应: {body}"
                )
            raise ApiError(f"GitHub 返回 {e.code}: {body}") if e.code != 401 else ApiError("token 无效或已过期（401）")
        except (urllib.error.URLError, socket.timeout, TimeoutError,
                http.client.HTTPException, ConnectionError) as e:
            last_error = ApiError(f"网络中断: {e}")
            time.sleep(1 + attempt)
    raise last_error or ApiError("未知错误")


def safe_get(path: str, token: str | None, default, allow_404: bool = True):
    """单点失败不应该拖垮整份报告：拿不到就用默认值，并把原因记下来。"""
    try:
        value = api_get(path, token, allow_404=allow_404)
        return default if value is None else value
    except ApiError:
        return default


# ---------------- 登录 / token ----------------

def config_dir() -> str:
    base = (
        os.environ.get("APPDATA")
        or os.environ.get("XDG_CONFIG_HOME")
        or os.path.join(os.path.expanduser("~"), ".config")
    )
    return os.path.join(base, "github-repo-brief")


def token_path() -> str:
    return os.path.join(config_dir(), "token")


def read_token_file() -> str | None:
    try:
        with open(token_path(), "r", encoding="utf-8") as fh:
            value = fh.read().strip()
        return value or None
    except OSError:
        return None


def save_token(tok: str) -> str:
    os.makedirs(config_dir(), exist_ok=True)
    path = token_path()
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(tok.strip())
    try:
        os.chmod(path, 0o600)  # Windows 上是空操作，POSIX 上收紧权限
    except OSError:
        pass
    return path


def gh_cli_token() -> str | None:
    exe = shutil.which("gh")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "auth", "token"], capture_output=True, text=True, timeout=8)
        return (out.stdout or "").strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def resolve_token(explicit: str | None) -> tuple[str | None, str]:
    if explicit:
        return explicit.strip(), "--token 参数"
    for env in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(env)
        if val and val.strip():
            return val.strip(), f"环境变量 {env}"
    saved = read_token_file()
    if saved:
        return saved, "本地登录"
    cli = gh_cli_token()
    if cli:
        return cli, "gh CLI"
    return None, "未登录"


TOKEN_PAGE = "https://github.com/settings/tokens/new?description=github-repo-brief&scopes=public_repo"
FINE_GRAINED_PAGE = "https://github.com/settings/personal-access-tokens/new"


def open_token_page() -> None:
    try:
        webbrowser.open(TOKEN_PAGE, new=2)
    except Exception:
        pass  # 打不开就退化成把链接打印出来


def clipboard_text() -> str | None:
    """先试 tkinter，再退到 PowerShell 的 Get-Clipboard；都拿不到就返回 None。"""
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        value = (root.clipboard_get() or "").strip()
        root.destroy()
        if value:
            return value
    except Exception:
        pass
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        return None
    try:
        out = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
            capture_output=True, text=True, timeout=10,
        )
        return (out.stdout or "").strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def describe_quota(token: str | None) -> str:
    try:
        r = api_get("/rate_limit", token) or {}
    except ApiError as e:
        return f"配额查询失败（{e}）"
    core = (r.get("resources") or {}).get("core") or {}
    reset = core.get("reset")
    when = (
        datetime.fromtimestamp(reset, timezone.utc).astimezone().strftime("%H:%M")
        if reset
        else "未知"
    )
    return f"剩余 {core.get('remaining', '?')}/{core.get('limit', '?')} 次，{when} 重置"


def cmd_login(args) -> int:
    tok = (args.token or "").strip()

    # 1) 已经指明从剪贴板读
    if not tok and args.from_clipboard:
        tok = clipboard_text() or ""
        if not tok:
            print("剪贴板是空的。先在网页上点 token 旁边的“复制”，再重试。")
            return 2

    # 2) 交互模式：弹浏览器 → 提示复制 → 自动读剪贴板
    if not tok:
        if not sys.stdin.isatty():
            tok = sys.stdin.readline().strip()
        else:
            if not args.no_browser:
                open_token_page()
                print("已打开 GitHub 创建 token 的页面（经典 token，已预填 public_repo 权限）。")
                print(f"没弹出的话手动打开：{TOKEN_PAGE}")
                print(f"想用更细粒度的 fine-grained token：{FINE_GRAINED_PAGE}")
                print("")
                input("生成后点“复制”，回到这里按回车（脚本会自动读剪贴板）… ")
            tok = clipboard_text() or ""
            if not tok:
                tok = getpass.getpass("没读到剪贴板，手动粘贴（不回显）: ").strip()

    if not tok:
        print("没收到 token，已取消。")
        return 2

    if not args.no_check:
        try:
            r = api_get("/rate_limit", tok) or {}
        except ApiError as e:
            print(f"token 校验失败：{e}\n没有保存。请确认复制完整、未过期、且类型是 Personal Access Token。")
            return 1
        limit = ((r.get("resources") or {}).get("core") or {}).get("limit")
        if limit and limit < 1000:
            print(f"注意：这个 token 的配额只有 {limit}/小时，可能不是有效的 PAT。仍会保存。")

    path = save_token(tok)
    print(f"已保存：{path}")
    print(f"配额：{describe_quota(tok)}")
    print("之后直接跑：python scripts/repo_digest.py owner/repo")
    print("提示：token 还留在剪贴板里，用完可以随手复制点别的覆盖掉。")
    return 0


def cmd_logout(_args) -> int:
    path = token_path()
    if os.path.exists(path):
        os.remove(path)
        print(f"已删除本地 token：{path}")
    else:
        print("本来就没有登录过。")
    return 0


def cmd_status(args) -> int:
    tok, source = resolve_token(args.token)
    print(f"登录来源：{source}")
    if tok:
        masked = f"{tok[:4]}…{tok[-2:]}" if len(tok) > 8 else "（过短，不显示）"
        print(f"token：{masked}")
    print(f"配额：{describe_quota(tok)}")
    if not tok:
        print("提示：大仓库或批量跑时，未登录很容易碰到 60 次/小时的上限。")
        print("登录：python scripts/repo_digest.py login")
    return 0




def days_since(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - dt).days


def b64_text(payload: dict | None) -> str:
    if not payload or "content" not in payload:
        return ""
    try:
        return base64.b64decode(payload["content"]).decode("utf-8", "replace")
    except Exception:
        return ""


def count_deps_rough(name: str, text: str) -> int | None:
    """只做粗计数，用来判断项目体量；不解析依赖树。"""
    if not text:
        return None
    if name == "package.json":
        try:
            data = json.loads(text)
            return len(data.get("dependencies", {})) + len(data.get("devDependencies", {}))
        except Exception:
            return None
    if name == "requirements.txt":
        return len([l for l in text.splitlines() if l.strip() and not l.strip().startswith("#")])
    if name == "go.mod":
        return len(re.findall(r"^\s+[a-z0-9_.\-/]+\s+v[0-9]", text, re.M))
    if name == "Cargo.toml":
        return len(re.findall(r"^\[(?:dependencies|dev-dependencies)\.", text, re.M))
    return None


def pick_readme(tree_paths: dict[str, int]) -> str | None:
    for cand in ("README.md", "README.rst", "README.zh-CN.md", "README.zh.md", "readme.md", "README"):
        if cand in tree_paths:
            return cand
    for p in tree_paths:
        if p.count("/") == 0 and p.lower().startswith("readme"):
            return p
    return None


def analyze(slug: str, token: str | None) -> dict:
    meta = api_get(f"/repos/{slug}", token) or die(f"仓库不存在或无权访问: {slug}")
    branch = meta.get("default_branch") or "main"

    notes: list[str] = []

    langs = safe_get(f"/repos/{slug}/languages", token, {})
    tree = safe_get(f"/repos/{slug}/git/trees/{branch}?recursive=1", token, {})
    if not tree:
        notes.append("文件树未能获取（仓库过大或连接中断），结构统计不完整")
    entries = [e for e in tree.get("tree", []) if e.get("type") == "blob"]

    files: dict[str, int] = {e["path"]: int(e.get("size") or 0) for e in entries}
    readme_path = pick_readme(files)
    readme_payload = safe_get(f"/repos/{slug}/readme", token, None)
    readme_text = b64_text(readme_payload)
    if not readme_path and readme_text:
        readme_path = (readme_payload.get("path") if isinstance(readme_payload, dict) else None) or "README"
    if not readme_text:
        notes.append("README 未能读取，判断只能从文件结构和清单反推")

    releases = safe_get(f"/repos/{slug}/releases?per_page=5", token, [])
    commits = safe_get(f"/repos/{slug}/commits?per_page=20", token, [])
    contributors = safe_get(f"/repos/{slug}/contributors?per_page=100&anon=true", token, [])

    # ---------- 结构统计 ----------
    top_dirs = Counter()
    ext_bytes = Counter()
    ext_files = Counter()
    skipped = 0
    for path, size in files.items():
        parts = path.split("/")
        if len(parts) > 1 and parts[0] in VENDORED:
            skipped += 1
            continue
        if len(parts) > 1:
            top_dirs[parts[0]] += 1
        ext = os.path.splitext(parts[-1])[1].lower() or "(no ext)"
        ext_bytes[ext] += size
        ext_files[ext] += 1

    dirs_root = {p.split("/")[0] for p in files if p.count("/") >= 1}

    flags = {
        "tests": sorted(d for d in dirs_root if d.lower() in TEST_DIRS) or [
            p for p in files if re.search(r"(^|/)(test_.*\.py|.*\.(test|spec)\.(js|ts|tsx|jsx))$", p)
        ][:5],
        "docs": sorted(d for d in dirs_root if d.lower() in DOC_DIRS),
        "ci": [p for p in files if p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))],
        "docker": [p for p in files if os.path.basename(p) in ("Dockerfile", "docker-compose.yml", "compose.yml")],
        "manifests": [p for p in files if p.count("/") == 0 and os.path.basename(p) in MANIFESTS],
        "license": [p for p in files if p.count("/") == 0 and os.path.basename(p).upper().startswith(("LICENSE", "LICENCE", "COPYING"))],
        "examples": sorted(d for d in dirs_root if d.lower() in {"example", "examples", "samples", "demo", "demos"}),
        "changelog": [p for p in files if p.count("/") == 0 and os.path.basename(p).upper().startswith(("CHANGELOG", "HISTORY", "RELEASE"))],
        "contributing": [p for p in files if p.count("/") == 0 and os.path.basename(p).upper().startswith("CONTRIBUTING")],
    }

    manifest_info = []
    for m in flags["manifests"][:5]:
        payload = safe_get(f"/repos/{slug}/contents/{m}", token, None)
        text = b64_text(payload)
        manifest_info.append({
            "path": m,
            "bytes": files.get(m, 0),
            "deps": count_deps_rough(m, text),
            "scripts": (json.loads(text).get("scripts", {}) if m == "package.json" and text else {}),
        })

    # ---------- README 里的可执行步骤 ----------
    readme_headings = re.findall(r"^#{1,4}\s+(.+)$", readme_text, re.M)[:20]
    code_blocks = re.findall(r"```[a-zA-Z0-9]*\n(.*?)```", readme_text, re.S)
    cmd_lines, seen = [], set()
    for blk in code_blocks:
        for line in blk.splitlines():
            line = line.strip()
            if not line or line.startswith(("#", "//", "echo")):
                continue
            if CMD_RE.search(line) and line not in seen and len(line) < 120:
                seen.add(line)
                cmd_lines.append(line)
    cmd_lines = cmd_lines[:25]

    # ---------- 维护活跃度 ----------
    push_days = days_since(meta.get("pushed_at"))
    created_days = days_since(meta.get("created_at"))
    commit_days = [days_since(c["commit"]["author"].get("date")) for c in commits if c.get("commit")]
    commit_days = [d for d in commit_days if d is not None]
    commit_span = (max(commit_days) - min(commit_days)) if len(commit_days) >= 2 else 0
    recent_commit_ratio = (
        sum(1 for d in commit_days if d <= 90) / len(commit_days) if commit_days else None
    )
    author_names = {(c["commit"]["author"].get("name") or "") for c in commits if c.get("commit")}
    latest_release = None
    if releases:
        latest_release = {
            "tag": releases[0].get("tag_name"),
            "days": days_since(releases[0].get("published_at")),
            "prerelease": releases[0].get("prerelease"),
        }
    top_contributor_share = None
    if contributors:
        total = sum(c.get("contributions", 0) for c in contributors) or 1
        top_contributor_share = round((contributors[0].get("contributions", 0) / total) * 100, 1)

    # ---------- 粗评分（只作为讨论起点，不能当结论用） ----------
    score, why_up, why_down = 58, [], []
    if flags["tests"]:
        score += 7; why_up.append("有测试目录/测试文件")
    else:
        why_down.append("没找到测试")
    if flags["ci"]:
        score += 7; why_up.append("有 GitHub Actions 工作流")
    else:
        why_down.append("没有 CI 配置")
    if flags["docs"]:
        score += 4; why_up.append("有文档目录")
    if flags["license"]:
        score += 4; why_up.append("有许可证文件")
    else:
        why_down.append("缺许可证文件")
    if latest_release and (latest_release["days"] or 9999) <= 365:
        score += 5; why_up.append("近一年内有发布")
    elif not latest_release:
        why_down.append("没有 Release")
    if recent_commit_ratio is not None:
        if recent_commit_ratio >= 0.3:
            score += 6; why_up.append("近 90 天仍有提交")
        else:
            why_down.append("近 90 天基本没有提交")
    if len(contributors) >= 5:
        score += 5; why_up.append(f"贡献者 {len(contributors)}+")
    if meta.get("archived"):
        score -= 40; why_down.append("仓库已归档（archived）")
    if push_days is not None:
        if push_days > 730:
            score -= 25; why_down.append("两年多没推送")
        elif push_days > 365:
            score -= 12; why_down.append("一年多没推送")
    if not readme_text:
        score -= 15; why_down.append("没有 README")
    elif not cmd_lines:
        score -= 5; why_down.append("README 里没找到可直接执行的命令")
    score = max(0, min(100, score))
    grade = "A" if score >= 80 else "B" if score >= 65 else "C" if score >= 45 else "D"

    return {
        "slug": slug,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "meta": {
            k: meta.get(k)
            for k in (
                "full_name", "description", "homepage", "topics", "language",
                "stargazers_count", "forks_count", "open_issues_count",
                "subscribers_count", "created_at", "pushed_at", "archived",
                "default_branch", "size",
            )
        },
        "license": (meta.get("license") or {}).get("spdx_id"),
        "age_days": created_days,
        "push_days": push_days,
        "notes": notes,
        "languages": dict(sorted(langs.items(), key=lambda kv: -kv[1])[:8]),
        "tree": {
            "files": len(files),
            "vendored_skipped": skipped,
            "truncated": bool(tree.get("truncated")),
            "top_dirs": top_dirs.most_common(15),
            "ext_files": ext_files.most_common(12),
            "ext_bytes": ext_bytes.most_common(8),
        },
        "flags": flags,
        "manifests": manifest_info,
        "readme": {
            "path": readme_path,
            "chars": len(readme_text),
            "headings": readme_headings,
            "commands": cmd_lines,
            "mentions_install": bool(re.search(r"install|安装|getting started|快速开始|quick ?start", readme_text, re.I)),
            "badges": len(re.findall(r"!\[[^\]]*\]\(https?://", readme_text)),
        },
        "activity": {
            "release": latest_release,
            "recent_commit_ratio": round(recent_commit_ratio, 2) if recent_commit_ratio is not None else None,
            "last_commits": [
                {
                    "date": (c["commit"]["author"].get("date") or "")[:10],
                    "msg": (c["commit"]["message"] or "").splitlines()[0][:80],
                }
                for c in sorted(commits[:10], key=lambda c: c["commit"]["author"].get("date") or "", reverse=True)
            ],
            "commit_authors_in_page": len([a for a in author_names if a]),
            "contributors_listed": len(contributors),
            "top_contributor_share_pct": top_contributor_share,
        },
        "score": {"value": score, "grade": grade, "up": why_up, "down": why_down},
    }


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}GB"


def render_digest(d: dict) -> str:
    m = d["meta"]
    lic = d["license"] or "未声明"
    desc = (m.get("description") or "（仓库未填写描述）").strip()
    topics = ", ".join(m.get("topics") or []) or "（无）"
    age = d["age_days"]
    push = d["push_days"]
    lines = [
        f"# 仓库资料包：{m['full_name']}",
        "",
        f"> 抓取时间 {d['fetched_at']}　·　来源 GitHub REST API　·　本文件只陈述事实，不含结论",
        "",
        *([f"> ⚠ 数据缺口：{n}" for n in d["notes"]] + [""] if d.get("notes") else []),
        "## 1. 元信息",
        "",
        "| 字段 | 值 |",
        "|---|---|",
        f"| 仓库 | {m['full_name']} |",
        f"| 描述 | {desc} |",
        f"| 主页 | {m.get('homepage') or '（无）'} |",
        f"| Topics | {topics} |",
        f"| 主语言 | {m.get('language') or '（未知）'} |",
        f"| Star / Fork / 订阅 | {m.get('stargazers_count')} / {m.get('forks_count')} / {m.get('subscribers_count')} |",
        f"| 未关闭 Issue | {m.get('open_issues_count')} |",
        f"| 许可证 | {lic} |",
        f"| 已归档 | {'是' if m.get('archived') else '否'} |",
        f"| 仓库年龄 / 距上次推送 | {age} 天 / {push} 天 |",
        f"| 体积（API 估算） | {human_size(int(m.get('size') or 0) * 1024)} |",
        "",
        "## 2. 语言构成（字节）",
        "",
    ]
    lang_total = sum(d["languages"].values()) or 1
    for name, b in d["languages"].items():
        lines.append(f"- {name}: {round(b / lang_total * 100, 1)}%（{human_size(b)}）")
    if not d["languages"]:
        lines.append("- （接口未返回语言统计）")

    t = d["tree"]
    lines += [
        "",
        f"## 3. 文件结构（共 {t['files']} 个文件，已忽略 {t['vendored_skipped']} 个依赖/产物目录内的文件）",
        "",
        "顶层目录（按文件数）:",
        "",
    ]
    lines += [f"- `{name}/` — {cnt} 个文件" for name, cnt in t["top_dirs"]] or ["- （仓库几乎没有子目录）"]
    lines += ["", "文件类型:", ""]
    lines += [f"- `{ext}` — {cnt} 个" for ext, cnt in t["ext_files"]]
    if t["truncated"]:
        lines += ["", "> 注意：文件树被 GitHub 截断，本清单不完整（仓库文件数极多）。"]

    f = d["flags"]
    lines += [
        "",
        "## 4. 结构信号（有什么 / 缺什么）",
        "",
        "| 信号 | 结果 |",
        "|---|---|",
        f"| 测试 | {'有：' + ', '.join(f['tests'][:6]) if f['tests'] else '未发现'} |",
        f"| CI | {'有：' + ', '.join(f['ci'][:5]) if f['ci'] else '无'} |",
        f"| 文档目录 | {', '.join(f['docs']) if f['docs'] else '无'} |",
        f"| 示例 | {', '.join(f['examples']) if f['examples'] else '无'} |",
        f"| 依赖清单 | {', '.join(f['manifests']) if f['manifests'] else '无'} |",
        f"| 许可证文件 | {', '.join(f['license']) if f['license'] else '无'} |",
        f"| CHANGELOG | {', '.join(f['changelog']) if f['changelog'] else '无'} |",
        f"| CONTRIBUTING | {', '.join(f['contributing']) if f['contributing'] else '无'} |",
        f"| Docker | {', '.join(f['docker']) if f['docker'] else '无'} |",
        "",
    ]
    if d["manifests"]:
        lines += ["依赖清单细节:", ""]
        for mi in d["manifests"]:
            extra = f"，依赖数约 {mi['deps']}" if mi["deps"] is not None else ""
            lines.append(f"- `{mi['path']}`（{human_size(mi['bytes'])}{extra}）")
        lines.append("")

    r = d["readme"]
    lines += [
        "## 5. README 阅读信号",
        "",
        f"- 文件：`{r['path'] or '无'}`，{r['chars']} 字符，徽章 {r['badges']} 个，含安装/快速开始字样：{'是' if r['mentions_install'] else '否'}",
        "- 标题结构：" + (" / ".join(r["headings"][:12]) if r["headings"] else "（无标题）"),
    ]
    if r["commands"]:
        lines += ["", "README 中出现的可执行命令（原样截取，未验证）:", "", "```text", *r["commands"], "```"]
    else:
        lines += ["", "README 里没有找到可直接执行的命令 —— 这通常意味着新人跑不起来。"]

    a = d["activity"]
    rel = a["release"]
    lines += [
        "",
        "## 6. 维护活跃度",
        "",
        f"- 最近发布：{('`' + str(rel['tag']) + '`，' + str(rel['days']) + ' 天前') if rel else '没有任何 Release'}",
        f"- 最近 20 次提交中有 {round((a['recent_commit_ratio'] or 0) * 100)}% 发生在 90 天内；这些提交来自 {a['commit_authors_in_page']} 位作者",
        f"- 接口返回的贡献者（最多 100 位）：{a['contributors_listed']} 位"
        + (f"，第一名占 {a['top_contributor_share_pct']}% 的提交" if a["top_contributor_share_pct"] is not None else ""),
        "",
    ]
    if a["last_commits"]:
        lines += ["最近提交:", ""]
        lines += [f"{i}. {c['date']} — {c['msg']}" for i, c in enumerate(a["last_commits"], 1)]

    s = d["score"]
    lines += [
        "",
        "## 7. 机器粗评分（仅供讨论，不是结论）",
        "",
        f"**{s['value']}/100（{s['grade']} 级）**",
        "",
        "- 加分：" + ("；".join(s["up"]) if s["up"] else "无"),
        "- 扣分：" + ("；".join(s["down"]) if s["down"] else "无"),
        "",
        "> 这个分数只看结构事实（测试/CI/发布/活跃度），不看代码质量，也不能替代人的判断。",
        "",
        "## 8. 数据文件",
        "",
        "同目录下 `data.json` 保存了以上全部原始字段，便于逐条核对。",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="把一个 GitHub 仓库变成一份可核对的资料包",
        epilog="登录相关：login / status / logout",
    )
    ap.add_argument("repo", nargs="?", help="https://github.com/owner/repo 或 owner/repo；或 login / status / logout")
    ap.add_argument("--out", help="输出目录（默认 .repo-brief/<owner>__<repo>）")
    ap.add_argument("--token", help="GitHub token；也可用环境变量 GITHUB_TOKEN 或先执行 login")
    ap.add_argument("--quiet", action="store_true", help="不打印摘要")
    ap.add_argument("--no-check", action="store_true", help="login 时跳过在线校验，直接保存")
    ap.add_argument("--from-clipboard", action="store_true", help="login 时直接从剪贴板取 token")
    ap.add_argument("--no-browser", action="store_true", help="login 时不自动打开浏览器")
    args = ap.parse_args()

    if args.repo in ("login", "logout", "status"):
        sys.exit({"login": cmd_login, "logout": cmd_logout, "status": cmd_status}[args.repo](args))
    if not args.repo:
        ap.print_help()
        sys.exit(1)

    slug = parse_slug(args.repo)
    token, token_source = resolve_token(args.token)
    started = time.time()
    data = analyze(slug, token)

    out = args.out or os.path.join(".repo-brief", slug.replace("/", "__"))
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "data.json"), "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    digest = render_digest(data)
    with open(os.path.join(out, "digest.md"), "w", encoding="utf-8") as fh:
        fh.write(digest)

    if not args.quiet:
        m = data["meta"]
        print(f"{m['full_name']}  |  {m.get('language')}  |  ★{m.get('stargazers_count')}  |  "
              f"{'已归档' if m.get('archived') else '活跃'}  |  粗评分 {data['score']['value']} ({data['score']['grade']})")
        print(f"语言 {len(data['languages'])} 种，文件 {data['tree']['files']} 个，"
              f"README 命令 {len(data['readme']['commands'])} 条，贡献者 {data['activity']['contributors_listed']} 位")
        print(f"凭据: {token_source}")
        print(f"输出: {os.path.abspath(out)}  ({time.time() - started:.1f}s)")


if __name__ == "__main__":
    main()
