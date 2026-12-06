<img src="assets/icon.svg" width="64" height="64" alt="">

# Agent swarm

A Paperclip-style company of AI agents with a T3 Code-like interface built around long-running tasks.
You tell the master manager what should get done; it turns that into a task with a clear goal, starts
projects (each with its own manager agent) and delegates to specialists, and every task keeps going,
woken by events, until its goal is met. Unlike Paperclip, every agent runs in its own Agent Substrate
1.0.0 sandbox (a gVisor actor that sleeps at zero cost between turns), and managers are hired at runtime
per project. LAN only, production cluster, namespace `agent-swarm`.

## This repo

| Path | What |
| --- | --- |
| `app/swarm_api.py` | The board: tasks, runs, projects, the agents' board tools (MCP) and the dispatcher that wakes agents on events |
| `app/ui.html` | The web app: one file, vanilla JS (marked and DOMPurify from cdnjs) |
| `app/llm_proxy.py` | Swaps the generated model key for the copied ChatGPT token |
| `Dockerfile` | One image for both, with the kagent CLI |
| `chart/` | Helm chart: the org (`values.yaml`: agents, prompts, MCP catalog), the agent manual, agentgateway, the nested k3s with kagent + Substrate and its installer scripts, Postgres, browser, routes |
| `desktop/` | **Swarm for macOS**: a native client in Rust on [Rune](https://github.com/anomalyco/rune) (GPU-rendered UI) with T3-style keyboard navigation; see "Mac app" |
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

## Mac app

`desktop/` is a native macOS client for the same server: the task sidebar (Needs you, Tasks as a
tree, Managers, Routines, Done), each task as a thread with live turn steps and Markdown replies, an
inspector with the owner, schedule and sub-tasks, and a composer that starts tasks for the master
manager (or any agent). It talks to `SWARM_URL` (default `https://swarm-tasks.montalabs.com`, LAN
only) and refreshes every second while a task's owner is working.

```sh
desktop/scripts/bundle.sh          # release build → ~/Applications/Swarm.app
cd desktop && cargo run            # dev build
cargo run -- --snap out.png --scene task --size 1240x800   # headless render of live data
```

Shortcuts (all in the menu bar too): ⌘N / ⌘K new task · ↩ send, ⇧↩ new line · ⌘L focus the
composer · ⌘1–⌘9 jump to a task · ⌥⌘↑ / ⌥⌘↓ previous / next task · ⌘[ / ⌘] back / forward ·
⇧⌘U next task that needs you · ⌘R run now · ⇧⌘D done · ⇧⌘E reopen · ⇧⌘⌫ cancel · ⇧⌘B sidebar ·
⌥⌘I inspector · ⇧⌘H done tasks · ⇧⌘O open in the browser · ⇧⌘R refresh · ⌘/ all shortcuts.

Rune is pre-release: `desktop/Cargo.toml` pins one `dev` revision for Rune and every
`[patch.crates-io]` entry; bump them together (see Rune's "Bumping Rune").

```
you (board) ── tasks / webhook / events ──▶ swarm-api (tasks, runs, schedules, heartbeats, budgets; Postgres)
                                     │ wakes agents: kagent CLI → nested controller
                                     ▼
swarm-k3s (nested Kubernetes 1.37): kagent + Substrate, one sandbox per agent session
   master manager · project-N managers (hired per project) · tester · ops · scout · infra · marketing
                                     │ every agent: one MCP endpoint, its role's key
                                     ▼
swarm-gateway (agentgateway) ──▶ board tools (swarm-api) · browser (Chromium + Playwright MCP)
Codex in sandboxes ──▶ swarm-llm ──▶ ChatGPT Codex backend (copied ~/.codex/auth.json)
```

## Dashboards (LAN or VPN only)

| URL | What | Login |
| --- | --- | --- |
| https://swarm-tasks.montalabs.com | The app: tasks, managers, agents, runs, tools and MCP, activity, settings | none |
| https://swarm.montalabs.com | kagent UI: agents, session transcripts (linked from every run) | none |
| https://swarm-browser.montalabs.com | Live view of the shared Chromium the agents drive | `andraz.marinsek@gmail.com` / `password1234` |
| https://swarm-sites.montalabs.com | Sites that projects publish | none |
| https://swarm-llm.montalabs.com/healthz | Hours left on the copied ChatGPT token | none |

## How it works

- **Tasks** are the unit of work and look like threads: a title, a goal (what done looks like), one owner,
  a timeline (your messages, the owner's reply after every turn, live tool calls, system events) and
  sub-tasks. Start one from **New task**: it goes to the master manager, whose first turn sets the goal.
- **Hierarchy**: you → the master manager → project managers (one per project, hired at runtime with
  their own sandbox and a session that remembers the whole project) and specialists (tester, ops, scout,
  infra, marketing). Managers delegate to specialists or to other managers. Every sub-task is a thread you
  can open and steer.
- **Long-running and event-driven**: a task stays open until its owner calls `complete_task`. The owner
  wakes when you message it, a sub-task is done or blocked, a check it scheduled (`schedule_check`) comes
  due, another system posts an event (`POST /api/tasks/<id>/events`), its heartbeat fires, or you click
  Run now. Every turn ends in one state: done, waiting on sub-tasks, waiting for a scheduled check, or
  waiting for an answer. The last one shows **Needs you** in the sidebar for top-level tasks; for
  sub-tasks it goes to the parent's owner.
- **Projects** are started by the master manager or the scout (`create_project`), up to
  `maxActiveProjects` at once. Each gets a manager `project-N`, removed when the project ends. For a web
  product its default path is: build a static MVP, infra publishes it to `swarm-sites`, the tester checks
  it, marketing drafts the launch.
- **Tools** come from one MCP endpoint, agentgateway. Each role has its own key and sees only the tools
  its catalog entry allows; anything else is hidden from `tools/list` and rejected when called.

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
2. **New task**: "Build and launch a free tool that turns a CSV into a clean shareable chart." The master
   manager sets the goal and starts a project; its manager appears under Managers (ready once its sandbox
   snapshot is built, about 4 minutes) and works through build → infra → tester → marketing. Open any
   sub-task to follow or steer it; the project page has files, the live preview and the task tree.
3. **New task**: "Watch https://swarm-sites.montalabs.com every few hours and fix anything that breaks
   until Friday." A long-running task with scheduled checks.
4. Send an outside event to a task:
   ```sh
   curl -X POST https://swarm-tasks.montalabs.com/api/tasks/<id>/events -H 'content-type: application/json' \
     -d '{"source":"monitor","text":"swarm-sites returned 502"}'
   ```
5. **Tools & MCP**: see each role's tools as the gateway reports them, and call a tool as a role (try
   `create_task` as `tester` to see the gateway refuse it).
6. Webhook (goal → new task for the master manager):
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
