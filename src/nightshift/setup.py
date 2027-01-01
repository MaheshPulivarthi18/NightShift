"""`nightshift setup`: from a fresh clone to a working install, in one command that can be run again.

It checks the tools, creates `.env` and asks for the keys it lacks (each one tried before it is saved), then starts
Postgres, creates the tables, builds the web app and the sandbox image. Every step can be repeated, so the same
command finishes an interrupted install and updates an old one. A missing key does not stop the install: it is listed
at the end. `--check` only looks, and changes nothing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import httpx
import typer
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
NODE_MAJOR = 20
OPENROUTER_KEY, GITHUB_TOKEN, LOGIN = "OPENROUTER_API_KEY", "GITHUB_TOKEN", "NIGHTSHIFT_GITHUB_LOGIN"


def _output(*args: str) -> str | None:
    """A command's output, or None when it is missing, fails or hangs."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def tool_problems() -> tuple[list[str], list[str]]:
    """(what the install cannot do without, what only publishing needs)."""
    needed, later = [], []
    if not shutil.which("docker"):
        needed.append("Docker is not installed: https://docs.docker.com/get-docker/")
    elif _output("docker", "info", "--format", "{{.ServerVersion}}") is None:
        needed.append("Docker is installed but not running: start it")
    elif _output("docker", "compose", "version") is None:
        needed.append("Docker has no `compose` command: update Docker")
    if not shutil.which("git"):
        needed.append("git is not installed")
    node = re.match(r"v(\d+)", _output("node", "--version") or "")
    if not node or int(node[1]) < NODE_MAJOR or not shutil.which("npm"):
        needed.append(f"Node.js {NODE_MAJOR} or later is needed to build the web app: https://nodejs.org")
    if not shutil.which("gh"):
        later.append("Install the GitHub CLI, used only to publish as you: https://cli.github.com")
    elif _output("gh", "auth", "status") is None:
        later.append("Log in to the GitHub CLI, used only to publish as you: gh auth login")
    return needed, later


# ---------- keys ----------


def openrouter_problem(key: str) -> str | None:
    if not key:
        return "missing: create one at https://openrouter.ai/keys"
    try:
        r = httpx.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}, timeout=20)
    except httpx.HTTPError as e:
        return f"could not be tried ({type(e).__name__})"
    return (
        None if r.status_code == 200 else f"refused by OpenRouter ({r.status_code}): it is wrong, expired or disabled"
    )


def github_problem(token: str) -> tuple[str | None, str]:
    """(what is wrong with the token, the login it belongs to). A classic token that can write is refused:
    NightShift reads with this token while it works on untrusted code, and never needs more."""
    if not token:
        return "missing: create a fine-grained, read-only one at https://github.com/settings/tokens?type=beta", ""
    try:
        r = httpx.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    except httpx.HTTPError as e:
        return f"could not be tried ({type(e).__name__})", ""
    if r.status_code != 200:
        return f"refused by GitHub ({r.status_code}): it is wrong, expired or revoked", ""
    scopes = {s.strip() for s in r.headers.get("x-oauth-scopes", "").split(",") if s.strip()}
    if wide := sorted(s for s in scopes if not s.startswith("read:")):
        return f"can do more than read ({', '.join(wide)}): use a fine-grained, read-only token", ""
    return None, str(r.json().get("login", ""))


def save_value(path: Path, name: str, value: str) -> None:
    """Set one line of `.env`, leaving every other line as it is. Only its owner can read the file."""
    if not re.fullmatch(r"[\w.:/@+=-]*", value):
        raise ValueError(f"{name} has characters a key cannot have")
    lines = path.read_text().splitlines()
    line = f"{name}={value}"
    at = [i for i, ln in enumerate(lines) if re.match(rf"\s*(export\s+)?{name}\s*=", ln)]
    if at:
        lines[at[-1]] = line  # the last one is the one that counts
    else:
        lines.append(line)
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    os.environ[name] = value  # the steps below run as child processes: they must not get the old value


def _ask(path: Path, name: str, what: str, value: str, problem: Callable[[str], str | None], ask: bool) -> str | None:
    """Try the key that is there, and ask for a better one while there is someone to ask. Returns what is wrong."""
    wrong = problem(value)
    while wrong and ask:
        typer.echo(f"  {what}: {wrong}")
        entered = typer.prompt("  Paste it here (hidden), or press Enter to do it later", default="", hide_input=True,
                               show_default=False).strip()  # fmt: skip
        if not entered:
            break
        if (wrong := problem(entered)) is None:
            try:
                save_value(path, name, entered)
            except ValueError as e:
                wrong = str(e)
    typer.echo(f"  {what}: {'ok' if wrong is None else 'not ready'}")
    return wrong


def keys(path: Path, ask: bool) -> list[str]:
    """Check the keys in `.env`; returns what is still to do."""
    have = {**dotenv_values(path), **{k: v for k, v in os.environ.items() if k in (OPENROUTER_KEY, GITHUB_TOKEN)}}
    todo = []
    if wrong := _ask(path, OPENROUTER_KEY, "OpenRouter key", have.get(OPENROUTER_KEY) or "", openrouter_problem, ask):
        todo.append(f"{OPENROUTER_KEY} in .env is {wrong}")
    login = ""

    def github(token: str) -> str | None:
        nonlocal login
        wrong, login = github_problem(token)
        return wrong

    if wrong := _ask(path, GITHUB_TOKEN, "GitHub token", have.get(GITHUB_TOKEN) or "", github, ask):
        todo.append(f"{GITHUB_TOKEN} in .env is {wrong}")
    if not have.get(LOGIN):
        if login and ask:
            save_value(path, LOGIN, login)
            typer.echo(f"  GitHub login: {login}")
        else:
            todo.append(f"Set {LOGIN} in .env to your GitHub username")
    return todo


# ---------- the install ----------


STEPS: list[tuple[str, str, list[str]]] = [  # (what it does, the folder, the command)
    ("Starting Postgres", ".", ["docker", "compose", "up", "-d", "--wait"]),
    ("Creating the tables", ".", [sys.executable, "-m", "alembic", "upgrade", "head"]),
    ("Creating the checkpoint tables", ".", [sys.executable, "-c", "from nightshift import main; main()", "db-setup"]),
    ("Installing the web app's packages", "frontend", ["npm", "ci", "--no-audit", "--no-fund"]),
    ("Building the web app", "frontend", ["npm", "run", "build"]),
    ("Building the sandbox image (several minutes the first time)", ".",
     [sys.executable, "-c", "from nightshift import main; main()", "sandbox", "build"]),
]  # fmt: skip


def run_step(what: str, folder: str, command: list[str], log: Path) -> bool:
    """Run one step with its output in `log`; on failure show the end of it."""
    typer.echo(f"  {what}…")
    with log.open("a") as out:
        out.write(f"\n== {what}\n")
        out.flush()
        start = log.stat().st_size
        ok = subprocess.run(command, cwd=ROOT / folder, stdout=out, stderr=subprocess.STDOUT).returncode == 0
    if not ok:
        tail = log.read_bytes()[start:].decode(errors="replace").strip().splitlines()[-15:]
        typer.echo("\n".join(f"    {line}" for line in tail))
        typer.echo(f"  Failed. The full output is in {log}")
    return ok


def run(check: bool = False) -> int:
    """The whole setup. Returns the exit code: 0 when NightShift is ready to use."""
    if not (ROOT / "docker-compose.yml").exists():
        typer.echo("Run this from a clone of the NightShift repository.", err=True)
        return 1
    env = ROOT / ".env"
    typer.echo("Tools")
    needed, later = tool_problems()
    for problem in needed:
        typer.echo(f"  {problem}")
    if not needed:
        typer.echo("  ok")
    if needed and not check:
        typer.echo("\nFix these, then run `uv run nightshift setup` again.")
        return 1

    typer.echo("Keys")
    if not env.exists() and not check:
        shutil.copyfile(ROOT / ".env.example", env)
        env.chmod(0o600)
    todo = keys(env, ask=not check and sys.stdin.isatty()) + later

    if not check:
        typer.echo("Install")
        log = ROOT / "setup.log"
        log.write_text("")
        for what, folder, command in STEPS:
            if not run_step(what, folder, command, log):
                typer.echo("\nFix this, then run `uv run nightshift setup` again: it repeats what is needed.")
                return 1
    if todo := needed + todo:
        typer.echo("\nStill to do:")
        for item in todo:
            typer.echo(f"  - {item}")
        return 1
    typer.echo("\nReady. Start it with `uv run nightshift serve` and open the link it prints.")
    return 0
