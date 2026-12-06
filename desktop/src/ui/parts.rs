//! Small shared pieces: how a task's state reads, agent avatars and labels.

use rune::{Color, El, oklch, row, text};
use rune_kit::Kit;

use crate::App;
use crate::api::{Agent, Task};

#[derive(Clone, Copy, PartialEq)]
pub enum Kind {
    Working,
    Queued,
    NeedsYou,
    Blocked,
    Waiting,
    Scheduled,
    Done,
    Cancelled,
    Open,
}

/// A task's state as people read it, from the most pressing fact down.
pub fn state(t: &Task) -> (Kind, String) {
    if t.working {
        return (Kind::Working, "Working".into());
    }
    match t.status.as_str() {
        "done" => return (Kind::Done, "Done".into()),
        "cancelled" => return (Kind::Cancelled, "Cancelled".into()),
        "blocked" if t.parent_id.is_none() => return (Kind::NeedsYou, "Needs you".into()),
        "blocked" => return (Kind::Blocked, "Blocked".into()),
        _ => {}
    }
    if t.queued {
        return (Kind::Queued, "Up next".into());
    }
    if t.open_children > 0 {
        let s = if t.open_children == 1 { "" } else { "s" };
        return (Kind::Waiting, format!("Waiting on {} sub-task{s}", t.open_children));
    }
    if t.next_wake_at.is_some() {
        return (Kind::Scheduled, format!("Next check {}", crate::time::clock(t.next_wake_at.as_deref())));
    }
    if t.status == "todo" { (Kind::Queued, "Queued".into()) } else { (Kind::Open, "In progress".into()) }
}

pub fn is_open(t: &Task) -> bool {
    t.status != "done" && t.status != "cancelled"
}

pub fn color(kind: Kind, k: &Kit) -> Color {
    match kind {
        Kind::Working | Kind::Queued | Kind::Waiting | Kind::Scheduled | Kind::Open => k.c.text_accent,
        Kind::NeedsYou | Kind::Blocked => k.c.warning.fg,
        Kind::Done => k.c.success.fg,
        Kind::Cancelled => k.c.text_faint,
    }
}

/// A coloured dot and the state's words.
pub fn state_chip(t: &Task, k: &Kit) -> El {
    let (kind, label) = state(t);
    let c = color(kind, k);
    row()
        .gap(6.0)
        .center_y()
        .child(row().size(7.0, 7.0).radius(3.5).fill(c))
        .child(text(label).font(k.ty.small_medium).color(if kind == Kind::NeedsYou { c } else { k.c.text_muted }))
}

pub fn agent<'a>(s: &'a App, name: &str) -> Option<&'a Agent> {
    s.board.agents.iter().find(|a| a.name == name)
}

/// "Master manager", "QA tester", "Manager · CSV charts"; the name when the agent is gone.
pub fn label(s: &App, name: &str) -> String {
    agent(s, name).map(|a| if a.title.is_empty() { a.name.clone() } else { a.title.clone() }).unwrap_or_else(|| name.to_owned())
}

fn hue(name: &str) -> f32 {
    name.bytes().fold(7u32, |h, b| h.wrapping_mul(31).wrapping_add(b as u32)) as f32 % 360.0
}

/// Two letters on a colour that stays the same for an agent across the app.
pub fn avatar(s: &App, name: &str, size: f32, k: &Kit) -> El {
    let title = label(s, name);
    let title = title.strip_prefix("Manager · ").map(|t| format!("M {t}")).unwrap_or(title);
    let letters: String = title.split_whitespace().filter_map(|w| w.chars().find(|c| c.is_alphanumeric())).take(if size > 18.0 { 2 } else { 1 }).collect::<String>().to_uppercase();
    row()
        .size(size, size)
        .radius(size * 0.28)
        .center()
        .fill(oklch(0.62, 0.13, hue(name)))
        .child(text(if letters.is_empty() { "?".into() } else { letters }).font(if size > 20.0 { k.ty.ui_medium } else { k.ty.small_medium }).color(Color::WHITE))
}
