#[path = "../../shared/local_api.rs"]
mod transport;

use reqwest::Client;
use serde_json::Value;
use transport::DesktopKey;

#[tauri::command]
async fn choose_workspace_directory(
    client: tauri::State<'_, Client>,
    desktop_key: tauri::State<'_, DesktopKey>,
    initial_directory: Option<String>,
) -> Result<Option<String>, String> {
    let key = desktop_key.get()?;
    let selection = tauri::async_runtime::spawn_blocking(move || {
        transport::workspace_selection(
            transport::workspace_picker(initial_directory.as_deref()).output(),
        )
    })
    .await
    .map_err(|_| "The project folder picker could not finish.".to_owned())??;
    if let Some(directory) = &selection {
        transport::set_workspace(&client, key, directory).await?;
    }
    Ok(selection)
}

#[tauri::command]
async fn local_api(
    client: tauri::State<'_, Client>,
    desktop_key: tauri::State<'_, DesktopKey>,
    operation: &str,
    body: Option<Value>,
    run_id: Option<&str>,
) -> Result<Value, String> {
    transport::local_api(&client, &desktop_key, operation, body, run_id).await
}

fn main() {
    let desktop_key = DesktopKey::from_env();
    let client = match transport::client() {
        Ok(client) => client,
        Err(error) => {
            eprintln!("Suto Desktop failed to initialize local API access: {error}");
            std::process::exit(1);
        }
    };
    if let Err(error) = tauri::Builder::default()
        .manage(client)
        .manage(desktop_key)
        .invoke_handler(tauri::generate_handler![
            local_api,
            choose_workspace_directory
        ])
        .run(tauri::generate_context!())
    {
        eprintln!("Suto Desktop failed to open: {error}");
        std::process::exit(1);
    }
}
