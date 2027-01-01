"""Bounded subprocess wrapper around Git's actual ignore matching engine."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Sequence

from . import __version__

MAX_PATHS = 1000
MAX_PATH_BYTES = 4096
MAX_INPUT_BYTES = 1024 * 1024
MAX_STDOUT = 2 * 1024 * 1024
MAX_STDERR = 64 * 1024
TIMEOUT = 10
DRIVE = re.compile(r"^[A-Za-z]:")
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


class GitCheckError(Exception):
    """A safe error that omits arbitrary Git diagnostics and absolute paths."""


def validate_paths(paths: Sequence[str]) -> list[str]:
    if not paths or len(paths) > MAX_PATHS:
        raise GitCheckError("Supply between 1 and 1000 paths")
    sanitized = []
    total_bytes = 0
    for path in paths:
        if path.startswith("./"):
            path = path[2:]
        if not path or path.startswith("/") or "\\" in path or DRIVE.match(path) or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
            raise GitCheckError("Paths must be literal, repository-relative slash-separated names without control characters")
        components = path.rstrip("/").split("/")
        if any(part in ("", ".", "..") for part in components):
            raise GitCheckError("Empty, dot, or parent path components are not supported")
        if path.endswith("//"):
            raise GitCheckError("Repeated path separators are not supported")
        if os.name == "nt" and any(part.endswith((".", " ")) or any(ch in part for ch in ':<>"|?*') or part.split(".")[0].upper() in WINDOWS_DEVICES for part in components):
            raise GitCheckError("Path contains a Windows-ambiguous character or device name")
        try:
            size = len(os.fsencode(path))
        except UnicodeError:
            raise GitCheckError("Path cannot be encoded for the local filesystem") from None
        if size > MAX_PATH_BYTES:
            raise GitCheckError("Path exceeds the 4096-byte limit")
        total_bytes += size + 3  # ./ plus NUL
        if total_bytes > MAX_INPUT_BYTES:
            raise GitCheckError("Combined path input exceeds the 1 MiB limit")
        sanitized.append(path)
    return sanitized


def git_environment() -> dict[str, str]:
    # Prevent caller-controlled Git worktree/index/pathspec/config overrides,
    # tracing, and credential prompts; standard HOME/XDG config is retained.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    return env


def bounded_git(executable: str, repo: Path, args: Sequence[str], data: bytes = b"") -> tuple[int, bytes]:
    cmd = [executable, "-c", "core.fsmonitor=false", "-C", str(repo), *args]
    try:
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=git_environment(), shell=False)
    except OSError:
        raise GitCheckError("Could not execute Git locally") from None
    assert process.stdin is not None and process.stdout is not None and process.stderr is not None
    stdout = bytearray()
    stderr = bytearray()
    exceeded = threading.Event()
    io_error = threading.Event()

    def drain(pipe, buffer: bytearray, limit: int):
        try:
            while True:
                chunk = pipe.read(16 * 1024)
                if not chunk:
                    return
                if len(buffer) + len(chunk) > limit:
                    exceeded.set()
                    try:
                        process.kill()
                    except OSError:
                        pass
                    return
                buffer.extend(chunk)
        except OSError:
            io_error.set()
        finally:
            pipe.close()

    def feed():
        try:
            process.stdin.write(data)
            process.stdin.flush()
        except BrokenPipeError:
            pass  # Git error/early exit is handled by the return code.
        except OSError:
            io_error.set()
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    threads = [threading.Thread(target=drain, args=(process.stdout, stdout, MAX_STDOUT), daemon=True), threading.Thread(target=drain, args=(process.stderr, stderr, MAX_STDERR), daemon=True), threading.Thread(target=feed, daemon=True)]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        code = process.wait(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            process.kill()
        except OSError:
            pass
        code = process.wait()
    for thread in threads:
        thread.join(timeout=1)
    if timed_out:
        raise GitCheckError("Git command timed out")
    if exceeded.is_set():
        raise GitCheckError("Git output exceeded the safety limit")
    if io_error.is_set() or any(thread.is_alive() for thread in threads):
        raise GitCheckError("Git subprocess I/O failed")
    return code, bytes(stdout)


def get_repo(executable: str, raw: str) -> Path:
    if raw.startswith(("//", "\\\\")) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise GitCheckError("Repository path must identify a local directory")
    try:
        selected = Path(raw).resolve(strict=True)
        if not selected.is_dir():
            raise GitCheckError("Repository path must identify a directory")
    except OSError:
        raise GitCheckError("Repository directory does not exist or is unreadable") from None
    if str(selected).startswith(("//", "\\\\")):
        raise GitCheckError("Network-style repository roots are not supported")
    code, out = bounded_git(executable, selected, ["rev-parse", "--show-toplevel"])
    if code != 0 or not out.endswith(b"\n"):
        raise GitCheckError("Not a Git working tree or Git could not determine its root")
    raw_root = out.rstrip(b"\r\n")
    if not raw_root or any(ch < 32 or ch == 127 for ch in raw_root):
        raise GitCheckError("Git returned an unsupported working-tree root")
    try:
        root = Path(os.fsdecode(raw_root))
        if not root.is_absolute():
            raise GitCheckError("Git returned an invalid working-tree root")
        root = root.resolve(strict=True)
        selected.relative_to(root)
    except (OSError, ValueError):
        raise GitCheckError("Git working-tree root could not be verified") from None
    if str(root).startswith(("//", "\\\\")):
        raise GitCheckError("Network-style repository roots are not supported")
    return root


def source_label(raw: bytes, root: Path) -> str:
    source = os.fsdecode(raw)
    if not source:
        return ""
    path = Path(source)
    if path.is_absolute() or DRIVE.match(source) or source.startswith(("/", "\\")):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return "[external excludes file]"
    if ".." in path.parts:
        return "[external excludes file]"
    return source


def parse_output(raw: bytes, paths: Sequence[str], root: Path) -> list[dict]:
    fields = raw.split(b"\0")
    if not fields or fields[-1] != b"" or len(fields) - 1 != len(paths) * 4:
        raise GitCheckError("Git returned unexpected check-ignore output")
    results = []
    for i, supplied in enumerate(paths):
        source, line, pattern, path = fields[i * 4 : i * 4 + 4]
        expected = os.fsencode("./" + supplied)
        if path != expected:
            raise GitCheckError("Git returned a path that does not match the request")
        if not source and not line and not pattern:
            results.append({"path": supplied, "ignored": False, "decision": "no_rule_reported", "rule": None})
            continue
        if not source or not line.isdigit() or len(line) > 15 or not pattern:
            raise GitCheckError("Git returned malformed rule metadata")
        negative = pattern.startswith(b"!")
        results.append({"path": supplied, "ignored": not negative, "decision": "negated_rule" if negative else "ignored_rule", "rule": {"source": source_label(source, root), "line": int(line), "pattern": os.fsdecode(pattern)}})
    return results


def check(executable: str, repo: Path, paths: Sequence[str], *, no_index: bool = False) -> dict:
    normalized = validate_paths(paths)
    # A literal ./ prefix prevents Git pathspec-magic parsing. NUL framing
    # keeps whitespace and leading hyphens out of the option parser. Git's
    # check-ignore command rejects GIT_LITERAL_PATHSPECS, so don't use it.
    data = b"".join(os.fsencode("./" + path) + b"\0" for path in normalized)
    args = ["check-ignore", "--verbose", "--non-matching", "--stdin", "-z"]
    if no_index:
        args.append("--no-index")
    code, raw = bounded_git(executable, repo, args, data)
    if code not in (0, 1):
        raise GitCheckError("Git could not check one or more paths (for example, a path behind a symlink or unsupported repository)")
    items = parse_output(raw, normalized, repo)
    ignored = sum(item["ignored"] for item in items)
    return {"format": "gitignorecheck/v1", "no_index": no_index, "checked": len(items), "ignored": ignored, "not_ignored": len(items) - ignored, "paths": items}


def render(report: dict, output_format: str) -> str:
    if output_format == "json":
        return json.dumps(report, ensure_ascii=True, indent=2) + "\n"
    rows = []
    for item in report["paths"]:
        path = json.dumps(item["path"], ensure_ascii=True)
        rule = item["rule"]
        if rule is None:
            detail = "no ignore rule reported (or tracked path)"
        else:
            detail = f"{json.dumps(rule['source'], ensure_ascii=True)}:{rule['line']} {json.dumps(rule['pattern'], ensure_ascii=True)}"
        rows.append(f"{'IGNORED' if item['ignored'] else 'NOT IGNORED'} {path}: {detail}")
    rows.append(f"Checked: {report['checked']} | Ignored: {report['ignored']} | Not ignored: {report['not_ignored']}")
    return "\n".join(rows) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Explain local Git ignore rules for explicit paths.")
    parser.add_argument("paths", nargs="+", help="Paths relative to the Git working-tree root; use -- before leading-hyphen names")
    parser.add_argument("--repo", default=".", help="Git working tree or subdirectory (default current directory)")
    parser.add_argument("--no-index", action="store_true", help="Check ignore rules even for tracked paths")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)
    try:
        paths = validate_paths(args.paths)
        # Use the native executable on Windows, not a .cmd/.bat wrapper.
        executable = shutil.which("git.exe" if os.name == "nt" else "git")
        if not executable:
            raise GitCheckError("Git is not installed or unavailable on PATH")
        repo = get_repo(executable, args.repo)
        result = check(executable, repo, paths, no_index=args.no_index)
        sys.stdout.write(render(result, args.format))
        return 1 if result["ignored"] else 0
    except GitCheckError as exc:
        print(f"gitignorecheck: {exc}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError):
        print("gitignorecheck: local input or output error", file=sys.stderr)
        return 2
