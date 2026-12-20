//! The command catalog kept on disk, so the slash panel works before the
//! backend has answered.
//!
//! One file of this client's own beside `cli.json` (so `NYMERIA_CLI_CONFIG`
//! moves it too), `nym_catalog.json`, written for its owner only: the last
//! catalog of each of a few backend and user pairs, newest first, each with
//! the backend version it came from. A catalog is used only for the same
//! backend address, acting user and backend version; saving one for a pair
//! replaces that pair's older one, whatever its version.
//!
//! The cache is a convenience. Every failure here is silent, and a file
//! that cannot be read whole, or holds anything unexpected, is a miss: the
//! session then works without a catalog until the fetch answers.
//!
//! ```ignore
//! let cache = CatalogCache::beside(cli_config_path(&ambient).as_deref());
//! let key = Key { api_url: &url, user: &identity.user_id, backend_version: &version };
//! let cached = cache.as_ref().and_then(|cache| cache.load(&key)); // Vec<Value>
//! // ... once `client.commands()` answers:
//! if let Some(cache) = &cache { cache.save(&key, &entries); }
//! ```

#![cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "the session lane of milestone 3 wires the cache in"
    )
)]

use std::fs::File;
use std::io::Read as _;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};

/// The file's name beside `cli.json`.
const FILE_NAME: &str = "nym_catalog.json";
/// The file's own format.
const FORMAT: u64 = 1;
/// How many backend and user pairs the file keeps.
const KEEP: usize = 4;
/// A larger file is not read (a catalog is a few hundred KiB).
const MAX_BYTES: u64 = 16 << 20;

/// Which catalog: the backend's address, the user the session acts as, and
/// the backend's version (`GET /health`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Key<'a> {
    pub api_url: &'a str,
    pub user: &'a str,
    pub backend_version: &'a str,
}

impl Key<'_> {
    /// Whether a stored entry is this key's pair (`same_version`: and its
    /// version).
    fn matches(&self, entry: &Value, same_version: bool) -> bool {
        entry.get("api_url").and_then(Value::as_str) == Some(address(self.api_url))
            && entry.get("user").and_then(Value::as_str) == Some(self.user)
            && (!same_version
                || entry.get("backend_version").and_then(Value::as_str)
                    == Some(self.backend_version))
    }
}

/// The address as stored: without a trailing slash.
fn address(api_url: &str) -> &str {
    api_url.trim_end_matches('/')
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CatalogCache {
    path: PathBuf,
}

impl CatalogCache {
    /// The cache that belongs to this saved-login file; `None` when there
    /// is no such file location (no home directory).
    pub fn beside(cli_config: Option<&Path>) -> Option<Self> {
        let directory = cli_config?.parent()?;
        Some(Self {
            path: directory.join(FILE_NAME),
        })
    }

    /// The entries of `GET /commands` saved for `key`, as the server sent
    /// them (`nym_core::command::Catalog::new` reads them).
    pub fn load(&self, key: &Key<'_>) -> Option<Vec<Value>> {
        let entries = self.read()?;
        let entry = entries.into_iter().find(|entry| key.matches(entry, true))?;
        match entry.get("commands") {
            Some(Value::Array(commands)) => Some(commands.clone()),
            _ => None,
        }
    }

    /// Keeps `commands` for `key`, in place of what this backend and user
    /// had, and drops the oldest pairs past a few.
    pub fn save(&self, key: &Key<'_>, commands: &[Value]) {
        let mut entries = self.read().unwrap_or_default();
        entries.retain(|entry| !key.matches(entry, false));
        entries.insert(
            0,
            json!({
                "api_url": address(key.api_url),
                "user": key.user,
                "backend_version": key.backend_version,
                "commands": commands,
            }),
        );
        entries.truncate(KEEP);
        let document = json!({"version": FORMAT, "catalogs": entries});
        if let Ok(bytes) = serde_json::to_vec(&document) {
            let _ = crate::config::write_private(&self.path, &bytes);
        }
    }

    /// The stored entries, or `None` when the file is missing, larger than
    /// [`MAX_BYTES`], or not this format.
    fn read(&self) -> Option<Vec<Value>> {
        let file = File::open(&self.path).ok()?;
        let mut bytes = Vec::new();
        file.take(MAX_BYTES + 1).read_to_end(&mut bytes).ok()?;
        if bytes.len() as u64 > MAX_BYTES {
            return None;
        }
        let mut document: Value = serde_json::from_slice(&bytes).ok()?;
        if document.get("version").and_then(Value::as_u64) != Some(FORMAT) {
            return None;
        }
        match document.get_mut("catalogs").map(Value::take) {
            Some(Value::Array(entries)) => Some(entries),
            _ => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let directory =
            std::env::temp_dir().join(format!("nym-catalog-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).expect("scratch directory");
        directory
    }

    fn cache_in(directory: &Path) -> CatalogCache {
        CatalogCache::beside(Some(&directory.join("cli.json"))).expect("a location")
    }

    const KEY: Key<'static> = Key {
        api_url: "http://localhost:8000",
        user: "user-1",
        backend_version: "0.2.0-beta.8",
    };

    fn catalog(word: &str) -> Vec<Value> {
        vec![json!({"path": [word], "description": format!("the {word} command")})]
    }

    #[test]
    fn it_lives_beside_the_saved_login() {
        let cache =
            CatalogCache::beside(Some(Path::new("/home/u/.nymeria/cli.json"))).expect("a location");
        assert_eq!(cache.path, Path::new("/home/u/.nymeria/nym_catalog.json"));
        assert_eq!(CatalogCache::beside(None), None);
    }

    #[test]
    fn a_saved_catalog_comes_back_for_the_same_backend_user_and_version() {
        let cache = cache_in(&scratch("round-trip"));
        assert_eq!(cache.load(&KEY), None, "no file yet");
        cache.save(&KEY, &catalog("thread"));
        assert_eq!(cache.load(&KEY), Some(catalog("thread")));
        let slash = Key {
            api_url: "http://localhost:8000/",
            ..KEY
        };
        assert_eq!(cache.load(&slash), Some(catalog("thread")));
        for other in [
            Key {
                api_url: "http://localhost:8010",
                ..KEY
            },
            Key {
                user: "user-2",
                ..KEY
            },
            Key {
                backend_version: "0.2.0-beta.9",
                ..KEY
            },
        ] {
            assert_eq!(cache.load(&other), None, "{other:?}");
        }
    }

    #[test]
    fn each_pair_keeps_its_newest_catalog_and_old_pairs_drop_off() {
        let cache = cache_in(&scratch("pairs"));
        let user = |user| Key { user, ..KEY };
        cache.save(&user("a"), &catalog("a"));
        cache.save(&user("b"), &catalog("b"));
        // A new version replaces the pair's old catalog.
        let upgraded = Key {
            backend_version: "0.3.0",
            ..user("a")
        };
        cache.save(&upgraded, &catalog("a2"));
        assert_eq!(cache.load(&user("a")), None);
        assert_eq!(cache.load(&upgraded), Some(catalog("a2")));
        assert_eq!(cache.load(&user("b")), Some(catalog("b")));
        for name in ["c", "d", "e"] {
            cache.save(&user(name), &catalog(name));
        }
        // Four pairs at most: "b" was the oldest.
        assert_eq!(cache.load(&user("b")), None);
        assert_eq!(cache.load(&upgraded), Some(catalog("a2")));
        assert_eq!(cache.load(&user("e")), Some(catalog("e")));
    }

    #[test]
    fn a_damaged_file_is_a_miss_and_is_replaced_on_save() {
        let directory = scratch("damaged");
        let cache = cache_in(&directory);
        let good = |commands: &str| {
            format!(
                r#"{{"version": 1, "catalogs": [{{"api_url": "http://localhost:8000",
                    "user": "user-1", "backend_version": "0.2.0-beta.8", "commands": {commands}}}]}}"#
            )
        };
        assert!(cache.load(&KEY).is_none());
        std::fs::write(&cache.path, good("[]")).expect("write");
        assert_eq!(
            cache.load(&KEY),
            Some(Vec::new()),
            "the shape the tests below break"
        );
        for damaged in [
            String::from("not json"),
            String::from("[]"),
            good("[]").replace("\"version\": 1", "\"version\": 2"),
            good("[]").replace("\"catalogs\"", "\"other\""),
            good("{}"),
            good("[]")[..40].to_owned(),
            String::from_utf8_lossy(b"\xff\xfe").into_owned(),
        ] {
            std::fs::write(&cache.path, &damaged).expect("write");
            assert_eq!(cache.load(&KEY), None, "{damaged}");
        }
        cache.save(&KEY, &catalog("thread"));
        assert_eq!(cache.load(&KEY), Some(catalog("thread")));
    }

    #[test]
    fn a_file_past_the_size_limit_is_not_read() {
        let cache = cache_in(&scratch("large"));
        cache.save(&KEY, &catalog("thread"));
        let small = std::fs::read_to_string(&cache.path).expect("the file");
        let limit = usize::try_from(MAX_BYTES).expect("fits");
        // A whole document, then white space past the limit: still too large.
        std::fs::write(&cache.path, format!("{small}{}", " ".repeat(limit))).expect("write");
        assert_eq!(cache.load(&KEY), None);
        // One that fits is read.
        std::fs::write(
            &cache.path,
            format!("{small}{}", " ".repeat(limit - small.len())),
        )
        .expect("write");
        assert_eq!(cache.load(&KEY), Some(catalog("thread")));
    }

    #[cfg(unix)]
    #[test]
    fn the_file_is_the_owners_alone() {
        use std::os::unix::fs::PermissionsExt as _;
        let directory = scratch("mode").join("fresh");
        let cache = cache_in(&directory);
        cache.save(&KEY, &catalog("thread"));
        let mode = |path: &Path| {
            std::fs::metadata(path)
                .expect("exists")
                .permissions()
                .mode()
                & 0o777
        };
        assert_eq!(mode(&cache.path), 0o600);
        assert_eq!(mode(&directory), 0o700, "a directory the save created");
    }
}
