use eframe::egui;
use serde::Deserialize;

use crate::{
    api::{receive, Api, Catalog, Reply},
    chat::{Chat, ChatAction, ChatView, CodeContext, ACCENT},
    transport,
};

#[derive(Deserialize)]
struct Selection {
    workspace: Option<String>,
}

enum FolderAction {
    Choose,
    Clear,
}

pub struct SuCode {
    chat: Chat,
    directory: Option<String>,
    selecting: Option<Reply<Selection>>,
    folder_error: String,
    models: Option<Catalog>,
    loading_models: Option<Reply<Catalog>>,
    model_error: String,
    tools: Vec<String>,
}

impl Default for SuCode {
    fn default() -> Self {
        Self {
            chat: Chat::default(),
            directory: None,
            selecting: None,
            folder_error: String::new(),
            models: None,
            loading_models: None,
            model_error: String::new(),
            tools: vec!["search_workspace".into(), "read_workspace_file".into()],
        }
    }
}

impl SuCode {
    pub fn refresh_models(&mut self, api: &Api) {
        if self.loading_models.is_none() {
            self.model_error.clear();
            self.loading_models = Some(api.request("sucode_models", None, None));
        }
    }

    pub fn update(&mut self, api: &Api, ctx: &egui::Context, model: &mut String) {
        if self.chat.update(api, ctx, true) {
            self.refresh_models(api);
        }
        if let Some(result) = receive(&mut self.loading_models) {
            match result {
                Ok(catalog) => {
                    catalog.choose_default(model);
                    self.model_error = catalog.error.clone().unwrap_or_default();
                    self.models = Some(catalog);
                }
                Err(error) => {
                    self.models = None;
                    self.model_error = error;
                }
            }
        }
        if let Some(result) = receive(&mut self.selecting) {
            match result {
                Ok(selection) => self.directory = selection.workspace,
                Err(error) => self.folder_error = error,
            }
        }
    }

    pub fn show(
        &mut self,
        ui: &mut egui::Ui,
        api: &Api,
        model: &mut String,
        mascot: impl FnOnce(&mut egui::Ui),
    ) -> bool {
        let view = ChatView {
            api,
            catalog: self.models.as_ref(),
            model_error: &self.model_error,
            search_error: false,
            enter_to_send: true,
            code: Some(CodeContext {
                directory: self.directory.as_deref(),
                checking: self.selecting.is_some(),
                loading_models: self.loading_models.is_some(),
            }),
        };
        let mut folder = None;
        let action = self
            .chat
            .show(ui, view, model, &mut self.tools, mascot, |ui| {
                ui.horizontal(|ui| {
                    let label = if self.selecting.is_some() {
                        "Opening…"
                    } else if self.directory.is_some() {
                        "Change folder"
                    } else {
                        "Choose folder"
                    };
                    if ui
                        .add_enabled(self.selecting.is_none(), egui::Button::new(label))
                        .clicked()
                    {
                        folder = Some(FolderAction::Choose);
                    }
                    if let Some(directory) = &self.directory {
                        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                            if ui
                                .add_enabled(self.selecting.is_none(), egui::Button::new("×"))
                                .on_hover_text("Remove project folder")
                                .clicked()
                            {
                                folder = Some(FolderAction::Clear);
                            }
                            ui.add(
                                egui::Label::new(
                                    egui::RichText::new(directory).monospace().size(12.0),
                                )
                                .truncate(),
                            )
                            .on_hover_text(directory);
                        });
                    }
                });
                if !self.folder_error.is_empty() {
                    ui.colored_label(ACCENT, &self.folder_error);
                }
            });
        if let Some(folder) = folder {
            self.folder_error.clear();
            self.selecting = Some(match folder {
                FolderAction::Clear => api.request("clear_code_workspace", None, None),
                FolderAction::Choose => {
                    let previous = self.directory.clone();
                    api.spawn(move |client, key| async move {
                        let key = key.get()?;
                        let mut picker = tokio::process::Command::from(
                            transport::workspace_picker(previous.as_deref()),
                        );
                        let selection = transport::workspace_selection(
                            picker.kill_on_drop(true).output().await,
                        )?;
                        if let Some(directory) = &selection {
                            transport::set_workspace(&client, key, directory).await?;
                        }
                        Ok(Selection {
                            workspace: selection.or(previous),
                        })
                    })
                }
            });
        }
        if matches!(action, ChatAction::RefreshModels) {
            self.refresh_models(api);
        }
        matches!(action, ChatAction::Settings)
    }
}
