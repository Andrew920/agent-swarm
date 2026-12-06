"""Swarm board: a Paperclip-style company of kagent agents running in Agent Substrate sandboxes.

The board (the human) talks to agents in chat threads; a thread is an issue of kind "chat" whose comments
are the messages, so delegation, wakes and sessions work the same for chats and work items.
Work is issues with comments and sub-issues. An agent wakes (one run = one turn in its kagent session)
when an issue is assigned to it, someone comments on its issue, one of its sub-issues changes status,
its heartbeat fires, or the board clicks Run now. Runs are queued in Postgres, so wakes survive
restarts. Agents reach these tools through agentgateway, which decides per role what they may call.

The installer sidecar in the nested cluster posts the live Agent list to /internal/agents and applies
the per-project agents served at /internal/agents.json.
"""
import asyncio
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import psycopg
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from psycopg.rows import dict_row
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

DB = os.environ["DATABASE_URL"]
CODE = os.environ.get("CODE_DIR", "/code")
KEYS_FILE = os.environ.get("KEYS_FILE", "/keys/tool-keys.json")
KAGENT = [os.environ.get("KAGENT_BIN", "/tmp/kagent"), "--api-url", os.environ["KAGENT_API"], "--gateway-url", os.environ["KAGENT_API"],
          "-n", "kagent", "--timeout", "45m"]
INTERNAL_KEY = os.environ["INTERNAL_KEY"]
SITES_HOST = os.environ["SITES_HOST"]
UI_HOST = os.environ["UI_HOST"]
GATEWAY_URL = os.environ["GATEWAY_URL"]
DEFAULT_BUDGET = int(os.environ.get("DAILY_RUN_BUDGET", "40"))
MANUAL = open(f"{CODE}/manual.md").read() if os.path.exists(f"{CODE}/manual.md") else ""
OPEN = ("todo", "in_progress", "blocked")
CLOSED = ("done", "cancelled")

SCHEMA = """
drop table if exists reports;
drop table if exists tasks;
drop table if exists goals;
create table if not exists settings (key text primary key, value text not null);
create table if not exists agents (
  name text primary key, role text not null default '', title text not null default '',
  reports_to text not null default 'board', description text not null default '', routine text not null default '',
  ready boolean not null default false, dynamic boolean not null default false, paused boolean not null default false,
  heartbeat_minutes int not null default 0, budget_per_day int not null default 40, last_heartbeat timestamptz,
  updated_at timestamptz default now());
create table if not exists projects (
  id serial primary key, title text not null, brief text not null, rationale text,
  status text not null default 'queued', agent_name text, session text, root_task_id int,
  slug text, site_published boolean not null default false, deploy_url text, repo_url text,
  notes text, created_at timestamptz default now(), updated_at timestamptz default now());
create table if not exists project_files (
  project_id int references projects(id), path text not null, content text not null,
  updated_at timestamptz default now(), primary key (project_id, path));
create table if not exists issues (
  id serial primary key, title text not null, description text not null default '',
  status text not null default 'todo', assignee text, created_by text not null default 'board',
  parent_id int references issues(id), project_id int references projects(id), session text, summary text,
  created_at timestamptz default now(), updated_at timestamptz default now(), closed_at timestamptz);
create table if not exists comments (
  id serial primary key, issue_id int not null references issues(id), author text not null, body text not null,
  created_at timestamptz default now());
create table if not exists runs (
  id serial primary key, agent text not null, issue_id int references issues(id), trigger text not null,
  reason text not null default '', status text not null default 'queued', session text, output text,
  created_at timestamptz default now(), started_at timestamptz, finished_at timestamptz);
create table if not exists run_events (
  id serial primary key, run_id int not null references runs(id), kind text not null, ref text not null default '',
  name text not null default '', body text not null default '', created_at timestamptz default now());
create index if not exists run_events_run on run_events (run_id, id);
create table if not exists activity (
  id serial primary key, at timestamptz default now(), actor text not null, action text not null,
  detail text not null default '', issue_id int, project_id int);
alter table agents drop column if exists capabilities;
alter table agents add column if not exists role text not null default '';
alter table agents add column if not exists title text not null default '';
alter table agents add column if not exists reports_to text not null default 'board';
alter table agents add column if not exists routine text not null default '';
alter table agents add column if not exists paused boolean not null default false;
alter table agents add column if not exists heartbeat_minutes int not null default 0;
alter table agents add column if not exists budget_per_day int not null default 40;
alter table agents add column if not exists last_heartbeat timestamptz;
alter table projects add column if not exists root_issue_id int;
alter table projects add column if not exists created_by text;
alter table projects add column if not exists thread_id int;
alter table runs add column if not exists attempts int not null default 0;
alter table runs add column if not exists not_before timestamptz;
alter table issues add column if not exists kind text not null default 'task';
alter table comments add column if not exists run_id int
"""


def query(sql, *args):
    with psycopg.connect(DB, row_factory=dict_row, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def one(sql, *args):
    rows = query(sql, *args)
    return rows[0] if rows else None


def setting(key, default):
    row = one("select value from settings where key=%s", key)
    return row["value"] if row else default


def log(actor, action, detail="", issue_id=None, project_id=None):
    query("insert into activity (actor, action, detail, issue_id, project_id) values (%s, %s, %s, %s, %s)",
          actor, action, detail[:1000], issue_id, project_id)


def in_background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True).start()


# --- Issues ---------------------------------------------------------------------------------------

def resolve_agent(assignee="", role=""):
    if assignee:
        return one("select name from agents where name=%s", assignee)
    if role:
        return one("select name from agents where role=%s order by ready desc, paused, dynamic, name", role)
    return None


def new_issue(title, description="", assignee=None, created_by="board", parent_id=None, project_id=None):
    if parent_id and not project_id:
        parent = one("select project_id from issues where id=%s", parent_id)
        project_id = parent and parent["project_id"]
    issue = one("insert into issues (title, description, assignee, created_by, parent_id, project_id) "
                "values (%s, %s, %s, %s, %s, %s) returning *", title, description, assignee, created_by,
                parent_id, project_id)
    log(created_by, "created issue", f"#{issue['id']} {title} → {assignee or 'unassigned'}", issue["id"], project_id)
    if assignee:
        wake(assignee, issue["id"], "assigned", f"{created_by} assigned you issue #{issue['id']}: {title}")
    return issue


def add_comment(issue_id, author, body, wake_assignee=True, run_id=None):
    issue = one("select * from issues where id=%s", issue_id)
    if not issue:
        return None
    query("insert into comments (issue_id, author, body, run_id) values (%s, %s, %s, %s)", issue_id, author, body, run_id)
    query("update issues set updated_at=now() where id=%s", issue_id)
    if issue["kind"] != "chat":
        log(author, "commented", f"#{issue_id}: {body[:200]}", issue_id, issue["project_id"])
    if wake_assignee and issue["assignee"] and author != issue["assignee"] and issue["status"] not in CLOSED:
        if issue["kind"] == "chat":
            wake(issue["assignee"], issue_id, "message", f"[{'Board' if author == 'board' else author}] {body[:12000]}")
        else:
            wake(issue["assignee"], issue_id, "comment", f"{author} commented on issue #{issue_id}: {body[:1500]}")
    return issue


def new_thread(agent, message, project_id=None):
    """A chat with an agent: the first message wakes it."""
    title = re.sub(r"\s+", " ", message).strip()
    title = title if len(title) <= 70 else title[:67].rsplit(" ", 1)[0] + "…"
    thread = one("insert into issues (title, assignee, created_by, project_id, kind) values (%s, %s, 'board', %s, 'chat') "
                 "returning *", title or "New thread", agent, project_id)
    log("board", "started thread", f"#{thread['id']} with {agent}: {title}", thread["id"], project_id)
    add_comment(thread["id"], "board", message)
    return thread


def set_status(issue_id, status, summary, author):
    issue = one("select * from issues where id=%s", issue_id)
    if not issue or issue["status"] == status:
        return issue
    closed = status in CLOSED
    query("update issues set status=%s, summary=coalesce(nullif(%s, ''), summary), updated_at=now(), "
          "closed_at=case when %s then now() else null end where id=%s", status, summary, closed, issue_id)
    log(author, f"marked {status}", f"#{issue_id} {issue['title']}: {summary[:300]}", issue_id, issue["project_id"])
    if summary:
        query("insert into comments (issue_id, author, body) values (%s, %s, %s)", issue_id, author,
              f"Status → {status}. {summary}")
    if closed:
        query("delete from runs where issue_id=%s and status='queued'", issue_id)
    if issue["parent_id"] and status in ("done", "cancelled", "blocked"):
        add_comment(issue["parent_id"], "system",
                    f"Sub-issue #{issue_id} \"{issue['title']}\" ({issue['assignee']}) is {status}: {summary[:2000]}")
    project = one("select * from projects where root_issue_id=%s", issue_id)
    if project and project["status"] == "active" and closed:
        query("update projects set status=%s, updated_at=now() where id=%s",
              "done" if status == "done" else "cancelled", project["id"])
        log("system", f"project {status}", project["title"], project_id=project["id"])
    return issue


def open_children(issue_id):
    return query("select id from issues where parent_id=%s and status = any(%s)", issue_id, list(OPEN))


# --- Runs -----------------------------------------------------------------------------------------

def wake(agent, issue_id, trigger, reason):
    """Queue a turn for an agent on an issue; repeated wakes before it starts merge into one run."""
    queued = one("select id from runs where agent=%s and issue_id is not distinct from %s and status='queued'",
                 agent, issue_id)
    if queued:
        query("update runs set reason=reason || E'\\n' || %s where id=%s", reason, queued["id"])
    else:
        query("insert into runs (agent, issue_id, trigger, reason) values (%s, %s, %s, %s)", agent, issue_id, trigger, reason)


turns = ThreadPoolExecutor(max_workers=int(os.environ.get("MAX_TURNS", "4")))
busy_guard = threading.Lock()
busy: set[str] = set()


def busy_key(run):
    agent = one("select dynamic from agents where name=%s", run["agent"])
    return run["agent"] if agent and agent["dynamic"] else f"{run['agent']}:{run['issue_id']}"


def kagent(args, timeout):
    return subprocess.run(KAGENT + args, capture_output=True, text=True, timeout=timeout)


def new_session(agent):
    created = kagent(["agent", "session", "create", "--agent", agent, "-o", "json"], 300)
    if created.returncode != 0:
        raise RuntimeError(f"session create failed: {created.stderr.strip()[-1500:]}")
    return json.loads(created.stdout)["session"]["id"]


def session_for(run, issue):
    """Project agents keep one session per project; others keep one session per issue they work."""
    if issue["project_id"]:
        project = one("select * from projects where id=%s", issue["project_id"])
        if project and project["agent_name"] == run["agent"]:
            if not project["session"]:
                project["session"] = new_session(run["agent"])
                query("update projects set session=%s where id=%s", project["session"], project["id"])
            return project["session"]
    if issue["session"] and issue["assignee"] == run["agent"]:
        return issue["session"]
    session = new_session(run["agent"])
    if issue["assignee"] == run["agent"]:
        query("update issues set session=%s where id=%s", session, issue["id"])
    return session


def turn_message(run, issue, agent):
    head = (f"You are {agent['name']} ({agent['title'] or agent['role']}).\n"
            f"Company mission: {setting('mission', 'not set')}\n")
    if issue["kind"] != "chat":
        return (head + f"Woken by: {run['trigger']}\n{run['reason']}\n\n"
                f"Issue #{issue['id']}: {issue['title']}. Start with get_issue({issue['id']}).")
    project = issue["project_id"] and one("select id, title, status from projects where id=%s", issue["project_id"])
    where = f" about project #{project['id']} \"{project['title']}\" ({project['status']})" if project else ""
    return (head + f"This is chat thread #{issue['id']}{where} with the board, the human who owns the company. "
            "You remember the conversation so far. New in the thread:\n\n"
            f"{run['reason']}\n\n"
            "Reply to the board in Markdown; your final message is posted to the thread. Keep it short and concrete. "
            "When the board asks for work, act with your tools instead of only describing it: "
            f"create_project(..., thread_id={issue['id']}) to start a new product or idea, "
            f"create_issue(..., parent_id={issue['id']}) to delegate to a colleague. You are woken in this thread when "
            "that work finishes or gets blocked, so you can report back. Never call update_issue on this thread.")


class Timeline:
    """Records a streaming turn's text, thoughts and tool calls in run_events, a few times per second."""
    PART_TYPE = "kagent.dev/a2a/part-type"
    THOUGHT = "kagent.dev/a2a/thought"

    def __init__(self, run_id):
        self.run_id, self.rows, self.order, self.flushed = run_id, {}, [], 0.0
        self.state, self.status_text = "", ""

    def row(self, ref, kind, name=""):
        if ref not in self.rows:
            self.rows[ref] = {"id": None, "kind": kind, "name": name, "body": "", "dirty": True}
            self.order.append(ref)
        return self.rows[ref]

    def apply(self, event):
        update = event.get("artifactUpdate")
        if update:
            artifact = update.get("artifact") or {}
            ref = artifact.get("artifactId") or artifact.get("id") or str(len(self.order))
            for part in artifact.get("parts") or []:
                meta = part.get("metadata") or {}
                kind = meta.get(self.PART_TYPE)
                if kind in ("function_call", "function_response"):
                    data = part.get("data")
                    if isinstance(data, dict) and set(data) == {"data"}:
                        data = data["data"]
                    data = data if isinstance(data, dict) else {}
                    payload = data.get("args") if kind == "function_call" else data.get("response")
                    row = self.row(f"{kind}:{data.get('id') or ref}", "tool_call" if kind == "function_call" else "tool_result",
                                   data.get("name", ""))
                    row["body"], row["dirty"] = json.dumps(payload, ensure_ascii=False)[:6000], True
                elif part.get("text"):
                    row = self.row(f"text:{ref}", "thought" if meta.get(self.THOUGHT) else "text")
                    row["body"] += part["text"]
                    row["dirty"] = True
        status = (event.get("statusUpdate") or event.get("task") or {}).get("status")
        if status:
            self.state = status.get("state", self.state)
            message = status.get("message") or {}
            text = "".join(p.get("text", "") for p in message.get("parts") or [] if isinstance(p, dict))
            self.status_text = text or self.status_text
        if time.time() - self.flushed > 0.7:
            self.flush()

    def flush(self):
        self.flushed = time.time()
        for ref in self.order:
            row = self.rows[ref]
            if not row["dirty"]:
                continue
            if row["id"] is None:
                row["id"] = one("insert into run_events (run_id, kind, ref, name, body) values (%s, %s, %s, %s, %s) returning id",
                                self.run_id, row["kind"], ref, row["name"], row["body"])["id"]
            else:
                query("update run_events set body=%s where id=%s", row["body"], row["id"])
            row["dirty"] = False

    def texts(self):
        return [self.rows[r]["body"].strip() for r in self.order if self.rows[r]["kind"] == "text" and self.rows[r]["body"].strip()]


def stream_turn(run_id, session, message):
    """One agent turn, streamed: returns the timeline; raises with kagent's reason when the turn fails."""
    timeline = Timeline(run_id)
    query("delete from run_events where run_id=%s", run_id)
    with tempfile.TemporaryFile("w+") as stderr:
        proc = subprocess.Popen(KAGENT + ["agent", "invoke", "--session", session, "--task", message, "-S", "-o", "json"],
                                stdout=subprocess.PIPE, stderr=stderr, text=True)
        watchdog = threading.Timer(3000, proc.kill)
        watchdog.start()
        try:
            for line in proc.stdout:
                try:
                    timeline.apply(json.loads(line))
                except ValueError:
                    continue
            proc.wait()
        finally:
            watchdog.cancel()
            timeline.flush()
        stderr.seek(0)
        err = stderr.read().strip()
    if proc.returncode != 0 or timeline.state.endswith(("FAILED", "CANCELED", "REJECTED")):
        raise RuntimeError(" ".join(filter(None, [err[-1200:], timeline.state, timeline.status_text[-1500:]])) or "agent turn failed")
    return timeline


def execute(run_id, key):
    run = one("select * from runs where id=%s", run_id)
    issue = one("select * from issues where id=%s", run["issue_id"])
    agent = one("select * from agents where name=%s", run["agent"])
    chat = issue["kind"] == "chat"
    try:
        session = session_for(run, issue)
        query("update runs set session=%s where id=%s", session, run_id)
        if issue["status"] == "todo" and issue["assignee"] == run["agent"] and not chat:
            query("update issues set status='in_progress', updated_at=now() where id=%s", issue["id"])
        if not chat:
            log(run["agent"], "run started", f"#{issue['id']} ({run['trigger']})", issue["id"], issue["project_id"])
        texts = stream_turn(run_id, session, turn_message(run, issue, agent)).texts()
        reply = (texts[-1] if chat else "\n\n".join(texts)) if texts else ""
        query("update runs set status='done', output=%s, finished_at=now() where id=%s", reply[-8000:], run_id)
        if chat:
            add_comment(issue["id"], run["agent"], reply or "(no reply)", wake_assignee=False, run_id=run_id)
            return
        log(run["agent"], "run finished", f"#{issue['id']}", issue["id"], issue["project_id"])
        issue = one("select * from issues where id=%s", issue["id"])
        if issue["assignee"] == run["agent"] and issue["status"] in ("todo", "in_progress") and not open_children(issue["id"]):
            # The agent ended its turn without closing or delegating: record its answer and close.
            set_status(issue["id"], "done", reply[-3000:] or "(no reply)", run["agent"])
    except Exception as error:
        if retry_later(run, str(error), key):
            return
        query("update runs set status='failed', output=%s, finished_at=now() where id=%s", str(error)[-8000:], run_id)
        log(run["agent"], "run failed", str(error)[:300], issue["id"], issue["project_id"])
        if chat:
            add_comment(issue["id"], "system", f"{run['agent']} could not answer: {str(error)[-1500:]}",
                        wake_assignee=False, run_id=run_id)
        else:
            add_comment(issue["id"], "system", f"Run by {run['agent']} failed: {str(error)[-1500:]}", wake_assignee=False)
            set_status(issue["id"], "blocked", "", "system")
    finally:
        with busy_guard:
            busy.discard(key)


# Errors that mean "kagent is not reachable or not ready yet" (for example right after a restart).
TRANSIENT = ("connect to kagent API", "Unavailable", "connection refused", "context deadline exceeded",
             "ready prepared revision", "not registered")
MAX_ATTEMPTS = 6


def retry_later(run, error, key):
    """Requeue a run that failed for a passing reason; True when it was requeued."""
    attempts = run["attempts"] + 1
    transient = any(marker in error for marker in TRANSIENT)
    if not ((transient and attempts < MAX_ATTEMPTS) or ("TASK_STATE_FAILED" in error and attempts < 2)):
        return False
    query("update runs set status='queued', attempts=%s, not_before=now() + make_interval(secs => %s), output=%s, "
          "started_at=null where id=%s", attempts, 30 * attempts, f"retrying: {error}"[-4000:], run["id"])
    log(run["agent"], "run retry", f"attempt {attempts + 1} in {30 * attempts}s: {error[:200]}", run["issue_id"])
    return True


def runs_today(agent):
    return one("select count(*) as n from runs where agent=%s and started_at >= date_trunc('day', now())", agent)["n"]


def dispatcher():
    while True:
        try:
            heartbeats()
            start_queued_projects()
            for run in query("select r.* from runs r join agents a on a.name=r.agent where r.status='queued' "
                             "and a.ready and not a.paused and (r.not_before is null or r.not_before <= now()) order by r.id limit 50"):
                agent = one("select budget_per_day from agents where name=%s", run["agent"])
                if runs_today(run["agent"]) >= agent["budget_per_day"]:
                    continue
                key = busy_key(run)
                with busy_guard:
                    if key in busy:
                        continue
                    busy.add(key)
                if query("update runs set status='running', started_at=now() where id=%s and status='queued' returning id", run["id"]):
                    turns.submit(execute, run["id"], key)
                else:
                    with busy_guard:
                        busy.discard(key)
            for run in query("select * from runs where status='queued' and created_at < now() - interval '30 minutes' "
                             "and agent not in (select name from agents)"):
                query("update runs set status='failed', output='agent no longer exists' where id=%s", run["id"])
        except Exception as error:
            print(f"dispatcher: {error}", flush=True)
        time.sleep(2)


def heartbeats():
    for agent in query("select * from agents where heartbeat_minutes > 0 and ready and not paused and "
                       "(last_heartbeat is null or last_heartbeat < now() - make_interval(mins => heartbeat_minutes))"):
        query("update agents set last_heartbeat=now() where name=%s", agent["name"])
        routine_issue(agent, "heartbeat")


def routine_issue(agent, trigger):
    """Heartbeats and Run now create a tracked routine issue, unless the last one is still open."""
    if one("select 1 from issues where assignee=%s and created_by in ('heartbeat', 'run now') and status = any(%s)",
           agent["name"], ["todo", "in_progress"]):
        return None
    routine = agent["routine"] or ("Check your open issues with list_issues(assignee=<your name>) and continue the "
                                   "most important one. Close this issue with what you did.")
    return new_issue(f"{agent['title'] or agent['name']}: routine check", routine, agent["name"], trigger)


# --- Projects -------------------------------------------------------------------------------------

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "project"


def start_queued_projects():
    limit = int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2")))
    active = one("select count(*) as n from projects where status='active'")["n"]
    for project in query("select * from projects where status='queued' order by id limit %s", max(limit - active, 0)):
        agent = f"project-{project['id']}"
        query("update projects set status='active', agent_name=%s, slug=%s, updated_at=now() where id=%s",
              agent, f"{project['id']}-{slugify(project['title'])}", project["id"])
        log("system", "hired project agent", f"{agent} for {project['title']}", project_id=project["id"])
        # The thread or issue that asked for the project is its parent, so it hears when the project ends.
        parent = project["thread_id"] if project["thread_id"] and one("select 1 from issues where id=%s", project["thread_id"]) else None
        issue = new_issue(f"Build and launch: {project['title']}", project["brief"], agent,
                          project["created_by"] or "board", parent, project["id"])
        query("update projects set root_issue_id=%s where id=%s", issue["id"], project["id"])


PROJECT_PROMPT = """You are the project lead for project {id}: "{title}". You own it from idea to launch.
Brief: {brief}

The board may also chat with you about this project: answer with its real status (files, URLs, open
issues) and carry out requested changes the same way as the steps below.

1. Build a small but genuinely useful MVP as a static web app: index.html plus optional CSS/JS files, no
   build step, no backend, no external API keys. Save every file with save_file (relative paths) and
   review the code yourself before shipping.
2. Get it deployed: find the infra role with list_agents and create a sub-issue for it. End your turn.
3. When infra reports the URL, test the core flow in the browser. If it is broken, fix the files and ask
   infra to redeploy.
4. Get launch materials: create a sub-issue for the marketing role with the deployed URL. End your turn.
5. When marketing is done, call update_project with a short status note and close your issue with what
   was built, the URL and the marketing outcome.
"""


def desired_agents():
    items = []
    for project in query("select * from projects where status='active' and agent_name is not null order by id"):
        items.append({
            "apiVersion": "api.kagent.dev/v1alpha3", "kind": "Agent",
            "metadata": {"name": project["agent_name"], "namespace": "kagent",
                         "labels": {"swarm.montalabs.com/dynamic": "true"},
                         "annotations": {"swarm.montalabs.com/role": "project",
                                         "swarm.montalabs.com/title": f"Project lead #{project['id']}",
                                         "swarm.montalabs.com/reports-to": "manager",
                                         "swarm.montalabs.com/project-id": str(project["id"])}},
            "spec": {"harnessRef": {"name": "codex-default"}, "template": {"inline": {
                "description": f"Leads project #{project['id']} {project['title']}",
                "modelConfig": {"name": "default-model-config"},
                "systemPrompt": PROJECT_PROMPT.format(**project) + "\n" + MANUAL,
                "tools": [{"mcp": {"server": {"kind": "RemoteMCPServer", "name": "tools-project"}}}],
            }}},
        })
    return {"apiVersion": "v1", "kind": "List", "items": items}


def create_project_row(title, brief, rationale, author, thread_id=None):
    project = one("insert into projects (title, brief, rationale, created_by, thread_id) values (%s, %s, %s, %s, %s) "
                  "returning id, status", title, brief, rationale, author, thread_id or None)
    log(author, "created project", f"#{project['id']} {title}", thread_id or None, project["id"])
    return project


def stop(project_id, actor):
    query("update projects set status='stopped', updated_at=now() where id=%s and status in ('queued', 'active')", project_id)
    for issue in query("select id from issues where project_id=%s and status = any(%s)", project_id, list(OPEN)):
        set_status(issue["id"], "cancelled", "Project stopped by the board.", actor)
    log(actor, "stopped project", f"#{project_id}", project_id=project_id)


# --- MCP tools (reached through agentgateway) -----------------------------------------------------

mcp = FastMCP("swarm-board", stateless_http=True, json_response=True, host="0.0.0.0", port=8000,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


@mcp.tool()
def list_agents(role: str = "") -> list[dict]:
    """The org chart: every agent's name, role, title, manager, whether it is ready or paused, and open issues."""
    rows = query("select name, role, title, reports_to, description, ready, paused, "
                 "(select count(*) from issues i where i.assignee=a.name and i.status = any(%s)) as open_issues "
                 "from agents a order by dynamic, name", list(OPEN))
    return [r for r in rows if not role or r["role"] == role]


@mcp.tool()
def list_issues(assignee: str = "", status: str = "", project_id: int = 0, parent_id: int = 0) -> list[dict]:
    """List issues (latest 50), optionally filtered by assignee, status, project or parent issue."""
    sql = ("select id, title, status, assignee, created_by, parent_id, project_id, left(summary, 300) as summary, "
           "round(extract(epoch from now()-updated_at)/60)::int as minutes_since_update from issues where kind <> 'chat'")
    args = []
    for column, value in (("assignee", assignee), ("status", status), ("project_id", project_id), ("parent_id", parent_id)):
        if value:
            sql += f" and {column}=%s"
            args.append(value)
    return query(sql + " order by id desc limit 50", *args)


@mcp.tool()
def get_issue(issue_id: int) -> dict:
    """Read an issue with its comments and sub-issues."""
    issue = one("select id, title, description, status, assignee, created_by, parent_id, project_id, summary "
                "from issues where id=%s", issue_id)
    if not issue:
        return {"error": f"issue {issue_id} not found"}
    issue["comments"] = query("select author, body, to_char(created_at, 'MM-DD HH24:MI') as at from comments "
                              "where issue_id=%s order by id", issue_id)
    issue["sub_issues"] = query("select id, title, assignee, status, left(summary, 500) as summary from issues "
                                "where parent_id=%s order by id", issue_id)
    return issue


@mcp.tool()
def create_issue(title: str, description: str, author: str, assignee: str = "", role: str = "",
                 parent_id: int = 0, project_id: int = 0) -> dict:
    """Create an issue for an agent (by name, or by role). Set parent_id to your own issue to delegate:
    you are woken when it changes status. The assignee is woken immediately."""
    target = resolve_agent(assignee, role)
    if (assignee or role) and not target:
        roles = sorted({r["role"] for r in query("select role from agents")})
        return {"error": f"no agent {assignee or role!r}; roles: {', '.join(roles)}"}
    if parent_id:
        parent = one("select created_by from issues where id=%s", parent_id)
        if parent and target and parent["created_by"] == target["name"]:
            return {"error": "do not delegate an issue back to the agent that assigned it to you"}
    issue = new_issue(title, description, target and target["name"], author, parent_id or None, project_id or None)
    return {"id": issue["id"], "assignee": issue["assignee"], "status": issue["status"]}


@mcp.tool()
def comment(issue_id: int, body: str, author: str) -> str:
    """Comment on an issue. The assignee is woken if it is someone else."""
    return f"commented on #{issue_id}" if add_comment(issue_id, author, body) else f"issue {issue_id} not found"


@mcp.tool()
def update_issue(issue_id: int, status: str, summary: str, author: str) -> str:
    """Set an issue's status: in_progress, blocked, done or cancelled, with a summary (evidence, URLs).
    The parent issue's assignee is told when it becomes done, blocked or cancelled."""
    if status not in ("in_progress", "blocked", "done", "cancelled"):
        return "status must be in_progress, blocked, done or cancelled"
    if one("select 1 from issues where id=%s and kind='chat'", issue_id):
        return f"#{issue_id} is a chat thread; it stays open. Just reply."
    set_status(issue_id, status, summary, author)
    return f"issue {issue_id} → {status}"


@mcp.tool()
def list_projects(status: str = "") -> list[dict]:
    """List projects (or one status: queued, active, done, cancelled, stopped) to avoid duplicate ideas."""
    sql = "select id, title, status, agent_name, left(brief, 300) as brief, deploy_url from projects"
    return query(sql + " where status=%s order by id desc", status) if status else query(sql + " order by id desc limit 50")


@mcp.tool()
def create_project(title: str, brief: str, author: str, rationale: str = "", thread_id: int = 0) -> dict:
    """Start a new project. A project lead agent is hired for it (its sandbox is ready in a few minutes) and
    builds, deploys, tests and launches it; it waits in a queue while the maximum number of projects is active.
    The brief says who it is for, the problem and the MVP scope. Set thread_id to your chat thread or issue to
    be woken there when the project is done or blocked."""
    project = create_project_row(title, brief, rationale, author, thread_id)
    limit = int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2")))
    active = one("select count(*) as n from projects where status='active'")["n"]
    return {**project, "lead": f"project-{project['id']}",
            "note": "starts within seconds" if active < limit else f"queued: {active}/{limit} projects are active"}


@mcp.tool()
def get_project(project_id: int) -> dict:
    """Read a project: brief, status, URLs, notes and saved files."""
    project = one("select id, title, brief, rationale, status, agent_name, slug, deploy_url, repo_url, notes, "
                  "site_published from projects where id=%s", project_id)
    if not project:
        return {"error": f"project {project_id} not found"}
    project["files"] = query("select path, length(content) as bytes from project_files where project_id=%s "
                             "order by path", project_id)
    return project


@mcp.tool()
def update_project(project_id: int, notes: str = "", deploy_url: str = "", repo_url: str = "") -> str:
    """Update a project's notes or URLs."""
    query("update projects set notes=coalesce(nullif(%s, ''), notes), deploy_url=coalesce(nullif(%s, ''), deploy_url), "
          "repo_url=coalesce(nullif(%s, ''), repo_url), updated_at=now() where id=%s",
          notes, deploy_url, repo_url, project_id)
    return f"project {project_id} updated"


@mcp.tool()
def save_file(project_id: int, path: str, content: str) -> str:
    """Save (create or replace) a project file at a relative path such as index.html or marketing/campaign.md."""
    path = path.strip().lstrip("/")
    if not path or ".." in path.split("/") or len(content) > 500_000:
        return "rejected: use a relative path without '..' and keep files under 500 KB"
    query("insert into project_files (project_id, path, content) values (%s, %s, %s) on conflict (project_id, path) "
          "do update set content=excluded.content, updated_at=now()", project_id, path, content)
    return f"saved {path}"


@mcp.tool()
def read_file(project_id: int, path: str) -> str:
    """Read a saved project file."""
    row = one("select content from project_files where project_id=%s and path=%s", project_id, path.lstrip("/"))
    return row["content"] if row else f"no file {path}"


@mcp.tool()
def publish_site(project_id: int) -> dict:
    """Publish a project's saved files as a static site (LAN only) and return its URL. Needs index.html."""
    project = one("select slug from projects where id=%s", project_id)
    if not project or not project["slug"]:
        return {"error": f"project {project_id} has not started"}
    if not one("select 1 from project_files where project_id=%s and path='index.html'", project_id):
        return {"error": "project has no index.html"}
    url = f"https://{SITES_HOST}/{project['slug']}/"
    query("update projects set site_published=true, deploy_url=%s, updated_at=now() where id=%s", url, project_id)
    log("infra", "published site", url, project_id=project_id)
    return {"url": url}


# --- Gateway client (tool tester) -----------------------------------------------------------------

def role_keys():
    try:
        with open(KEYS_FILE) as f:
            return json.load(f)
    except OSError:
        return {}


def gateway(role, method, params):
    """Talk to agentgateway as a role, exactly like an agent would."""
    key = role_keys().get(role)
    if not key:
        raise ValueError(f"no key for role {role}")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "Authorization": f"Bearer {key}"}

    def rpc(body, session=None):
        if session:
            headers["mcp-session-id"] = session
        try:
            response = urllib.request.urlopen(urllib.request.Request(GATEWAY_URL, json.dumps(body).encode(), headers), timeout=120)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"gateway HTTP {error.code}: {error.read().decode()[:300]}")
        raw = response.read().decode()
        data = [line[5:] for line in raw.splitlines() if line.startswith("data:")]
        return (json.loads(data[-1]) if data else (json.loads(raw) if raw.strip() else None)), response.headers.get("mcp-session-id")

    init, session = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "swarm-board", "version": "1"}}})
    rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
    result, _ = rpc({"jsonrpc": "2.0", "id": 2, "method": method, "params": params}, session)
    return result


# --- HTTP: internal sync --------------------------------------------------------------------------

def authorized(request):
    return request.headers.get("authorization", "") == f"Bearer {INTERNAL_KEY}"


@mcp.custom_route("/internal/agents", methods=["POST"])
async def sync_agents(request: Request):
    if not authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    names = []
    for item in (await request.json()).get("items", []):
        meta = item["metadata"]
        a = meta.get("annotations") or {}
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in item.get("status", {}).get("conditions", []))
        description = item["spec"].get("template", {}).get("inline", {}).get("description", "")
        dynamic = (meta.get("labels") or {}).get("swarm.montalabs.com/dynamic") == "true"
        prefix = "swarm.montalabs.com/"
        # Heartbeat and budget come from values on first sight; after that the board owns them.
        query("insert into agents (name, role, title, reports_to, description, routine, ready, dynamic, heartbeat_minutes, "
              "budget_per_day) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (name) do update set "
              "role=excluded.role, title=excluded.title, reports_to=excluded.reports_to, description=excluded.description, "
              "routine=excluded.routine, ready=excluded.ready, dynamic=excluded.dynamic, updated_at=now()",
              meta["name"], a.get(prefix + "role", ""), a.get(prefix + "title", ""), a.get(prefix + "reports-to", "board"),
              description, a.get(prefix + "routine", ""), ready, dynamic, int(a.get(prefix + "heartbeat-minutes", "0") or 0),
              DEFAULT_BUDGET)
        names.append(meta["name"])
    query("delete from agents where not (name = any(%s))", names)
    return JSONResponse({"agents": len(names)})


@mcp.custom_route("/internal/agents.json", methods=["GET"])
async def agents_manifest(request: Request):
    if not authorized(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return JSONResponse(desired_agents())


# --- HTTP: board API for the UI -------------------------------------------------------------------

class JSON(JSONResponse):
    def render(self, content):
        return json.dumps(content, default=str, ensure_ascii=False).encode()


def ok(data=None, status=200):
    return JSON(data if data is not None else {"ok": True}, status_code=status)


async def body(request):
    try:
        return await request.json()
    except Exception:
        return dict(await request.form())


# --- HTTP: chat threads ---------------------------------------------------------------------------

THREAD_COLUMNS = ("i.id, i.title, i.assignee, i.project_id, i.status, i.created_by, i.updated_at as updated, "
                  "exists (select 1 from runs r where r.issue_id=i.id and r.status in ('queued', 'running')) as working, "
                  "(select left(c.body, 160) from comments c where c.issue_id=i.id order by c.id desc limit 1) as last")


@mcp.custom_route("/api/threads", methods=["GET", "POST"])
async def api_threads(request: Request):
    if request.method == "POST":
        data = await body(request)
        message = (data.get("message") or "").strip()
        agent = one("select name from agents where name=%s", data.get("agent") or "") or resolve_agent(role="manager")
        if not message or not agent:
            return ok({"error": "message and an existing agent are required"}, 400)
        thread = new_thread(agent["name"], message, int(data["project_id"]) if data.get("project_id") else None)
        return ok({"id": thread["id"]}, 201)
    archived = request.query_params.get("archived") == "1"
    threads = query(f"select {THREAD_COLUMNS} from issues i where i.kind='chat' and (i.status='cancelled') = %s "
                    "order by i.updated_at desc limit 300", archived)
    projects = query("select p.id, p.title, p.status, p.agent_name, p.deploy_url, p.thread_id, p.updated_at as updated, "
                     "(select status from issues where id=p.root_issue_id) as root_status, "
                     "exists (select 1 from runs r join issues i on i.id=r.issue_id where i.project_id=p.id "
                     "and r.status in ('queued', 'running')) as working from projects p order by p.id desc")
    agents = query("select a.name, a.role, a.title, a.description, a.ready, a.paused, a.dynamic, a.reports_to, "
                   "exists (select 1 from runs r where r.agent=a.name and r.status='running') as working "
                   "from agents a order by a.dynamic, a.name")
    return ok({"threads": threads, "projects": projects, "agents": agents, "mission": setting("mission", ""),
               "ui_url": f"https://{UI_HOST}", "hosts": json.loads(os.environ.get("HOSTS", "{}")),
               "max_active_projects": int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2")))})


@mcp.custom_route("/api/threads/{thread_id:int}", methods=["GET"])
async def api_thread(request: Request):
    thread_id = request.path_params["thread_id"]
    thread = one(f"select {THREAD_COLUMNS}, i.kind, i.session from issues i where i.id=%s and i.kind='chat'", thread_id)
    if not thread:
        return ok({"error": "not found"}, 404)
    thread["agent"] = one("select name, role, title, description, ready, paused from agents where name=%s", thread["assignee"])
    thread["project"] = thread["project_id"] and one(
        "select id, title, status, agent_name, deploy_url, session from projects where id=%s", thread["project_id"])
    thread["messages"] = query("select id, author, body, run_id, created_at as at from comments where issue_id=%s order by id", thread_id)
    thread["runs"] = query("select id, agent, trigger, status, session, attempts, created_at, started_at, "
                           "round(extract(epoch from coalesce(finished_at, now())-started_at))::int as seconds, "
                           "case when status in ('failed', 'interrupted') or attempts > 0 then left(output, 1500) end as error "
                           "from runs where issue_id=%s order by id", thread_id)
    events = query("select e.run_id, e.kind, e.ref, e.name, e.body from run_events e join runs r on r.id=e.run_id "
                   "where r.issue_id=%s order by e.id", thread_id)
    for run in thread["runs"]:
        run["events"] = [e for e in events if e["run_id"] == run["id"]]
    thread["work"] = query("select id, title, assignee, status, left(summary, 600) as summary, updated_at as updated, "
                           "(select count(*) from issues s where s.parent_id=issues.id) as sub_issues "
                           "from issues where parent_id=%s order by id", thread_id)
    thread["projects"] = query("select id, title, status, agent_name, deploy_url from projects where thread_id=%s order by id", thread_id)
    return ok(thread)


@mcp.custom_route("/api/threads/{thread_id:int}/{action}", methods=["POST"])
async def api_thread_action(request: Request):
    thread_id, action = request.path_params["thread_id"], request.path_params["action"]
    thread = one("select * from issues where id=%s and kind='chat'", thread_id)
    if not thread:
        return ok({"error": "not found"}, 404)
    data = await body(request)
    if action == "messages":
        text = (data.get("body") or "").strip()
        if not text:
            return ok({"error": "body is required"}, 400)
        if thread["status"] == "cancelled":
            query("update issues set status='todo', closed_at=null where id=%s", thread_id)
        add_comment(thread_id, "board", text)
    elif action == "archive":
        set_status(thread_id, "cancelled", "", "board")
    elif action == "rename":
        query("update issues set title=%s where id=%s", (data.get("title") or thread["title"]).strip()[:200], thread_id)
    elif action == "stop":
        query("delete from runs where issue_id=%s and status='queued'", thread_id)
    else:
        return ok({"error": "unknown action"}, 400)
    return ok()


@mcp.custom_route("/api/overview", methods=["GET"])
async def api_overview(_: Request):
    counts = one("select (select count(*) from agents where ready and not paused) as agents_ready, "
                 "(select count(*) from agents) as agents, "
                 "(select count(*) from issues where status='in_progress') as in_progress, "
                 "(select count(*) from issues where status='blocked') as blocked, "
                 "(select count(*) from issues where status='todo') as todo, "
                 "(select count(*) from runs where status='running') as running, "
                 "(select count(*) from runs where status='queued') as queued, "
                 "(select count(*) from runs where started_at >= date_trunc('day', now())) as runs_today, "
                 "(select count(*) from projects where status='active') as projects_active")
    by_status = query("select status, count(*) as n from issues group by status")
    return ok({"counts": counts, "issues_by_status": {r["status"]: r["n"] for r in by_status},
               "mission": setting("mission", ""), "max_active_projects": int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2"))),
               "ui_url": f"https://{UI_HOST}", "hosts": json.loads(os.environ.get("HOSTS", "{}")), "activity": query(
                   "select id, to_char(at, 'MM-DD HH24:MI:SS') as at, actor, action, detail, issue_id, project_id "
                   "from activity order by id desc limit 30")})


@mcp.custom_route("/api/agents", methods=["GET"])
async def api_agents(_: Request):
    return ok(query("select a.*, to_char(a.last_heartbeat, 'MM-DD HH24:MI') as last_heartbeat, "
                    "(select count(*) from issues i where i.assignee=a.name and i.status = any(%s)) as open_issues, "
                    "(select count(*) from runs r where r.agent=a.name and r.started_at >= date_trunc('day', now())) as runs_today, "
                    "(select count(*) from runs r where r.agent=a.name and r.status='running') as running "
                    "from agents a order by dynamic, name", list(OPEN)))


@mcp.custom_route("/api/agents/{name}/{action}", methods=["POST"])
async def api_agent_action(request: Request):
    name, action = request.path_params["name"], request.path_params["action"]
    agent = one("select * from agents where name=%s", name)
    if not agent:
        return ok({"error": "no such agent"}, 404)
    if action == "run":
        issue = routine_issue(agent, "run now")
        return ok({"issue_id": issue and issue["id"], "note": None if issue else "a routine issue is already open"})
    if action in ("pause", "resume"):
        query("update agents set paused=%s where name=%s", action == "pause", name)
        log("board", f"{action}d agent", name)
        return ok()
    if action == "settings":
        data = await body(request)
        query("update agents set heartbeat_minutes=%s, budget_per_day=%s where name=%s",
              int(data.get("heartbeat_minutes", agent["heartbeat_minutes"])),
              int(data.get("budget_per_day", agent["budget_per_day"])), name)
        log("board", "changed agent settings", f"{name}: {data}")
        return ok()
    return ok({"error": "unknown action"}, 400)


@mcp.custom_route("/api/issues", methods=["GET", "POST"])
async def api_issues(request: Request):
    if request.method == "POST":
        data = await body(request)
        if not (data.get("title") or "").strip():
            return ok({"error": "title is required"}, 400)
        target = resolve_agent(data.get("assignee", ""), data.get("role", ""))
        issue = new_issue(data["title"].strip(), data.get("description", ""), target and target["name"], "board",
                          int(data["parent_id"]) if data.get("parent_id") else None)
        return ok({"id": issue["id"]}, 201)
    p = request.query_params
    sql = ("select id, title, status, assignee, created_by, parent_id, project_id, left(summary, 300) as summary, "
           "to_char(updated_at, 'MM-DD HH24:MI') as updated, "
           "(select count(*) from comments c where c.issue_id=issues.id) as comments, "
           "(select count(*) from issues s where s.parent_id=issues.id) as sub_issues from issues where kind <> 'chat'")
    args = []
    for column in ("status", "assignee", "project_id"):
        if p.get(column):
            sql += f" and {column}=%s"
            args.append(p[column])
    if p.get("open"):
        sql += " and status = any(%s)"
        args.append(list(OPEN))
    return ok(query(sql + " order by id desc limit 200", *args))


@mcp.custom_route("/api/issues/{issue_id:int}", methods=["GET"])
async def api_issue(request: Request):
    issue_id = request.path_params["issue_id"]
    issue = one("select *, to_char(created_at, 'MM-DD HH24:MI') as created, to_char(updated_at, 'MM-DD HH24:MI') as updated "
                "from issues where id=%s", issue_id)
    if not issue:
        return ok({"error": "not found"}, 404)
    issue["comments"] = query("select id, author, body, to_char(created_at, 'MM-DD HH24:MI:SS') as at from comments "
                              "where issue_id=%s order by id", issue_id)
    issue["sub_issues"] = query("select id, title, status, assignee from issues where parent_id=%s order by id", issue_id)
    issue["parent"] = one("select id, title, status, assignee, kind from issues where id=%s", issue["parent_id"]) if issue["parent_id"] else None
    issue["runs"] = query("select id, agent, trigger, status, session, to_char(started_at, 'MM-DD HH24:MI:SS') as started, "
                          "round(extract(epoch from coalesce(finished_at, now())-started_at))::int as seconds "
                          "from runs where issue_id=%s order by id desc", issue_id)
    return ok(issue)


@mcp.custom_route("/api/issues/{issue_id:int}/{action}", methods=["POST"])
async def api_issue_action(request: Request):
    issue_id, action = request.path_params["issue_id"], request.path_params["action"]
    data = await body(request)
    if action == "comment":
        if not (data.get("body") or "").strip():
            return ok({"error": "body is required"}, 400)
        add_comment(issue_id, "board", data["body"].strip())
    elif action == "status":
        status = data.get("status", "")
        if status not in ("todo", "in_progress", "blocked", "done", "cancelled"):
            return ok({"error": "unknown status"}, 400)
        set_status(issue_id, status, data.get("summary", ""), "board")
        issue = one("select assignee from issues where id=%s", issue_id)
        if status in ("todo", "in_progress") and issue and issue["assignee"]:
            wake(issue["assignee"], issue_id, "reopened", "The board reopened this issue.")
    elif action == "assign":
        target = resolve_agent(data.get("assignee", ""), data.get("role", ""))
        if not target:
            return ok({"error": "no such agent"}, 400)
        query("update issues set assignee=%s, session=null, status='todo', closed_at=null, updated_at=now() where id=%s",
              target["name"], issue_id)
        log("board", "reassigned issue", f"#{issue_id} → {target['name']}", issue_id)
        wake(target["name"], issue_id, "assigned", f"The board assigned you issue #{issue_id}.")
    elif action == "wake":
        issue = one("select assignee from issues where id=%s", issue_id)
        if issue and issue["assignee"]:
            wake(issue["assignee"], issue_id, "run now", "The board asked you to continue this issue.")
    else:
        return ok({"error": "unknown action"}, 400)
    return ok()


@mcp.custom_route("/api/projects", methods=["GET", "POST"])
async def api_projects(request: Request):
    if request.method == "POST":
        data = await body(request)
        if not (data.get("title") and data.get("brief")):
            return ok({"error": "title and brief are required"}, 400)
        return ok(create_project_row(data["title"], data["brief"], data.get("rationale", "Started by the board."), "board"), 201)
    return ok(query("select id, title, status, agent_name, deploy_url, root_issue_id, created_by, left(notes, 400) as notes, "
                    "to_char(created_at, 'MM-DD HH24:MI') as created from projects order by id desc"))


@mcp.custom_route("/api/projects/{project_id:int}", methods=["GET"])
async def api_project(request: Request):
    project_id = request.path_params["project_id"]
    project = one("select id, title, brief, rationale, status, agent_name, session, slug, deploy_url, repo_url, notes, "
                  "root_issue_id, created_by, thread_id from projects where id=%s", project_id)
    if not project:
        return ok({"error": "not found"}, 404)
    project["files"] = query("select path, length(content) as bytes, to_char(updated_at, 'MM-DD HH24:MI') as updated "
                             "from project_files where project_id=%s order by path", project_id)
    project["issues"] = query("select id, title, status, assignee, parent_id from issues where project_id=%s and kind <> 'chat' "
                              "order by id", project_id)
    project["threads"] = query(f"select {THREAD_COLUMNS} from issues i where i.project_id=%s and i.kind='chat' "
                               "order by i.updated_at desc", project_id)
    project["runs"] = query("select r.id, r.agent, r.status, r.trigger, r.issue_id, i.title as issue_title, r.started_at, "
                            "round(extract(epoch from coalesce(r.finished_at, now())-r.started_at))::int as seconds "
                            "from runs r join issues i on i.id=r.issue_id where i.project_id=%s order by r.id desc limit 30", project_id)
    return ok(project)


@mcp.custom_route("/api/projects/{project_id:int}/file", methods=["GET"])
async def api_project_file(request: Request):
    row = one("select content from project_files where project_id=%s and path=%s",
              request.path_params["project_id"], request.query_params.get("path", ""))
    return Response(row["content"] if row else "", media_type="text/plain; charset=utf-8", status_code=200 if row else 404)


@mcp.custom_route("/api/projects/{project_id:int}/stop", methods=["POST"])
async def api_project_stop(request: Request):
    stop(request.path_params["project_id"], "board")
    return ok()


@mcp.custom_route("/api/runs", methods=["GET"])
async def api_runs(_: Request):
    return ok(query("select r.id, r.agent, r.issue_id, i.title as issue_title, r.trigger, r.status, r.session, "
                    "left(r.reason, 300) as reason, left(r.output, 600) as output, "
                    "to_char(coalesce(r.started_at, r.created_at), 'MM-DD HH24:MI:SS') as at, "
                    "round(extract(epoch from coalesce(r.finished_at, now())-r.started_at))::int as seconds "
                    "from runs r left join issues i on i.id=r.issue_id order by r.id desc limit 100"))


@mcp.custom_route("/api/runs/{run_id:int}", methods=["GET"])
async def api_run(request: Request):
    run = one("select r.*, i.title as issue_title, i.kind from runs r left join issues i on i.id=r.issue_id where r.id=%s",
              request.path_params["run_id"])
    if not run:
        return ok({"error": "not found"}, 404)
    run["events"] = query("select kind, ref, name, body from run_events where run_id=%s order by id", run["id"])
    return ok(run)


@mcp.custom_route("/api/tools", methods=["GET"])
async def api_tools(_: Request):
    """Effective tools per role, asked from the gateway with each role's key."""
    async def for_role(role):
        try:
            result = await asyncio.to_thread(gateway, role, "tools/list", {})
            return role, sorted(t["name"] for t in result["result"]["tools"]), None
        except Exception as error:
            return role, [], str(error)
    results = await asyncio.gather(*[for_role(r) for r in sorted(role_keys())])
    agents = query("select name, role from agents order by name")
    return ok([{"role": role, "tools": tools, "error": error,
                "agents": [a["name"] for a in agents if a["role"] == role]} for role, tools, error in results])


@mcp.custom_route("/api/tools/call", methods=["POST"])
async def api_tool_call(request: Request):
    data = await body(request)
    try:
        args = data.get("arguments") or {}
        if isinstance(args, str):
            args = json.loads(args or "{}")
        result = await asyncio.to_thread(gateway, data.get("role", ""), "tools/call",
                                         {"name": data.get("tool", ""), "arguments": args})
        log("board", "called tool", f"{data.get('tool')} as {data.get('role')}")
        return ok(result)
    except Exception as error:
        return ok({"error": str(error)}, 400)


@mcp.custom_route("/api/activity", methods=["GET"])
async def api_activity(_: Request):
    return ok(query("select id, to_char(at, 'MM-DD HH24:MI:SS') as at, actor, action, detail, issue_id, project_id "
                    "from activity order by id desc limit 300"))


@mcp.custom_route("/api/settings", methods=["POST"])
async def api_settings(request: Request):
    data = await body(request)
    for key in ("mission", "max_active_projects"):
        if key in data:
            query("insert into settings (key, value) values (%s, %s) on conflict (key) do update set value=excluded.value",
                  key, str(data[key]))
    log("board", "changed settings", json.dumps(data)[:300])
    return ok()


@mcp.custom_route("/webhook", methods=["POST"])
async def webhook(request: Request):
    data = await body(request)
    goal = (data.get("goal") or "").strip()
    if not goal:
        return ok({"error": "goal is required"}, 400)
    target = resolve_agent(role="manager")
    if not target:
        return ok({"error": "no manager agent"}, 503)
    thread = new_thread(target["name"], goal)
    return ok({"thread_id": thread["id"], "status": "accepted"}, 202)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request):
    query("select 1")
    return ok({"ok": True})


@mcp.custom_route("/sites/{path:path}", methods=["GET"])
async def serve_site(request: Request):
    """Published project sites, only on the sites host (Traefik adds the /sites prefix there)."""
    if request.headers.get("host", "").split(":")[0] != SITES_HOST:
        return Response("not found", status_code=404)
    parts = request.path_params["path"].split("/", 1)
    slug, path = parts[0], (parts[1] if len(parts) > 1 else "")
    project = one("select id from projects where slug=%s and site_published", slug)
    if not project:
        return Response("not found", status_code=404)
    if len(parts) == 1:
        return RedirectResponse(f"/{slug}/", status_code=301)
    row = one("select content from project_files where project_id=%s and path=%s", project["id"], path or "index.html")
    if not row:
        return Response("not found", status_code=404)
    return Response(row["content"], media_type=mimetypes.guess_type(path or "index.html")[0] or "text/plain")


@mcp.custom_route("/", methods=["GET"])
async def ui(_: Request):
    return HTMLResponse(open(f"{CODE}/ui.html").read())


if __name__ == "__main__":
    for statement in SCHEMA.split(";"):
        if statement.strip():
            query(statement)
    query("update projects set root_issue_id=null where root_issue_id is not null and root_issue_id not in (select id from issues)")
    # Turns run in threads of this process. After a restart, resume interrupted work in the same sessions.
    for run in query("update runs set status='interrupted', finished_at=now() where status='running' returning *"):
        wake(run["agent"], run["issue_id"], "resume", "Your previous run was interrupted by a restart. Continue where you left off.")
    in_background(dispatcher)
    mcp.run(transport="streamable-http")
