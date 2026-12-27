use std::time::Duration;

use reqwest::{Client, Method};
use serde_json::Value;

#[tauri::command]
async fn local_api(
    client: tauri::State<'_, Client>,
    operation: &str,
    body: Option<Value>,
    run_id: Option<&str>,
) -> Result<Value, String> {
    let (method, path) = match operation {
        "models" => (Method::GET, "/desktop/models".to_owned()),
        "start_services" => (Method::POST, "/desktop/start".to_owned()),
        "create_run" => (Method::POST, "/runs".to_owned()),
        "get_run" => {
            let id = run_id
                .filter(|id| {
                    !id.is_empty()
                        && id.len() <= 64
                        && id
                            .bytes()
                            .all(|byte| byte.is_ascii_hexdigit() || byte == b'-')
                })
                .ok_or("Invalid run identifier.")?;
            (Method::GET, format!("/runs/{id}"))
        }
        _ => return Err("Unknown local API operation.".into()),
    };
    let mut request = client.request(method.clone(), format!("http://127.0.0.1:8766{path}"));
    if method == Method::POST {
        let payload = if operation == "create_run" {
            body.ok_or("A chat message is required.")?
        } else {
            serde_json::json!({})
        };
        request = request.header("X-Suto-Request", "1").json(&payload);
    }
    let response = request
        .send()
        .await
        .map_err(|_| "Could not reach the local Suto API.")?;
    let status = response.status();
    let data = response
        .json::<Value>()
        .await
        .map_err(|_| format!("Local API returned HTTP {status}."))?;
    if status.is_success() {
        Ok(data)
    } else {
        Err(data["error"]
            .as_str()
            .unwrap_or("Local API request failed.")
            .to_owned())
    }
}

fn main() {
    let client = match Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(Duration::from_secs(2))
        .timeout(Duration::from_secs(25))
        .build()
    {
        Ok(client) => client,
        Err(error) => {
            eprintln!("Suto Desktop failed to initialize local API access: {error}");
            std::process::exit(1);
        }
    };
    if let Err(error) = tauri::Builder::default()
        .manage(client)
        .invoke_handler(tauri::generate_handler![local_api])
        .run(tauri::generate_context!())
    {
        eprintln!("Suto Desktop failed to open: {error}");
        std::process::exit(1);
    }
}
