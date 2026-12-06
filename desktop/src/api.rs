//! The swarm board's HTTP API: the types it returns and blocking calls for the sync thread.
//! Every field is optional or defaulted so an older or newer server never breaks the app.

use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Task {
    pub id: i64,
    pub title: String,
    pub goal: String,
    pub assignee: Option<String>,
    pub project_id: Option<i64>,
    pub parent_id: Option<i64>,
    pub status: String,
    pub created_by: String,
    pub created_at: Option<String>,
    pub updated: Option<String>,
    pub next_wake_at: Option<String>,
    pub wake_note: Option<String>,
    pub summary: Option<String>,
    pub working: bool,
    pub queued: bool,
    pub open_children: i64,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Project {
    pub id: i64,
    pub title: String,
    pub status: String,
    pub agent_name: Option<String>,
    pub deploy_url: Option<String>,
    pub root_issue_id: Option<i64>,
    pub working: bool,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Agent {
    pub name: String,
    pub role: String,
    pub title: String,
    pub description: String,
    pub ready: bool,
    pub paused: bool,
    pub working: bool,
}

/// `GET /api/tasks`: everything the sidebar shows.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Board {
    pub tasks: Vec<Task>,
    pub projects: Vec<Project>,
    pub agents: Vec<Agent>,
    pub ui_url: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Message {
    pub id: i64,
    pub author: String,
    pub body: String,
    pub run_id: Option<i64>,
    pub at: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Event {
    pub kind: String,
    #[serde(rename = "ref")]
    pub reference: String,
    pub name: String,
    pub body: String,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Run {
    pub id: i64,
    pub agent: String,
    pub trigger: String,
    pub status: String,
    pub session: Option<String>,
    pub attempts: i64,
    pub seconds: Option<i64>,
    pub error: Option<String>,
    pub created_at: Option<String>,
    pub started_at: Option<String>,
    pub events: Vec<Event>,
}

impl Run {
    pub fn live(&self) -> bool {
        self.status == "running" || self.status == "queued"
    }
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Crumb {
    pub id: i64,
    pub title: String,
    pub assignee: Option<String>,
}

#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct TaskProject {
    pub id: i64,
    pub title: String,
    pub status: String,
    pub agent_name: Option<String>,
    pub deploy_url: Option<String>,
}

/// `GET /api/tasks/<id>`: one task with its timeline, runs and sub-tasks.
#[derive(Clone, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Detail {
    #[serde(flatten)]
    pub task: Task,
    pub description: String,
    pub session: Option<String>,
    pub agent: Option<Agent>,
    pub project: Option<TaskProject>,
    pub ancestors: Vec<Crumb>,
    pub messages: Vec<Message>,
    pub runs: Vec<Run>,
    pub children: Vec<Task>,
    pub projects: Vec<TaskProject>,
}

impl Detail {
    pub fn live(&self) -> bool {
        self.runs.iter().any(Run::live) || self.agent.as_ref().is_some_and(|a| !a.ready)
    }
}

pub struct Client {
    pub base: String,
    agent: ureq::Agent,
}

impl Client {
    pub fn new(base: &str) -> Client {
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(std::time::Duration::from_secs(5))
            .timeout(std::time::Duration::from_secs(20))
            .build();
        Client { base: base.trim_end_matches('/').to_owned(), agent }
    }

    fn get(&self, path: &str) -> Result<String, String> {
        self.agent
            .get(&format!("{}{path}", self.base))
            .call()
            .map_err(describe)?
            .into_string()
            .map_err(|e| e.to_string())
    }

    fn post(&self, path: &str, body: Value) -> Result<Value, String> {
        let response = self.agent.post(&format!("{}{path}", self.base)).send_json(body).map_err(describe)?;
        response.into_json().map_err(|e| e.to_string())
    }

    /// The raw body as well, so the sync thread can skip unchanged answers cheaply.
    pub fn board(&self) -> Result<(String, Board), String> {
        let raw = self.get("/api/tasks")?;
        let board = serde_json::from_str(&raw).map_err(|e| format!("bad /api/tasks: {e}"))?;
        Ok((raw, board))
    }

    pub fn detail(&self, id: i64) -> Result<(String, Detail), String> {
        let raw = self.get(&format!("/api/tasks/{id}"))?;
        let detail = serde_json::from_str(&raw).map_err(|e| format!("bad /api/tasks/{id}: {e}"))?;
        Ok((raw, detail))
    }

    pub fn create(&self, agent: Option<&str>, message: &str) -> Result<i64, String> {
        let r = self.post("/api/tasks", json!({ "agent": agent, "message": message }))?;
        r["id"].as_i64().ok_or_else(|| "the server returned no task id".to_owned())
    }

    pub fn action(&self, id: i64, action: &str, body: Value) -> Result<(), String> {
        self.post(&format!("/api/tasks/{id}/{action}"), body).map(|_| ())
    }
}

fn describe(e: ureq::Error) -> String {
    match e {
        ureq::Error::Status(code, r) => {
            let body = r.into_string().unwrap_or_default();
            let msg = serde_json::from_str::<Value>(&body).ok().and_then(|v| v["error"].as_str().map(str::to_owned));
            format!("HTTP {code}{}", msg.map(|m| format!(": {m}")).unwrap_or_default())
        }
        ureq::Error::Transport(t) => format!("can't reach the server: {t}"),
    }
}
