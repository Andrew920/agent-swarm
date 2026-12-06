//! Swarm for macOS: a native client for the agent swarm board, built with Rune.
//!
//! Tasks are threads: start one by telling the master manager what should get done, follow its
//! owner's turns live, steer it with messages, and move around with the keyboard as in T3 Code.
//! The server is `SWARM_URL` (default `https://swarm-tasks.montalabs.com`).

mod api;
mod menu;
mod sync;
mod time;
mod ui;
mod voice;

use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};

use rune::{AppHandle, Chrome, KeyEvent, TextEdit, Tx};
use rune_kit::shell::{self, PaneState};
use serde_json::json;

use crate::api::{Board, Detail};
use crate::sync::Sync;

const DEFAULT_SERVER: &str = "https://swarm-tasks.montalabs.com";

pub struct App {
    pub sync: Arc<Sync>,
    pub handle: AppHandle<App>,
    pub board: Board,
    pub offline: Option<String>,
    /// The open task, or none for the New task screen.
    pub selected: Option<i64>,
    pub task: Option<Detail>,
    /// Visited tasks for ⌘[ and ⌘].
    pub back: Vec<Option<i64>>,
    pub forward: Vec<Option<i64>>,
    pub draft: TextEdit,
    /// A message sent but not yet back from the server.
    pub pending: Option<String>,
    pub creating: bool,
    /// Who a new task goes to (none: the master manager).
    pub new_agent: Option<String>,
    pub sidebar: PaneState,
    pub inspector: PaneState,
    /// Sidebar tasks whose sub-tasks show.
    pub expanded: HashSet<i64>,
    pub show_done: bool,
    /// Finished runs whose steps show, live runs whose steps are folded, and opened tool calls.
    pub open_runs: HashSet<i64>,
    pub folded_runs: HashSet<i64>,
    pub open_tools: HashSet<String>,
    pub help: bool,
    /// A voice intake conversation, open or just ended.
    pub talk: Option<voice::Talk>,
    pub toast: Option<(String, Instant)>,
    framed: bool,
}

impl App {
    fn new(sync: Arc<Sync>, handle: AppHandle<App>) -> App {
        let mut draft = TextEdit::new("");
        draft.focused = true;
        App {
            sync,
            handle,
            board: Board::default(),
            offline: None,
            selected: None,
            task: None,
            back: Vec::new(),
            forward: Vec::new(),
            draft,
            pending: None,
            creating: false,
            new_agent: None,
            sidebar: PaneState::new(288.0).range(200.0, 520.0),
            inspector: PaneState::new(300.0).range(240.0, 440.0),
            expanded: HashSet::new(),
            show_done: false,
            open_runs: HashSet::new(),
            folded_runs: HashSet::new(),
            open_tools: HashSet::new(),
            help: false,
            talk: None,
            toast: None,
            framed: false,
        }
    }

    /// Show a short notice in the toolbar for a few seconds.
    pub fn notice(&mut self, text: impl Into<String>, tx: &mut Tx) {
        self.toast = Some((text.into(), Instant::now() + Duration::from_secs(4)));
        tx.wake_after(Duration::from_secs(4));
    }

    fn go(&mut self, id: Option<i64>, _tx: &mut Tx) {
        if id == self.selected {
            return;
        }
        self.selected = id;
        self.task = None;
        self.pending = None;
        self.draft = TextEdit::new("");
        self.draft.focused = true;
        // Open the path to the task in the sidebar.
        let mut parent = id.and_then(|id| self.board.tasks.iter().find(|t| t.id == id)).and_then(|t| t.parent_id);
        while let Some(p) = parent {
            self.expanded.insert(p);
            parent = self.board.tasks.iter().find(|t| t.id == p).and_then(|t| t.parent_id);
        }
        self.sync.select(id);
        self.draft.focused = true;
    }

    /// Open a task (none: New task), remembering where we were.
    pub fn open_task(&mut self, id: i64, tx: &mut Tx) {
        self.navigate(Some(id), tx);
    }

    pub fn navigate(&mut self, id: Option<i64>, tx: &mut Tx) {
        if id != self.selected {
            self.back.push(self.selected);
            self.forward.clear();
        }
        self.go(id, tx);
    }

    pub fn new_task(&mut self, agent: Option<String>, tx: &mut Tx) {
        self.new_agent = agent;
        self.navigate(None, tx);
        self.draft.focused = true;
    }

    pub fn go_back(&mut self, tx: &mut Tx) {
        if let Some(prev) = self.back.pop() {
            self.forward.push(self.selected);
            self.go(prev, tx);
        }
    }

    pub fn go_forward(&mut self, tx: &mut Tx) {
        if let Some(next) = self.forward.pop() {
            self.back.push(self.selected);
            self.go(next, tx);
        }
    }

    /// Step through the tasks in sidebar order.
    pub fn step(&mut self, delta: i64, tx: &mut Tx) {
        let order = ui::sidebar::order(self);
        if order.is_empty() {
            return;
        }
        let at = self.selected.and_then(|id| order.iter().position(|&x| x == id));
        let next = match at {
            Some(i) => (i as i64 + delta).clamp(0, order.len() as i64 - 1) as usize,
            None if delta > 0 => 0,
            None => order.len() - 1,
        };
        self.navigate(Some(order[next]), tx);
    }

    pub fn nth(&mut self, n: usize, tx: &mut Tx) {
        if let Some(&id) = ui::sidebar::order(self).get(n) {
            self.navigate(Some(id), tx);
        }
    }

    /// The next task waiting on the board, after the open one.
    pub fn next_needing_you(&mut self, tx: &mut Tx) {
        let needs: Vec<i64> = ui::sidebar::needs_you(self).iter().map(|t| t.id).collect();
        let next = needs.iter().copied().find(|&id| Some(id) > self.selected).or(needs.first().copied());
        match next {
            Some(id) => self.navigate(Some(id), tx),
            None => self.notice("Nothing needs you right now.", tx),
        }
    }

    pub fn send(&mut self, tx: &mut Tx) {
        let text = self.draft.text.trim().to_owned();
        if text.is_empty() || self.creating {
            return;
        }
        self.draft = TextEdit::new("");
        self.draft.focused = true;
        match self.selected {
            Some(id) => {
                self.pending = Some(text.clone());
                self.sync.act(self.handle.clone(), id, "messages", json!({ "body": text }), "Sent");
            }
            None => {
                self.creating = true;
                self.sync.create(self.handle.clone(), self.new_agent.clone(), text);
            }
        }
        let _ = tx;
    }

    pub fn act(&mut self, action: &'static str, body: serde_json::Value, done: &'static str) {
        if let Some(id) = self.selected {
            self.sync.act(self.handle.clone(), id, action, body, done);
        }
    }

    /// Start talking a new task through with the intake agent, or end the conversation.
    pub fn toggle_talk(&mut self, tx: &mut Tx) {
        match self.talk.as_mut() {
            Some(t) if t.active() => t.end(),
            _ => {
                self.navigate(None, tx);
                self.talk = Some(voice::start(self.sync.base(), self.handle.clone()));
                tx.wake_after(Duration::from_secs(1));
            }
        }
    }

    pub fn talk_create(&mut self, tx: &mut Tx) {
        match self.talk.as_ref().filter(|t| t.active()) {
            Some(t) => t.create_task(),
            None => self.notice("Start a conversation first (⌘T).", tx),
        }
    }

    pub fn talk_mute(&mut self) {
        if let Some(t) = self.talk.as_mut() {
            let m = !t.muted;
            t.set_muted(m);
        }
    }

    pub fn open_in_browser(&mut self, tx: &mut Tx) {
        let url = match self.selected {
            Some(id) => format!("{}/#/t/{id}", self.sync.base()),
            None => self.sync.base().to_owned(),
        };
        let _ = tx.open_url_then(&url, |_: &mut App, _, _| {});
    }
}

fn on_key(s: &mut App, ev: &KeyEvent, tx: &mut Tx) -> bool {
    if shell::is_sidebar_toggle(ev) {
        s.sidebar.toggle();
        return true;
    }
    if matches!(ev.key, rune::Key::Escape) && s.help {
        s.help = false;
        return true;
    }
    if matches!(ev.key, rune::Key::Escape) && s.talk.as_ref().is_some_and(|t| t.active()) {
        s.talk.as_mut().unwrap().end();
        return true;
    }
    let _ = tx;
    false
}

fn poll(s: &mut App, _: f64, tx: &mut Tx) -> bool {
    // The session clock ticks while a conversation is open.
    if s.talk.as_ref().is_some_and(|t| t.active()) {
        tx.wake_after(Duration::from_secs(1));
        return true;
    }
    if !s.framed {
        s.framed = rune_mac::remember_frame("Swarm");
    }
    if s.toast.as_ref().is_some_and(|(_, until)| Instant::now() >= *until) {
        s.toast = None;
        return true;
    }
    false
}

/// Headless scenes (`--scene board`, `--scene task`) load the live board synchronously, so
/// `--snap` renders real data without the sync thread. `SWARM_TASK` picks the task to open.
fn scene_board(s: &mut App) {
    let client = api::Client::new(s.sync.base());
    if let Ok((_, board)) = client.board() {
        s.board = board;
    }
}

fn scene_task(s: &mut App) {
    scene_board(s);
    let id = std::env::var("SWARM_TASK").ok().and_then(|v| v.parse().ok()).or_else(|| s.board.tasks.iter().find(|t| t.parent_id.is_none() && t.created_by == "board").map(|t| t.id));
    if let Some(id) = id {
        let client = api::Client::new(s.sync.base());
        s.selected = Some(id);
        s.task = client.detail(id).ok().map(|(_, d)| d);
        s.draft = TextEdit::new("");
    }
}

fn scene_talk(s: &mut App) {
    scene_board(s);
    s.talk = Some(voice::sample());
}

fn main() {
    rune_mac::launch();
    let server = std::env::var("SWARM_URL").unwrap_or_else(|_| DEFAULT_SERVER.to_owned());
    let sync = Sync::new(&server);
    let size = rune_mac::saved_size("Swarm").unwrap_or((1240.0, 800.0));
    let spec = rune::AppSpec {
        on_key: Some(on_key),
        poll: Some(poll),
        min_size: Some((760.0, 480.0)),
        scenes: &[("board", scene_board), ("task", scene_task), ("talk", scene_talk)],
        ..rune::AppSpec::new("Swarm", size, || unreachable!(), ui::view)
    };
    let chrome = Chrome { full_size_content: true, traffic_lights: Some((16.0, 25.0)), drag_regions: true };
    let app = rune::App::new(spec).chrome(chrome).color_scheme(rune::ColorScheme::System);
    let handle = app.handle();
    let app = menu::items().into_iter().fold(app, rune::App::menu_item);
    let (init_sync, init_handle) = (sync.clone(), handle.clone());
    app.init(move || App::new(init_sync, init_handle))
        .on_ready(move |_| {
            sync.start(handle.clone());
            handle.update(|s: &mut App, _| s.draft.focused = true);
        })
        .run();
}
