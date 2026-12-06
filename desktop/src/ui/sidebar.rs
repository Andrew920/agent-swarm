//! The sidebar: what needs you, running tasks as a tree, managers, routines and finished work.
//! `order` is the same list flattened, for ⌘1–9 and ⌥⌘↑/↓.

use std::collections::HashMap;

use rune::{El, Icon, Tx, text};
use rune_kit::shell::{RowStatus, Sidebar, SidebarRow, SidebarSection};
use rune_kit::{IconButton, IconButtonVariant, Kit, glyphs};

use super::parts::{self, Kind};
use crate::App;
use crate::api::Task;

static PLUS: Icon = Icon {
    name: "swarm-plus",
    view: 16.0,
    body: r#"<path d="M8 3.5V12.5M3.5 8H12.5" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>"#,
};

const ROUTINE: [&str; 2] = ["heartbeat", "run now"];

fn by_id(s: &App) -> HashMap<i64, &Task> {
    s.board.tasks.iter().map(|t| (t.id, t)).collect()
}

fn top(s: &App) -> Vec<&Task> {
    let ids = by_id(s);
    s.board.tasks.iter().filter(|t| t.parent_id.is_none_or(|p| !ids.contains_key(&p))).collect()
}

fn children<'a>(s: &'a App, id: i64) -> Vec<&'a Task> {
    let mut c: Vec<&Task> = s.board.tasks.iter().filter(|t| t.parent_id == Some(id)).collect();
    c.sort_by_key(|t| t.id);
    c
}

pub fn needs_you(s: &App) -> Vec<&Task> {
    top(s).into_iter().filter(|t| t.status == "blocked").collect()
}

fn active(s: &App) -> Vec<&Task> {
    top(s).into_iter().filter(|t| parts::is_open(t) && t.status != "blocked" && !ROUTINE.contains(&t.created_by.as_str())).collect()
}

fn routines(s: &App) -> Vec<&Task> {
    top(s).into_iter().filter(|t| parts::is_open(t) && t.status != "blocked" && ROUTINE.contains(&t.created_by.as_str())).collect()
}

fn done(s: &App) -> Vec<&Task> {
    let all: Vec<&Task> = top(s).into_iter().filter(|t| !parts::is_open(t) && !ROUTINE.contains(&t.created_by.as_str())).collect();
    let n = if s.show_done { 50 } else { 5 };
    all.into_iter().take(n).collect()
}

fn walk(s: &App, t: &Task, out: &mut Vec<i64>) {
    out.push(t.id);
    if s.expanded.contains(&t.id) {
        for c in children(s, t.id) {
            walk(s, c, out);
        }
    }
}

/// Every task row in the order the sidebar shows them.
pub fn order(s: &App) -> Vec<i64> {
    let mut out = Vec::new();
    for t in needs_you(s).into_iter().chain(active(s)).chain(routines(s)).chain(done(s)) {
        walk(s, t, &mut out);
    }
    out
}

fn task_row(s: &App, t: &Task, depth: u8, k: &Kit, rows: &mut Vec<El>) {
    let (kind, label) = parts::state(t);
    let kids = children(s, t.id);
    let open = s.expanded.contains(&t.id);
    let id = t.id;
    let owner = t.assignee.clone().unwrap_or_default();
    let mut r = SidebarRow::new(t.title.clone())
        .selected(s.selected == Some(id))
        .depth(depth)
        .on_select(move |s: &mut App, tx: &mut Tx| s.open_task(id, tx));
    r = if depth == 0 {
        r.height(44.0).avatar(parts::avatar(s, &owner, 16.0, k)).subtitle(format!("{label} · {}", parts::label(s, &owner)))
    } else {
        r.height(30.0).avatar(parts::avatar(s, &owner, 14.0, k))
    };
    r = match kind {
        Kind::Working | Kind::Queued => r.status(RowStatus::Busy),
        Kind::NeedsYou | Kind::Blocked => r.status(RowStatus::Attention),
        Kind::Done => r.status(RowStatus::Other(text("✓").font(k.ty.small_medium).color(k.c.success.fg))),
        _ if depth == 0 => r.detail(crate::time::ago(t.updated.as_deref())),
        _ => r,
    };
    if !kids.is_empty() {
        let toggle = IconButton::new(if open { &glyphs::CHEVRON_DOWN } else { &glyphs::CHEVRON_RIGHT })
            .variant(IconButtonVariant::GhostMuted)
            .label(if open { "Hide sub-tasks" } else { "Show sub-tasks" })
            .on_press(move |s: &mut App| {
                if !s.expanded.remove(&id) {
                    s.expanded.insert(id);
                }
            })
            .build(k)
            .key(format!("toggle-{id}"));
        r = r.trailing(toggle);
    }
    rows.push(r.build(k).key(format!("t{id}")));
    if open {
        for c in kids {
            task_row(s, c, depth.saturating_add(1), k, rows);
        }
    }
}

fn section(s: &App, title: &str, key: &str, tasks: Vec<&Task>, k: &Kit) -> Option<SidebarSection> {
    if tasks.is_empty() {
        return None;
    }
    let mut rows = Vec::new();
    for t in &tasks {
        task_row(s, t, 0, k, &mut rows);
    }
    Some(SidebarSection::new(title).key(key).count(tasks.len()).rows(rows))
}

pub fn build(s: &App, k: &Kit) -> El {
    let mut sb = Sidebar::new()
        .label("Tasks")
        .inset(0.0)
        .header_gap(4.0)
        .header_padding(0.0, 12.0)
        .row_gap(2.0)
        .header(
            SidebarRow::new("New task")
                .icon(&PLUS)
                .detail("⌘N")
                .height(32.0)
                .selected(s.selected.is_none())
                .on_select(|s: &mut App, tx: &mut Tx| s.new_task(None, tx))
                .build(k)
                .key("new"),
        );
    for sec in [
        section(s, "Needs you", "needs", needs_you(s), k),
        section(s, "Tasks", "tasks", active(s), k),
    ]
    .into_iter()
    .flatten()
    {
        sb = sb.section(sec);
    }
    let managers: Vec<El> = s
        .board
        .projects
        .iter()
        .filter(|p| p.status == "active" || p.status == "queued")
        .map(|p| {
            let root = p.root_issue_id;
            let agent = p.agent_name.clone().unwrap_or_default();
            let mut r = SidebarRow::new(p.title.clone())
                .height(30.0)
                .avatar(parts::avatar(s, &agent, 14.0, k))
                .selected(root.is_some() && s.selected == root)
                .on_select(move |s: &mut App, tx: &mut Tx| {
                    if let Some(id) = root {
                        s.open_task(id, tx);
                    }
                });
            if p.working {
                r = r.status(RowStatus::Busy);
            } else if p.status == "queued" {
                r = r.detail("queued");
            }
            r.build(k).key(format!("p{}", p.id))
        })
        .collect();
    if !managers.is_empty() {
        let n = managers.len();
        sb = sb.section(SidebarSection::new("Managers").key("managers").count(n).rows(managers));
    }
    for sec in [section(s, "Routines", "routines", routines(s), k), section(s, "Done", "done", done(s), k)].into_iter().flatten() {
        sb = sb.section(sec);
    }
    let footer = match &s.offline {
        Some(e) => text(format!("Offline: {e}")).font(k.ty.small).color(k.c.warning.fg).wrap(),
        None => {
            let ready = s.board.agents.iter().filter(|a| a.ready && !a.paused).count();
            let busy = s.board.agents.iter().filter(|a| a.working).count();
            let busy = if busy > 0 { format!(" · {busy} working") } else { String::new() };
            text(format!("{ready}/{} agents ready{busy}", s.board.agents.len())).font(k.ty.small).color(k.c.text_faint)
        }
    };
    sb.footer(footer.key("status")).build(k)
}
