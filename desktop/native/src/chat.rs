use std::time::{Duration, Instant};

use eframe::egui::{self, Color32, Key, Modifiers, RichText};
use serde::Deserialize;
use serde_json::json;

use crate::api::{receive, try_receive, Api, Catalog, Reply};

pub const CHAT_TOOLS: &[(&str, &str)] = &[
    ("search_web", "Web Search"),
    ("fetch_url", "Open URL"),
    ("research", "Research"),
    ("get_current_datetime", "Date and time"),
];

const CODE_TOOLS: &[(&str, &str)] = &[
    ("list_workspace_files", "List files"),
    ("search_workspace", "Search code"),
    ("read_workspace_file", "Read file"),
];

const MUTED: Color32 = Color32::from_rgb(188, 177, 179);
pub const ACCENT: Color32 = Color32::from_rgb(245, 151, 165);
pub const RED: Color32 = Color32::from_rgb(145, 44, 64);
const POLL_INTERVAL: Duration = Duration::from_millis(700);

pub fn primary(label: &str) -> egui::Button<'_> {
    egui::Button::new(label)
        .fill(RED)
        .min_size(egui::vec2(58.0, 32.0))
}

#[derive(Deserialize)]
struct Accepted {
    #[serde(alias = "run_id")]
    id: String,
    session_id: Option<String>,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
struct Activity {
    id: String,
    name: String,
    status: String,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Answer {
    Run { final_text: String },
    Job(String),
}

#[derive(Deserialize)]
struct Status {
    status: String,
    result: Option<Answer>,
    error: Option<String>,
    tool_activity: Option<Vec<Activity>>,
}

struct Message {
    text: String,
    assistant_model: Option<String>,
    activity: Vec<Activity>,
}

struct Submission {
    draft: String,
    text: String,
    model: String,
}

struct Pending {
    id: String,
    message: usize,
    model: String,
    draft: String,
}

pub struct CodeContext<'a> {
    pub directory: Option<&'a str>,
    pub checking: bool,
    pub loading_models: bool,
}

#[derive(Default)]
pub struct Chat {
    draft: String,
    messages: Vec<Message>,
    session_id: Option<String>,
    submitting: Option<(Submission, Reply<Accepted>)>,
    pending: Option<Pending>,
    polling: Option<Reply<Status>>,
    next_poll: Option<Instant>,
    error: String,
    phase: &'static str,
    scroll_latest: bool,
    focus_editor: bool,
    composing: bool,
}

impl Chat {
    fn busy(&self) -> bool {
        self.submitting.is_some() || self.polling.is_some() || self.next_poll.is_some()
    }

    fn accept(&mut self, accepted: Accepted, submission: Submission, code: bool) {
        self.session_id = accepted.session_id;
        if (code && self.draft == submission.draft)
            || (!code && self.draft.trim() == submission.text)
        {
            self.draft.clear();
        }
        self.pending = Some(Pending {
            id: accepted.id,
            message: self.messages.len(),
            model: submission.model,
            draft: submission.draft,
        });
        self.messages.push(Message {
            text: submission.text,
            assistant_model: None,
            activity: vec![],
        });
        self.scroll_latest = true;
        self.next_poll = Some(Instant::now());
    }

    fn apply_status(&mut self, status: Status, code: bool) {
        let Some(pending) = &self.pending else { return };
        if let Some(activity) = status.tool_activity {
            let existing = &mut self.messages[pending.message].activity;
            if *existing != activity {
                self.scroll_latest |= !activity.is_empty();
                *existing = activity;
            }
        }
        match status.status.as_str() {
            "queued" | "running" => {
                if code {
                    self.phase = if status.status == "queued" {
                        "Queued for the worker…"
                    } else {
                        "Inspecting the project…"
                    };
                }
                self.next_poll = Some(Instant::now() + POLL_INTERVAL);
            }
            outcome => {
                let pending = self.pending.take().expect("pending request");
                if matches!(outcome, "completed" | "waiting_input") {
                    let text = match status.result {
                        Some(Answer::Run { final_text }) | Some(Answer::Job(final_text)) => {
                            final_text
                        }
                        None => String::new(),
                    };
                    self.messages.push(Message {
                        text,
                        assistant_model: Some(pending.model),
                        activity: vec![],
                    });
                    self.scroll_latest = true;
                } else {
                    if code && self.draft.is_empty() {
                        self.draft = pending.draft;
                    }
                    let title = if code { "SuCode" } else { "SuChat" };
                    self.error = status
                        .error
                        .filter(|error| !error.is_empty())
                        .unwrap_or_else(|| {
                            format!("{title} request ended with status: {outcome}.")
                        });
                }
            }
        }
    }

    // Returns true when SuCode should refresh its installed models after a submit failure.
    pub fn update(&mut self, api: &Api, ctx: &egui::Context, code: bool) -> bool {
        let mut refresh_models = false;
        if let Some((_, reply)) = &self.submitting {
            if let Some(result) = try_receive(reply) {
                let (submission, _) = self.submitting.take().expect("active submission");
                match result {
                    Ok(accepted) => self.accept(accepted, submission, code),
                    Err(error) => {
                        self.error = error;
                        refresh_models = code;
                    }
                }
            }
        }
        if let Some(result) = receive(&mut self.polling) {
            match result {
                Ok(status) => self.apply_status(status, code),
                Err(error) => self.error = error,
            }
        }
        if let Some(next) = self.next_poll {
            let delay = next.saturating_duration_since(Instant::now());
            if delay.is_zero() {
                self.next_poll = None;
                if let Some(pending) = &self.pending {
                    let operation = if code { "get_code_job" } else { "get_run" };
                    self.polling = Some(api.request(operation, None, Some(pending.id.clone())));
                }
            } else {
                ctx.request_repaint_after(delay);
            }
        }
        refresh_models
    }

    fn submit(&mut self, view: &ChatView<'_>, model: &str, tools: Vec<&str>) {
        let text = self.draft.trim();
        let submission = Submission {
            draft: self.draft.clone(),
            text: text.into(),
            model: model.into(),
        };
        let mut payload = json!({ "message": text, "tools": tools });
        let operation = if let Some(code) = &view.code {
            payload["workspace"] = json!(code.directory);
            payload["model"] = json!(model);
            self.phase = "Submitting question…";
            "create_code_job"
        } else {
            if let Some(session) = &self.session_id {
                payload["session_id"] = json!(session);
            }
            if view
                .catalog
                .is_some_and(|catalog| catalog.provider == "ollama")
            {
                payload["model"] = json!(model);
            }
            self.phase = "Waiting for Suto…";
            "create_run"
        };
        self.error.clear();
        self.submitting = Some((submission, view.api.request(operation, Some(payload), None)));
    }

    pub fn show(
        &mut self,
        ui: &mut egui::Ui,
        view: ChatView<'_>,
        selected_model: &mut String,
        selected_tools: &mut Vec<String>,
        header_action: impl FnOnce(&mut egui::Ui),
        workspace: impl FnOnce(&mut egui::Ui),
    ) -> ChatAction {
        let code = view.code.is_some();
        let (id, title, empty, placeholder) = if code {
            (
                "sucode",
                "SuCode",
                "Choose a folder and draft a question about your code.",
                "Ask SuCode about your project…",
            )
        } else {
            (
                "suchat",
                "SuChat",
                "Start a conversation",
                "Message SuChat…",
            )
        };
        let mut action = ChatAction::None;
        ui.horizontal(|ui| {
            ui.heading(RichText::new(title).size(21.0));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                header_action(ui);
                let reset = !self.busy()
                    && !(code && self.pending.is_some())
                    && (!self.draft.is_empty() || !self.messages.is_empty());
                if ui
                    .add_enabled(
                        reset,
                        egui::Button::new(if code { "Clear" } else { "New chat" }),
                    )
                    .clicked()
                {
                    *self = Self {
                        focus_editor: true,
                        ..Self::default()
                    };
                }
            });
        });
        ui.separator();

        egui::Panel::bottom(egui::Id::new((id, "compose")))
            .resizable(false)
            .show_separator_line(false)
            .default_size(150.0)
            .min_size(0.0)
            .frame(egui::Frame::NONE.inner_margin(egui::Margin::symmetric(0, 10)))
            .show(ui, |ui| {
                let active_model = view
                    .catalog
                    .and_then(|catalog| catalog.active_model(selected_model));
                let error = if !self.error.is_empty() {
                    &self.error
                } else if !code && active_model.is_none() {
                    view.model_error
                } else {
                    ""
                };
                if !error.is_empty() {
                    ui.colored_label(ACCENT, error);
                }
                egui::Frame::new()
                    .fill(Color32::from_gray(41))
                    .corner_radius(17)
                    .inner_margin(12)
                    .show(ui, |ui| {
                        workspace(ui);
                        let editor = ui.id().with("draft");
                        if std::mem::take(&mut self.focus_editor) {
                            ui.memory_mut(|memory| memory.request_focus(editor));
                        }
                        let read_only = code && (self.busy() || self.pending.is_some());
                        let focused = ui.memory(|memory| memory.has_focus(editor));
                        if !focused {
                            self.composing = false;
                        }
                        let send_key = !read_only
                            && focused
                            && ui.input_mut(|input| {
                                composer_enter(
                                    &mut input.events,
                                    &mut self.composing,
                                    view.enter_to_send,
                                )
                            });
                        let mut readonly;
                        let text: &mut dyn egui::TextBuffer = if read_only {
                            readonly = self.draft.as_str();
                            &mut readonly
                        } else {
                            &mut self.draft
                        };
                        let mut layouter = |ui: &egui::Ui, text: &dyn egui::TextBuffer, width| {
                            let mut job = message_layout(text.as_str(), Color32::from_gray(227));
                            job.wrap.max_width = width;
                            job.keep_trailing_whitespace = true;
                            ui.fonts_mut(|fonts| fonts.layout_job(job))
                        };
                        let edit = egui::TextEdit::multiline(text)
                            .id(editor)
                            .frame(egui::Frame::NONE)
                            .desired_width(f32::INFINITY)
                            .desired_rows(3)
                            .char_limit(8000)
                            .layouter(&mut layouter)
                            .hint_text(placeholder);
                        egui::ScrollArea::vertical()
                            .id_salt("draft scroll")
                            .max_height(
                                (ui.ctx().content_rect().height() * 0.27).clamp(60.0, 174.0),
                            )
                            .auto_shrink([false, true])
                            .show(ui, |ui| {
                                let output = edit.show(ui);
                                let moved = output.response.response.changed()
                                    || ui.input(|input| {
                                        input.events.iter().any(|event| {
                                            matches!(
                                                event,
                                                egui::Event::Key {
                                                    pressed: true,
                                                    key: Key::ArrowUp
                                                        | Key::ArrowDown
                                                        | Key::Home
                                                        | Key::End
                                                        | Key::PageUp
                                                        | Key::PageDown,
                                                    ..
                                                }
                                            )
                                        })
                                    });
                                if moved && output.response.response.has_focus() {
                                    if let Some(cursor) = output.cursor_range {
                                        let cursor = output.galley.pos_from_cursor(cursor.primary);
                                        ui.scroll_to_rect(
                                            cursor.translate(output.galley_pos.to_vec2()),
                                            None,
                                        );
                                    }
                                }
                            });

                        let mut click_send = false;
                        ui.horizontal_wrapped(|ui| {
                            ui.set_height(32.0);
                            if let Some(model) = active_model {
                                if let Some(catalog) =
                                    view.catalog.filter(|value| value.provider == "ollama")
                                {
                                    ui.add_enabled_ui(!self.busy(), |ui| {
                                        model_picker(ui, catalog, selected_model, model);
                                    });
                                } else {
                                    ui.label(RichText::new(format!("Model  {model}")).color(MUTED));
                                }
                            } else {
                                if let Some(code) = &view.code {
                                    if ui
                                        .add_enabled(
                                            !code.loading_models,
                                            egui::Button::new("Refresh models"),
                                        )
                                        .clicked()
                                    {
                                        action = ChatAction::RefreshModels;
                                    }
                                }
                                if ui.button("Set up model").clicked() {
                                    action = ChatAction::Settings;
                                }
                            }

                            let options = if code { CODE_TOOLS } else { CHAT_TOOLS };
                            tool_menu(
                                ui,
                                options,
                                selected_tools,
                                self.busy(),
                                code,
                                view.search_error,
                            );
                            let tools = message_tools(options, selected_tools, view.search_error);
                            let model = view
                                .catalog
                                .and_then(|catalog| catalog.active_model(selected_model));
                            let blocker = self.blocker(
                                view.code.as_ref(),
                                model,
                                tools.is_empty(),
                                view.model_error,
                            );
                            ui.with_layout(
                                egui::Layout::right_to_left(egui::Align::Center),
                                |ui| {
                                    if self.pending.is_some() && !self.busy() {
                                        if ui.add(primary("Check reply")).clicked() {
                                            self.error.clear();
                                            self.next_poll = Some(Instant::now());
                                            ui.ctx().request_repaint();
                                        }
                                    } else {
                                        let enabled = !self.busy()
                                            && model.is_some()
                                            && !self.draft.trim().is_empty()
                                            && blocker.is_none();
                                        click_send =
                                            ui.add_enabled(enabled, primary("Send")).clicked();
                                    }
                                },
                            );
                        });
                        let tools = message_tools(
                            if code { CODE_TOOLS } else { CHAT_TOOLS },
                            selected_tools,
                            view.search_error,
                        );
                        let model = view
                            .catalog
                            .and_then(|catalog| catalog.active_model(selected_model));
                        if let Some(model) = model.filter(|model| {
                            self.blocker(
                                view.code.as_ref(),
                                Some(model),
                                tools.is_empty(),
                                view.model_error,
                            )
                            .is_none()
                        }) {
                            if (click_send || send_key)
                                && !self.busy()
                                && self.pending.is_none()
                                && !self.draft.trim().is_empty()
                            {
                                self.submit(&view, model, tools);
                            }
                        }
                    });
                let model = view
                    .catalog
                    .and_then(|catalog| catalog.active_model(selected_model));
                let hint = if code && (self.busy() || self.pending.is_some()) {
                    None
                } else {
                    self.blocker(
                        view.code.as_ref(),
                        model,
                        selected_tools.is_empty(),
                        view.model_error,
                    )
                    .or(view
                        .enter_to_send
                        .then_some("Enter to send · Shift + Enter for a new line"))
                };
                if let Some(hint) = hint {
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        ui.label(RichText::new(hint).small().color(MUTED));
                    });
                }
            });

        let follow_latest = std::mem::take(&mut self.scroll_latest);
        egui::ScrollArea::vertical()
            .id_salt((id, "transcript"))
            .min_scrolled_height(0.0)
            .auto_shrink([false; 2])
            .show(ui, |ui| {
                ui.add_space(12.0);
                if self.messages.is_empty() {
                    ui.add_space(24.0);
                    ui.label(RichText::new(empty).color(MUTED));
                }
                for (position, message) in self.messages.iter().enumerate() {
                    if position != 0 {
                        ui.separator();
                    }
                    ui.push_id(position, |ui| {
                        ui.horizontal_wrapped(|ui| {
                            if let Some(model) = &message.assistant_model {
                                ui.label(RichText::new("Suto").strong().color(ACCENT));
                                ui.label(RichText::new(model).small().color(MUTED));
                            } else {
                                ui.label(RichText::new("You").strong().color(MUTED));
                            }
                        });
                        ui.add(
                            egui::Label::new(message_layout(
                                &message.text,
                                Color32::from_gray(227),
                            ))
                            .wrap()
                            .selectable(true),
                        );
                        for call in &message.activity {
                            let label = CHAT_TOOLS
                                .iter()
                                .chain(CODE_TOOLS)
                                .find(|(name, _)| *name == call.name)
                                .map_or(call.name.as_str(), |(_, label)| label);
                            let status = match call.status.as_str() {
                                "running" => "Running…",
                                "completed" => "Done",
                                "failed" => "Failed",
                                "stopped" => "Stopped",
                                other => other,
                            };
                            ui.label(
                                RichText::new(format!("{label}   {status}"))
                                    .small()
                                    .color(MUTED),
                            );
                        }
                        ui.add_space(8.0);
                    });
                }
                if self.busy() {
                    ui.label(RichText::new(self.phase).small().color(MUTED));
                }
                if follow_latest {
                    ui.scroll_to_cursor_animation(
                        Some(egui::Align::BOTTOM),
                        egui::style::ScrollAnimation::none(),
                    );
                }
            });
        action
    }

    fn blocker<'a>(
        &self,
        code: Option<&CodeContext<'_>>,
        model: Option<&str>,
        no_tools: bool,
        model_error: &'a str,
    ) -> Option<&'a str> {
        let code = code?;
        if code.checking {
            Some("Checking project folder…")
        } else if code.directory.is_none() {
            Some("Choose a project folder.")
        } else if code.loading_models {
            Some("Checking installed Ollama models…")
        } else if model.is_none() {
            Some(if model_error.is_empty() {
                "Select an installed Ollama model with tool calling."
            } else {
                model_error
            })
        } else if no_tools {
            Some("Enable at least one Tool.")
        } else if self.draft.trim().is_empty() {
            Some("Enter a question about your project.")
        } else {
            None
        }
    }
}

pub enum ChatAction {
    None,
    Settings,
    RefreshModels,
}

pub struct ChatView<'a> {
    pub api: &'a Api,
    pub catalog: Option<&'a Catalog>,
    pub model_error: &'a str,
    pub search_error: bool,
    pub enter_to_send: bool,
    pub code: Option<CodeContext<'a>>,
}

fn message_layout(text: &str, color: Color32) -> egui::text::LayoutJob {
    let mut format = egui::TextFormat::simple(egui::FontId::proportional(15.0), color);
    format.line_height = Some(23.0);
    egui::text::LayoutJob::simple_format(text.to_owned(), format)
}

fn composer_enter(
    events: &mut Vec<egui::Event>,
    composing: &mut bool,
    send_on_enter: bool,
) -> bool {
    let mut ime_event = *composing;
    for event in events.iter() {
        if let egui::Event::Ime(event) = event {
            ime_event = true;
            match event {
                egui::ImeEvent::Preedit { text, .. } => *composing = !text.is_empty(),
                egui::ImeEvent::Commit(_) => *composing = false,
                _ => {}
            }
        }
    }
    let mut submit = false;
    events.retain_mut(|event| {
        if let egui::Event::Key {
            key: Key::Enter,
            pressed: true,
            modifiers,
            repeat,
            ..
        } = event
        {
            // IME commit arrives separately. Don't insert a line break or send it.
            if ime_event {
                return false;
            }
            if send_on_enter && *modifiers == Modifiers::NONE {
                submit |= !*repeat;
                return false;
            }
            // egui's default return shortcut skips Ctrl/Super combinations.
            *modifiers = Modifiers::NONE;
        }
        true
    });
    submit
}

fn restore_popup_focus(ui: &egui::Ui, button: &egui::Response, popup: &egui::Popup<'_>) {
    if popup.is_open() && ui.input(|input| input.key_pressed(Key::Escape)) {
        button.request_focus();
    }
}

fn model_picker(ui: &mut egui::Ui, catalog: &Catalog, selected: &mut String, model: &str) {
    let button = ui.add(
        egui::Button::new(format!("Model  {model}"))
            .truncate()
            .min_size(egui::vec2(0.0, 32.0))
            .corner_radius(7),
    );
    let popup = egui::Popup::from_toggle_button_response(&button).align(egui::RectAlign::TOP_START);
    restore_popup_focus(ui, &button, &popup);
    let just_opened = button.clicked();
    popup.show(|ui| {
        let up = ui.input(|input| input.key_pressed(Key::ArrowUp));
        let down = ui.input(|input| input.key_pressed(Key::ArrowDown));
        egui::ScrollArea::vertical()
            .max_height(270.0)
            .show(ui, |ui| {
                let mut options = Vec::with_capacity(catalog.models.len());
                let mut focus = None;
                for (index, name) in catalog.models.iter().enumerate() {
                    let option = ui.selectable_label(name == selected, name);
                    if just_opened && name == selected {
                        focus = Some(index);
                    }
                    if option.has_focus() && (up || down) {
                        ui.memory_mut(|memory| memory.move_focus(egui::FocusDirection::None));
                        focus = Some(if down {
                            (index + 1).min(catalog.models.len() - 1)
                        } else {
                            index.saturating_sub(1)
                        });
                    }
                    if option.clicked() {
                        *selected = name.clone();
                        button.request_focus();
                        ui.close();
                    }
                    options.push(option);
                }
                if let Some(option) = focus.and_then(|index| options.get(index)) {
                    option.request_focus();
                    option.scroll_to_me(None);
                }
            });
    });
}

fn available(name: &str, search_error: bool) -> bool {
    !search_error || !matches!(name, "search_web" | "research")
}

fn message_tools<'a>(
    options: &'a [(&str, &str)],
    selected: &[String],
    search_error: bool,
) -> Vec<&'a str> {
    options
        .iter()
        .map(|(name, _)| *name)
        .filter(|name| available(name, search_error) && selected.iter().any(|value| value == name))
        .collect()
}

fn tool_menu(
    ui: &mut egui::Ui,
    options: &[(&str, &str)],
    selected: &mut Vec<String>,
    busy: bool,
    code: bool,
    search_error: bool,
) {
    let count = message_tools(options, selected, search_error).len();
    let label = if count == 0 {
        "Tools".to_owned()
    } else {
        format!("Tools  {count}")
    };
    let button = ui.add(
        egui::Button::new(label)
            .min_size(egui::vec2(0.0, 32.0))
            .corner_radius(7),
    );
    let popup = egui::Popup::from_toggle_button_response(&button)
        .align(egui::RectAlign::TOP_START)
        .close_behavior(egui::PopupCloseBehavior::CloseOnClickOutside);
    restore_popup_focus(ui, &button, &popup);
    popup.show(|ui| {
        ui.set_min_width(180.0);
        if !code {
            let all = count
                == options
                    .iter()
                    .filter(|(name, _)| available(name, search_error))
                    .count();
            ui.horizontal(|ui| {
                ui.label("Message tools");
                if ui
                    .add_enabled(
                        !busy,
                        egui::Button::new(if all { "Clear" } else { "Select all" }),
                    )
                    .clicked()
                {
                    if all {
                        selected.clear();
                    } else {
                        for (name, _) in options {
                            if available(name, search_error)
                                && !selected.iter().any(|value| value == name)
                            {
                                selected.push((*name).into());
                            }
                        }
                    }
                }
            });
            ui.separator();
        }
        for (name, label) in options {
            let mut checked = selected.iter().any(|value| value == name);
            if ui
                .add_enabled(
                    !busy && available(name, search_error),
                    egui::Checkbox::new(&mut checked, *label),
                )
                .changed()
            {
                if checked {
                    selected.push((*name).into());
                } else {
                    selected.retain(|value| value != name);
                }
            }
        }
        if search_error {
            ui.colored_label(ACCENT, "Web search is offline. Start services in Settings.");
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enter_to_send_respects_modifiers_preference_and_ime_confirmation() {
        let enter = |modifiers| egui::Event::Key {
            key: Key::Enter,
            physical_key: Some(Key::Enter),
            pressed: true,
            repeat: false,
            modifiers,
        };
        let mut composing = false;
        for (mods, preference) in [
            (Modifiers::SHIFT, true),
            (Modifiers::CTRL, true),
            (Modifiers::NONE, false),
        ] {
            let mut events = vec![enter(mods)];
            assert!(!composer_enter(&mut events, &mut composing, preference));
            assert_eq!(events, [enter(Modifiers::NONE)]);
        }
        let mut events = vec![egui::Event::Ime(egui::ImeEvent::Preedit {
            text: "ก่".into(),
            active_range_chars: None,
        })];
        assert!(!composer_enter(&mut events, &mut composing, true));
        assert!(composing);
        let commit = egui::Event::Ime(egui::ImeEvent::Commit("ก่".into()));
        let mut events = vec![enter(Modifiers::NONE), commit.clone()];
        assert!(!composer_enter(&mut events, &mut composing, true));
        assert_eq!(events, [commit]);
        assert!(!composing);
        let mut events = vec![enter(Modifiers::NONE)];
        assert!(composer_enter(&mut events, &mut composing, true));
        assert!(events.is_empty());
    }

    #[test]
    fn accepted_chat_preserves_edits_and_tracks_activity_until_reply() {
        let mut chat = Chat {
            draft: "ข้อความถัดไป".into(),
            ..Chat::default()
        };
        chat.accept(
            Accepted {
                id: "run".into(),
                session_id: Some("session".into()),
            },
            Submission {
                draft: "สวัสดี".into(),
                text: "สวัสดี".into(),
                model: "local".into(),
            },
            false,
        );
        assert_eq!(chat.draft, "ข้อความถัดไป");
        assert_eq!(chat.session_id.as_deref(), Some("session"));
        let decode = |raw| serde_json::from_str(raw).unwrap();
        chat.apply_status(decode(r#"{"status":"running","tool_activity":[{"id":"1","name":"research","status":"running"}]}"#), false);
        assert_eq!(chat.messages[0].activity[0].status, "running");
        chat.apply_status(decode(r#"{"status":"waiting_input","result":{"final_text":"ต้องการข้อมูลอะไรเพิ่ม"},"tool_activity":[{"id":"1","name":"research","status":"stopped"}]}"#), false);
        assert!(chat.pending.is_none());
        assert_eq!(chat.messages[0].activity[0].status, "stopped");
        assert_eq!(chat.messages[1].text, "ต้องการข้อมูลอะไรเพิ่ม");
    }

    #[test]
    fn failed_code_job_restores_draft() {
        let mut chat = Chat {
            draft: "  Where?\n".into(),
            ..Chat::default()
        };
        chat.accept(
            Accepted {
                id: "job_12345678".into(),
                session_id: None,
            },
            Submission {
                draft: chat.draft.clone(),
                text: "Where?".into(),
                model: "local".into(),
            },
            true,
        );
        assert_eq!(chat.draft, "");
        chat.apply_status(
            serde_json::from_str(r#"{"status":"failed","error":"Worker unavailable"}"#).unwrap(),
            true,
        );
        assert_eq!(chat.draft, "  Where?\n");
        assert_eq!(chat.error, "Worker unavailable");
        assert!(chat.pending.is_none());
    }
}
