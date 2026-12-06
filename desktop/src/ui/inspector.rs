//! The inspector: the task's owner, schedule, project, and sub-tasks with live status.

use rune::{El, Tx, col, row, text};
use rune_kit::Kit;

use super::parts;
use crate::App;
use crate::api::Detail;

fn heading(t: &str, k: &Kit) -> El {
    text(t.to_uppercase()).font(k.ty.text_xsmall_medium).color(k.c.text_faint)
}

fn card(k: &Kit) -> El {
    col().w_full().gap(4.0).padding(12.0).radius(k.radius.md).fill(k.c.layer_01).border(1.0, k.c.border_weak)
}

pub fn view(s: &App, d: Option<&Detail>, k: &Kit) -> El {
    let c = &k.c;
    let mut out = col().key("inspector-body").w_full().gap(10.0).padding(16.0);
    let Some(d) = d else {
        return out.child(text("Open a task to see its owner and sub-tasks.").font(k.ty.small).color(c.text_faint).wrap());
    };
    let owner = d.task.assignee.clone().unwrap_or_default();
    let mut who = card(k).child(
        row()
            .gap(10.0)
            .center_y()
            .child(parts::avatar(s, &owner, 32.0, k))
            .child(col().shrink().child(text(parts::label(s, &owner)).font(k.ty.ui_medium).color(c.text_base)).child(
                text(format!("{} · {}", owner, d.agent.as_ref().map(|a| a.role.as_str()).unwrap_or("gone"))).font(k.ty.small).color(c.text_muted),
            )),
    );
    if let Some(a) = &d.agent {
        if !a.description.is_empty() {
            who = who.child(text(a.description.clone()).font(k.ty.small).color(c.text_muted).wrap());
        }
    }
    out = out.child(heading("Owner", k)).child(who);
    if let Some(at) = &d.task.next_wake_at {
        out = out.child(heading("Scheduled", k)).child(
            card(k)
                .child(text(format!("Next check at {}", crate::time::clock(Some(at)))).font(k.ty.ui_medium).color(c.text_base))
                .child(text(d.task.wake_note.clone().unwrap_or_default()).font(k.ty.small).color(c.text_muted).wrap()),
        );
    }
    if let Some(p) = &d.project {
        let mut pc = card(k).child(text(format!("▣ {}", p.title)).font(k.ty.ui_medium).color(c.text_base)).child(
            text(format!("{} · {}", p.status, p.agent_name.clone().unwrap_or_default())).font(k.ty.small).color(c.text_muted),
        );
        if let Some(url) = &p.deploy_url {
            let url = url.clone();
            pc = pc.child(text(url.clone()).font(k.ty.small).color(c.text_accent).truncate().on_press_tx(move |_: &mut App, tx: &mut Tx| {
                let _ = tx.open_url_then(&url, |_: &mut App, _, _| {});
            }));
        }
        out = out.child(heading("Project", k)).child(pc);
    }
    if !d.projects.is_empty() {
        out = out.child(heading("Projects started", k));
        for p in &d.projects {
            out = out.child(card(k).key(format!("proj-{}", p.id)).child(text(format!("▣ {}", p.title)).font(k.ty.ui_medium).color(c.text_base)).child(
                text(format!("{} · {}", p.status, p.agent_name.clone().unwrap_or_else(|| "manager not hired yet".into()))).font(k.ty.small).color(c.text_muted),
            ));
        }
    }
    out = out.child(heading("Sub-tasks", k));
    if d.children.is_empty() {
        out = out.child(text("Work this task hands to managers and specialists shows up here.").font(k.ty.small).color(c.text_faint).wrap());
    }
    for child in &d.children {
        let id = child.id;
        let owner = child.assignee.clone().unwrap_or_default();
        let mut cc = card(k)
            .key(format!("child-{id}"))
            .hover_fill(c.hover)
            .on_press_tx(move |s: &mut App, tx: &mut Tx| s.open_task(id, tx))
            .child(row().gap(8.0).center_y().child(parts::avatar(s, &owner, 16.0, k)).child(text(child.title.clone()).font(k.ty.ui_medium).color(c.text_base).truncate()))
            .child(parts::state_chip(child, k));
        if let (Some(sum), true) = (&child.summary, child.status == "done" || child.status == "blocked") {
            cc = cc.child(text(sum.clone()).font(k.ty.small).color(c.text_muted).wrap().max_lines(3));
        }
        out = out.child(cc);
    }
    out
}
