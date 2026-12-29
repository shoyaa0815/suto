use eframe::egui;
use serde::Deserialize;
use serde_json::json;

use crate::{
    api::{receive, try_receive, Api, Catalog, Reply},
    chat::{primary, ACCENT},
};

#[derive(Deserialize)]
struct Services {
    local_catalog: Catalog,
    search_error: Option<String>,
}

#[derive(Default)]
pub struct Settings {
    local: Option<Catalog>,
    checking_local: Option<Reply<Catalog>>,
    local_error: String,
    starting: Option<Reply<Services>>,
    service_error: String,
    services_checked: bool,
    pub search_error: Option<String>,
    key_change: Option<(bool, Reply<Catalog>)>,
    key_error: String,
    key_removed: bool,
    key_form: KeyForm,
}

#[derive(Default)]
struct KeyForm {
    editing: bool,
    api_key: String,
    model: Option<String>,
}

#[derive(Default)]
pub struct Updates {
    pub reload_models: bool,
    pub key_catalog: Option<Catalog>,
}

impl Settings {
    pub fn open(&mut self, api: &Api) {
        self.close_form();
        self.refresh(api);
    }

    pub fn close_form(&mut self) {
        self.key_form = KeyForm::default();
        self.key_error.clear();
        self.key_removed = false;
    }

    fn refresh(&mut self, api: &Api) {
        if self.checking_local.is_none() && self.starting.is_none() {
            self.local_error.clear();
            self.checking_local = Some(api.request("local_models", None, None));
        }
    }

    pub fn update(&mut self) -> Updates {
        let mut updates = Updates::default();
        if let Some(result) = receive(&mut self.checking_local) {
            match result {
                Ok(catalog) => self.local = Some(catalog),
                Err(error) => self.local_error = error,
            }
        }
        if let Some(result) = receive(&mut self.starting) {
            match result {
                Ok(services) => {
                    self.local = Some(services.local_catalog);
                    self.search_error = services.search_error;
                    self.services_checked = true;
                    updates.reload_models = true;
                }
                Err(error) => self.service_error = error,
            }
        }
        if let Some((clear, reply)) = &self.key_change {
            if let Some(result) = try_receive(reply) {
                let clear = *clear;
                self.key_change = None;
                match result {
                    Ok(catalog) => {
                        self.close_form();
                        self.key_removed = clear;
                        updates.key_catalog = Some(catalog);
                    }
                    Err(error) => self.key_error = error,
                }
            }
        }
        updates
    }

    pub fn show(
        &mut self,
        ui: &mut egui::Ui,
        api: &Api,
        catalog: Option<&Catalog>,
        loading_models: bool,
    ) {
        egui::ScrollArea::vertical()
            .auto_shrink([false, false])
            .show(ui, |ui| {
                ui.add_space(18.0);
                ui.heading(egui::RichText::new("Settings").size(28.0));
                ui.add_space(18.0);
                self.services(ui, api);
                ui.add_space(16.0);
                self.api_key(ui, api, catalog, loading_models);
                ui.add_space(16.0);
                ui.label("Edit config.yaml and restart Suto to change runtime defaults.");
            });
    }

    fn services(&mut self, ui: &mut egui::Ui, api: &Api) {
        let starting = self.starting.is_some();
        let refreshing = self.checking_local.is_some();
        let ollama_error = if self.local_error.is_empty() {
            self.local
                .as_ref()
                .and_then(|catalog| catalog.error.as_deref())
        } else {
            Some(self.local_error.as_str())
        };
        let ready = self.local.is_some() && ollama_error.is_none();
        let retry = !self.service_error.is_empty()
            || (self.services_checked && (ollama_error.is_some() || self.search_error.is_some()));
        let mut start = false;
        ui.horizontal_wrapped(|ui| {
            ui.heading("Local services");
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                let label = if starting {
                    "Starting…"
                } else if retry {
                    "Retry services"
                } else {
                    "Start services"
                };
                start = ui.add_enabled(!starting, primary(label)).clicked();
            });
        });
        ui.label("Run Ollama for local models and enable web search.");
        if !self.service_error.is_empty() {
            ui.colored_label(ACCENT, &self.service_error);
        }
        let ollama = if starting {
            "Starting…"
        } else if refreshing {
            "Checking…"
        } else if ollama_error.is_some() {
            "Unavailable"
        } else if ready {
            "Ready"
        } else {
            "Not checked yet"
        };
        let search = if starting {
            "Starting…"
        } else if self.search_error.is_some() {
            "Unavailable"
        } else if self.services_checked {
            "Ready"
        } else {
            "Not checked yet"
        };
        service_row(
            ui,
            "Ollama",
            ollama,
            (!starting && !refreshing).then_some(ollama_error).flatten(),
        );
        service_row(
            ui,
            "Web search",
            search,
            (!starting)
                .then_some(self.search_error.as_deref())
                .flatten(),
        );
        ui.add_space(12.0);
        let mut refresh = false;
        ui.horizontal_wrapped(|ui| {
            ui.strong("Installed models");
            let label = if refreshing {
                "Refreshing…"
            } else {
                "Refresh models"
            };
            refresh = ui
                .add_enabled(!refreshing && !starting, egui::Button::new(label))
                .clicked();
        });
        match &self.local {
            Some(catalog) if ready && !catalog.models.is_empty() => {
                for model in &catalog.models {
                    ui.monospace(model);
                }
            }
            _ if starting || refreshing => {
                ui.label("Checking for installed models…");
            }
            _ if ready => {
                ui.label("Install a model in Ollama, then select Refresh models.");
            }
            _ => {
                ui.label("Connect to Ollama to see installed models.");
            }
        }
        if start {
            self.checking_local = None;
            self.service_error.clear();
            self.local_error.clear();
            self.starting = Some(api.request("start_services", None, None));
        }
        if refresh {
            self.refresh(api);
        }
    }

    fn api_key(
        &mut self,
        ui: &mut egui::Ui,
        api: &Api,
        catalog: Option<&Catalog>,
        loading_models: bool,
    ) {
        ui.heading("SuChat API key");
        let Some((catalog, host)) =
            catalog.and_then(|value| Some((value, value.api_host.as_deref()?)))
        else {
            ui.label(if loading_models {
                "Loading provider settings…"
            } else {
                "Open Suto Desktop through main.py to configure an API key."
            });
            return;
        };
        ui.label(format!(
            "Connect to {host} for this session. Applying or removing a key opens a new chat."
        ));
        let busy = self.key_change.is_some();
        let mut clear = false;
        if catalog.api_key_active {
            ui.colored_label(
                egui::Color32::LIGHT_GREEN,
                format!("Key active for this session · {}", catalog.default_model),
            );
            ui.horizontal(|ui| {
                if catalog.api_allowed {
                    let label = if self.key_form.editing {
                        "Cancel change"
                    } else {
                        "Change key"
                    };
                    if ui.add_enabled(!busy, egui::Button::new(label)).clicked() {
                        let editing = !self.key_form.editing;
                        self.close_form();
                        self.key_form.editing = editing;
                        self.key_form.model = editing.then(|| catalog.default_model.clone());
                    }
                }
                let label = if self.key_change.as_ref().is_some_and(|(clear, _)| *clear) {
                    "Removing…"
                } else {
                    "Remove key"
                };
                clear = ui.add_enabled(!busy, egui::Button::new(label)).clicked();
            });
        } else if self.key_removed {
            ui.label("API key removed.");
        }
        if !catalog.api_allowed {
            ui.label(
                "Set an HTTPS provider URL in config.yaml and restart Suto to use an API key.",
            );
        } else if !catalog.api_key_active || self.key_form.editing {
            let model = self
                .key_form
                .model
                .get_or_insert_with(|| catalog.api_model.clone().unwrap_or_default());
            let mut apply = false;
            ui.add_enabled_ui(!busy, |ui| {
                let enter = ui.input(|input| input.key_pressed(egui::Key::Enter));
                ui.label("API key");
                let key_field = api_key_field(ui, &mut self.key_form.api_key);
                ui.label("Model ID");
                let model_field = ui.add(
                    egui::TextEdit::singleline(model)
                        .char_limit(256)
                        .hint_text("Enter the provider’s model ID"),
                );
                apply = ui.add(primary("Use API key")).clicked()
                    || (enter && (key_field.lost_focus() || model_field.lost_focus()));
            });
            if busy && !self.key_change.as_ref().is_some_and(|(clear, _)| *clear) {
                ui.label("Applying…");
            }
            if apply {
                let api_key = self.key_form.api_key.trim();
                let model = model.trim();
                self.key_removed = false;
                if api_key.is_empty() || model.is_empty() {
                    self.key_error = "Enter an API key and a model ID.".into();
                } else {
                    self.key_error.clear();
                    self.key_change = Some((
                        false,
                        api.request(
                            "set_api_key",
                            Some(json!({ "api_key": api_key, "model": model })),
                            None,
                        ),
                    ));
                }
            }
        }
        if clear {
            self.key_error.clear();
            self.key_change = Some((true, api.request("set_api_key", Some(json!({})), None)));
        }
        if !self.key_error.is_empty() {
            ui.colored_label(ACCENT, &self.key_error);
        }
    }
}

fn api_key_field(ui: &mut egui::Ui, key: &mut String) -> egui::Response {
    let mut output = egui::TextEdit::singleline(key)
        .password(true)
        .char_limit(4096)
        .hint_text("Paste API key")
        .show(ui);
    // egui's undo snapshots contain the unmasked text and outlive the form.
    output.state.clear_undoer();
    output.response.response
}

fn service_row(ui: &mut egui::Ui, name: &str, status: &str, error: Option<&str>) {
    ui.horizontal(|ui| {
        ui.add_sized(
            [92., 19.],
            egui::Label::new(egui::RichText::new(name).strong()),
        );
        let status = egui::RichText::new(status);
        ui.label(if status.text() == "Ready" {
            status.color(egui::Color32::LIGHT_GREEN)
        } else {
            status
        });
    });
    if let Some(error) = error {
        ui.label(error);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn api_key_field_clears_undo_snapshots() {
        egui::__run_test_ui(|ui| {
            let id = ui.next_auto_id();
            let mut state = egui::text_edit::TextEditState::default();
            let mut history = state.undoer();
            let current = (egui::text::CCursorRange::default(), String::new());
            history.add_undo(&(current.0, "dummy-test-key".into()));
            assert!(history.has_undo(&current));
            state.set_undoer(history);
            state.store(ui.ctx(), id);

            let response = api_key_field(ui, &mut String::new());

            assert_eq!(response.id, id);
            let history = egui::text_edit::TextEditState::load(ui.ctx(), id)
                .unwrap()
                .undoer();
            assert!(!history.has_undo(&current));
            assert!(!history.has_redo(&current));
        });
    }
}
