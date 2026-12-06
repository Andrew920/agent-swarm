//! New task: tell the master manager (or another agent) what should get done.

use rune::{El, Tx, col, row, text};
use rune_kit::{Button, ButtonVariant, ControlSize, Kit};

use super::parts;
use crate::App;

const SUGGESTIONS: [(&str, &str); 4] = [
    ("Build something", "Build and launch a free tool that turns a CSV into a clean shareable chart."),
    ("Keep an eye on it", "Watch https://swarm-sites.montalabs.com every few hours and fix anything that breaks until Friday."),
    ("Get it checked", "Have the tester verify that https://swarm.montalabs.com loads and shows the agent list."),
    ("Find opportunities", "Find three small web-tool opportunities, pick the best one and launch it."),
];

/// Who a new task goes to: the chosen agent, or the master manager.
pub fn recipient(s: &App) -> Option<String> {
    s.new_agent.clone().or_else(|| s.board.agents.iter().find(|a| a.role == "manager").map(|a| a.name.clone()))
}

pub fn view(s: &App, composer: El, k: &Kit) -> El {
    let c = &k.c;
    let to = recipient(s).unwrap_or_default();
    let master = parts::agent(s, &to).is_some_and(|a| a.role == "manager");
    let sub = if master {
        "Tell the master manager. It turns this into a task with a clear goal, starts projects and delegates until it's done.".to_owned()
    } else {
        format!("This task goes straight to {}.", parts::label(s, &to))
    };
    let mut chips = row().gap(6.0).flex_wrap().justify_center();
    for a in &s.board.agents {
        let name = a.name.clone();
        let selected = a.name == to;
        let label = format!("{}{}", if a.title.is_empty() { &a.name } else { &a.title }, if a.ready { "" } else { " · starting" });
        chips = chips.child(
            Button::new(label)
                .variant(if selected { ButtonVariant::Outline } else { ButtonVariant::GhostMuted })
                .control_size(ControlSize::Small)
                .on_press(move |s: &mut App| s.new_agent = Some(name.clone()))
                .build(k)
                .key(format!("to-{}", a.name)),
        );
    }
    let mut grid = col().w_full().gap(8.0);
    for pair in SUGGESTIONS.chunks(2) {
        let mut r = row().w_full().gap(8.0);
        for (title, prompt) in pair {
            let prompt = *prompt;
            r = r.child(
                col()
                    .key(format!("suggest-{title}"))
                    .w(0.0)
                    .grow(1.0)
                    .gap(2.0)
                    .padding(12.0)
                    .radius(k.radius.lg)
                    .border(1.0, c.border_weak)
                    .hover_fill(c.hover)
                    .child(text(*title).font(k.ty.ui_medium).color(c.text_base))
                    .child(text(prompt).font(k.ty.small).color(c.text_muted).wrap())
                    .on_press_tx(move |s: &mut App, _: &mut Tx| {
                        s.draft = rune::TextEdit::new(prompt);
                        s.draft.focused = true;
                    }),
            );
        }
        grid = grid.child(r);
    }
    col().w_full().h_full().center().px(24.0).child(
        col()
            .w_full()
            .max_w(760.0)
            .gap(14.0)
            .child(text("What should get done?").font(rune::TextStyle { size: 24.0, ..k.ty.body_medium }).color(c.text_base).align(rune::Align::Center).w_full())
            .child(text(sub).font(k.ty.ui).color(c.text_muted).wrap().align(rune::Align::Center).w_full())
            .child(composer)
            .child(
                row().w_full().justify_center().child(
                    Button::new("Talk it through instead")
                        .variant(ButtonVariant::Outline)
                        .control_size(ControlSize::Small)
                        .shortcut("⌘T")
                        .on_press_tx(|s: &mut App, tx: &mut Tx| s.toggle_talk(tx))
                        .build(k)
                        .key("talk-start"),
                ),
            )
            .child(chips)
            .child(grid),
    )
}
