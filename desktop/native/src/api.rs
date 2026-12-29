use std::{
    future::Future,
    sync::{mpsc, Arc},
};

use eframe::egui;
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::Value;

use crate::transport::{self, DesktopKey};

pub type Reply<T> = mpsc::Receiver<Result<T, String>>;

#[derive(Deserialize)]
pub struct Catalog {
    pub provider: String,
    pub default_model: String,
    pub models: Vec<String>,
    pub error: Option<String>,
    #[serde(default)]
    pub api_key_active: bool,
    pub api_host: Option<String>,
    pub api_model: Option<String>,
    #[serde(default)]
    pub api_allowed: bool,
}

impl Catalog {
    pub fn choose_default(&self, selected: &mut String) {
        if self.provider == "ollama" && self.error.is_none() && !self.models.contains(selected) {
            *selected = if self.models.contains(&self.default_model) {
                self.default_model.clone()
            } else {
                self.models.first().cloned().unwrap_or_default()
            };
        }
    }

    pub fn active_model<'a>(&'a self, selected: &str) -> Option<&'a str> {
        if self.provider == "ollama" {
            return self
                .models
                .iter()
                .find(|model| self.error.is_none() && model.as_str() == selected)
                .map(String::as_str);
        }
        (!self.default_model.is_empty()).then_some(self.default_model.as_str())
    }
}

pub struct Api {
    runtime: tokio::runtime::Runtime,
    client: reqwest::Client,
    key: Arc<DesktopKey>,
    ctx: egui::Context,
}

impl Api {
    pub fn new(
        key: DesktopKey,
        ctx: egui::Context,
    ) -> Result<Self, Box<dyn std::error::Error + Send + Sync>> {
        Ok(Self {
            runtime: tokio::runtime::Builder::new_multi_thread()
                .worker_threads(1)
                .enable_all()
                .build()?,
            client: transport::client()?,
            key: Arc::new(key),
            ctx,
        })
    }

    pub fn request<T: DeserializeOwned + Send + 'static>(
        &self,
        operation: &'static str,
        body: Option<Value>,
        id: Option<String>,
    ) -> Reply<T> {
        self.spawn(move |client, key| async move {
            let raw = transport::local_api(&client, &key, operation, body, id.as_deref()).await?;
            serde_json::from_value(raw)
                .map_err(|_| "The local API returned an unexpected response.".into())
        })
    }

    pub fn spawn<T, F, Fut>(&self, call: F) -> Reply<T>
    where
        T: Send + 'static,
        F: FnOnce(reqwest::Client, Arc<DesktopKey>) -> Fut + Send + 'static,
        Fut: Future<Output = Result<T, String>> + Send,
    {
        let (sender, receiver) = mpsc::channel();
        let client = self.client.clone();
        let key = self.key.clone();
        let ctx = self.ctx.clone();
        self.runtime.spawn(async move {
            let _ = sender.send(call(client, key).await);
            ctx.request_repaint();
        });
        receiver
    }
}

pub fn try_receive<T>(reply: &Reply<T>) -> Option<Result<T, String>> {
    match reply.try_recv() {
        Ok(result) => Some(result),
        Err(mpsc::TryRecvError::Empty) => None,
        Err(mpsc::TryRecvError::Disconnected) => {
            Some(Err("The local API request did not finish.".into()))
        }
    }
}

pub fn receive<T>(reply: &mut Option<Reply<T>>) -> Option<Result<T, String>> {
    let result = try_receive(reply.as_ref()?)?;
    *reply = None;
    Some(result)
}
