mod api;
mod chat;
mod mascot;
mod preferences;
mod settings;
mod sucode;

#[path = "../../shared/local_api.rs"]
mod transport;

use eframe::egui::{self, Color32, RichText};

use api::{receive, Api, Catalog, Reply};
use chat::{Chat, ChatAction, ChatView};
use preferences::{Preferences, Store};

const BACKGROUND: Color32 = Color32::from_gray(27);
const PANEL: Color32 = Color32::from_gray(18);

#[derive(Clone, Copy, PartialEq)]
enum Page {
    Home,
    Chat,
    Code,
    Mcp,
    Settings,
}

impl Page {
    const ALL: [Self; 5] = [
        Self::Home,
        Self::Chat,
        Self::Code,
        Self::Mcp,
        Self::Settings,
    ];

    fn title(self) -> &'static str {
        match self {
            Self::Home => "Home",
            Self::Chat => "SuChat",
            Self::Code => "SuCode",
            Self::Mcp => "MCP",
            Self::Settings => "Settings",
        }
    }
}

struct Desktop {
    api: Api,
    page: Page,
    preferences: Preferences,
    saved_preferences: Preferences,
    store: Option<Store>,
    preference_error: String,
    chat: Chat,
    code: sucode::SuCode,
    settings: settings::Settings,
    pip: mascot::Pip,
    catalog: Option<Catalog>,
    loading_models: Option<Reply<Catalog>>,
    model_error: String,
}

impl Desktop {
    fn navigate(&mut self, page: Page) {
        if page == self.page {
            if page == Page::Chat {
                self.load_models(false);
            }
            return;
        }
        if self.page == Page::Settings {
            self.settings.close_form();
        }
        self.page = page;
        match page {
            Page::Chat => self.load_models(false),
            Page::Settings => {
                self.load_models(false);
                self.settings.open(&self.api);
            }
            Page::Code => self.code.refresh_models(&self.api),
            Page::Home => self.pip.enter_home(),
            Page::Mcp => {}
        }
    }

    fn load_models(&mut self, force: bool) {
        if force || self.loading_models.is_none() {
            self.loading_models = Some(self.api.request("models", None, None));
        }
    }

    fn apply_catalog(&mut self, catalog: Catalog) {
        catalog.choose_default(&mut self.preferences.chat_model);
        self.model_error = catalog.error.clone().unwrap_or_default();
        self.catalog = Some(catalog);
    }

    fn save_preferences(&mut self) {
        if self.preferences != self.saved_preferences {
            if let Some(store) = &self.store {
                if self.preference_error.is_empty() && store.save(&self.preferences).is_err() {
                    self.preference_error = "Could not save Suto Desktop preferences.".into();
                }
            }
            self.saved_preferences = self.preferences.clone();
        }
    }

    fn sidebar(&mut self, ui: &mut egui::Ui, compact: bool) {
        for page in Page::ALL {
            let label = RichText::new(page.title()).size(15.0);
            let selected = self.page == page;
            let button = if compact {
                egui::Button::new(label).corner_radius(18)
            } else {
                egui::Button::new(()).left_text(label).corner_radius(20)
            };
            let button = button.frame_when_inactive(selected);
            let button = if selected {
                button.fill(chat::RED).stroke(egui::Stroke::NONE)
            } else {
                button
            };
            let response = if compact {
                ui.add(button.min_size(egui::vec2(60.0, 34.0)))
            } else {
                ui.add_sized([ui.available_width(), 42.0], button)
            };
            if response.clicked() {
                self.navigate(page);
            }
        }
    }
}

impl eframe::App for Desktop {
    fn logic(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        if let Some(result) = receive(&mut self.loading_models) {
            match result {
                Ok(catalog) => self.apply_catalog(catalog),
                Err(error) => self.model_error = error,
            }
        }
        let updates = self.settings.update();
        if updates.reload_models {
            self.load_models(true);
        }
        if let Some(catalog) = updates.key_catalog {
            self.loading_models = None;
            self.chat = Chat::default();
            self.pip.reset_pet(false);
            self.apply_catalog(catalog);
        }
        self.chat.update(&self.api, ctx, false);
        self.code
            .update(&self.api, ctx, &mut self.preferences.code_model);
        self.save_preferences();
    }

    fn ui(&mut self, ui: &mut egui::Ui, _: &mut eframe::Frame) {
        let compact = ui.available_width() <= 680.0;
        let narrow = ui.available_width() <= 960.0;
        egui::Panel::top("top bar")
            .resizable(false)
            .show_separator_line(false)
            .exact_size(if compact { 66.0 } else { 80.0 })
            .frame(
                egui::Frame::new()
                    .fill(BACKGROUND)
                    .inner_margin(egui::Margin::symmetric(22, 0)),
            )
            .show(ui, |ui| {
                ui.horizontal_centered(|ui| {
                    let toggle = ui
                        .add(
                            egui::Button::new(())
                                .min_size(egui::vec2(34.0, 34.0))
                                .frame_when_inactive(false),
                        )
                        .on_hover_text(if self.preferences.sidebar_open {
                            "Hide sidebar"
                        } else {
                            "Show sidebar"
                        });
                    let icon =
                        egui::Rect::from_center_size(toggle.rect.center(), egui::vec2(18., 14.));
                    let stroke = egui::Stroke::new(1.0, Color32::from_gray(196));
                    ui.painter()
                        .rect_stroke(icon, 3.0, stroke, egui::StrokeKind::Inside);
                    let divider = icon.left() + 6.;
                    ui.painter().vline(divider, icon.y_range(), stroke);
                    if self.preferences.sidebar_open {
                        ui.painter().rect_filled(
                            egui::Rect::from_min_max(
                                icon.min + egui::vec2(1., 2.),
                                egui::pos2(divider, icon.bottom() - 2.),
                            ),
                            1.0,
                            Color32::from_gray(90),
                        );
                    }
                    if toggle.clicked() {
                        self.preferences.sidebar_open = !self.preferences.sidebar_open;
                    }
                    if ui
                        .add(
                            egui::Button::new(RichText::new("Suto").size(29.0))
                                .frame_when_inactive(false),
                        )
                        .clicked()
                    {
                        self.navigate(Page::Home);
                    }
                });
            });
        if self.preferences.sidebar_open {
            let frame = egui::Frame::new()
                .fill(BACKGROUND)
                .inner_margin(egui::Margin::symmetric(8, 4));
            if compact {
                egui::Panel::top("sidebar compact")
                    .resizable(false)
                    .show_separator_line(false)
                    .frame(frame)
                    .show(ui, |ui| {
                        ui.horizontal_wrapped(|ui| self.sidebar(ui, true));
                    });
            } else {
                egui::Panel::left("sidebar")
                    .resizable(false)
                    .show_separator_line(false)
                    .frame(frame)
                    .exact_size(if narrow { 222.0 } else { 290.0 })
                    .show(ui, |ui| self.sidebar(ui, false));
            }
        }
        egui::CentralPanel::default()
            .frame(
                egui::Frame::new()
                    .fill(PANEL)
                    .corner_radius(20)
                    .outer_margin(egui::Margin::symmetric(9, 0))
                    .inner_margin(egui::Margin::symmetric(16, 4)),
            )
            .show(ui, |ui| {
                let width = if self.page == Page::Home {
                    ui.available_width()
                } else {
                    ui.available_width().min(if self.page == Page::Settings {
                        660.0
                    } else {
                        780.0
                    })
                };
                ui.vertical_centered(|ui| {
                    let rect = egui::Rect::from_min_size(
                        ui.available_rect_before_wrap().center_top() - egui::vec2(width / 2.0, 0.0),
                        egui::vec2(width, ui.available_height()),
                    );
                    ui.scope_builder(
                        egui::UiBuilder::new()
                            .max_rect(rect)
                            .layout(egui::Layout::top_down(egui::Align::Min)),
                        |ui| match self.page {
                            Page::Chat => {
                                let view = ChatView {
                                    api: &self.api,
                                    catalog: self.catalog.as_ref(),
                                    model_error: &self.model_error,
                                    search_error: self.settings.search_error.is_some(),
                                    enter_to_send: self.preferences.enter_to_send,
                                    code: None,
                                };
                                if matches!(
                                    self.chat.show(
                                        ui,
                                        view,
                                        &mut self.preferences.chat_model,
                                        &mut self.preferences.chat_tools,
                                        |ui| self.pip.pet(ui, false),
                                        |_| {}
                                    ),
                                    ChatAction::Settings
                                ) {
                                    self.navigate(Page::Settings);
                                }
                            }
                            Page::Mcp => {
                                ui.heading("MCP");
                                ui.group(|ui| {
                                    ui.heading("Servers");
                                    ui.label("Server connections are unavailable in this preview.");
                                });
                            }
                            Page::Code => {
                                if self.code.show(
                                    ui,
                                    &self.api,
                                    &mut self.preferences.code_model,
                                    |ui| self.pip.pet(ui, true),
                                ) {
                                    self.navigate(Page::Settings);
                                }
                            }
                            Page::Home => self.pip.home(ui),
                            Page::Settings => {
                                if !self.preference_error.is_empty() {
                                    ui.colored_label(chat::ACCENT, &self.preference_error);
                                }
                                self.settings.show(
                                    ui,
                                    &self.api,
                                    self.catalog.as_ref(),
                                    self.loading_models.is_some(),
                                );
                            }
                        },
                    );
                });
            });
        self.save_preferences();
    }
}

fn style(ctx: &egui::Context) {
    let mut style = egui::Style {
        visuals: egui::Visuals::dark(),
        ..Default::default()
    };
    style.visuals.panel_fill = BACKGROUND;
    style.visuals.window_fill = Color32::from_gray(48);
    style.visuals.widgets.inactive.bg_fill = Color32::from_gray(61);
    style.visuals.widgets.inactive.weak_bg_fill = Color32::from_gray(61);
    style.visuals.widgets.hovered.weak_bg_fill = Color32::from_gray(74);
    style.visuals.selection.bg_fill = chat::RED;
    style.visuals.override_text_color = Some(Color32::from_gray(227));
    style
        .text_styles
        .insert(egui::TextStyle::Body, egui::FontId::proportional(15.0));
    style
        .text_styles
        .insert(egui::TextStyle::Button, egui::FontId::proportional(14.0));
    style
        .text_styles
        .insert(egui::TextStyle::Small, egui::FontId::proportional(12.0));
    ctx.set_theme(egui::Theme::Dark);
    ctx.set_style_of(egui::Theme::Dark, style);
    let mut fonts = egui::FontDefinitions::default();
    if let Some(data) = thai_font() {
        fonts
            .font_data
            .insert("Thai".into(), egui::FontData::from_owned(data).into());
        for family in [egui::FontFamily::Proportional, egui::FontFamily::Monospace] {
            fonts
                .families
                .entry(family)
                .or_default()
                .push("Thai".into());
        }
    }
    ctx.set_fonts(fonts);
}

fn thai_font() -> Option<Vec<u8>> {
    let output = std::process::Command::new("fc-match")
        .args(["-f", "%{file}", "Noto Sans Thai:lang=th"])
        .output()
        .ok()?;
    if !output.status.success() {
        return None;
    }
    std::fs::read(std::str::from_utf8(&output.stdout).ok()?).ok()
}

fn main() -> eframe::Result {
    let key = transport::DesktopKey::from_env();
    eframe::run_native(
        "Suto",
        eframe::NativeOptions {
            viewport: egui::ViewportBuilder::default()
                .with_inner_size([1100., 700.])
                .with_min_inner_size([440., 360.]),
            ..Default::default()
        },
        Box::new(move |cc| {
            style(&cc.egui_ctx);
            let store = Store::for_user();
            let (preferences, preference_error) = match store.as_ref().map(Store::load) {
                Some(Ok(preferences)) => (preferences, String::new()),
                Some(Err(error)) => (Preferences::default(), error),
                None => (Preferences::default(), String::new()),
            };
            Ok(Box::new(Desktop {
                api: Api::new(key, cc.egui_ctx.clone())?,
                page: Page::Home,
                saved_preferences: preferences.clone(),
                preferences,
                store,
                code: sucode::SuCode::default(),
                settings: settings::Settings::default(),
                pip: mascot::Pip::new(&cc.egui_ctx)?,
                preference_error,
                chat: Chat::default(),
                catalog: None,
                loading_models: None,
                model_error: String::new(),
            }))
        }),
    )
}
