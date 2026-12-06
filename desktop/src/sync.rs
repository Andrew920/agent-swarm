//! Keeps the app in step with the server from one background thread: the sidebar every few
//! seconds, the open task every second while its owner is working. Actions run on their own
//! threads and kick the loop so their effect shows at once. Unchanged answers never reach the UI.

use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use rune::{AppHandle, Tx};
use serde_json::Value;

use crate::App;
use crate::api::Client;

pub struct Sync {
    client: Client,
    selected: Mutex<Option<i64>>,
    live: Mutex<bool>,
    kick: (Mutex<bool>, Condvar),
}

impl Sync {
    pub fn new(base: &str) -> Arc<Sync> {
        Arc::new(Sync { client: Client::new(base), selected: Mutex::new(None), live: Mutex::new(false), kick: (Mutex::new(false), Condvar::new()) })
    }

    pub fn base(&self) -> &str {
        &self.client.base
    }

    /// Follow another task (or none); the next fetch happens right away.
    pub fn select(&self, id: Option<i64>) {
        *self.selected.lock().unwrap() = id;
        self.refresh();
    }

    pub fn refresh(&self) {
        let (lock, cv) = &self.kick;
        *lock.lock().unwrap() = true;
        cv.notify_one();
    }

    fn wait(&self, timeout: Duration) {
        let (lock, cv) = &self.kick;
        let guard = lock.lock().unwrap();
        let (mut kicked, _) = cv.wait_timeout_while(guard, timeout, |k| !*k).unwrap();
        *kicked = false;
    }

    pub fn start(self: &Arc<Self>, handle: AppHandle<App>) {
        let sync = self.clone();
        std::thread::Builder::new()
            .name("swarm-sync".into())
            .spawn(move || sync.run(handle))
            .expect("start the sync thread");
    }

    fn run(&self, handle: AppHandle<App>) {
        let (mut last_board, mut last_detail) = (String::new(), String::new());
        let mut tick: u64 = 0;
        loop {
            let selected = *self.selected.lock().unwrap();
            let live = *self.live.lock().unwrap();
            // The sidebar refreshes every 3 s (every pass when idle); the open task every pass.
            if tick % 3 == 0 || !live {
                match self.client.board() {
                    Ok((raw, board)) => {
                        if raw != last_board {
                            last_board = raw;
                            handle.update(move |s: &mut App, _| {
                                s.board = board;
                                s.offline = None;
                            });
                        } else {
                            handle.update_if(|s: &mut App, _| s.offline.take().is_some());
                        }
                    }
                    Err(e) => handle.update(move |s: &mut App, _| s.offline = Some(e)),
                }
            }
            if let Some(id) = selected {
                match self.client.detail(id) {
                    Ok((raw, detail)) => {
                        *self.live.lock().unwrap() = detail.live();
                        if raw != last_detail {
                            last_detail = raw;
                            handle.update(move |s: &mut App, _| {
                                if s.selected == Some(detail.task.id) {
                                    s.pending = s.pending.take().filter(|p| !detail.messages.iter().any(|m| m.author == "board" && &m.body == p));
                                    s.task = Some(detail);
                                }
                            });
                        }
                    }
                    Err(e) => handle.update(move |s: &mut App, _| s.offline = Some(e)),
                }
            } else {
                last_detail.clear();
                *self.live.lock().unwrap() = false;
            }
            tick += 1;
            self.wait(Duration::from_millis(if *self.live.lock().unwrap() { 1000 } else { 3000 }));
        }
    }

    /// Post an action on a task off the UI thread; failures show as a notice.
    pub fn act(self: &Arc<Self>, handle: AppHandle<App>, id: i64, action: &'static str, body: Value, done: &'static str) {
        let sync = self.clone();
        std::thread::spawn(move || {
            let result = sync.client.action(id, action, body);
            sync.refresh();
            handle.update(move |s: &mut App, tx: &mut Tx| match result {
                Ok(()) => s.notice(done, tx),
                Err(e) => s.notice(format!("Couldn't {}: {e}", action.replace('_', " ")), tx),
            });
        });
    }

    /// Start a task and open it when the server has it.
    pub fn create(self: &Arc<Self>, handle: AppHandle<App>, agent: Option<String>, message: String) {
        let sync = self.clone();
        std::thread::spawn(move || {
            let result = sync.client.create(agent.as_deref(), &message);
            handle.update(move |s: &mut App, tx: &mut Tx| match result {
                Ok(id) => {
                    s.creating = false;
                    s.open_task(id, tx);
                }
                Err(e) => {
                    s.creating = false;
                    s.draft = rune::TextEdit::new(message);
                    s.notice(format!("Couldn't start the task: {e}"), tx);
                }
            });
        });
    }
}
