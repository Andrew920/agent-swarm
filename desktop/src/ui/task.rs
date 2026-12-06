//! One task as a thread: the goal at the top, then your messages, each turn's steps (thoughts
//! and tool calls, live while it runs) followed by the owner's reply, and system events.

use std::collections::{HashMap, HashSet};

use rune::{El, Tx, col, row, text};
use rune_kit::{Kit, Markdown};

use super::parts::{self, Kind};
use crate::App;
use crate::api::{Detail, Event, Message, Run};
use crate::time;

fn goal_card(s: &App, d: &Detail, k: &Kit) -> El {
    let t = &d.task;
    let c = &k.c;
    let owner = t.assignee.clone().unwrap_or_default();
    let mut card = col().key("goal").w_full().gap(6.0).padding(16.0).radius(k.radius.lg).fill(c.layer_01).border(1.0, c.border_weak);
    if !d.ancestors.is_empty() {
        let mut crumbs = row().gap(6.0).center_y();
        for a in &d.ancestors {
            let id = a.id;
            crumbs = crumbs
                .child(
                    text(a.title.clone())
                        .font(k.ty.small)
                        .color(c.text_muted)
                        .truncate()
                        .on_press_tx(move |s: &mut App, tx: &mut Tx| s.open_task(id, tx)),
                )
                .child(text("›").font(k.ty.small).color(c.text_faint));
        }
        card = card.child(crumbs);
    }
    card = card.child(text(t.title.clone()).font(k.ty.body_medium).color(c.text_base).wrap());
    card = card.child(text("GOAL").font(k.ty.text_xsmall_medium).color(c.text_faint));
    card = card.child(if t.goal.is_empty() {
        text(format!("{} sets the goal on its first turn.", parts::label(s, &owner))).font(k.ty.ui).color(c.text_faint).wrap()
    } else {
        text(t.goal.clone()).font(k.ty.ui).color(c.text_base).wrap()
    });
    let (kind, _) = parts::state(t);
    if kind == Kind::NeedsYou {
        card = card.child(text("Needs you: reply below to unblock it.").font(k.ty.small_medium).color(c.warning.fg));
    } else if kind == Kind::Blocked {
        let parent = d.ancestors.last().and_then(|a| a.assignee.clone()).unwrap_or_else(|| "its parent's owner".into());
        card = card.child(text(format!("Blocked: {parent} is told and decides.")).font(k.ty.small_medium).color(c.warning.fg));
    }
    let meta = row()
        .gap(10.0)
        .center_y()
        .child(parts::state_chip(t, k))
        .child(row().gap(6.0).center_y().child(parts::avatar(s, &owner, 16.0, k)).child(text(parts::label(s, &owner)).font(k.ty.small).color(c.text_muted)))
        .child(text(format!("from {} · {} ago", t.created_by, time::ago(t.created_at.as_deref()))).font(k.ty.small).color(c.text_faint));
    card.child(meta)
}

/// "create_task" from "mcp__tools-manager__create_task" or "tools-manager.create_task".
fn tool_name(n: &str) -> String {
    let n = n.strip_prefix("mcp__").unwrap_or(n);
    let n = n.rsplit("__").next().unwrap_or(n);
    let n = if n.starts_with("tools-") { n.split(['.', ':', '/']).next_back().unwrap_or(n) } else { n };
    n.to_owned()
}

fn arg_summary(body: &str) -> String {
    let Ok(v) = serde_json::from_str::<serde_json::Value>(body) else { return body.chars().take(80).collect() };
    let Some(map) = v.as_object() else { return v.to_string().chars().take(80).collect() };
    if let Some(cmd) = map.get("command") {
        return match cmd {
            serde_json::Value::Array(a) => a.iter().filter_map(|x| x.as_str()).collect::<Vec<_>>().join(" "),
            other => other.as_str().map(str::to_owned).unwrap_or_else(|| other.to_string()),
        };
    }
    let keys = ["url", "title", "goal", "path", "task_id", "role", "assignee", "status", "minutes", "element", "text", "body"];
    let shown: Vec<String> = keys
        .iter()
        .filter_map(|k| map.get(*k).map(|v| format!("{k}: {}", v.as_str().map(str::to_owned).unwrap_or_else(|| v.to_string()).chars().take(60).collect::<String>())))
        .collect();
    if shown.is_empty() {
        map.iter().take(2).map(|(k, v)| format!("{k}: {}", v.to_string().chars().take(50).collect::<String>())).collect::<Vec<_>>().join(" · ")
    } else {
        shown.join(" · ")
    }
}

fn pretty_result(body: &str) -> String {
    let Ok(v) = serde_json::from_str::<serde_json::Value>(body) else { return body.to_owned() };
    let inner = v.get("result").unwrap_or(&v);
    if let Some(content) = inner.get("content").and_then(|c| c.as_array()) {
        return content.iter().map(|c| c.get("text").and_then(|t| t.as_str()).map(str::to_owned).unwrap_or_else(|| c.to_string())).collect::<Vec<_>>().join("\n");
    }
    inner.as_str().map(str::to_owned).unwrap_or_else(|| serde_json::to_string_pretty(inner).unwrap_or_default())
}

fn steps(s: &App, run: &Run, skip_last_text: bool, k: &Kit) -> El {
    let c = &k.c;
    let results: HashMap<&str, &Event> =
        run.events.iter().filter(|e| e.kind == "tool_result").map(|e| (e.reference.trim_start_matches("function_response:"), e)).collect();
    let last_text = if skip_last_text { run.events.iter().rposition(|e| e.kind == "text") } else { None };
    let mut list = col().w_full().gap(2.0).py(6.0);
    for (i, e) in run.events.iter().enumerate() {
        let line = match e.kind.as_str() {
            "tool_result" => continue,
            "text" if Some(i) == last_text => continue,
            "text" => col().px(12.0).py(4.0).child(Markdown::new(&e.body).build(k).key(format!("r{}e{i}", run.id))),
            "thought" => col().px(12.0).py(2.0).child(text(e.body.clone()).font(k.ty.small).color(c.text_faint).wrap().max_lines(3)),
            _ => {
                let call = e.reference.trim_start_matches("function_call:").to_owned();
                let result = results.get(call.as_str());
                let key = format!("{}:{call}", run.id);
                let open = s.open_tools.contains(&key);
                let failed = result.is_some_and(|r| r.body.contains("\"isError\": true") || r.body.contains("\"isError\":true"));
                let mark = match result {
                    None => text("…").font(k.ty.small_medium).color(c.text_accent),
                    Some(_) if failed => text("✕").font(k.ty.small_medium).color(c.danger.fg),
                    Some(_) => text("✓").font(k.ty.small_medium).color(c.success.fg),
                };
                let head = row()
                    .gap(8.0)
                    .center_y()
                    .child(mark)
                    .child(text(tool_name(&e.name)).font(k.ty.mono).color(c.text_base))
                    .child(text(arg_summary(&e.body)).font(k.ty.mono).color(c.text_muted).truncate());
                let mut item = col().key(format!("tool-{key}")).w_full().px(12.0).py(4.0).gap(6.0).radius(6.0).hover_fill(c.hover).child(head).on_press({
                    let key = key.clone();
                    move |s: &mut App| {
                        if !s.open_tools.remove(&key) {
                            s.open_tools.insert(key.clone());
                        }
                    }
                });
                if open {
                    let pretty = serde_json::from_str::<serde_json::Value>(&e.body).ok().and_then(|v| serde_json::to_string_pretty(&v).ok()).unwrap_or_else(|| e.body.clone());
                    let block = |body: String| col().w_full().padding(8.0).radius(6.0).fill(c.layer_02).child(text(body).font(k.ty.mono).color(c.text_muted).wrap());
                    item = item.child(block(pretty));
                    if let Some(r) = result {
                        item = item.child(block(pretty_result(&r.body)));
                    }
                }
                item
            }
        };
        list = list.child(line);
    }
    list
}

fn run_block(s: &App, run: &Run, has_reply: bool, k: &Kit) -> Option<El> {
    let c = &k.c;
    let live = run.live();
    if !live && run.events.is_empty() && run.error.is_none() {
        return None;
    }
    let open = if live { !s.folded_runs.contains(&run.id) } else { s.open_runs.contains(&run.id) };
    let tools = run.events.iter().filter(|e| e.kind == "tool_call").count();
    let what = match run.status.as_str() {
        "queued" if run.attempts > 0 => "Retrying soon".to_owned(),
        "queued" => "Waiting for the agent".to_owned(),
        "running" => format!("Working · {}", time::duration(run.seconds)),
        "done" => format!("Worked for {}", time::duration(run.seconds)),
        "interrupted" => format!("Interrupted after {}", time::duration(run.seconds)),
        _ => format!("Failed after {}", time::duration(run.seconds)),
    };
    let tools = if tools > 0 { format!(" · {tools} tool call{}", if tools == 1 { "" } else { "s" }) } else { String::new() };
    let id = run.id;
    let head = row()
        .w_full()
        .gap(8.0)
        .px(12.0)
        .py(8.0)
        .center_y()
        .child(text(if live { "●" } else if run.status == "done" { "✓" } else { "!" }).font(k.ty.small_medium).color(if live { c.text_accent } else { c.text_faint }))
        .child(text(format!("{what}{tools}")).font(k.ty.small).color(c.text_muted))
        .child(text(run.trigger.clone()).font(k.ty.small).color(c.text_faint))
        .child(row().grow(1.0))
        .child(text(if open { "▾" } else { "▸" }).font(k.ty.small).color(c.text_faint))
        .hover_fill(c.hover)
        .on_press(move |s: &mut App| {
            if live {
                if !s.folded_runs.remove(&id) {
                    s.folded_runs.insert(id);
                }
            } else if !s.open_runs.remove(&id) {
                s.open_runs.insert(id);
            }
        });
    let mut block = col().key(format!("run-{id}")).w_full().radius(k.radius.md).border(1.0, c.border_weak).clip_rounded(k.radius.md).child(head);
    if open {
        let body = if run.events.is_empty() {
            col().px(12.0).py(8.0).child(text(if live { "Starting the sandbox…" } else { "No recorded steps." }).font(k.ty.small).color(c.text_faint))
        } else {
            steps(s, run, has_reply, k)
        };
        block = block.child(col().w_full().border_sides([1.0, 0.0, 0.0, 0.0], c.border_weak).child(body));
        if let (true, Some(err)) = (live && run.attempts > 0, &run.error) {
            block = block.child(col().px(12.0).pb(8.0).child(text(err.clone()).font(k.ty.small).color(c.danger.fg).wrap()));
        }
    }
    Some(block)
}

fn message(s: &App, m: &Message, run: Option<&Run>, k: &Kit) -> El {
    let c = &k.c;
    let key = format!("m{}", m.id);
    match m.author.as_str() {
        "board" => row().key(key).w_full().child(row().grow(1.0)).child(
            col().max_w(560.0).padding(12.0).radius(16.0).fill(c.layer_02).child(text(m.body.clone()).font(k.ty.body).color(c.text_base).wrap().selectable(true)),
        ),
        "system" => {
            let bad = m.body.contains("failed") || m.body.contains("blocked");
            let mut out = col().key(key).w_full().gap(8.0);
            if let Some(b) = run.and_then(|r| run_block(s, r, false, k)) {
                out = out.child(b);
            }
            out.child(
                row()
                    .w_full()
                    .gap(8.0)
                    .px(12.0)
                    .py(8.0)
                    .radius(10.0)
                    .fill(if bad { c.warning.bg } else { c.layer_01 })
                    .child(text("↳").font(k.ty.small).color(c.text_faint))
                    .child(col().grow(1.0).shrink().child(Markdown::new(&m.body).build(k).key(format!("{}-md", m.id)))),
            )
        }
        author => {
            let mut out = col().key(key).w_full().gap(8.0);
            if let Some(b) = run.and_then(|r| run_block(s, r, true, k)) {
                out = out.child(b);
            }
            out.child(
                row()
                    .gap(8.0)
                    .center_y()
                    .child(parts::avatar(s, author, 20.0, k))
                    .child(text(parts::label(s, author)).font(k.ty.ui_medium).color(c.text_base))
                    .child(text(time::clock(m.at.as_deref())).font(k.ty.small).color(c.text_faint)),
            )
            .child(Markdown::new(&m.body).selectable(true).build(k).key(format!("{}-md", m.id)))
        }
    }
}

/// The scrollable thread for the open task.
pub fn timeline(s: &App, d: &Detail, k: &Kit) -> El {
    let runs: HashMap<i64, &Run> = d.runs.iter().map(|r| (r.id, r)).collect();
    let replied: HashSet<i64> = d.messages.iter().filter_map(|m| m.run_id).collect();
    let mut body = col().w_full().max_w(780.0).gap(18.0).px(24.0).pt(20.0).pb(28.0).child(goal_card(s, d, k));
    // Messages in order; a run without its own message yet (still running, or failed silently)
    // sits by its start time among them, and live ones go last.
    enum Item<'a> {
        Msg(&'a Message),
        Run(&'a Run),
    }
    let mut items: Vec<(i32, f64, Item)> = d.messages.iter().map(|m| (0, m.at.as_deref().and_then(time::parse).unwrap_or(0.0), Item::Msg(m))).collect();
    for r in d.runs.iter().filter(|r| !replied.contains(&r.id) && (r.live() || !r.events.is_empty())) {
        let at = r.started_at.as_deref().or(r.created_at.as_deref()).and_then(time::parse).unwrap_or(0.0);
        items.push((i32::from(r.live()), at, Item::Run(r)));
    }
    items.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)));
    for (_, _, item) in items {
        let el = match item {
            Item::Msg(m) => Some(message(s, m, m.run_id.and_then(|id| runs.get(&id).copied()), k)),
            Item::Run(r) => run_block(s, r, false, k),
        };
        if let Some(el) = el {
            body = body.child(el);
        }
    }
    if let Some(p) = &s.pending {
        body = body.child(row().key("pending").w_full().child(row().grow(1.0)).child(
            col().max_w(560.0).padding(12.0).radius(16.0).fill(k.c.layer_02).opacity(0.6).child(text(p.clone()).font(k.ty.body).color(k.c.text_base).wrap()),
        ));
    }
    match &d.agent {
        Some(a) if !a.ready => {
            body = body.child(text(format!("{} is starting its sandbox (the first start takes a few minutes).", parts::label(s, &a.name))).font(k.ty.small).color(k.c.text_faint));
        }
        None if parts::is_open(&d.task) => {
            body = body.child(text("The owner no longer exists (its project ended).").font(k.ty.small).color(k.c.warning.fg));
        }
        _ => {}
    }
    col().w_full().items_center().child(body)
}
