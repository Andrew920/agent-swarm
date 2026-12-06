"""Swarm board: a Paperclip-style company of kagent agents running in Agent Substrate sandboxes.

Work is tasks: a goal owned by one agent, shown as a thread. The board starts a task by messaging the
master manager; managers (one per project) and specialists take sub-tasks. A task stays open until its
owner completes it, and its owner wakes on events: board messages, sub-tasks finishing or blocking,
scheduled checks, external events, heartbeats and Run now. (Tasks are stored in the issues table.) An agent wakes (one run = one turn in its kagent session)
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
import voice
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
alter table comments add column if not exists run_id int;
alter table issues add column if not exists goal text not null default '';
alter table issues add column if not exists next_wake_at timestamptz;
alter table issues add column if not exists wake_note text;
alter table projects add column if not exists goal text;
alter table projects add column if not exists parent_task_id int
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


# --- Tasks ----------------------------------------------------------------------------------------
# A task is a goal owned by one agent, open until its owner completes it. Its comments are the
# timeline: the board's messages, the owner's reply after every turn, progress notes and system events
# (sub-tasks created, finished or blocked; scheduled checks; external events).

def resolve_agent(assignee="", role=""):
    if assignee:
        return one("select name from agents where name=%s", assignee)
    if role:
        return one("select name from agents where role=%s order by ready desc, paused, dynamic, name", role)
    return None


def who(author):
    return "The board" if author == "board" else author


def new_task(title, goal="", description="", assignee=None, created_by="board", parent_id=None, project_id=None):
    if parent_id and not project_id:
        parent = one("select project_id from issues where id=%s", parent_id)
        project_id = parent and parent["project_id"]
    task = one("insert into issues (title, goal, description, assignee, created_by, parent_id, project_id) "
               "values (%s, %s, %s, %s, %s, %s, %s) returning *", title, goal, description, assignee, created_by,
               parent_id, project_id)
    log(created_by, "created task", f"#{task['id']} {title} → {assignee or 'unassigned'}", task["id"], project_id)
    if parent_id:
        add_comment(parent_id, "system", f"Created sub-task #{task['id']} \"{title}\" for {assignee or 'nobody'}.",
                    wake_assignee=False)
    if assignee:
        wake(assignee, task["id"], "assigned",
             f"{who(created_by)} assigned you this task." + (f"\n\n{description[:6000]}" if description else ""))
    return task


def board_task(agent, message, parent_id=None, goal="", title=""):
    """A task started by the board: the first message is the brief. Without a goal (typed tasks), the owner's first
    job is to set one; voice intake hands over a finished spec with the goal already set."""
    if not title:
        title = re.sub(r"\s+", " ", message).strip()
        title = title if len(title) <= 70 else title[:67].rsplit(" ", 1)[0] + "…"
    project = one("select id from projects where agent_name=%s and status='active'", agent)
    task = one("insert into issues (title, goal, description, assignee, created_by, parent_id, project_id) "
               "values (%s, %s, %s, %s, 'board', %s, %s) returning *", title[:200] or "New task", goal or "", message, agent,
               parent_id, project and project["id"])
    log("board", "started task", f"#{task['id']} with {agent}: {title}", task["id"], task["project_id"])
    add_comment(task["id"], "board", message)
    return task


def add_comment(task_id, author, body, wake_assignee=True, run_id=None):
    task = one("select * from issues where id=%s", task_id)
    if not task:
        return None
    query("insert into comments (issue_id, author, body, run_id) values (%s, %s, %s, %s)", task_id, author, body, run_id)
    query("update issues set updated_at=now() where id=%s", task_id)
    if not run_id and author not in ("board", "system"):
        log(author, "commented", f"#{task_id}: {body[:200]}", task_id, task["project_id"])
    if not (wake_assignee and task["assignee"] and author != task["assignee"]):
        return task
    if author == "board" and task["status"] != "in_progress":
        # A message from the board reopens a finished, cancelled or waiting task.
        query("update issues set status='in_progress', closed_at=null where id=%s", task_id)
    elif task["status"] in CLOSED:
        return task
    wake(task["assignee"], task_id, "message" if author == "board" else "event", f"{who(author)}: {body[:12000]}")
    return task


def set_status(task_id, status, summary, author, note=True):
    task = one("select * from issues where id=%s", task_id)
    if not task or task["status"] == status:
        return task
    closed = status in CLOSED
    query("update issues set status=%s, summary=coalesce(nullif(%s, ''), summary), updated_at=now(), "
          "closed_at=case when %s then now() else null end, next_wake_at=case when %s then null else next_wake_at end "
          "where id=%s", status, summary, closed, closed, task_id)
    log(author, f"marked {status}", f"#{task_id} {task['title']}: {summary[:300]}", task_id, task["project_id"])
    if summary and note:
        label = status.replace("_", " ")
        body = (f"The board set this task to {label}." if author == "board" else f"**{label.capitalize()}.** {summary}")
        query("insert into comments (issue_id, author, body) values (%s, %s, %s)", task_id,
              "system" if author == "board" else author, body)
    if closed:
        query("delete from runs where issue_id=%s and status='queued'", task_id)
    if task["parent_id"] and status in ("done", "cancelled", "blocked"):
        state = "blocked and needs input" if status == "blocked" else status
        add_comment(task["parent_id"], "system",
                    f"Sub-task #{task_id} \"{task['title']}\" ({task['assignee']}) is {state}: {summary[:2000]}")
    project = one("select * from projects where root_issue_id=%s", task_id)
    if project and project["status"] == "active" and closed:
        query("update projects set status=%s, updated_at=now() where id=%s",
              "done" if status == "done" else "cancelled", project["id"])
        log("system", f"project {status}", project["title"], project_id=project["id"])
    return task


def open_children(task_id):
    return query("select id from issues where parent_id=%s and status = any(%s)", task_id, list(OPEN))


# --- Runs -----------------------------------------------------------------------------------------

def wake(agent, task_id, trigger, reason):
    """Queue a turn for an agent on a task; repeated wakes before it starts merge into one run."""
    queued = one("select id from runs where agent=%s and issue_id is not distinct from %s and status='queued'",
                 agent, task_id)
    if queued:
        query("update runs set reason=reason || E'\\n\\n' || %s where id=%s", reason, queued["id"])
    else:
        query("insert into runs (agent, issue_id, trigger, reason) values (%s, %s, %s, %s)", agent, task_id, trigger, reason)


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


def session_for(run, task):
    """A manager keeps one session for its whole project; other agents keep one session per task."""
    if task["project_id"]:
        project = one("select * from projects where id=%s", task["project_id"])
        if project and project["agent_name"] == run["agent"]:
            if not project["session"]:
                project["session"] = new_session(run["agent"])
                query("update projects set session=%s where id=%s", project["session"], project["id"])
            return project["session"]
    if task["session"] and task["assignee"] == run["agent"]:
        return task["session"]
    session = new_session(run["agent"])
    if task["assignee"] == run["agent"]:
        query("update issues set session=%s where id=%s", session, task["id"])
    return session


def turn_message(run, task, agent):
    lines = [f"You are {agent['name']} ({agent['title'] or agent['role']}).",
             f"Company mission: {setting('mission', 'not set')}", "",
             f"Your task #{task['id']}: {task['title']}",
             "Goal: " + (task["goal"] or "not set yet. First set a clear, checkable goal (and a short title) with "
                         "update_task, based on the brief and the board's messages.")]
    if task["parent_id"]:
        parent = one("select id, title, assignee from issues where id=%s", task["parent_id"])
        lines.append(f"Part of task #{parent['id']} \"{parent['title']}\" owned by {parent['assignee']}.")
    if task["project_id"]:
        project = one("select id, title, status from projects where id=%s", task["project_id"])
        lines.append(f"Project #{project['id']} \"{project['title']}\" ({project['status']}).")
    children = query("select id, title, assignee, status from issues where parent_id=%s order by id", task["id"])
    if children:
        lines.append("Sub-tasks: " + "; ".join(f"#{c['id']} {c['title']} → {c['assignee']}: {c['status']}" for c in children))
    if task["next_wake_at"]:
        lines.append(f"Next scheduled check: {task['next_wake_at']:%Y-%m-%d %H:%M} UTC ({task['wake_note'] or ''}).")
    lines += ["", f"Why you are awake ({run['trigger']}):", run["reason"], "",
              "Make progress toward the goal now, then end the turn in exactly one of these states: goal achieved → "
              "complete_task; waiting on others → open sub-tasks; waiting on time or an outside change → schedule_check; "
              "need a decision or information from the board → ask in your reply (the task then shows Needs you). "
              "Your final message is posted to the task's timeline: tell the board what you did and what happens next."]
    return "\n".join(lines)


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
    task = one("select * from issues where id=%s", run["issue_id"])
    agent = one("select * from agents where name=%s", run["agent"])
    owner = task["assignee"] == run["agent"]
    try:
        session = session_for(run, task)
        query("update runs set session=%s where id=%s", session, run_id)
        if owner and task["status"] in ("todo", "blocked"):
            query("update issues set status='in_progress', updated_at=now() where id=%s", task["id"])
        task = one("select * from issues where id=%s", task["id"])
        texts = stream_turn(run_id, session, turn_message(run, task, agent)).texts()
        reply = texts[-1] if texts else ""
        query("update runs set status='done', output=%s, finished_at=now() where id=%s", reply[-8000:], run_id)
        if reply:
            add_comment(task["id"], run["agent"], reply, wake_assignee=False, run_id=run_id)
        task = one("select * from issues where id=%s", task["id"])
        idle = (owner and task["status"] in ("todo", "in_progress") and not open_children(task["id"])
                and not task["next_wake_at"] and not one("select 1 from runs where issue_id=%s and status='queued'", task["id"]))
        if idle:
            # Nothing completes, delegates or schedules this task: it is waiting for its owner's owner.
            set_status(task["id"], "blocked", reply[-2000:] or "(no reply)", run["agent"], note=False)
    except Exception as error:
        if retry_later(run, str(error), key):
            return
        query("update runs set status='failed', output=%s, finished_at=now() where id=%s", str(error)[-8000:], run_id)
        log(run["agent"], "run failed", str(error)[:300], task["id"], task["project_id"])
        add_comment(task["id"], "system", f"{run['agent']}'s turn failed: {str(error)[-1500:]}", wake_assignee=False, run_id=run_id)
        set_status(task["id"], "blocked", f"turn failed: {str(error)[-300:]}", "system", note=False)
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
            scheduled_checks()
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


def scheduled_checks():
    for task in query("select id, wake_note from issues where next_wake_at <= now() and status = any(%s) "
                      "and assignee is not null", list(OPEN)):
        query("update issues set next_wake_at=null where id=%s", task["id"])
        add_comment(task["id"], "system", f"Scheduled check: {task['wake_note'] or 'continue'}")


def routine_issue(agent, trigger):
    """Heartbeats and Run now create a routine task, unless the last one is still open."""
    if one("select 1 from issues where assignee=%s and created_by in ('heartbeat', 'run now') and status = any(%s)",
           agent["name"], ["todo", "in_progress"]):
        return None
    routine = agent["routine"] or ("Check your open tasks with list_tasks(assignee=<your name>) and move the most "
                                   "important one forward, then complete this task with what you did.")
    return new_task(f"{agent['title'] or agent['name']}: routine check", routine, routine, agent["name"], trigger)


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
        log("system", "hired manager", f"{agent} for {project['title']}", project_id=project["id"])
        # The task that asked for the project is its parent, so its owner hears when the project ends.
        parent = project["parent_task_id"]
        parent = parent if parent and one("select 1 from issues where id=%s", parent) else None
        task = new_task(project["title"], project["goal"] or "", project["brief"], agent,
                        project["created_by"] or "board", parent, project["id"])
        query("update projects set root_issue_id=%s where id=%s", task["id"], project["id"])


PROJECT_PROMPT = """You are the manager of project #{id}: "{title}". You own the project and every task
assigned to you, from plan to launch, and you keep going until each task's goal is met.
Brief: {brief}

How you work:
- Plan the work as sub-tasks with clear goals and give each to the right agent with create_task(parent_id=
  <your task>): specialists by role (tester, infra, marketing, scout, ops) or other managers (role
  "project") when another project owns that part. Do quick work yourself.
- For a web product, the default path: build a small, genuinely useful MVP as a static web app (index.html
  plus optional CSS/JS, no build step, backend or paid APIs) with save_file and review it; infra deploys it;
  the tester checks the live URL; marketing drafts the launch. Fix and redeploy when tests fail.
- Keep update_project notes current (status, URLs, what is next). When the goal is met, complete_task with
  what was delivered, the URLs and the outcome.
"""


def desired_agents():
    items = []
    for project in query("select * from projects where status='active' and agent_name is not null order by id"):
        items.append({
            "apiVersion": "api.kagent.dev/v1alpha3", "kind": "Agent",
            "metadata": {"name": project["agent_name"], "namespace": "kagent",
                         "labels": {"swarm.montalabs.com/dynamic": "true"},
                         "annotations": {"swarm.montalabs.com/role": "project",
                                         "swarm.montalabs.com/title": f"Manager · {project['title']}"[:60],
                                         "swarm.montalabs.com/reports-to": "manager",
                                         "swarm.montalabs.com/project-id": str(project["id"])}},
            "spec": {"harnessRef": {"name": "codex-default"}, "template": {"inline": {
                "description": f"Manages project #{project['id']} {project['title']}",
                "modelConfig": {"name": "default-model-config"},
                "systemPrompt": PROJECT_PROMPT.format(**project) + "\n" + MANUAL,
                "tools": [{"mcp": {"server": {"kind": "RemoteMCPServer", "name": "tools-project"}}}],
            }}},
        })
    return {"apiVersion": "v1", "kind": "List", "items": items}


def create_project_row(title, brief, rationale, author, goal="", parent_task_id=None):
    project = one("insert into projects (title, brief, goal, rationale, created_by, parent_task_id) "
                  "values (%s, %s, %s, %s, %s, %s) returning id, status", title, brief, goal, rationale, author,
                  parent_task_id or None)
    log(author, "created project", f"#{project['id']} {title}", parent_task_id or None, project["id"])
    if parent_task_id:
        add_comment(parent_task_id, "system", f"Started project #{project['id']} \"{title}\"; its manager is "
                    f"project-{project['id']}.", wake_assignee=False)
    return project


def stop(project_id, actor):
    query("update projects set status='stopped', updated_at=now() where id=%s and status in ('queued', 'active')", project_id)
    for issue in query("select id from issues where project_id=%s and status = any(%s)", project_id, list(OPEN)):
        set_status(issue["id"], "cancelled", "Project stopped by the board.", actor)
    log(actor, "stopped project", f"#{project_id}", project_id=project_id)


# --- MCP tools (reached through agentgateway) -----------------------------------------------------

mcp = FastMCP("swarm-board", stateless_http=True, json_response=True, host="0.0.0.0", port=8000,
              transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


def owns(task_id, author):
    """The owner's own status change needs no timeline note: its reply follows at the end of the turn."""
    return bool(one("select 1 from issues where id=%s and assignee=%s", task_id, author))


@mcp.tool()
def list_agents(role: str = "") -> list[dict]:
    """The org: every agent's name, role, title, manager, whether it is ready or paused, and open tasks.
    Role "manager" is the master manager, role "project" are project managers, the rest are specialists."""
    rows = query("select name, role, title, reports_to, description, ready, paused, "
                 "(select count(*) from issues i where i.assignee=a.name and i.status = any(%s)) as open_tasks "
                 "from agents a order by dynamic, name", list(OPEN))
    return [r for r in rows if not role or r["role"] == role]


@mcp.tool()
def list_tasks(assignee: str = "", status: str = "", project_id: int = 0, parent_id: int = 0) -> list[dict]:
    """List tasks (latest 50), optionally filtered by assignee, status, project or parent task."""
    sql = ("select id, title, goal, status, assignee, created_by, parent_id, project_id, left(summary, 300) as summary, "
           "round(extract(epoch from now()-updated_at)/60)::int as minutes_since_update from issues where true")
    args = []
    for column, value in (("assignee", assignee), ("status", status), ("project_id", project_id), ("parent_id", parent_id)):
        if value:
            sql += f" and {column}=%s"
            args.append(value)
    return query(sql + " order by id desc limit 50", *args)


@mcp.tool()
def get_task(task_id: int) -> dict:
    """Read a task: goal, brief, status, its latest timeline entries and its sub-tasks."""
    task = one("select id, title, goal, description as brief, status, assignee, created_by, parent_id, project_id, summary, "
               "next_wake_at, wake_note from issues where id=%s", task_id)
    if not task:
        return {"error": f"task {task_id} not found"}
    task["timeline"] = list(reversed(query("select author, left(body, 3000) as body, to_char(created_at, 'MM-DD HH24:MI') as at "
                                           "from comments where issue_id=%s order by id desc limit 30", task_id)))
    task["sub_tasks"] = query("select id, title, assignee, status, left(summary, 500) as summary from issues "
                              "where parent_id=%s order by id", task_id)
    return task


@mcp.tool()
def create_task(title: str, goal: str, author: str, assignee: str = "", role: str = "", parent_id: int = 0,
                description: str = "") -> dict:
    """Give a task to an agent (by name, or any agent with a role). The goal says what done looks like.
    Set parent_id to your own task to delegate: you are woken when it is done or blocked. The assignee
    is woken immediately and works on it until it completes it."""
    target = resolve_agent(assignee, role)
    if (assignee or role) and not target:
        roles = sorted({r["role"] for r in query("select role from agents")})
        return {"error": f"no agent {assignee or role!r}; roles: {', '.join(roles)}"}
    if parent_id:
        parent = one("select created_by, assignee from issues where id=%s", parent_id)
        if parent and target and parent["created_by"] == target["name"]:
            return {"error": "do not delegate a task back to the agent that gave it to you"}
    task = new_task(title, goal, description, target and target["name"], author, parent_id or None)
    return {"id": task["id"], "assignee": task["assignee"], "status": task["status"]}


@mcp.tool()
def comment(task_id: int, body: str, author: str) -> str:
    """Add a progress note, question or evidence to a task's timeline. Its owner is woken if that is someone else."""
    return f"commented on #{task_id}" if add_comment(task_id, author, body) else f"task {task_id} not found"


@mcp.tool()
def update_task(task_id: int, author: str, status: str = "", summary: str = "", title: str = "", goal: str = "") -> str:
    """Change a task's title or goal, or its status (in_progress, blocked, cancelled, done) with a summary.
    The parent task's owner is told when it becomes done, blocked or cancelled."""
    if not one("select 1 from issues where id=%s", task_id):
        return f"task {task_id} not found"
    if title or goal:
        query("update issues set title=coalesce(nullif(%s, ''), title), goal=coalesce(nullif(%s, ''), goal), "
              "updated_at=now() where id=%s", title.strip()[:200], goal.strip(), task_id)
        if goal:
            add_comment(task_id, "system", f"Goal set by {author}: {goal.strip()}", wake_assignee=False)
    if status:
        if status not in ("in_progress", "blocked", "done", "cancelled"):
            return "status must be in_progress, blocked, done or cancelled"
        set_status(task_id, status, summary, author, note=not owns(task_id, author))
    return f"task {task_id} updated"


@mcp.tool()
def complete_task(task_id: int, result: str, author: str) -> str:
    """Mark your task done because its goal is met. The result says what was delivered, with evidence and URLs."""
    set_status(task_id, "done", result, author, note=not owns(task_id, author))
    return f"task {task_id} done"


@mcp.tool()
def schedule_check(task_id: int, minutes: int, note: str, author: str) -> str:
    """Wake yourself on this task after some minutes (1 to 10080), for work that waits on time or an outside change
    (a deploy, a campaign, a site to watch). The note is what to check then."""
    minutes = max(1, min(int(minutes), 10080))
    query("update issues set next_wake_at=now() + make_interval(mins => %s), wake_note=%s, "
          "status=case when status='blocked' then 'in_progress' else status end where id=%s", minutes, note[:500], task_id)
    add_comment(task_id, "system", f"{author} scheduled a check in {minutes} min: {note[:500]}", wake_assignee=False)
    return f"check scheduled in {minutes} minutes"


@mcp.tool()
def list_projects(status: str = "") -> list[dict]:
    """List projects and their managers (or one status: queued, active, done, cancelled, stopped)."""
    sql = "select id, title, status, agent_name as manager, left(brief, 300) as brief, deploy_url from projects"
    return query(sql + " where status=%s order by id desc", status) if status else query(sql + " order by id desc limit 50")


@mcp.tool()
def create_project(title: str, brief: str, goal: str, author: str, parent_task_id: int = 0, rationale: str = "") -> dict:
    """Start a project for a large goal: a manager agent is hired for it (ready in a few minutes) and owns the goal,
    delegating parts to specialists and other managers. It waits in a queue while the maximum number of projects is
    active. The brief says who it is for, the problem and the scope. Set parent_task_id to your task to be woken
    when the project's goal is met or blocked."""
    project = create_project_row(title, brief, rationale, author, goal, parent_task_id)
    limit = int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2")))
    active = one("select count(*) as n from projects where status='active'")["n"]
    return {**project, "manager": f"project-{project['id']}",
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


# --- HTTP: tasks --------------------------------------------------------------------------------

TASK_COLUMNS = ("i.id, i.title, i.goal, i.assignee, i.project_id, i.parent_id, i.status, i.created_by, "
                "i.created_at, i.updated_at as updated, i.next_wake_at, i.wake_note, i.summary, "
                "exists (select 1 from runs r where r.issue_id=i.id and r.status='running') as working, "
                "exists (select 1 from runs r where r.issue_id=i.id and r.status='queued') as queued, "
                "(select count(*) from issues c where c.parent_id=i.id and c.status = any(%s)) as open_children")


@mcp.custom_route("/api/tasks", methods=["GET", "POST"])
async def api_tasks(request: Request):
    if request.method == "POST":
        data = await body(request)
        message = (data.get("message") or "").strip()
        agent = one("select name from agents where name=%s", data.get("agent") or "") or resolve_agent(role="manager")
        if not message or not agent:
            return ok({"error": "message and an existing agent are required"}, 400)
        task = board_task(agent["name"], message, int(data["parent_id"]) if data.get("parent_id") else None,
                          (data.get("goal") or "").strip(), (data.get("title") or "").strip())
        return ok({"id": task["id"]}, 201)
    tasks = query(f"select {TASK_COLUMNS} from issues i where i.status <> 'cancelled' or i.updated_at > now() - interval '2 days' "
                  "order by i.updated_at desc limit 600", list(OPEN))
    projects = query("select p.id, p.title, p.status, p.agent_name, p.deploy_url, p.root_issue_id, p.updated_at as updated, "
                     "exists (select 1 from runs r join issues i on i.id=r.issue_id where i.project_id=p.id "
                     "and r.status='running') as working from projects p order by p.id desc")
    agents = query("select a.name, a.role, a.title, a.description, a.ready, a.paused, a.dynamic, a.reports_to, "
                   "exists (select 1 from runs r where r.agent=a.name and r.status='running') as working "
                   "from agents a order by a.dynamic, a.name")
    return ok({"tasks": tasks, "projects": projects, "agents": agents, "mission": setting("mission", ""),
               "ui_url": f"https://{UI_HOST}", "hosts": json.loads(os.environ.get("HOSTS", "{}")),
               "max_active_projects": int(setting("max_active_projects", os.environ.get("MAX_ACTIVE_PROJECTS", "2")))})


@mcp.custom_route("/api/tasks/{task_id:int}", methods=["GET"])
async def api_task(request: Request):
    task_id = request.path_params["task_id"]
    task = one(f"select {TASK_COLUMNS}, i.description, i.session from issues i where i.id=%s", list(OPEN), task_id)
    if not task:
        return ok({"error": "not found"}, 404)
    task["agent"] = one("select name, role, title, description, ready, paused, dynamic from agents where name=%s", task["assignee"])
    task["project"] = task["project_id"] and one(
        "select id, title, status, agent_name, deploy_url, session from projects where id=%s", task["project_id"])
    chain, parent_id = [], task["parent_id"]
    while parent_id and len(chain) < 10:
        parent = one("select id, title, assignee, status, parent_id from issues where id=%s", parent_id)
        if not parent:
            break
        chain.insert(0, parent)
        parent_id = parent["parent_id"]
    task["ancestors"] = chain
    task["messages"] = query("select id, author, body, run_id, created_at as at from comments where issue_id=%s order by id", task_id)
    task["runs"] = query("select id, agent, trigger, status, session, attempts, created_at, started_at, "
                         "round(extract(epoch from coalesce(finished_at, now())-started_at))::int as seconds, "
                         "case when status in ('failed', 'interrupted') or attempts > 0 then left(output, 1500) end as error "
                         "from runs where issue_id=%s order by id", task_id)
    events = query("select e.run_id, e.kind, e.ref, e.name, e.body from run_events e join runs r on r.id=e.run_id "
                   "where r.issue_id=%s order by e.id", task_id)
    for run in task["runs"]:
        run["events"] = [e for e in events if e["run_id"] == run["id"]]
    task["children"] = query(f"select {TASK_COLUMNS} from issues i where i.parent_id=%s order by i.id", list(OPEN), task_id)
    task["projects"] = query("select id, title, status, agent_name, deploy_url from projects where parent_task_id=%s order by id", task_id)
    return ok(task)


@mcp.custom_route("/api/tasks/{task_id:int}/{action}", methods=["POST"])
async def api_task_action(request: Request):
    task_id, action = request.path_params["task_id"], request.path_params["action"]
    task = one("select * from issues where id=%s", task_id)
    if not task:
        return ok({"error": "not found"}, 404)
    data = await body(request)
    if action == "messages":
        text = (data.get("body") or "").strip()
        if not text:
            return ok({"error": "body is required"}, 400)
        add_comment(task_id, "board", text)
    elif action == "events":
        # External events (CI, monitors, other systems) wake the owner like any other event.
        text = (data.get("text") or "").strip()
        if not text:
            return ok({"error": "text is required"}, 400)
        add_comment(task_id, "system", f"Event from {data.get('source') or 'outside'}: {text[:8000]}")
    elif action == "status":
        status = data.get("status", "")
        if status not in ("in_progress", "done", "cancelled"):
            return ok({"error": "status must be in_progress, done or cancelled"}, 400)
        set_status(task_id, status, data.get("summary", "") or ("Reopened by the board." if status == "in_progress" else
                                                                f"Marked {status} by the board."), "board")
        if status == "in_progress" and task["assignee"]:
            wake(task["assignee"], task_id, "reopened", "The board reopened this task.")
    elif action == "goal":
        query("update issues set goal=%s, updated_at=now() where id=%s", (data.get("goal") or "").strip(), task_id)
        add_comment(task_id, "board", f"Goal changed to: {(data.get('goal') or '').strip()}")
    elif action == "rename":
        query("update issues set title=%s where id=%s", (data.get("title") or task["title"]).strip()[:200], task_id)
    elif action == "wake":
        if task["assignee"]:
            wake(task["assignee"], task_id, "run now", "The board asked you to continue this task now.")
    else:
        return ok({"error": "unknown action"}, 400)
    return ok()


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
        task = routine_issue(agent, "run now")
        return ok({"task_id": task and task["id"], "note": None if task else "a routine task is already open"})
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


@mcp.custom_route("/api/projects", methods=["GET", "POST"])
async def api_projects(request: Request):
    if request.method == "POST":
        data = await body(request)
        if not (data.get("title") and data.get("brief")):
            return ok({"error": "title and brief are required"}, 400)
        return ok(create_project_row(data["title"], data["brief"], data.get("rationale", "Started by the board."), "board",
                                     data.get("goal", "")), 201)
    return ok(query("select id, title, status, agent_name, deploy_url, root_issue_id, created_by, left(notes, 400) as notes, "
                    "to_char(created_at, 'MM-DD HH24:MI') as created from projects order by id desc"))


@mcp.custom_route("/api/projects/{project_id:int}", methods=["GET"])
async def api_project(request: Request):
    project_id = request.path_params["project_id"]
    project = one("select id, title, brief, goal, rationale, status, agent_name, session, slug, deploy_url, repo_url, notes, "
                  "root_issue_id, created_by, parent_task_id from projects where id=%s", project_id)
    if not project:
        return ok({"error": "not found"}, 404)
    project["files"] = query("select path, length(content) as bytes, to_char(updated_at, 'MM-DD HH24:MI') as updated "
                             "from project_files where project_id=%s order by path", project_id)
    project["tasks"] = query(f"select {TASK_COLUMNS} from issues i where i.project_id=%s order by i.id", list(OPEN), project_id)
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
    task = board_task(target["name"], goal)
    return ok({"task_id": task["id"], "status": "accepted"}, 202)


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


# --- Voice intake (GPT-Live, relayed so the key stays here) -------------------------------------

def voice_context():
    agents = query("select name, title, role, description from agents where ready order by dynamic, name")
    projects = query("select id, title, status, agent_name, deploy_url from projects where status in ('active', 'queued') order by id")
    tasks = query("select id, title, status, assignee from issues where parent_id is null and status = any(%s) "
                  "order by updated_at desc limit 15", list(OPEN))
    lines = [f"Mission: {setting('mission', 'not set')}", "Agents:"]
    lines += [f"- {a['name']} ({a['title'] or a['role']}): {a['description']}" for a in agents]
    lines += ["Active projects:"] + ([f"- #{p['id']} {p['title']} ({p['status']}, manager {p['agent_name']}"
                                      f"{', live at ' + p['deploy_url'] if p['deploy_url'] else ''})" for p in projects] or ["- none"])
    lines += ["Open tasks:"] + ([f"- #{t['id']} {t['title']} ({t['status']}, {t['assignee']})" for t in tasks] or ["- none"])
    return "\n".join(lines)


def voice_task(spec, text):
    manager = resolve_agent(role="manager")
    if not manager:
        raise RuntimeError("no master manager")
    task = board_task(manager["name"], text, goal=spec.get("goal", ""), title=spec.get("title", ""))
    log("voice", "started task", f"#{task['id']} {task['title']}", task["id"])
    return task["id"]


async def voice_ws(ws):
    await voice.relay(ws, os.environ.get("OPENAI_API_KEY", ""), voice_context, voice_task,
                      lambda detail: log("voice", "intake session", detail))


if __name__ == "__main__":
    for statement in SCHEMA.split(";"):
        if statement.strip():
            query(statement)
    query("update projects set root_issue_id=null where root_issue_id is not null and root_issue_id not in (select id from issues)")
    # From the chat-thread version: projects pointed at their thread, and chats were never closed.
    query("update projects set parent_task_id=thread_id where parent_task_id is null and thread_id is not null")
    query("update issues set kind='task', status='done', closed_at=coalesce(closed_at, now()) where kind='chat' and status <> 'cancelled'")
    query("update issues set kind='task' where kind='chat'")
    # Turns run in threads of this process. After a restart, resume interrupted work in the same sessions.
    for run in query("update runs set status='interrupted', finished_at=now() where status='running' returning *"):
        wake(run["agent"], run["issue_id"], "resume", "Your previous run was interrupted by a restart. Continue where you left off.")
    in_background(dispatcher)
    import uvicorn
    from starlette.routing import WebSocketRoute

    app = mcp.streamable_http_app()
    app.router.routes.append(WebSocketRoute("/api/voice", voice_ws))
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), ws_ping_interval=20, ws_ping_timeout=20)
