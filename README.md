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
python3 -m unittest discover -s tests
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
  "model": "provider/model",
  "interval": 300
}
```

State lives under `/data` (`$IA_DATA`). Losing it costs nothing but the
issue-to-PR bookkeeping; the PRs themselves are on GitHub.

## Notes

- `GH_TOKEN` is passed at runtime, never baked into the image. The agent child
  that runs opencode gets no token and a shell allowlist
  (`xdg/opencode/opencode.json`).
- Reactions track each run: 👀 on pickup, then 👍🏼 when done or 🤔 when the agent
  asks a question. A 👍🏼 on one of the agent's "... what do you think?" comments
  is treated as yes.
- Pin `OPENCODE_VERSION` with `--build-arg` when you need a different opencode.
