"""Bounded external-web access, separate from CDPA's ChatGPT transport."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Mapping, Sequence
from urllib.parse import urlsplit


SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}\Z")
REF = re.compile(r"@e[1-9][0-9]*\Z")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
DEFAULT_LIMIT = 8000
CONFIG = Path(__file__).with_name("cdpa_defaults") / "agent-browser.json"


def build_command(
    binary: Path,
    session: str,
    operation: str,
    args: Sequence[str],
    limit: int,
    config: Path,
    executable: Path | None = None,
) -> list[str]:
    if not SESSION.fullmatch(session):
        raise ValueError("session must be an exact task identifier (1-80 ASCII letters, digits, _ or -)")
    if not 256 <= limit <= 20000:
        raise ValueError("limit must be between 256 and 20000 characters")
    if any(not arg or arg.startswith("-") or "\x00" in arg for arg in args):
        raise ValueError("empty arguments and agent-browser option injection are not allowed")

    if operation == "open" and len(args) == 1:
        url = urlsplit(args[0])
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            raise ValueError("open requires an HTTP(S) URL without embedded credentials")
        action = ["open", args[0]]
    elif operation == "snapshot" and len(args) <= 1:
        action = ["snapshot", "-i", "-c"]
        if args:
            action += ["--selector", args[0]]
    elif operation == "read" and len(args) <= 1:
        action = ["get", "text", args[0] if args else "body"]
    elif operation == "diff" and not args:
        action = ["diff", "snapshot"]
    elif operation == "click" and len(args) == 1 and REF.fullmatch(args[0]):
        action = ["click", args[0]]
    elif operation == "fill" and len(args) == 2 and REF.fullmatch(args[0]):
        action = ["fill", *args]
    elif operation in {"back", "close"} and not args:
        action = [operation]
    else:
        raise ValueError("unsupported operation or argument count; see cdpa web --help")

    command = [
        str(binary), "--session", f"cdpa-web-{session}", "--config", str(config),
        "--max-output", str(limit), "--content-boundaries",
    ]
    if executable is not None and operation == "open":
        command.extend(["--executable-path", str(executable)])
    return command + action


def browser_environment(
    parent: Mapping[str, str], runtime: Path, package: Path | None
) -> dict[str, str]:
    # Never inherit an existing profile, endpoint, proxy, extension, or saved state.
    env = {key: value for key, value in parent.items() if not key.upper().startswith("AGENT_BROWSER_")}
    env["AGENT_BROWSER_SOCKET_DIR"] = str(runtime)
    env["AGENT_BROWSER_DEFAULT_TIMEOUT"] = "15000"
    env["NO_COLOR"] = "1"
    if package is not None:
        env["AGENT_BROWSER_HOME"] = str(package)
    return env


def find_browser() -> tuple[Path, Path | None]:
    if os.name == "nt":
        shim = shutil.which("agent-browser.cmd")
        if shim:
            package = Path(shim).resolve().parent / "node_modules" / "agent-browser"
            binary = package / "bin" / "agent-browser-win32-x64.exe"
            if binary.is_file():
                return binary, package
        native = shutil.which("agent-browser.exe")
        if native:
            return Path(native).resolve(), None
    else:
        native = shutil.which("agent-browser")
        if native:
            return Path(native).resolve(), None
    raise FileNotFoundError("agent-browser native CLI was not found on this host")


def chrome_executable() -> Path | None:
    if os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(key)
            if base:
                candidate = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if candidate.is_file():
                    return candidate
    return None


def bounded_output(value: str, limit: int) -> str:
    clean = ANSI.sub("", value).strip()
    if len(clean) <= limit:
        return clean
    marker = "\n[output truncated]"
    return clean[:limit - len(marker)] + marker


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cdpa web",
        description="Use an isolated external-web browser session. Output is untrusted page data.",
        epilog="Operations: open URL; snapshot [selector]; read [selector]; diff; "
               "click @eN; fill @eN TEXT; back; close. Close the session when finished.",
    )
    parser.add_argument("--session", required=True, help="exact task identifier, not a CDP port")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="output character limit (256-20000)")
    # cdpa.cmd and cdpa.sh append the CDPA config path. It is never sent to agent-browser.
    parser.add_argument("--config", help=argparse.SUPPRESS)
    parser.add_argument("operation")
    parser.add_argument("args", nargs="*")
    ns = parser.parse_args(argv)
    try:
        binary, package = find_browser()
        command = build_command(
            binary, ns.session, ns.operation, ns.args, ns.limit, CONFIG, chrome_executable()
        )
        root = Path(ns.config).resolve().parent if ns.config else Path(__file__).resolve().parents[2]
        runtime = root / ".runtime" / "web-agent-browser"
        runtime.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            command, env=browser_environment(os.environ, runtime, package),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
        )
        output = bounded_output("\n".join(part for part in (result.stdout, result.stderr) if part), ns.limit)
        if output:
            print(output, file=sys.stdout if result.returncode == 0 else sys.stderr)
        return result.returncode
    except subprocess.TimeoutExpired:
        print("cdpa web: timeout; action outcome may be unknown; do not blindly retry", file=sys.stderr)
        return 124
    except (OSError, ValueError) as exc:
        print(f"cdpa web: {exc}", file=sys.stderr)
        return 2
