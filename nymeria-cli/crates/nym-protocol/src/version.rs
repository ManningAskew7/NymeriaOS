//! Backend version skew. The backend has no capability negotiation: `GET
//! /health` reports its version, and a client that needs newer behavior can
//! only compare that string with the oldest version it was built against.

use std::cmp::Ordering;
use std::fmt;

/// The oldest backend this client is built for: the version the shared
/// conformance corpus was recorded against. Older backends lack parts of the
/// stream contract the client relies on (client-id stamping, reclaim offers).
pub const MIN_BACKEND_VERSION: &str = "0.2.0-beta.8";

/// The one warning a version check can give.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum VersionWarning {
    /// The backend is older than the minimum.
    Older {
        backend: String,
        minimum: &'static str,
    },
    /// The backend reported no version, or one this client cannot compare.
    Unreadable { reported: Option<String> },
}

impl fmt::Display for VersionWarning {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Older { backend, minimum } => write!(
                f,
                "the backend is version {backend}; this client expects {minimum} or later"
            ),
            Self::Unreadable {
                reported: Some(text),
            } => {
                write!(
                    f,
                    "the backend reports a version this client cannot read: {text}"
                )
            }
            Self::Unreadable { reported: None } => {
                f.write_str("the backend does not report its version")
            }
        }
    }
}

/// Compares a reported backend version with `minimum` (semantic versioning
/// order: `0.2.0-beta.8` is older than `0.2.0-beta.10`, which is older than
/// `0.2.0`; build metadata after `+` is ignored).
#[must_use]
pub fn version_warning(reported: Option<&str>, minimum: &'static str) -> Option<VersionWarning> {
    let Some(backend) = reported.and_then(Version::parse) else {
        return Some(VersionWarning::Unreadable {
            reported: reported.map(str::to_owned),
        });
    };
    let floor = Version::parse(minimum)?;
    (backend < floor).then(|| VersionWarning::Older {
        backend: reported.unwrap_or_default().to_owned(),
        minimum,
    })
}

#[derive(PartialEq, Eq)]
struct Version<'a> {
    core: [u64; 3],
    /// Dot-separated pre-release identifiers; empty for a release.
    pre: Vec<&'a str>,
}

impl<'a> Version<'a> {
    fn parse(text: &'a str) -> Option<Self> {
        let text = text.trim();
        let text = text.split_once('+').map_or(text, |(version, _)| version);
        let (core, pre) = match text.split_once('-') {
            Some((core, pre)) => (core, pre.split('.').collect()),
            None => (text, Vec::new()),
        };
        let mut numbers = core.split('.').map(numeric);
        let parsed = [numbers.next()??, numbers.next()??, numbers.next()??];
        let pre_ok = pre.iter().all(|id| !id.is_empty());
        (numbers.next().is_none() && pre_ok).then_some(Self { core: parsed, pre })
    }
}

impl Ord for Version<'_> {
    fn cmp(&self, other: &Self) -> Ordering {
        self.core.cmp(&other.core).then_with(|| {
            match (self.pre.is_empty(), other.pre.is_empty()) {
                (true, true) => Ordering::Equal,
                // A pre-release sorts before its release.
                (true, false) => Ordering::Greater,
                (false, true) => Ordering::Less,
                (false, false) => {
                    for (mine, theirs) in self.pre.iter().zip(&other.pre) {
                        let order = compare_identifier(mine, theirs);
                        if order != Ordering::Equal {
                            return order;
                        }
                    }
                    self.pre.len().cmp(&other.pre.len())
                }
            }
        })
    }
}

impl PartialOrd for Version<'_> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

/// Digits only: `u64::from_str` alone would also take a leading `+`.
fn numeric(id: &str) -> Option<u64> {
    if id.bytes().all(|byte| byte.is_ascii_digit()) {
        id.parse().ok()
    } else {
        None
    }
}

/// Numeric identifiers compare as numbers and sort before alphanumeric ones.
fn compare_identifier(mine: &str, theirs: &str) -> Ordering {
    match (numeric(mine), numeric(theirs)) {
        (Some(a), Some(b)) => a.cmp(&b),
        (Some(_), None) => Ordering::Less,
        (None, Some(_)) => Ordering::Greater,
        (None, None) => mine.cmp(theirs),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn warning(reported: Option<&str>) -> Option<VersionWarning> {
        version_warning(reported, "0.2.0-beta.8")
    }

    #[test]
    fn the_compiled_minimum_is_readable() {
        assert!(Version::parse(MIN_BACKEND_VERSION).is_some());
    }

    #[test]
    fn an_older_backend_gets_exactly_one_warning_naming_both_versions() {
        assert_eq!(
            warning(Some("0.2.0-beta.7")),
            Some(VersionWarning::Older {
                backend: "0.2.0-beta.7".to_owned(),
                minimum: "0.2.0-beta.8",
            })
        );
    }

    #[test]
    fn the_minimum_itself_and_anything_newer_give_no_warning() {
        for version in [
            "0.2.0-beta.8",
            "0.2.0-beta.10",
            "0.2.0-rc.1",
            "0.2.0",
            "0.2.1",
            "0.10.0",
            "1.0.0-alpha",
            "0.2.0-beta.8+build.5",
        ] {
            assert_eq!(warning(Some(version)), None, "{version}");
        }
    }

    #[test]
    fn older_versions_are_found_in_every_position() {
        for version in [
            "0.1.9",
            "0.1.0-beta.2",
            "0.2.0-beta.1",
            "0.2.0-alpha.9",
            "0.0.99",
        ] {
            assert!(
                matches!(warning(Some(version)), Some(VersionWarning::Older { .. })),
                "{version}"
            );
        }
    }

    #[test]
    fn a_missing_or_unreadable_version_is_one_unreadable_warning() {
        for reported in [
            None,
            Some(""),
            Some("dev"),
            Some("0.2"),
            Some("0.2.0.1"),
            Some("v0.2.0"),
        ] {
            assert_eq!(
                warning(reported),
                Some(VersionWarning::Unreadable {
                    reported: reported.map(str::to_owned)
                }),
                "{reported:?}"
            );
        }
    }

    /// The precedence example from the semantic versioning specification.
    #[test]
    fn pre_release_precedence_follows_the_specification() {
        let ordered = [
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
        ];
        for (index, lower) in ordered.iter().enumerate() {
            for higher in &ordered[index + 1..] {
                let (a, b) = (
                    Version::parse(lower).unwrap(),
                    Version::parse(higher).unwrap(),
                );
                assert_eq!(a.cmp(&b), Ordering::Less, "{lower} < {higher}");
                assert_eq!(b.cmp(&a), Ordering::Greater, "{higher} > {lower}");
            }
        }
    }
}
