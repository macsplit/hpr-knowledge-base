# HPR Knowledge Base – private chat demo

A small web chat that lets people try the knowledge base without setting anything up.
The browser talks to `server.js`. That server calls the Claude API with your key and starts the MCP server (`../index.js`) as a local child process over stdio. Neither the key nor the MCP server is exposed.

```
browser ──HTTPS──▶ Cloudflare Tunnel ──▶ server.js (127.0.0.1:8090) ──▶ Claude API
                                              └─ stdio ─▶ ../index.js (HPR MCP server)
```

## Safeguards

| What         | How                                                                                         |
|--------------|---------------------------------------------------------------------------------------------|
| Access       | Link contains `?k=<DEMO_ACCESS_KEY>`. The first visit sets a cookie; anything else gets 404 |
| Spend        | Set a monthly spend limit on the API key's workspace in the Claude Console (hard cap)       |
| Per visitor  | `DEMO_DAILY_PER_USER` questions per day (default 30)                                        |
| Overall      | `DEMO_DAILY_TOTAL` questions per day (default 300), at most 4 answers running at once       |
| Per question | At most `DEMO_MAX_TOOL_ROUNDS` tool rounds (default 6); tool output capped at 30k chars     |
| History      | Only the last 12 messages are sent back to Claude                                           |

Counters are kept in memory, so they reset when the service restarts.

## Run locally

```bash
cd demo
npm install            # also run `npm install` in the repo root for the MCP server
cp .env.example .env   # fill in ANTHROPIC_API_KEY and DEMO_ACCESS_KEY
node --env-file=.env server.js
# open http://localhost:8090/?k=<DEMO_ACCESS_KEY>
```

## Deploy (Debian + existing Cloudflare Tunnel)

As root on the server:

```bash
apt install -y nodejs npm rsync
useradd --system --home /opt/hpr-knowledge-base --shell /usr/sbin/nologin hprdemo

# from your machine, in the repo root:
#   rsync -a --delete --exclude .git --exclude node_modules --exclude cache ./ yourserver:/opt/hpr-knowledge-base/

cd /opt/hpr-knowledge-base && npm ci --omit=dev
cd demo && npm ci --omit=dev
chown -R root:root /opt/hpr-knowledge-base

install -m 600 -o hprdemo -g hprdemo /dev/null /etc/hpr-demo.env
editor /etc/hpr-demo.env          # contents as in .env.example
cp hpr-demo.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now hpr-demo
journalctl -u hpr-demo -f         # expect "MCP server ready" then "listening"
```

Then, in the Cloudflare Zero Trust dashboard, open Networks → Tunnels → (this tunnel) → Public Hostname and add the hostname (for example `hpr-demo.example.com`), with service `http://localhost:8090`.
Keep it on the tunnel: Cloudflare's wildcard certificate covers the hostname, so the name never appears in public certificate logs. Don't issue a separate certificate for it.

Share `https://<hostname>/?k=<DEMO_ACCESS_KEY>`. To revoke access, change `DEMO_ACCESS_KEY` and restart; everyone then needs the new link.

## Updating

Re-run the rsync, then `systemctl restart hpr-demo`. Run `npm ci` again only if dependencies changed.
