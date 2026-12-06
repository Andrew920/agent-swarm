//! The window: sidebar, the open task (or New task) with the composer under it, the inspector,
//! and a toolbar with the task's actions.

pub mod home;
pub mod inspector;
pub mod parts;
pub mod sidebar;
pub mod talk;
pub mod task;

use rune::{Cx, El, ScrollSpec, Spring, col, row, text};
use rune_kit::shell::{self, PaneMotion, SidebarToggle, SplitView, Toolbar};
use rune_kit::{Button, ButtonVariant, ControlSize, IconButton, IconButtonVariant, Kit, TextArea};
use serde_json::json;

use crate::App;
use crate::menu::SHORTCUTS;

fn composer(s: &App, k: &Kit) -> El {
    let to = match s.selected {
        Some(_) => s.task.as_ref().and_then(|d| d.task.assignee.clone()).unwrap_or_default(),
        None => home::recipient(s).unwrap_or_default(),
    };
    let placeholder = match (s.selected, parts::agent(s, &to).map(|a| a.role.as_str())) {
        (None, Some("manager")) => "Describe the goal…".to_owned(),
        (None, _) => format!("Describe the task for {}…", parts::label(s, &to)),
        (Some(_), _) => format!("Message {}…", parts::label(s, &to)),
    };
    let send = Button::new(if s.creating { "Starting…" } else { "Send" })
        .variant(ButtonVariant::Submit)
        .control_size(ControlSize::Small)
        .shortcut("↩")
        .on_press_tx(|s: &mut App, tx| s.send(tx))
        .build(k)
        .key("send");
    let field = TextArea::new(&s.draft)
        .plain()
        .auto_grow(1, 10)
        .width(None)
        .placeholder(placeholder)
        .label("Message")
        .on_edit(|s: &mut App| &mut s.draft)
        .on_submit(|s: &mut App, tx| s.send(tx))
        .trailing(send)
        .build(k);
    let hint = match s.selected {
        Some(_) => "↩ send · ⇧↩ new line · messages wake the owner, even on finished tasks",
        None => "↩ start the task · ⇧↩ new line · ⌘/ shortcuts",
    };
    col()
        .key("composer-wrap")
        .w_full()
        .max_w(780.0)
        .gap(6.0)
        .child(col().key("composer").w_full().padding(10.0).radius(16.0).fill(k.c.layer_01).border(1.0, k.c.border_base).child(field))
        .child(text(hint).font(k.ty.small).color(k.c.text_faint))
}

fn help_panel(k: &Kit) -> El {
    let c = &k.c;
    let mut list = col().gap(6.0);
    for (keys, what) in SHORTCUTS {
        list = list.child(row().gap(12.0).child(text(*keys).font(k.ty.mono).color(c.text_base).w(120.0)).child(text(*what).font(k.ty.ui).color(c.text_muted)));
    }
    col()
        .key("help")
        .w_full()
        .max_w(520.0)
        .gap(12.0)
        .padding(20.0)
        .radius(k.radius.lg)
        .fill(c.layer_01)
        .border(1.0, c.border_base)
        .child(row().w_full().child(text("Keyboard shortcuts").font(k.ty.body_medium).color(c.text_base)).child(row().grow(1.0)).child(text("esc").font(k.ty.small).color(c.text_faint)))
        .child(list)
}

pub fn view(s: &App, cx: &mut Cx<App>) -> El {
    let k = Kit::neutral(cx.system_dark());
    let talking = s.talk.as_ref().filter(|_| s.selected.is_none());
    let main = if s.help {
        col().key("main-help").w_full().h_full().center().padding(24.0).child(help_panel(&k))
    } else if let Some(t) = talking {
        talk::view(s, t, &k)
    } else if s.selected.is_some() {
        let thread = match &s.task {
            Some(d) => task::timeline(s, d, &k),
            None => col().w_full().padding(40.0).items_center().child(text("Loading…").font(k.ty.ui).color(k.c.text_faint)),
        };
        col()
            .key("main-task")
            .w_full()
            .h_full()
            .min_h(0.0)
            .child(col().key(format!("thread-{}", s.selected.unwrap_or(0))).w_full().grow(1.0).min_h(0.0).scroll(ScrollSpec { stick_bottom: true }).child(thread))
            .child(col().w_full().items_center().px(24.0).pb(16.0).child(composer(s, &k)))
    } else {
        col().key("main-home").w_full().h_full().child(home::view(s, composer(s, &k), &k))
    };

    let title = match (&s.task, s.selected) {
        (Some(d), Some(_)) => d.task.title.clone(),
        (None, Some(_)) => String::new(),
        _ if talking.is_some() => "Talk a task through".to_owned(),
        _ => "New task".to_owned(),
    };
    let mut trailing = row().gap(4.0).center_y();
    if let Some((msg, _)) = &s.toast {
        trailing = trailing.child(text(msg.clone()).font(k.ty.small).color(k.c.text_muted).truncate().max_w(320.0));
    }
    if let Some(d) = s.task.as_ref().filter(|_| s.selected.is_some()) {
        trailing = trailing.child(Button::new("Run now").variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small).shortcut("⌘R")
            .on_press(|s: &mut App| s.act("wake", json!({}), "Woken: the owner takes a turn now")).build(&k).key("run-now"));
        trailing = trailing.child(if parts::is_open(&d.task) {
            Button::new("Done").variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small).shortcut("⇧⌘D")
                .on_press(|s: &mut App| s.act("status", json!({ "status": "done" }), "Marked done")).build(&k).key("done")
        } else {
            Button::new("Reopen").variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small).shortcut("⇧⌘E")
                .on_press(|s: &mut App| s.act("status", json!({ "status": "in_progress" }), "Reopened")).build(&k).key("reopen")
        });
    }
    trailing = trailing.child(
        IconButton::new(&shell::INSPECTOR)
            .variant(IconButtonVariant::GhostMuted)
            .expanded(s.inspector.is_open())
            .label(if s.inspector.is_open() { "Hide inspector" } else { "Show inspector" })
            .shortcut("⌥⌘I")
            .on_press(|s: &mut App| s.inspector.toggle())
            .build(&k)
            .key("inspector-toggle"),
    );
    let toolbar = Toolbar::new().title(title).trailing(trailing);
    let needs = sidebar::needs_you(s).len();
    SplitView::new(main)
        .sidebar(&s.sidebar, |s: &mut App| &mut s.sidebar, sidebar::build(s, &k))
        .inspector(&s.inspector, |s: &mut App| &mut s.inspector, match talking {
            Some(t) => talk::spec(t, &k),
            None => inspector::view(s, s.task.as_ref().filter(|_| s.selected.is_some()), &k),
        })
        .toolbar(toolbar)
        .titlebar_inset(cx.titlebar_inset())
        .frame_inset(8.0)
        .toolbar_in_panel()
        .sidebar_padding(18.0, 10.0)
        .sidebar_toggle(SidebarToggle::new().size(ControlSize::Large).past_lights(16.0).edge(18.0).gap(4.0).in_header().unread(needs > 0))
        .pane_motion(PaneMotion::new().spring(Spring::new(0.3, 0.0)))
        .reduced_motion(cx.is_reduced_motion())
        .build(&k)
}
