//! The menu bar. Every shortcut lives here as a key equivalent, so it works from anywhere
//! (also while typing) and shows next to its command, as in T3 Code.

use rune::{MenuItem, Shortcut, Tx};
use serde_json::json;

use crate::App;

fn keys(s: &str) -> Shortcut {
    s.parse().expect("valid shortcut")
}

fn item(title: &str, menu: &str, shortcut: &str, action: fn(&mut App, &mut Tx)) -> MenuItem<App> {
    let item = MenuItem::new(title, action).id(title.to_lowercase().replace(' ', "-")).menu(menu);
    if shortcut.is_empty() { item } else { item.key_equivalent(keys(shortcut)) }
}

pub fn items() -> Vec<MenuItem<App>> {
    let mut items = vec![
        item("New Task", "File", "cmd+n", |s, tx| s.new_task(None, tx)),
        item("Find or Start", "File", "cmd+k", |s, tx| s.new_task(None, tx)),
        item("Focus Composer", "File", "cmd+l", |s, _| s.draft.focused = true),
        item("Talk a Task Through", "Voice", "cmd+t", |s, tx| s.toggle_talk(tx)),
        item("Start Task from Talk", "Voice", "cmd+enter", |s, tx| s.talk_create(tx)),
        item("Mute Microphone", "Voice", "cmd+shift+m", |s, _| s.talk_mute()),
        item("Open in Browser", "File", "cmd+shift+o", |s, tx| s.open_in_browser(tx)),
        item("Refresh", "File", "cmd+shift+r", |s, _| s.sync.refresh()),
        item("Run Now", "Task", "cmd+r", |s, _| s.act("wake", json!({}), "Woken: the owner takes a turn now")),
        item("Mark Done", "Task", "cmd+shift+d", |s, _| s.act("status", json!({ "status": "done" }), "Marked done")),
        item("Reopen", "Task", "cmd+shift+e", |s, _| s.act("status", json!({ "status": "in_progress" }), "Reopened")),
        item("Cancel Task", "Task", "cmd+shift+backspace", |s, _| s.act("status", json!({ "status": "cancelled" }), "Cancelled")),
        item("Back", "Go", "cmd+bracketleft", |s, tx| s.go_back(tx)),
        item("Forward", "Go", "cmd+bracketright", |s, tx| s.go_forward(tx)),
        item("Previous Task", "Go", "cmd+alt+up", |s, tx| s.step(-1, tx)),
        item("Next Task", "Go", "cmd+alt+down", |s, tx| s.step(1, tx)),
        item("Next Needing You", "Go", "cmd+shift+u", |s, tx| s.next_needing_you(tx)),
        item("Toggle Sidebar", "View", "cmd+shift+b", |s, _| s.sidebar.toggle()),
        item("Toggle Inspector", "View", "cmd+alt+i", |s, _| s.inspector.toggle()),
        item("Show Done Tasks", "View", "cmd+shift+h", |s, _| s.show_done = !s.show_done),
        item("Keyboard Shortcuts", "Help", "cmd+slash", |s, _| s.help = !s.help),
    ];
    for n in 1..=9usize {
        items.push(
            MenuItem::with_action(format!("Task {n}"), move |s: &mut App, tx| s.nth(n - 1, tx))
                .id(format!("task-{n}"))
                .menu("Go")
                .key_equivalent(keys(&format!("cmd+{n}"))),
        );
    }
    items
}

/// What the Keyboard Shortcuts panel lists.
pub const SHORTCUTS: &[(&str, &str)] = &[
    ("⌘N  ⌘K", "New task (to the master manager)"),
    ("↩", "Send · ⇧↩ new line"),
    ("⌘L", "Focus the composer"),
    ("⌘T", "Talk a new task through (voice) · again to end"),
    ("⌘↩", "Start the task from the conversation"),
    ("⇧⌘M", "Mute or unmute the microphone"),
    ("⌘1 … ⌘9", "Jump to a task in the sidebar"),
    ("⌥⌘↑  ⌥⌘↓", "Previous / next task"),
    ("⌘[  ⌘]", "Back / forward"),
    ("⇧⌘U", "Next task that needs you"),
    ("⌘R", "Run now: wake the owner"),
    ("⇧⌘D", "Mark done"),
    ("⇧⌘E", "Reopen"),
    ("⇧⌘⌫", "Cancel the task"),
    ("⇧⌘B", "Toggle the sidebar"),
    ("⌥⌘I", "Toggle the inspector"),
    ("⇧⌘H", "Show or hide done tasks"),
    ("⇧⌘O", "Open in the browser"),
    ("⇧⌘R", "Refresh now"),
    ("⌘/", "These shortcuts"),
];
