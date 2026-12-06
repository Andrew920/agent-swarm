//! The voice intake screen: the conversation as it's transcribed, and the spec it builds.

use rune::{El, ScrollSpec, Tx, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit};

use crate::App;
use crate::voice::{Phase, Talk, Who};

fn clock(secs: u64) -> String {
    format!("{}:{:02}", secs / 60, secs % 60)
}

pub fn view(s: &App, t: &Talk, k: &Kit) -> El {
    let c = &k.c;
    let status = match &t.phase {
        Phase::Connecting => "Connecting…".to_owned(),
        Phase::Live if t.muted => format!("Muted · {} · about ${:.2}", clock(t.seconds()), t.cost()),
        Phase::Live => format!("Listening · {} · about ${:.2}", clock(t.seconds()), t.cost()),
        Phase::Ending => "Ending…".to_owned(),
        Phase::Ended(reason) => format!("{reason} · {} · about ${:.2}", clock(t.seconds()), t.cost()),
    };
    let live = matches!(t.phase, Phase::Live);
    let dot = row().size(9.0, 9.0).radius(4.5).fill(if live && !t.muted { c.danger.fg } else { c.text_faint });
    let mut actions = row().gap(6.0).center_y();
    if t.active() {
        actions = actions
            .child(Button::new(if t.muted { "Unmute" } else { "Mute" }).variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small).shortcut("⇧⌘M")
                .on_press(|s: &mut App| s.talk_mute()).build(k).key("talk-mute"))
            .child(Button::new("End").variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small).shortcut("esc")
                .on_press(|s: &mut App| { if let Some(t) = s.talk.as_mut() { t.end(); } }).build(k).key("talk-end"))
            .child(Button::new("Start task").variant(ButtonVariant::Submit).control_size(ControlSize::Small).shortcut("⌘↩")
                .on_press_tx(|s: &mut App, tx: &mut Tx| s.talk_create(tx)).build(k).key("talk-create"));
    } else {
        actions = actions
            .child(Button::new("Close").variant(ButtonVariant::GhostMuted).control_size(ControlSize::Small)
                .on_press(|s: &mut App| s.talk = None).build(k).key("talk-close"))
            .child(Button::new("Talk again").variant(ButtonVariant::Submit).control_size(ControlSize::Small).shortcut("⌘T")
                .on_press_tx(|s: &mut App, tx: &mut Tx| { s.talk = None; s.toggle_talk(tx); }).build(k).key("talk-again"));
    }
    let header = row()
        .w_full()
        .gap(10.0)
        .center_y()
        .child(dot)
        .child(text(status).font(k.ty.ui_medium).color(c.text_base))
        .child(row().grow(1.0))
        .child(actions);

    let mut convo = col().w_full().gap(14.0).py(16.0);
    if t.turns.is_empty() {
        convo = convo.child(
            text(if live { "Say what you want done. The intake agent asks what it needs, keeps the spec on the right, and starts the task when you say go." } else { "Connecting to the voice agent…" })
                .font(k.ty.body).color(c.text_muted).wrap(),
        );
    }
    for (i, (who, said)) in t.turns.iter().enumerate() {
        let line = match who {
            Who::You => row().w_full().child(row().grow(1.0)).child(
                col().max_w(520.0).padding(12.0).radius(16.0).fill(c.layer_02).child(text(said.clone()).font(k.ty.body).color(c.text_base).wrap()),
            ),
            Who::Agent => col().w_full().gap(4.0)
                .child(text("Intake").font(k.ty.small_medium).color(c.text_faint))
                .child(text(said.clone()).font(k.ty.body).color(c.text_base).wrap()),
            Who::Note => row().w_full().px(12.0).py(8.0).radius(10.0).fill(c.layer_01)
                .child(text(said.clone()).font(k.ty.small).color(c.text_muted).wrap()),
        };
        convo = convo.child(line.key(format!("turn-{i}")));
    }
    let _ = s;
    col()
        .key("talk")
        .w_full()
        .h_full()
        .min_h(0.0)
        .items_center()
        .child(
            col()
                .w_full()
                .max_w(780.0)
                .h_full()
                .min_h(0.0)
                .px(24.0)
                .pt(16.0)
                .child(header)
                .child(col().key("talk-scroll").w_full().grow(1.0).min_h(0.0).scroll(ScrollSpec { stick_bottom: true }).child(convo)),
        )
}

/// The inspector while talking: the spec as the agent understands it so far.
pub fn spec(t: &Talk, k: &Kit) -> El {
    let c = &k.c;
    let field = |label: &str, value: El| col().w_full().gap(4.0).child(text(label.to_uppercase()).font(k.ty.text_xsmall_medium).color(c.text_faint)).child(value);
    let body = |v: &str, empty: &str| {
        if v.is_empty() { text(empty.to_owned()).font(k.ty.small).color(c.text_faint).wrap() } else { text(v.to_owned()).font(k.ty.ui).color(c.text_base).wrap() }
    };
    let list = |items: &[String], empty: &str| {
        if items.is_empty() {
            return text(empty.to_owned()).font(k.ty.small).color(c.text_faint).wrap();
        }
        items.iter().fold(col().gap(4.0), |l, i| l.child(text(format!("• {i}")).font(k.ty.ui).color(c.text_base).wrap()))
    };
    col()
        .key("talk-spec")
        .w_full()
        .gap(14.0)
        .padding(16.0)
        .child(text("Task spec").font(k.ty.body_medium).color(c.text_base))
        .child(field("Title", body(&t.spec.title, "Not yet")))
        .child(field("Goal", body(&t.spec.goal, "What done looks like, once it's clear")))
        .child(field("Brief", body(&t.spec.brief, "Context, scope, constraints, access, approvals")))
        .child(field("Acceptance checks", list(&t.spec.acceptance, "How the agents prove it works")))
        .child(field("Left to the agents", list(&t.spec.open_questions, "Nothing open")))
        .child(match t.task {
            Some(id) => text(format!("Started as task #{id}.")).font(k.ty.small_medium).color(c.success.fg),
            None => text("Say \"go\" or press ⌘↩ to start it.").font(k.ty.small).color(c.text_faint).wrap(),
        })
}
