use eframe::egui::{self, pos2, vec2, Color32, Rect, RichText};

pub struct Pip {
    texture: egui::TextureHandle,
    wave_at: Option<f64>,
    pet_at: [Option<f64>; 2],
    animate: bool,
}

impl Pip {
    pub fn new(ctx: &egui::Context) -> Result<Self, image::ImageError> {
        let rgba =
            image::load_from_memory(include_bytes!("../../src/assets/pip-wave.png"))?.to_rgba8();
        let texture = ctx.load_texture(
            "Pip",
            egui::ColorImage::from_rgba_unmultiplied(
                [rgba.width() as usize, rgba.height() as usize],
                &rgba,
            ),
            egui::TextureOptions::NEAREST,
        );
        // GTK exposes the Linux desktop's reduced-motion setting when available.
        let animate = std::process::Command::new("gsettings")
            .args(["get", "org.gnome.desktop.interface", "enable-animations"])
            .output()
            .ok()
            .is_none_or(|output| output.stdout != b"false\n");
        Ok(Self {
            texture,
            wave_at: None,
            pet_at: [None; 2],
            animate,
        })
    }

    pub fn reset_pet(&mut self, code: bool) {
        self.pet_at[usize::from(code)] = None;
    }

    pub fn enter_home(&mut self) {
        self.wave_at = None;
    }

    fn image(&self, width: f32, frame: usize) -> egui::Image<'_> {
        let x = frame as f32 / 4.0;
        egui::Image::new((self.texture.id(), vec2(width, width * 40.0 / 48.0)))
            .uv(Rect::from_min_max(pos2(x, 0.), pos2(x + 0.25, 1.)))
    }

    pub fn home(&mut self, ui: &mut egui::Ui) {
        let now = ui.input(|input| input.time);
        let began = *self.wave_at.get_or_insert(now);
        let progress = if self.animate {
            (now - began) / 1.35
        } else {
            1.0
        };
        let frames = [
            (0.12, 0),
            (0.24, 1),
            (0.32, 2),
            (0.40, 3),
            (0.48, 2),
            (0.60, 1),
            (0.72, 2),
            (0.80, 1),
            (0.88, 3),
            (1.00, 2),
        ];
        let frame = frames
            .iter()
            .find(|(end, _)| progress < *end)
            .map_or(0, |(_, frame)| *frame);
        if progress < 1.0 {
            ui.ctx().request_repaint_after_secs(0.025);
        }
        let size = ui.available_size();
        let (rect, _) = ui.allocate_exact_size(size, egui::Sense::hover());
        ui.painter()
            .rect_filled(rect, 22, Color32::from_rgb(34, 25, 28));
        let center = pos2(rect.center().x, rect.top() + rect.height() * 0.44);
        let radii = vec2(rect.width() * 0.49, rect.height() * 0.43);
        let mut mesh = egui::Mesh::default();
        mesh.colored_vertex(center, Color32::from_rgb(77, 35, 43));
        for step in 0..=64 {
            let angle = step as f32 / 64.0 * std::f32::consts::TAU;
            mesh.colored_vertex(
                center + radii * vec2(angle.cos(), angle.sin()),
                Color32::from_rgb(34, 25, 28),
            );
            if step != 0 {
                mesh.add_triangle(0, step, step + 1);
            }
        }
        ui.painter().add(egui::Shape::mesh(mesh));
        ui.scope_builder(
            egui::UiBuilder::new()
                .max_rect(rect)
                .layout(egui::Layout::top_down(egui::Align::Center)),
            |ui| {
                let width = 480.0_f32
                    .min(size.x - 24.0)
                    .min((size.y - 78.0) * 1.2)
                    .max(60.0);
                ui.add_space(((size.y - width * 40.0 / 48.0 - 64.0) * 0.5).max(0.0));
                ui.add(
                    self.image(width, frame)
                        .alt_text("Pip, a red pixel-art mascot"),
                );
                ui.add_space(12.0);
                let wave = egui::Button::new(
                    RichText::new("Wave to Pip").color(Color32::from_rgb(248, 200, 201)),
                )
                .fill(Color32::from_rgb(49, 32, 37))
                .corner_radius(25)
                .min_size(vec2(120.0, 46.0));
                if ui.add(wave).clicked() {
                    self.wave_at = Some(now);
                    ui.ctx().request_repaint();
                }
            },
        );
    }

    pub fn pet(&mut self, ui: &mut egui::Ui, code: bool) {
        let now = ui.input(|input| input.time);
        let index = usize::from(code);
        let mut age = self.pet_at[index].map_or(1.0, |start| now - start);
        let (rect, response) = ui.allocate_exact_size(vec2(48.0, 44.0), egui::Sense::click());
        response.widget_info(|| {
            egui::WidgetInfo::labeled(egui::WidgetType::Button, ui.is_enabled(), "Pet Pip")
        });
        if response.clicked() {
            self.pet_at[index] = Some(now);
            age = 0.0;
        }
        if response.hovered() {
            ui.painter().rect_filled(rect, 8, Color32::from_gray(38));
        }
        let image_rect = Rect::from_center_size(rect.center(), vec2(48., 40.));
        let image = if self.animate && age < 0.46 {
            let phase = (age as f32 / 0.46 * std::f32::consts::TAU).sin();
            self.image(48.0, 0).rotate(phase * -0.10, vec2(0.5, 0.82))
        } else {
            self.image(48.0, 0)
        };
        image.paint_at(ui, image_rect);
        if age < 0.75 {
            let shift = if self.animate { age as f32 * 14.0 } else { 0.0 };
            ui.painter().text(
                rect.right_top() + vec2(-7., 5. - shift),
                egui::Align2::CENTER_CENTER,
                "♥",
                egui::FontId::proportional(14.0),
                Color32::from_rgb(255, 158, 170),
            );
            ui.ctx().request_repaint_after_secs(if self.animate {
                0.025
            } else {
                0.75 - age as f32
            });
        }
        response.on_hover_text("Pet Pip");
    }
}
