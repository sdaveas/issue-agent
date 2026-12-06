# issue-agent

Watches GitHub issues and keeps one draft PR per issue, written by
[opencode](https://github.com/sst/opencode) running inside the container.

The poller (`agent.py`, stdlib only) lists issues on the repos in `config.json`,
clones each one, asks opencode to implement it, then opens a draft PR and
comments on its own PRs when they change. `preview.mjs` screenshots the result
with Playwright for the PR body; `brief.md` is the prompt template.

## Build

```sh
docker build -t issue-agent:local .
```

Runtime is container-only: no `--init` inside the image, but the host should add
`--init`, `--shm-size=1g` (Chromium dies on the 64 MB default) and
`--memory=4g`.

## Test

```sh
python3 -m unittest discover -v
```

## Run

```sh
docker run -d --name issue-agent \
  --init --shm-size=1g --memory=4g --pids-limit=1024 \
  --dns=8.8.8.8 --security-opt=no-new-privileges \
  -e GH_TOKEN \
  -v /var/lib/issue-agent:/data \
  -v /var/lib/issue-agent/config.json:/app/config.json:ro \
  -v /var/lib/issue-agent/secrets/auth.json:/data/opencode-data/opencode/auth.json:ro \
  issue-agent:local
```

`config.json` (not in this repo — it names your repos and model — `model` is whatever your opencode
auth supports):

```json
{
  "repos": ["owner/repo"],
  "allowlist": ["owner"],
  "bot": "owner-agent",
  "model": "provider/model",
  "interval": 300
}
```

`bot` is optional; it is the GitHub login the poller writes as when it is not
your own account (see below). State lives under `/data` (`$IA_DATA`). Losing it
costs nothing but the issue-to-PR bookkeeping; the PRs themselves are on GitHub.

## Separate bot account

By default the poller acts as whoever owns `GH_TOKEN`, so its PRs and comments
look like you talking to yourself. Give it its own identity instead:

1. Create a dedicated GitHub account — a machine user, or a GitHub App for an
   organisation — and add it as a collaborator with write access to every repo
   in `config.json`.
2. Mint a token for that account (a fine-grained PAT with Contents, Issues and
   Pull requests read/write is enough) and pass **it** as `GH_TOKEN`. Your own
   token is no longer needed by the container.
3. Keep the humans in `allowlist` and put the bot's login in `bot`:
   `"allowlist": ["owner"], "bot": "owner-agent"`.

The bot's issues and comments are treated as the agent's own output: they never
count as instructions, even if the login also appears in `allowlist`, so the
agent cannot wake itself. Comments and reviews from `allowlist` humans still
trigger work. A GitHub App also gives the `[bot]` badge and short-lived tokens;
pass an installation token as `GH_TOKEN` the same way.

## Notes

- `GH_TOKEN` is passed at runtime, never baked into the image. The agent child
  that runs opencode gets no token and a shell allowlist
  (`xdg/opencode/opencode.json`).
- Reactions track each run: 👀 on pickup, then 👍🏼 when done or 🤔 when the agent
  asks a question. A 👍🏼 on one of the agent's "... what do you think?" comments
  is treated as yes.
- Pin `OPENCODE_VERSION` with `--build-arg` when you need a different opencode.
