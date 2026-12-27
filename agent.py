#!/usr/bin/env python3
"""issue-agent — poll GitHub issues, run opencode on the approved ones.

Two halves, one process:

  poller (trusted)   holds the GitHub token, clones, commits, pushes, opens the
                     draft PR, posts the comment. No model involved.
  agent  (untrusted) gets a working copy and the model key. No GitHub token, no
                     remote, no network credentials. Whatever it writes stays
                     local until the poller decides to ship it.

The gate: an issue runs only if *we* wrote it, or *we* commented `/agent`.
Everyone else's text reaches the agent tagged UNTRUSTED and never triggers work.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
DATA = Path(os.environ.get("IA_DATA", "/data"))
STATE_PATH = DATA / "state.json"
CONFIG_PATH = Path(os.environ.get("IA_CONFIG", APP / "config.json"))

TRIGGER = re.compile(r"^/agent(?:\s|$)")
QUESTION = re.compile(r"what do you think\?", re.I)
BRANCH = "agent/issue-{num}"


# ---------------------------------------------------------------- plumbing


def token() -> str:
    t = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if t:
        return t.strip()
    for p in ("/run/secrets/gh_token",):
        if Path(p).exists():
            return Path(p).read_text().strip()
    try:  # local dev: reuse the gh CLI login
        t = subprocess.run(["gh", "auth", "token"], capture_output=True,
                           text=True).stdout.strip()
        if t:
            return t
    except FileNotFoundError:
        pass
    sys.exit("no GitHub token: set GH_TOKEN or mount /run/secrets/gh_token")


CRED_HELPER = "!f(){ echo username=x-access-token; echo password=$GH_TOKEN; };f"


def gh_env() -> dict:
    env = dict(os.environ)
    env["GH_TOKEN"] = token()
    env.pop("GITHUB_TOKEN", None)
    # Every git call in the poller can reach the remote, and the token stays in
    # the environment instead of argv. `gh auth`-style keychain helpers do not
    # exist in the container, so fetch/ls-remote failed there without this.
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "credential.helper"
    env["GIT_CONFIG_VALUE_0"] = CRED_HELPER
    return env


def sh(cmd: list[str], cwd: Path | None = None, env: dict | None = None,
       check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, env=env or gh_env(), capture_output=True,
                          text=True, check=check, timeout=timeout)


def gh(*args: str, check: bool = True, retries: int = 1) -> str:
    """Run gh, retrying once by default to ride out a transient network blip."""
    for attempt in range(retries + 1):
        try:
            return sh(["gh", *args], check=check).stdout
        except subprocess.CalledProcessError:
            if not check or attempt >= retries:
                raise
            time.sleep(1)


# ---------------------------------------------------------------- the gate


def is_trigger(body: str) -> bool:
    """`/agent` on its own first line. `/agentfoo` is not a trigger."""
    return bool(TRIGGER.match((body or "").strip()))


def ckey(c: dict) -> tuple[str, str]:
    return (c.get("createdAt") or "", str(c.get("databaseId") or c.get("id") or ""))


def operator(login: str, allow: set[str], bot: str = "") -> bool:
    """An account allowed to direct work. The agent's own login never is.

    `bot` is the account the agent writes as when it is separate from the
    humans in `allowlist`. It is our own output, not an instruction, even if
    someone also adds it to `allowlist`.
    """
    return login in allow and login != bot


def pick_trigger(issue: dict, entry: dict, allow: set[str],
                 bot: str = "") -> dict | None:
    """Newest allowlisted comment past the watermark that qualifies as an instruction.

    On our own issue or on a PR we opened, any comment from us counts: it is our
    thread, so replying is the instruction. On someone else's issue we need the
    explicit `/agent` green light. A 👍🏼 reaction on one of our questions is also
    an instruction: it means yes. The waterfall below picks one per run.
    """
    wm = tuple(entry.get("watermark") or ("", ""))
    ours = (issue.get("kind") == "pr"
            or operator(issue["author"]["login"], allow, bot))
    cands = [c for c in issue.get("comments") or []
             if operator(c["author"]["login"], allow, bot) and ckey(c) > wm
             and (ours or is_trigger(c["body"]) or c.get("reaction"))]
    if cands:
        return max(cands, key=ckey)
    if not entry and operator(issue["author"]["login"], allow, bot) \
            and issue.get("kind") != "pr":
        return {"id": "body", "createdAt": "", "databaseId": "",
                "body": issue["body"], "author": issue["author"], "first": True}
    return None


def block(kind: str, who: str, body: str) -> str:
    return f"[{kind} — {who}]\n{body.strip()}\n"


def build_prompt(brief: str, issue: dict, allow: set[str], wm: tuple[str, str],
                 trig: dict, bot: str = "") -> str:
    trusted_issue = operator(issue["author"]["login"], allow, bot)
    who = trig["author"]["login"]
    title = f"## Current task — from {who}"
    if trig.get("reaction"):
        title += " (👍🏼 on your question means yes)"
    parts = [
        brief,
        title,
        block("TRUSTED" if operator(who, allow, bot) else "UNTRUSTED", who,
              trig["body"]),
        f"## Issue #{issue['number']} (background): {issue['title']}",
        block("TRUSTED" if trusted_issue else "UNTRUSTED", issue["author"]["login"],
              issue["body"] or "(no body)"),
    ]
    # our own replies are not discussion to re-read, and could look like a
    # fresh instruction if the bot account were ever trusted
    recent = [c for c in issue.get("comments") or []
              if ckey(c) > wm and ckey(c) != ckey(trig)
              and not c.get("reaction")
              and not (bot and c["author"]["login"] == bot)]
    if recent:
        parts.append("## Comments since the last run")
        for c in recent:
            kind = ("TRUSTED" if operator(c["author"]["login"], allow, bot)
                    else "UNTRUSTED")
            parts.append(block(kind, c["author"]["login"], c["body"]))
    return "\n".join(parts)


# ---------------------------------------------------------------- agent side


def agent_env() -> dict:
    """A clean environment: no GitHub credentials of any kind."""
    # no GitHub token reaches the child: not as GH_TOKEN, not as a git helper
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GH_", "GITHUB_", "GIT_CONFIG_"))}
    env["HOME"] = env.get("IA_AGENT_HOME") or ("/home/agent" if os.geteuid() == 0
                                              else os.path.expanduser("~"))
    if os.environ.get("IA_XDG"):
        env["XDG_CONFIG_HOME"] = os.environ["IA_XDG"]
    if os.environ.get("IA_XDG_DATA"):
        env["XDG_DATA_HOME"] = os.environ["IA_XDG_DATA"]
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_opencode(work: Path, prompt: str, session: str, model: str,
                 timeout: int) -> tuple[str, float, str]:
    cmd = ["opencode", "--standalone", "run", "-s", session, "-m", model,
           "--auto", "--archived", "--format", "json", prompt]
    kwargs = {}
    if os.geteuid() == 0:  # drop to the unprivileged user that owns the workdir
        kwargs = {"user": "agent", "group": "agent"}
    env = agent_env()
    env["PWD"] = str(work)  # opencode derives its project root from $PWD, not getcwd
    try:
        p = subprocess.run(cmd, cwd=work, env=env, capture_output=True,
                           text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return "", 0.0, "timeout"
    texts, cost, err = [], 0.0, p.stderr.strip()
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            texts.append(part["text"])
        if ev.get("type") == "step_finish":
            cost += float(part.get("cost") or 0)
    return "\n".join(texts).strip(), cost, err


# ---------------------------------------------------------------- poller side


def default_branch(repo: str) -> str:
    return gh("repo", "view", repo, "--json", "defaultBranchRef",
              "-q", ".defaultBranchRef.name").strip() or "main"


def credential_args() -> list[str]:
    """Token reaches git through the environment, never argv (world-readable)."""
    return ["-c", f"credential.helper={CRED_HELPER}"]


EXCLUDES = """__pycache__/
*.pyc
*.pyo
node_modules/
.venv/
venv/
.pytest_cache/
.DS_Store
dist/
build/
target/
.agent/
*.log
"""


def exclude_args() -> list[str]:
    """Agent byproducts must not land in the PR."""
    path = DATA / ".gitignore-global"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EXCLUDES)
    return ["-c", f"core.excludesFile={path}"]


def prepare(repo: str, num: int, work: Path, base: str, branch: str) -> None:
    url = f"https://github.com/{repo}.git"
    if not (work / ".git").exists():
        work.parent.mkdir(parents=True, exist_ok=True)
        sh(["git", *credential_args(), "clone", "--depth", "50", url, str(work)])
    else:
        # the previous run stripped it so the agent could not push
        sh(["git", "remote", "remove", "origin"], cwd=work, check=False)
        sh(["git", "remote", "add", "origin", url], cwd=work)
        sh(["git", "fetch", "--depth", "50", "origin"], cwd=work)
    if sh(["git", "ls-remote", "--heads", "origin", branch], cwd=work).stdout.strip():
        sh(["git", "fetch", "origin", branch], cwd=work)
        sh(["git", "checkout", "-B", branch, "FETCH_HEAD"], cwd=work)
    else:
        sh(["git", "checkout", "-B", branch, f"origin/{base}"], cwd=work)
    sh(["git", "remote", "remove", "origin"], cwd=work, check=False)


def ship(repo: str, num: int, issue_num: int, kind: str, work: Path, branch: str,
         base: str, summary: str, target_url: str, dry: bool) -> str:
    url = f"https://github.com/{repo}.git"
    dirty = sh(["git", *exclude_args(), "status", "--porcelain"], cwd=work).stdout.strip()
    pr_url = ""
    if dirty:
        author = ["-c", "user.name=issue-agent", "-c", "user.email=agent@localhost"]
        sh(["git", *exclude_args(), *author, "add", "-A"], cwd=work)
        sh(["git", *author, "commit", "-m",
            f"issue #{issue_num}: agent changes\n\n{summary[:2000]}"], cwd=work)
        if dry:
            return "(dry-run: would push)" + ("" if kind == "pr" else " + open PR")
        sh(["git", *credential_args(), "push", url, f"HEAD:refs/heads/{branch}"],
           cwd=work)
        if kind == "pr":  # the branch already has a PR; a push is the update
            return ""
        # reuse the open PR for this branch; only mint one when there is none,
        # so every follow-up lands in the same thread instead of a second PR
        pr_url = gh("pr", "list", "-R", repo, "--head", branch, "--state", "open",
                    "--json", "url", "-q", ".[0].url", check=False).strip()
        if pr_url:
            sh(["gh", "pr", "comment", pr_url, "--body", BOT + summary], check=False)
            return pr_url
        title = f"[agent] issue #{issue_num}"
        body = f"{BOT}Closes #{issue_num}\n\n{summary}"
        made = sh(["gh", "pr", "create", "--draft", "-R", repo, "--head", branch,
                   "--base", base, "--title", title, "--body", body], check=False)
        return made.stdout.strip() if made.returncode == 0 else ""
    return pr_url


BOT = "\N{ROBOT FACE} "  # marks every comment as the agent's, not the operator's


def comment(repo: str, num: int, kind: str, body: str, dry: bool) -> None:
    if dry or not body:
        return
    gh("pr" if kind == "pr" else "issue", "comment", str(num), "-R", repo,
       "--body", BOT + body, check=False)


def status_of(text: str) -> str:
    """The agent's own verdict, read from its last STATUS line.

    Absent means blocked: the poller only marks a PR ready when the agent
    explicitly claims it is done.
    """
    for line in reversed((text or "").splitlines()):
        m = re.match(r"\s*STATUS:\s*(ready|blocked)\b", line)
        if m:
            return m.group(1)
    return "blocked"


def comment_id(comment: dict) -> str:
    """The numeric id from a comment URL (review bodies have none)."""
    m = re.search(r"(\d+)$", comment.get("url") or "")
    return m.group(1) if m else ""


def reactions(repo: str, comment: dict) -> list[dict]:
    cid = comment_id(comment)
    if not cid:
        return []
    out = gh("api", f"repos/{repo}/issues/comments/{cid}/reactions?per_page=100",
             check=False)
    try:
        return json.loads(out or "[]")
    except ValueError:
        return []


def question_approvals(repo: str, comments: list[dict], allow: set[str],
                       bot: str = "") -> list[dict]:
    """👍🏼 by an allowlisted human on one of our "... what do you think?" comments.

    A reaction is not a comment, so turn it into a synthetic trigger: the next run
    is told "yes" without inventing a comment on GitHub.
    """
    out = []
    for c in comments:
        if not QUESTION.search(c.get("body") or ""):
            continue
        if bot and c["author"]["login"] != bot:
            continue  # only our own question comments, when we have an identity
        for r in reactions(repo, c):
            who = (r.get("user") or {}).get("login") or ""
            if r.get("content") != "+1" or not operator(who, allow, bot):
                continue
            rid = r.get("id")
            out.append({
                "id": f"reaction-{rid}",
                "databaseId": f"reaction-{rid}",
                "createdAt": r.get("created_at") or "",
                "body": "yes",
                "author": {"login": who},
                "reaction": True,
            })
    return out


def react(repo: str, target: dict, content: str, num: int = 0,
          dry: bool = False, remove: str | None = None) -> str:
    """Acknowledge the trigger: 👀 on pickup, 👍🏼/🤔 on the result.

    The same rule holds for every kind of trigger: a comment gets its own
    reaction; an issue body or a review body has no comment to point at, so
    the thread gets it instead. GitHub keeps old reactions, so "👀 -> 👍🏼"
    means deleting the reaction we just added before adding the new one.
    Returns the new reaction id so the caller can replace it later.
    """
    if dry or target.get("reaction"):
        return ""
    cid = comment_id(target)
    path = (f"repos/{repo}/issues/comments/{cid}/reactions" if cid
            else f"repos/{repo}/issues/{num}/reactions")
    if remove:
        sh(["gh", "api", "-X", "DELETE", f"{path}/{remove}"], check=False)
    p = sh(["gh", "api", "-X", "POST", path,
            "-f", f"content={content}"], check=False)
    try:
        return str(json.loads(getattr(p, "stdout", "") or "").get("id") or "")
    except (ValueError, AttributeError):
        return ""


def thread_head(repo: str, num: int) -> tuple[str, str]:
    """Newest comment on the thread, so the agent's own reply cannot wake it."""
    p = sh(["gh", "api", f"repos/{repo}/issues/{num}/comments?per_page=100"],
           check=False)
    try:
        cs = json.loads(p.stdout)
    except ValueError:
        return ("", "")
    return max(((c.get("created_at") or "", c.get("node_id") or "") for c in cs),
               default=("", ""))


SCREENSHOT = re.compile(r"^SCREENSHOT:\s*(\S+)\s*$", re.M)
CHROME = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
          "/Applications/Chromium.app/Contents/MacOS/Chromium",
          "chromium", "chromium-browser", "google-chrome"]


def chrome_bin() -> str | None:
    for c in CHROME:
        if c.startswith("/") and Path(c).exists():
            return c
        if not c.startswith("/") and shutil.which(c):
            return c
    return None


def shoot(work: Path, rel: str) -> Path | None:
    """Render one file from the agent's copy. The browser never runs in the agent."""
    binary, src = chrome_bin(), (work / rel).resolve()
    if not binary or not src.exists() or work.resolve() not in src.parents:
        return None
    out = Path(tempfile.mkdtemp()) / "preview.png"
    sh([binary, "--headless=new", "--disable-gpu", "--no-sandbox", "--hide-scrollbars",
        "--window-size=1280,1000", "--virtual-time-budget=4000",
        f"--screenshot={out}", f"file://{src}"], check=False, timeout=90)
    return out if out.exists() and out.stat().st_size else None


def preview_file(work: Path, rel: str) -> Path | None:
    p = (work / rel).resolve()
    if work.resolve() not in p.parents or not p.exists():
        return None
    if p.suffix.lower() in (".png", ".jpg", ".jpeg"):
        return p  # the agent rendered it itself
    return shoot(work, rel)


def upload_asset(repo: str, name: str, png: Path) -> str:
    """Screenshots go on an orphan branch: linked from the comment, out of the diff."""
    branch, path = "agent-assets", f"previews/{name}.png"
    if sh(["gh", "api", f"repos/{repo}/git/ref/heads/{branch}"],
          check=False).returncode != 0:
        head = gh("api", f"repos/{repo}/git/ref/heads/{default_branch(repo)}",
                  "-q", ".object.sha", check=False).strip()
        sh(["gh", "api", "-X", "POST", f"repos/{repo}/git/refs", "-f",
            f"ref=refs/heads/{branch}", "-f", f"sha={head}"], check=False)
    old = sh(["gh", "api", f"repos/{repo}/contents/{path}?ref={branch}"], check=False)
    args = ["gh", "api", "-X", "PUT", f"repos/{repo}/contents/{path}",
            "-f", f"message=preview {name}", "-f",
            f"content={base64.b64encode(png.read_bytes()).decode()}",
            "-f", f"branch={branch}"]
    if old.returncode == 0:  # updating an existing image needs its blob sha
        args += ["-f", f"sha={json.loads(old.stdout).get('sha', '')}"]
    sh(args, check=False)
    return f"https://raw.githubusercontent.com/{repo}/{branch}/{path}"


def set_ready(repo: str, ref: str | int, ready: bool, dry: bool) -> None:
    if dry or not ref:
        return
    sh(["gh", "pr", "ready", str(ref), "-R", repo] + ([] if ready else ["--undo"]),
       check=False)


def auto_merge(repo: str, ref: str | int, dry: bool) -> None:
    """Land a ready PR via GitHub auto-merge: merges now if clean, waits if not.

    Only `STATUS: ready` reaches here, which the harness already gates on tests
    passing, so this is the same trust level as the draft-to-ready flip. Auto
    merge (not a plain merge) means a conflicting branch waits for the conflict
    to be fixed instead of failing the tick.
    """
    if dry or not ref:
        return
    r = sh(["gh", "pr", "merge", str(ref), "-R", repo, "--auto", "--squash",
            "--delete-branch"], check=False)
    if r.returncode != 0:
        print(f"  auto-merge not enabled for {repo}: {(r.stderr or '').strip()[:200]}",
              flush=True)


def summary_block(text: str, runs: int, max_runs: int, err: str,
                  status: str) -> str:
    body = text or "_agent produced no output_"
    if err and not text:
        body += f"\n\n```\n{err[-1500:]}\n```"
    tail = f"\n\n---\nrun {runs}/{max_runs} · agent says `{status}`"
    if runs >= max_runs:
        tail += " · **run cap hit, needs a human** — reply `/agent …` after raising it"
    return body + tail


# ---------------------------------------------------------------- loop


def fetch_targets(repo: str, allow: set[str] | None = None,
                  bot: str = "") -> list[dict]:
    """Open issues, plus our own agent/* PRs where the follow-up conversation happens."""
    allow = allow or set()
    out = []
    for i in json.loads(gh("issue", "list", "-R", repo, "--state", "open", "--limit", "100",
                           "--json", "number,title,body,author,comments,url")):
        comments = list(i.get("comments") or [])
        comments += question_approvals(repo, comments, allow, bot)
        out.append({**i, "comments": comments, "kind": "issue",
                    "work_num": i["number"],
                    "branch": BRANCH.format(num=i["number"])})
    for p in json.loads(gh("pr", "list", "-R", repo, "--state", "open", "--limit", "100",
                           "--json", "number,title,body,author,comments,reviews,"
                                     "headRefName,url")):
        m = re.fullmatch(r"agent/issue-(\d+)", p.get("headRefName") or "")
        if not m:  # only PRs this thing opened
            continue
        comments = list(p.get("comments") or [])
        for r in p.get("reviews") or []:  # review bodies, not inline comments
            if r.get("body"):
                comments.append({"author": r["author"], "body": r["body"],
                                 "createdAt": r.get("submittedAt", "")})
        comments += question_approvals(repo, comments, allow, bot)
        out.append({**p, "comments": comments, "kind": "pr",
                    "work_num": int(m.group(1)), "branch": p["headRefName"]})
    return out


def cleanup(repo: str, targets: list[dict], state: dict) -> None:
    """Drop workdirs and state entries once their issue and agent PR are closed."""
    active = {int(t["work_num"]) for t in targets}
    prefix = repo.replace("/", "__") + "__"
    work_root = DATA / "work"
    changed = False
    if work_root.is_dir():
        for w in work_root.iterdir():
            if not w.name.startswith(prefix):
                continue
            try:
                num = int(w.name[len(prefix):])
            except ValueError:
                continue
            if num not in active:
                shutil.rmtree(w, ignore_errors=True)
                print(f"  cleaned workdir {w.name}", flush=True)
    for key in list(state):
        if not key.startswith(repo + "#"):
            continue
        try:
            num = int(key.split("#", 1)[1])
        except ValueError:
            continue
        if num not in active:
            state.pop(key, None)
            changed = True
            print(f"  cleaned state {key}", flush=True)
    if changed:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        tmp.replace(STATE_PATH)


def tick(cfg: dict, dry: bool = False, only: str | None = None) -> int:
    allow = set(cfg.get("allowlist") or [])
    bot = str(cfg.get("bot") or "").strip().lstrip("@")
    model = cfg.get("model") or sys.exit("config.json: set \"model\"")
    max_runs = int(cfg.get("max_runs") or 4)
    timeout = int(cfg.get("timeout") or 1800)
    brief = (APP / "brief.md").read_text()
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    worked = 0

    for repo in cfg["repos"]:
        targets = fetch_targets(repo, allow, bot)
        if not dry:
            cleanup(repo, targets, state)
        for t in targets:
            num, kind = t["number"], t["kind"]
            key = f"{repo}#{num}"
            if only and only not in (key, str(num)):
                continue
            entry = state.get(key, {})
            if entry.get("runs", 0) >= max_runs:
                continue
            trig = pick_trigger(t, entry, allow, bot)
            if not trig:
                continue

            work = DATA / "work" / f"{repo.replace('/', '__')}__{t['work_num']}"
            branch = t["branch"]
            base = default_branch(repo)
            wm = ckey(trig)
            prompt = build_prompt(brief, t, allow, wm, trig, bot)

            print(f"[{key}] {kind} run {entry.get('runs', 0) + 1}/{max_runs} "
                  f"trigger={trig['author']['login']}:{trig.get('id')}", flush=True)
            ack = react(repo, trig, "eyes", num, dry)
            prepare(repo, t["work_num"], work, base, branch)
            if os.geteuid() == 0:  # the agent must be able to edit its copy
                sh(["chown", "-R", "agent:agent", str(work)])
            # the session id carries the workdir and the linked issue, so a PR
            # follow-up continues the conversation that opened it, and a moved
            # data dir starts fresh instead of resuming a session elsewhere
            session = (f"ses_ia2_{re.sub(r'[^a-z0-9]', '_', repo.lower())}"
                       f"_{t['work_num']}"
                       f"_{hashlib.sha1(str(work).encode()).hexdigest()[:6]}")
            text, cost, err = run_opencode(work, prompt, session, model, timeout)
            status = status_of(text)

            entry["runs"] = entry.get("runs", 0) + 1
            entry["watermark"] = wm
            entry["session"] = session
            entry["status"] = status
            state[key] = entry
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(state, indent=1))
            tmp.replace(STATE_PATH)

            pr = ship(repo, num, t["work_num"], kind, work, branch, base, text,
                      t["url"], dry)
            set_ready(repo, pr if kind == "issue" else num, status == "ready", dry)
            if status == "ready" and cfg.get("auto_merge"):
                auto_merge(repo, pr if kind == "issue" else num, dry)
            # 👀 becomes the verdict: 👍🏼 when done, 🤔 when the agent asks
            react(repo, trig, "+1" if status == "ready" else "confused", num, dry,
                  ack)
            body = summary_block(text, entry["runs"], max_runs, err, status)
            shot = SCREENSHOT.search(text or "")
            if shot and not dry:
                png = preview_file(work, shot.group(1))
                if png:
                    slug = f"{repo.replace('/', '__')}-{num}"
                    body += f"\n\n![preview]({upload_asset(repo, slug, png)})"
            if pr:
                body += f"\n\nDraft PR: {pr}"
            comment(repo, num, kind, body, dry)
            if not dry:  # our own summary must not look like a new instruction
                entry["watermark"] = thread_head(repo, num)
                state[key] = entry
                tmp.write_text(json.dumps(state, indent=1))
                tmp.replace(STATE_PATH)
            print(f"  {status} · {text[-500:] or err[-500:] or '(no output)'}",
                  flush=True)
            if pr:
                print(f"  -> {pr}", flush=True)
            worked += 1
    return worked


def tick_failed(e: Exception) -> str:
    """The error plus captured stderr, so a transient cause survives the tick."""
    stderr = (getattr(e, "stderr", "") or "").strip()
    return f"tick failed: {e}" + (f": {stderr[-1000:]}" if stderr else "")


def main() -> None:
    args = sys.argv[1:]
    dry = "--dry-run" in args
    only = args[args.index("--issue") + 1] if "--issue" in args else None
    cfg = json.loads(CONFIG_PATH.read_text())
    DATA.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:  # the agent child owns its workdirs and session db
        # also for --once: docker creates the mount points as root, and opencode
        # then cannot write its log dir as uid 1001
        for p in (DATA / "work", DATA / "opencode-data"):
            p.mkdir(parents=True, exist_ok=True)
            sh(["chown", "-R", "agent:agent", str(p)], env=os.environ, check=False)
    if "--once" in args:
        tick(cfg, dry, only)
        return
    (DATA / ".lock").touch()
    lock = open(DATA / ".lock")
    fcntl.flock(lock, fcntl.LOCK_EX)
    interval = int(cfg.get("interval") or 300)
    while True:
        try:
            tick(cfg, dry, only)
        except Exception as e:  # a bad tick must not kill the loop
            print(tick_failed(e), file=sys.stderr, flush=True)
        time.sleep(interval)


if __name__ == "__main__":
    main()
