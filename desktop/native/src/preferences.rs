use std::{
    env, fs,
    io::Write,
    path::{Path, PathBuf},
};

use rusqlite::{types::Value, Connection, OpenFlags};
use serde::{Deserialize, Serialize};

#[derive(Clone, PartialEq, Deserialize, Serialize)]
#[serde(default)]
pub struct Preferences {
    pub chat_model: String,
    pub code_model: String,
    pub chat_tools: Vec<String>,
    pub sidebar_open: bool,
    pub enter_to_send: bool,
}

impl Default for Preferences {
    fn default() -> Self {
        Self {
            chat_model: String::new(),
            code_model: String::new(),
            chat_tools: Vec::new(),
            sidebar_open: true,
            enter_to_send: true,
        }
    }
}

pub struct Store {
    native: PathBuf,
    legacy: PathBuf,
}

impl Store {
    pub fn for_user() -> Option<Self> {
        let home = env::var_os("HOME").map(PathBuf::from);
        let xdg = |name: &str, fallback: &str| {
            env::var_os(name)
                .map(PathBuf::from)
                .filter(|path| path.is_absolute())
                .or_else(|| home.as_ref().map(|home| home.join(fallback)))
        };
        Some(Self {
            native: xdg("XDG_CONFIG_HOME", ".config")?.join("suto-desktop/preferences.json"),
            legacy: xdg("XDG_DATA_HOME", ".local/share")?
                .join("app.suto.desktop/localstorage/tauri_localhost_0.localstorage"),
        })
    }

    pub fn load(&self) -> Result<Preferences, String> {
        match fs::read(&self.native) {
            Ok(bytes) => serde_json::from_slice(&bytes)
                .map_err(|_| "Could not read Suto Desktop preferences.".into()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                if !self
                    .legacy
                    .try_exists()
                    .map_err(|_| "Could not check for legacy preferences.")?
                {
                    return Ok(Preferences::default());
                }
                let preferences = import_webkit(&self.legacy)
                    .map_err(|_| "Could not import preferences from the previous Desktop.")?;
                self.save_inner(&preferences, true)
                    .map_err(|_| "Could not save imported Desktop preferences.")?;
                Ok(preferences)
            }
            Err(_) => Err("Could not read Suto Desktop preferences.".into()),
        }
    }

    pub fn save(&self, preferences: &Preferences) -> std::io::Result<()> {
        self.save_inner(preferences, false)
    }

    fn save_inner(&self, preferences: &Preferences, importing: bool) -> std::io::Result<()> {
        let parent = self.native.parent().expect("preferences directory");
        fs::create_dir_all(parent)?;
        let mut staged = tempfile::NamedTempFile::new_in(parent)?;
        serde_json::to_writer(&mut staged, preferences)?;
        staged.flush()?;
        staged.as_file().sync_all()?;
        if importing {
            staged.persist_noclobber(&self.native)?;
        } else {
            staged.persist(&self.native)?;
        }
        Ok(())
    }
}

fn import_webkit(path: &Path) -> rusqlite::Result<Preferences> {
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut query = db.prepare(
        "SELECT key, value FROM ItemTable WHERE key IN (
            'suto.chat.model', 'suto.sucode.model', 'suto.chat.tools',
            'suto.desktop.sidebar-open', 'suto.preview.enter-to-send'
        )",
    )?;
    let mut preferences = Preferences::default();
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        let value = match row.get::<_, Value>(1)? {
            Value::Text(value) => value,
            Value::Blob(bytes) if bytes.len() % 2 == 0 => {
                let units: Vec<_> = bytes
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .copied()
                    .map(u16::from_le_bytes)
                    .collect();
                String::from_utf16(&units).map_err(|error| {
                    rusqlite::Error::FromSqlConversionFailure(
                        1,
                        rusqlite::types::Type::Blob,
                        Box::new(error),
                    )
                })?
            }
            _ => return Err(rusqlite::Error::InvalidQuery),
        };
        match row.get::<_, String>(0)?.as_str() {
            "suto.chat.model" => preferences.chat_model = value,
            "suto.sucode.model" => preferences.code_model = value,
            "suto.chat.tools" => {
                preferences.chat_tools = value
                    .split(',')
                    .filter(|tool| crate::chat::CHAT_TOOLS.iter().any(|(name, _)| tool == name))
                    .map(str::to_owned)
                    .collect()
            }
            "suto.desktop.sidebar-open" => preferences.sidebar_open = value != "false",
            "suto.preview.enter-to-send" => preferences.enter_to_send = value != "false",
            _ => unreachable!("query selects only supported keys"),
        }
    }
    Ok(preferences)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_import_leaves_the_legacy_database_and_retries() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store {
            native: directory.path().join("native/prefs.json"),
            legacy: directory.path().join("legacy.sqlite"),
        };
        let db = Connection::open(&store.legacy).unwrap();
        db.execute(
            "CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB NOT NULL)",
            [],
        )
        .unwrap();
        db.execute(
            "INSERT INTO ItemTable VALUES ('suto.chat.model', x'c3')",
            [],
        )
        .unwrap();
        assert!(store.load().is_err());
        assert!(!store.native.exists());
        let invalid: Vec<u8> = db
            .query_row("SELECT value FROM ItemTable", [], |row| row.get(0))
            .unwrap();
        assert_eq!(invalid, [0xc3]);
        db.execute("UPDATE ItemTable SET value = 'local:latest'", [])
            .unwrap();
        assert_eq!(store.load().unwrap().chat_model, "local:latest");
    }

    #[test]
    fn imports_only_active_preferences_once_from_webkit() {
        let directory = tempfile::tempdir().unwrap();
        let store = Store {
            native: directory.path().join("native/prefs.json"),
            legacy: directory.path().join("legacy.sqlite"),
        };
        let db = Connection::open(&store.legacy).unwrap();
        db.execute_batch(
            "CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB NOT NULL);
                          PRAGMA journal_mode=WAL;",
        )
        .unwrap();
        for (key, value) in [
            ("suto.chat.model", "ไทย:latest"),
            ("suto.sucode.model", "code:latest"),
            ("suto.chat.tools", "research,unknown,fetch_url"),
            ("suto.desktop.sidebar-open", "false"),
            ("suto.preview.enter-to-send", "false"),
            ("suto.preview.model", "retired"),
        ] {
            let bytes: Vec<_> = value.encode_utf16().flat_map(u16::to_le_bytes).collect();
            db.execute(
                "INSERT INTO ItemTable VALUES (?, ?)",
                rusqlite::params![key, bytes],
            )
            .unwrap();
        }
        let preferences = store.load().unwrap();
        assert_eq!(preferences.chat_model, "ไทย:latest");
        assert_eq!(preferences.code_model, "code:latest");
        assert_eq!(preferences.chat_tools, ["research", "fetch_url"]);
        assert!(!preferences.sidebar_open && !preferences.enter_to_send);
        db.execute("DELETE FROM ItemTable", []).unwrap();
        assert!(store.load().unwrap() == preferences);
    }
}
