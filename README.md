<img src="assets/icon.svg" width="64" height="64" alt="">

# Agent swarm

A Paperclip-style company of AI agents with a chat-first, T3 Code-like interface: you talk to the CEO (or
any agent) in threads, the CEO starts projects and delegates, and results come back into your thread. Under
it, an org chart of kagent 1.0.1 Codex agents take issues, delegate sub-issues to each other by role, and
wake only when there is something to do. Unlike
Paperclip, every agent runs in its own Agent Substrate 1.0.0 sandbox (a gVisor actor that sleeps at
zero cost between runs), and new agents are hired at runtime per project. LAN only, production
cluster, namespace `agent-swarm`.

## This repo

| Path | What |
| --- | --- |
| `app/swarm_api.py` | The board: threads, issues, runs, projects, the agents' board tools (MCP) and the dispatcher that wakes agents |
| `app/ui.html` | The whole web app: one file, vanilla JS (marked and DOMPurify from cdnjs) |
| `app/llm_proxy.py` | Swaps the generated model key for the copied ChatGPT token |
| `Dockerfile` | One image for both, with the kagent CLI |
| `chart/` | Helm chart: the org (`values.yaml`: agents, prompts, MCP catalog), the agent manual, agentgateway, the nested k3s with kagent + Substrate and its installer scripts, Postgres, browser, routes |
| `.github/workflows/release.yml` | On every push to main: image → `ghcr.io/andrew920/agent-swarm`, chart → `oci://ghcr.io/andrew920/charts/agent-swarm` version `0.2.<run>`, pinned to the image digest |

The infra repo (`agent-swarm.tf` and `agent-swarm/`) only holds the deployment wiring: DNS records, namespace,
secrets (generated keys, the copied Codex login, the GHCR pull secret) and a `helm_release` of a chart version.

**Ship a change**: push to main, wait for the Release workflow (its summary prints the chart version),
set `chart_version` in the infra repo's `agent-swarm.tf` and run `terraform apply -target=module.agent_swarm`.

**Run the board locally** against a local Postgres:

```sh
uv run --no-project --with-requirements app/requirements.txt python app/swarm_api.py
```

with `DATABASE_URL`, `KAGENT_API`, `INTERNAL_KEY`, `SITES_HOST`, `UI_HOST`, `GATEWAY_URL` and
`CODE_DIR=app` set (copy `chart/files/manual.md` to `app/` or leave the manual out).

```
you (board) ── threads / webhook ──▶ swarm-api (threads, issues, runs, heartbeats, budgets; Postgres)
                                     │ wakes agents: kagent CLI → nested controller
                                     ▼
swarm-k3s (nested Kubernetes 1.37): kagent + Substrate, one sandbox per agent session
   manager (CEO) · tester · ops · scout · infra · marketing · project-N (hired per project)
                                     │ every agent: one MCP endpoint, its role's key
                                     ▼
swarm-gateway (agentgateway) ──▶ board tools (swarm-api) · browser (Chromium + Playwright MCP)
Codex in sandboxes ──▶ swarm-llm ──▶ ChatGPT Codex backend (copied ~/.codex/auth.json)
```

## Dashboards (LAN or VPN only)

| URL | What | Login |
| --- | --- | --- |
| https://swarm-tasks.montalabs.com | The app: threads with agents, projects, agents, work, runs, tools and MCP, activity, settings | none |
| https://swarm.montalabs.com | kagent UI: agents, session transcripts (linked from every run) | none |
| https://swarm-browser.montalabs.com | Live view of the shared Chromium the agents drive | `andraz.marinsek@gmail.com` / `password1234` |
| https://swarm-sites.montalabs.com | Sites that projects publish | none |
| https://swarm-llm.montalabs.com/healthz | Hours left on the copied ChatGPT token | none |

## How it works

- **Threads** are chats with one agent, with no project or inside a project. The CEO is the default; a
  thread in a project defaults to that project's lead. Each thread is one kagent session, so the agent
  remembers the conversation (a project lead's threads share its project session). Every turn streams
  into the thread live: thoughts, tool calls with arguments and results, then the reply.
- **The CEO starts projects** with `create_project` and delegates smaller work with `create_issue`, both
  linked to your thread. When that work is done or blocked, a system message lands in the thread and wakes
  the CEO, who reports back. The right rail shows everything started from the thread with live status.
- **Issues** (the Work page) are what agents hand each other: title, description, status (todo, in progress, blocked, done,
  cancelled), an assignee, a comment thread and sub-issues.
- **An agent wakes** (one run, one turn in its kagent session) when an issue is assigned to it, someone
  comments on its issue, one of its sub-issues becomes done, blocked or cancelled, its heartbeat fires,
  or you click **Run now**. Runs queue in Postgres, wait while an agent is starting, paused, busy or over
  its daily run budget, and resume after restarts.
- **Delegation**: an agent finds a colleague by role (`list_agents`) and creates a sub-issue for it with
  `parent_id` set, then ends its turn. When the sub-issue changes status, a system comment on the parent
  wakes it again.
- **Projects**: the CEO (from a thread), the scout (daily heartbeat) or you (+ in the sidebar) start one; up to `maxActiveProjects` run at once.
  Each gets a project lead agent `project-N`, created in the nested cluster at runtime with one session
  (one workspace, one memory) for the whole project, and removed when the project ends. Today it builds a
  static site, asks infra to publish it to `swarm-sites`, tests it, and asks marketing for a campaign draft.
- **Tools** come from one MCP endpoint, agentgateway. Each role has its own key and sees only the tools its
  catalog entry allows; anything else is hidden from `tools/list` and rejected when called.

## Configuration: `chart/values.yaml`

- `agents`: the org. Name, title, role, manager, heartbeat, routine (what a heartbeat asks for) and prompt.
  Every agent also gets the shared operating manual in `chart/files/manual.md`.
- `mcp.servers`: upstream MCP servers behind the gateway. `mcp.roles`: role → server → allowed tools
  (`"*"` for all). Adding an MCP server or changing a role's tools is a catalog edit and an apply; the
  chart regenerates the gateway config, the role keys and every agent's MCP binding.
- `maxActiveProjects`, `dailyRunBudget`: defaults. Heartbeats, budgets, pausing, the mission and the
  project limit can be changed live on the board.

## Demo

1. **Settings**: set a mission, for example "Find small web tools people want, build and launch them".
2. **New thread** with the CEO: "Start a project: a free tool that turns a CSV into a clean shareable
   chart." The CEO creates it; it appears under Projects in the sidebar, `project-N` is ready once its
   sandbox snapshot is built (about 4 minutes) and works through build → infra → marketing. The CEO
   reports in your thread when it finishes. Open the project for files, the live preview and its work.
3. **+** next to the project: talk to its lead ("make the headline clearer and redeploy").
4. Another thread with the CEO: "Have the tester check that https://swarm.montalabs.com shows the agent
   list." Watch the delegation in the right rail and the report in the thread.
5. **Tools & MCP**: see each role's tools as the gateway reports them, and call a tool as a role (try
   `create_issue` as `tester` to see the gateway refuse it).
6. Webhook (goal → new thread with the CEO):
   ```sh
   curl -X POST https://swarm-tasks.montalabs.com/webhook -H 'content-type: application/json' \
     -d '{"goal":"Check that https://ideas.montalabs.com loads and shows a login form"}'
   ```

## Operating it

- Deploy: see **Ship a change** above.
- Nested cluster state: `swarm-k3s-0` container `installer` logs non-ready nested pods, agent conditions
  and Substrate errors every 2 minutes (`chart/files/status.sh`). `chart/files/sync.sh` applies the agents
  and role keys every 15 seconds and prunes agents and MCP servers that are no longer wanted. Both apply
  without restarting the nested cluster.
- Restarting `swarm-api` marks running runs interrupted and requeues them in the same sessions.
- ChatGPT token expiry: the proxy never refreshes the copied access token (that would rotate the Mac's
  login), so agents stop when it expires. Run `codex login`, bump `data_wo_revision` on
  `kubernetes_secret_v1.codex_auth` in the infra repo's `agent-swarm/main.tf`, and apply.
- Cost: every run uses the ChatGPT account's Codex quota; budgets cap runs per agent per day.
- agentgateway initializes every upstream for each session: if one MCP server is down (for example the
  browser while it restarts), every agent's tools fail until it is back.

## Removing it

1. In the infra repo, delete `agent-swarm.tf`, the `agent-swarm/` folder, and `local.agent_swarm_records`
   from the montalabs merge in `domains.tf`.
2. `terraform apply`. This removes the five DNS records, the Helm release and the namespace (including
   its local-path volumes).
3. Remove the agent swarm section from the infra repo's `SECRETS.md`, and the `agent-swarm` packages in
   GHCR if you want them gone.

The host inotify limits raised by the `host-prep` init container stay raised
(`fs.inotify.max_user_instances=8192`, `fs.inotify.max_user_watches=524288`) until the node reboots or
they are lowered by hand.

## What differs from the research brief

- **Nested k3s.** kagent 1.0 and Substrate 1.0 need Kubernetes 1.37 (PodCertificateRequest,
  ClusterTrustBundle); the cluster runs RKE2 1.35. Both run inside a privileged k3s 1.37 pod, installed by
  `kagent install` from the installer sidecar. That pod needed a shared root mount for atelet, a real
  volume at `/var/lib/ate` (overlay whiteouts fail on overlay), a fixed node IP on a dummy interface, a
  persisted node identity, stale Helm locks cleared before installs, and higher host inotify limits.
- **No Argo Events.** `swarm-api` serves the webhook and runs heartbeats.
- **agentgateway** is the MCP front door (standalone binary, config generated from the catalog). Substrate
  also runs its own agentgateway for actor egress.
- **LLM proxy.** The kagent Codex harness only accepts `baseUrl` and `apiFormat`, so `swarm-llm` swaps a
  generated key for the copied ChatGPT token.
- **Substrate limits that shaped the design**: sandboxes cannot get secret environment variables yet and
  egress is HTTP(S) to hostnames only, so credentials stay outside sandboxes (gateway keys per role,
  header injection at the egress gateway).
- **Shared browser.** One Chromium serves every agent through Playwright MCP.
- Not yet: GitHub repos per project, Terraform apply for the infra agent, ad platform launches, Gatus
  monitors. Applies were targeted at this module because the Dev cluster's Terraform credentials
  currently return Unauthorized, which is unrelated to this module.
