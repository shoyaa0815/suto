use std::{io::ErrorKind, path::Path, process::Command, time::Duration};

use reqwest::{Client, Method, RequestBuilder};
use serde_json::Value;

struct DesktopKey(Option<String>);

impl DesktopKey {
    fn get(&self) -> Result<&str, String> {
        self.0
            .as_deref()
            .ok_or_else(|| "Start Desktop and the local API together with main.py.".to_owned())
    }
}

const LOCAL_API: &str = "http://127.0.0.1:8766";

#[tauri::command]
async fn choose_workspace_directory(
    client: tauri::State<'_, Client>,
    desktop_key: tauri::State<'_, DesktopKey>,
    initial_directory: Option<String>,
) -> Result<Option<String>, String> {
    let key = desktop_key.get()?;
    let selection = tauri::async_runtime::spawn_blocking(move || {
        let mut command = Command::new("/usr/bin/zenity");
        command.args([
            "--file-selection",
            "--directory",
            "--title=Choose a SuCode workspace",
        ]);
        if let Some(directory) = initial_directory.filter(|directory| {
            let path = Path::new(directory);
            path.is_absolute() && path.is_dir()
        }) {
            command.arg(format!("--filename={}/", directory.trim_end_matches('/')));
        }
        let output = command.output().map_err(|error| {
            if error.kind() == ErrorKind::NotFound {
                "Install Zenity to choose a project folder.".to_owned()
            } else {
                "Could not open the project folder picker.".to_owned()
            }
        })?;
        if output.status.code() == Some(1) {
            return Ok(None);
        }
        if !output.status.success() {
            return Err("The project folder picker failed.".to_owned());
        }
        let selection = String::from_utf8(output.stdout)
            .map_err(|_| "The selected folder path is not valid UTF-8.".to_owned())?;
        let directory = selection.strip_suffix('\n').unwrap_or(&selection);
        let path = Path::new(directory);
        if !path.is_absolute() || !path.is_dir() {
            return Err("Choose an existing project folder.".to_owned());
        }
        Ok(Some(directory.to_owned()))
    })
    .await
    .map_err(|_| "The project folder picker could not finish.".to_owned())??;
    if let Some(directory) = &selection {
        send_local_request(
            client
                .post(format!("{LOCAL_API}/desktop/sucode/selection"))
                .header("X-Suto-Request", "1")
                .header("X-Suto-Desktop", key)
                .json(&serde_json::json!({"workspace": directory})),
        )
        .await?;
    }
    Ok(selection)
}

fn code_job_path(id: Option<&str>) -> Result<String, &'static str> {
    let id = id
        .filter(|id| {
            id.strip_prefix("job_").is_some_and(|suffix| {
                suffix.len() == 8 && suffix.bytes().all(|byte| byte.is_ascii_hexdigit())
            })
        })
        .ok_or("Invalid job identifier.")?;
    Ok(format!("/desktop/sucode/jobs/{id}"))
}

#[tauri::command]
async fn local_api(
    client: tauri::State<'_, Client>,
    desktop_key: tauri::State<'_, DesktopKey>,
    operation: &str,
    body: Option<Value>,
    run_id: Option<&str>,
) -> Result<Value, String> {
    let (method, path) = match operation {
        "models" => (Method::GET, "/desktop/models".to_owned()),
        "local_models" => (Method::GET, "/desktop/local-models".to_owned()),
        "start_services" => (Method::POST, "/desktop/start".to_owned()),
        "set_api_key" => (Method::POST, "/desktop/api-key".to_owned()),
        "create_run" => (Method::POST, "/runs".to_owned()),
        "sucode_models" => (Method::GET, "/desktop/sucode/models".to_owned()),
        "clear_code_workspace" => (Method::POST, "/desktop/sucode/selection".to_owned()),
        "create_code_job" => (Method::POST, "/desktop/sucode/jobs".to_owned()),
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
        "get_code_job" => (Method::GET, code_job_path(run_id)?),
        _ => return Err("Unknown local API operation.".into()),
    };
    let mut request = client.request(method.clone(), format!("{LOCAL_API}{path}"));
    if matches!(
        operation,
        "create_code_job" | "get_code_job" | "clear_code_workspace" | "set_api_key"
    ) {
        request = request.header("X-Suto-Desktop", desktop_key.get()?);
    } else if matches!(operation, "models" | "create_run") {
        if let Some(key) = &desktop_key.0 {
            request = request.header("X-Suto-Desktop", key);
        }
    }
    if method == Method::POST {
        let payload = if matches!(operation, "create_run" | "create_code_job" | "set_api_key") {
            body.ok_or("A request body is required.")?
        } else {
            serde_json::json!({})
        };
        request = request.header("X-Suto-Request", "1").json(&payload);
    }
    send_local_request(request).await
}

async fn send_local_request(request: RequestBuilder) -> Result<Value, String> {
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
    const KEY: &str = "SUTO_INTERNAL_DESKTOP_KEY";
    let desktop_key = DesktopKey(std::env::var(KEY).ok());
    std::env::remove_var(KEY);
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

#[cfg(test)]
mod tests {
    use super::code_job_path;

    #[test]
    fn only_durable_job_ids_can_be_polled() {
        assert_eq!(
            code_job_path(Some("job_2af681ae")),
            Ok("/desktop/sucode/jobs/job_2af681ae".to_owned())
        );
        for id in [None, Some("1234abcd"), Some("job_../../"), Some("job_1234")] {
            assert!(code_job_path(id).is_err());
        }
    }
}
