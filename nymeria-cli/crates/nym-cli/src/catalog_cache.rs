//! The command catalog kept on disk, so the slash panel works before the
//! backend has answered.
//!
//! One file of this client's own beside `cli.json` (so `NYMERIA_CLI_CONFIG`
//! moves it too), `nym_catalog.json`, written for its owner only: the last
//! catalog of each of a few backend and user pairs, newest first, each with
//! the backend version it came from. Saving a catalog for a pair replaces
//! that pair's older one, whatever its version.
//!
//! A pair is the backend's address and the user the session acts as (the
//! `--user-id` setting, `default` when acting as nobody else): what the
//! launch knows. The launch reads the pair's catalog before the backend has
//! answered, so before its version is known and before it has said whose
//! token this is: [`CatalogCache::load`] hands back the version and the
//! identity with the entries, and the session drops the catalog once the
//! backend names another version or another identity.
//!
//! The cache is a convenience. Every failure here is silent, and a file
//! that cannot be read whole, or holds anything unexpected, is a miss: the
//! session then works without a catalog until the fetch answers.

use std::collections::HashMap;
use std::fs::File;
use std::io::Read as _;
use std::path::{Path, PathBuf};

use serde_json::value::RawValue;
use serde_json::{Value, json};

use crate::nearby::same_place;

/// The file's name beside `cli.json`.
const FILE_NAME: &str = "nym_catalog.json";
/// The file's own format.
const FORMAT: u64 = 1;
/// How many backend and user pairs the file keeps.
const KEEP: usize = 4;
/// A larger file is not read (a catalog is a few hundred KiB).
const MAX_BYTES: u64 = 16 << 20;

/// Which catalog: the backend's address, the user the session acts as,
/// who the backend said the session is (`GET /me`), and the backend's
/// version (`GET /health`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Key<'a> {
    pub api_url: &'a str,
    pub user: &'a str,
    pub identity: &'a str,
    pub backend_version: &'a str,
}

/// A stored catalog, with the identity and backend version it came from.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Cached {
    pub identity: String,
    pub backend_version: String,
    /// The entries of `GET /commands` as the server sent them.
    pub commands: Vec<Value>,
}

/// Whether a stored entry is the pair's.
fn is_pair(entry: &Value, api_url: &str, user: &str) -> bool {
    let stored = entry.get("api_url").and_then(Value::as_str);
    stored.is_some_and(|stored| same_place(stored, api_url))
        && entry.get("user").and_then(Value::as_str) == Some(user)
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

    /// The catalog saved for this backend address and user, with the
    /// identity and version it came from (`nym_core::command::Catalog::new`
    /// reads the entries). Only this pair's commands are parsed: a launch
    /// waits for it before its first frame.
    pub fn load(&self, api_url: &str, user: &str) -> Option<Cached> {
        let text = self.read()?;
        let entries: Vec<Object<'_>> = serde_json::from_str(catalogs(&text)?).ok()?;
        let entry = entries.iter().find(|entry| {
            member(entry, "api_url").is_some_and(|stored| same_place(&stored, api_url))
                && member(entry, "user").as_deref() == Some(user)
        })?;
        Some(Cached {
            identity: member(entry, "identity")?,
            backend_version: member(entry, "backend_version")?,
            commands: serde_json::from_str(entry.get("commands")?.get()).ok()?,
        })
    }

    /// Keeps `commands` for `key`, in place of what this backend and user
    /// had, and drops the oldest pairs past a few. Writes nothing when the
    /// file already leads with exactly this.
    pub fn save(&self, key: &Key<'_>, commands: &[Value]) {
        let entry = json!({
            "api_url": key.api_url,
            "user": key.user,
            "identity": key.identity,
            "backend_version": key.backend_version,
            "commands": commands,
        });
        let mut entries = self.entries().unwrap_or_default();
        if entries.first() == Some(&entry) {
            return;
        }
        entries.retain(|entry| !is_pair(entry, key.api_url, key.user));
        entries.insert(0, entry);
        entries.truncate(KEEP);
        let document = json!({"version": FORMAT, "catalogs": entries});
        if let Ok(bytes) = serde_json::to_vec(&document) {
            let _ = crate::config::write_private(&self.path, &bytes);
        }
    }

    /// The stored entries, each whole.
    fn entries(&self) -> Option<Vec<Value>> {
        serde_json::from_str(catalogs(&self.read()?)?).ok()
    }

    /// The file's text, or `None` when it is missing, larger than
    /// [`MAX_BYTES`], or not text.
    fn read(&self) -> Option<String> {
        let file = File::open(&self.path).ok()?;
        let mut bytes = Vec::new();
        file.take(MAX_BYTES + 1).read_to_end(&mut bytes).ok()?;
        if bytes.len() as u64 > MAX_BYTES {
            return None;
        }
        String::from_utf8(bytes).ok()
    }
}

/// A JSON object whose values are read only where they are asked for.
type Object<'a> = HashMap<String, &'a RawValue>;

/// A member that is a string.
fn member(object: &Object<'_>, name: &str) -> Option<String> {
    serde_json::from_str(object.get(name)?.get()).ok()
}

/// The list of entries in the file's text, not read yet; `None` when the
/// file is not this format.
fn catalogs(text: &str) -> Option<&str> {
    let document: Object<'_> = serde_json::from_str(text).ok()?;
    let version: u64 = serde_json::from_str(document.get("version")?.get()).ok()?;
    (version == FORMAT)
        .then(|| document.get("catalogs").map(|entries| entries.get()))
        .flatten()
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Removed when the test lets go of it, also when it fails.
    fn scratch(name: &str) -> crate::test_dir::TestDir {
        crate::test_dir::TestDir::new(&format!("catalog-test-{name}"))
    }

    fn cache_in(directory: &Path) -> CatalogCache {
        CatalogCache::beside(Some(&directory.join("cli.json"))).expect("a location")
    }

    const KEY: Key<'static> = Key {
        api_url: "http://localhost:8000",
        user: "user-1",
        identity: "owner",
        backend_version: "0.2.0-beta.8",
    };

    /// The catalog for `key`'s pair, when it came from `key`'s identity and
    /// version.
    fn exact(cache: &CatalogCache, key: &Key<'_>) -> Option<Vec<Value>> {
        cache
            .load(key.api_url, key.user)
            .filter(|cached| {
                cached.identity == key.identity && cached.backend_version == key.backend_version
            })
            .map(|cached| cached.commands)
    }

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
        let directory = scratch("round-trip");
        let cache = cache_in(&directory);
        assert_eq!(exact(&cache, &KEY), None, "no file yet");
        cache.save(&KEY, &catalog("thread"));
        assert_eq!(exact(&cache, &KEY), Some(catalog("thread")));
        for same in ["http://localhost:8000/", "http://127.0.0.1:8000"] {
            let respelled = Key {
                api_url: same,
                ..KEY
            };
            assert_eq!(exact(&cache, &respelled), Some(catalog("thread")), "{same}");
        }
        for other in [
            Key {
                api_url: "http://localhost:8010",
                ..KEY
            },
            Key {
                api_url: "http://localhost:8000/nymeria",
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
            assert_eq!(exact(&cache, &other), None, "{other:?}");
        }
    }

    #[test]
    fn the_launch_reads_the_pairs_catalog_before_it_knows_the_version() {
        let directory = scratch("launch");
        let cache = cache_in(&directory);
        cache.save(&KEY, &catalog("thread"));
        let cached = cache
            .load("http://localhost:8000/", "user-1")
            .expect("the pair's catalog");
        // Its identity and version come with it, for the session to check
        // once the backend has said its own.
        assert_eq!(cached.identity, "owner");
        assert_eq!(cached.backend_version, "0.2.0-beta.8");
        assert_eq!(cached.commands, catalog("thread"));
        assert_eq!(cache.load("http://localhost:8000", "user-2"), None);
        assert_eq!(cache.load("http://localhost:8010", "user-1"), None);
    }

    #[test]
    fn each_pair_keeps_its_newest_catalog_and_old_pairs_drop_off() {
        let directory = scratch("pairs");
        let cache = cache_in(&directory);
        let user = |user| Key { user, ..KEY };
        cache.save(&user("a"), &catalog("a"));
        cache.save(&user("b"), &catalog("b"));
        // A new version replaces the pair's old catalog.
        let upgraded = Key {
            backend_version: "0.3.0",
            ..user("a")
        };
        cache.save(&upgraded, &catalog("a2"));
        assert_eq!(exact(&cache, &user("a")), None);
        assert_eq!(exact(&cache, &upgraded), Some(catalog("a2")));
        assert_eq!(exact(&cache, &user("b")), Some(catalog("b")));
        // So does the same backend's under its other spelling.
        let respelled = Key {
            api_url: "http://127.0.0.1:8000",
            ..upgraded
        };
        cache.save(&respelled, &catalog("a3"));
        assert_eq!(exact(&cache, &upgraded), Some(catalog("a3")));
        assert_eq!(cache.entries().map(|entries| entries.len()), Some(2));
        for name in ["c", "d", "e"] {
            cache.save(&user(name), &catalog(name));
        }
        // Four pairs at most: "b" was the oldest.
        assert_eq!(exact(&cache, &user("b")), None);
        assert_eq!(exact(&cache, &upgraded), Some(catalog("a3")));
        assert_eq!(exact(&cache, &user("e")), Some(catalog("e")));
    }

    #[test]
    fn a_damaged_file_is_a_miss_and_is_replaced_on_save() {
        let directory = scratch("damaged");
        let cache = cache_in(&directory);
        let good = |commands: &str| {
            format!(
                r#"{{"version": 1, "catalogs": [{{"api_url": "http://localhost:8000",
                    "user": "user-1", "identity": "owner", "backend_version": "0.2.0-beta.8",
                    "commands": {commands}}}]}}"#
            )
        };
        assert!(exact(&cache, &KEY).is_none());
        std::fs::write(&cache.path, good("[]")).expect("write");
        assert_eq!(
            exact(&cache, &KEY),
            Some(Vec::new()),
            "the shape the tests below break"
        );
        for damaged in [
            String::from("not json"),
            String::from("[]"),
            good("[]").replace("\"version\": 1", "\"version\": 2"),
            good("[]").replace("\"catalogs\"", "\"other\""),
            good("{}"),
            good("[]").replace(r#""identity": "owner","#, ""),
            good("[]")[..40].to_owned(),
            String::from_utf8_lossy(b"\xff\xfe").into_owned(),
        ] {
            std::fs::write(&cache.path, &damaged).expect("write");
            assert_eq!(exact(&cache, &KEY), None, "{damaged}");
        }
        cache.save(&KEY, &catalog("thread"));
        assert_eq!(exact(&cache, &KEY), Some(catalog("thread")));
    }

    #[test]
    fn a_file_past_the_size_limit_is_not_read() {
        let directory = scratch("large");
        let cache = cache_in(&directory);
        cache.save(&KEY, &catalog("thread"));
        let small = std::fs::read_to_string(&cache.path).expect("the file");
        let limit = usize::try_from(MAX_BYTES).expect("fits");
        // A whole document, then white space past the limit: still too large.
        std::fs::write(&cache.path, format!("{small}{}", " ".repeat(limit))).expect("write");
        assert_eq!(exact(&cache, &KEY), None);
        // One that fits is read.
        std::fs::write(
            &cache.path,
            format!("{small}{}", " ".repeat(limit - small.len())),
        )
        .expect("write");
        assert_eq!(exact(&cache, &KEY), Some(catalog("thread")));
    }

    #[cfg(unix)]
    #[test]
    fn saving_what_the_file_already_holds_writes_nothing() {
        use std::os::unix::fs::MetadataExt as _;
        let directory = scratch("unchanged");
        let cache = cache_in(&directory);
        // Every write replaces the file by a rename: a new inode.
        let inode = || std::fs::metadata(&cache.path).expect("the file").ino();
        cache.save(&KEY, &catalog("thread"));
        let first = inode();
        cache.save(&KEY, &catalog("thread"));
        assert_eq!(inode(), first, "the same catalog is not written again");
        assert_eq!(exact(&cache, &KEY), Some(catalog("thread")));
        cache.save(&KEY, &catalog("other"));
        assert_ne!(inode(), first, "a changed one is");
        let upgraded = Key {
            backend_version: "0.3.0",
            ..KEY
        };
        let second = inode();
        cache.save(&upgraded, &catalog("other"));
        assert_ne!(inode(), second, "so is the same one from another version");
        assert_eq!(exact(&cache, &upgraded), Some(catalog("other")));
    }

    #[cfg(unix)]
    #[test]
    fn the_file_is_the_owners_alone() {
        use std::os::unix::fs::PermissionsExt as _;
        let scratch = scratch("mode");
        let directory = scratch.join("fresh");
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
