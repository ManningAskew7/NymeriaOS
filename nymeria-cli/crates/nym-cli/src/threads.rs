//! Which thread `-r` and `-c` mean.
//!
//! The rules are the backend's (`resolve_thread_reference`, the resolver
//! behind `/thread switch`), so the same reference opens the same thread
//! here, in the Python client and in a `/thread` command: an exact id, then
//! a unique id prefix, then an exact title, then a unique title substring
//! (case folded). The first rule that matches anything decides: a prefix
//! shared by two threads is ambiguous even when a title would match one.

use std::fmt;

use nym_core::text::one_line;

/// The title shown, and exported, for a thread that has none (Python's
/// `UNTITLED_THREAD_TITLE`).
pub const UNTITLED: &str = "New Chat";

/// How many candidates an ambiguity message names.
const AMBIGUITY_PREVIEW: usize = 5;

/// One thread of the account, as far as resolution needs it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ThreadRef {
    pub id: String,
    /// The stored title; may be empty.
    pub title: String,
    /// ISO-8601 stamps as the server sent them; compared as text, which
    /// orders them correctly because the server writes one format.
    pub updated_at: String,
    pub created_at: String,
}

impl ThreadRef {
    /// A thread known by its id alone, as before any list names it.
    pub const fn unlisted(id: String) -> Self {
        Self {
            id,
            title: String::new(),
            updated_at: String::new(),
            created_at: String::new(),
        }
    }

    /// The title to show: the stored one, or the placeholder.
    pub fn display_title(&self) -> &str {
        match self.title.trim() {
            "" => UNTITLED,
            title => title,
        }
    }
}

/// An id for a thread this client is about to create: eight hex digits,
/// the Python client's shape (the first group of a random UUID). Unique,
/// not secret: who may use a thread is decided by its owner on the server,
/// which is why a new id is claimed before its first message.
pub fn new_id() -> String {
    use std::hash::{BuildHasher as _, RandomState};
    // The standard library seeds each `RandomState` from the system's
    // random source.
    let random = RandomState::new().hash_one(std::process::id());
    format!("{:08x}", random & 0xFFFF_FFFF)
}

/// Why a reference did not resolve to one thread.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ResolveError {
    /// Nothing matched (or the reference was blank).
    Missing { reference: String },
    /// Several threads matched under the deciding rule.
    Ambiguous {
        reference: String,
        matches: Vec<ThreadRef>,
    },
    /// `-c` on an account without threads.
    NoThreads,
}

/// One line, with no server or typed text that a terminal would act on.
impl fmt::Display for ResolveError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Missing { reference } => {
                write!(
                    f,
                    "No thread matching \"{}\". `nym list` shows them.",
                    one_line(reference)
                )
            }
            Self::Ambiguous { reference, matches } => {
                let preview: Vec<String> = matches
                    .iter()
                    .take(AMBIGUITY_PREVIEW)
                    .map(|thread| one_line(&format!("{} {}", thread.id, thread.display_title())))
                    .collect();
                write!(
                    f,
                    "{} threads match \"{}\": {}. Use more of the title or the id.",
                    matches.len(),
                    one_line(reference),
                    preview.join(", ")
                )
            }
            Self::NoThreads => f.write_str("There is no thread to continue yet."),
        }
    }
}

impl std::error::Error for ResolveError {}

/// Resolves `-r <reference>`.
pub fn resolve<'a>(
    threads: &'a [ThreadRef],
    reference: &str,
) -> Result<&'a ThreadRef, ResolveError> {
    // Runs of whitespace collapse, as a shell-quoted title often carries them.
    let needle = reference.split_whitespace().collect::<Vec<_>>().join(" ");
    let missing = || ResolveError::Missing {
        reference: needle.clone(),
    };
    if needle.is_empty() {
        return Err(missing());
    }
    if let Some(exact) = threads.iter().find(|thread| thread.id == needle) {
        return Ok(exact);
    }
    let folded = fold(&needle);
    let rules: [&dyn Fn(&ThreadRef) -> bool; 3] = [
        &|thread| thread.id.starts_with(&needle),
        &|thread| thread.display_title() == needle,
        &|thread| fold(thread.display_title()).contains(&folded),
    ];
    for rule in rules {
        let matches: Vec<&ThreadRef> = threads.iter().filter(|thread| rule(thread)).collect();
        match matches.as_slice() {
            [] => {}
            [one] => return Ok(one),
            _ => {
                return Err(ResolveError::Ambiguous {
                    reference: needle.clone(),
                    matches: matches.into_iter().cloned().collect(),
                });
            }
        }
    }
    Err(missing())
}

/// Resolves `-c`: the thread updated most recently (created, when it was
/// never updated). Among equals the first listed wins, as in the Python
/// client.
pub fn most_recent(threads: &[ThreadRef]) -> Result<&ThreadRef, ResolveError> {
    let stamp = |thread: &'_ ThreadRef| -> String {
        if thread.updated_at.is_empty() {
            thread.created_at.clone()
        } else {
            thread.updated_at.clone()
        }
    };
    let mut best: Option<&ThreadRef> = None;
    for thread in threads {
        if best.is_none_or(|held| stamp(thread) > stamp(held)) {
            best = Some(thread);
        }
    }
    // The Python client picks first and then finds the pick has no id.
    best.filter(|thread| !thread.id.is_empty())
        .ok_or(ResolveError::NoThreads)
}

/// Case folding for title search. Full Unicode case folding is not in the
/// standard library; lowercasing agrees with it for everything but a few
/// special letters (such as the German sharp s), which only makes the
/// substring search slightly stricter there.
fn fold(text: &str) -> String {
    text.to_lowercase()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_new_id_is_eight_hex_digits_and_differs_each_time() {
        let ids: std::collections::BTreeSet<String> = (0..64).map(|_| new_id()).collect();
        assert!(ids.len() > 60, "{ids:?}");
        for id in &ids {
            assert_eq!(id.len(), 8, "{id}");
            assert!(
                id.bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
                "{id}"
            );
        }
    }

    fn thread(id: &str, title: &str, updated: &str) -> ThreadRef {
        ThreadRef {
            id: id.into(),
            title: title.into(),
            updated_at: updated.into(),
            created_at: "2026-01-01T00:00:00+00:00".into(),
        }
    }

    fn sample() -> Vec<ThreadRef> {
        vec![
            thread("a1b2c3d4", "Release notes", "2026-12-01T10:00:00+00:00"),
            thread("a1ffffff", "Tax return 2026", "2026-12-18T09:00:00+00:00"),
            thread("telegram_42", "", "2026-12-19T01:00:00+00:00"),
            thread("notes", "release checklist", "2026-11-30T00:00:00+00:00"),
            thread("b7", "Tax", "2026-10-01T00:00:00+00:00"),
        ]
    }

    fn id(result: Result<&ThreadRef, ResolveError>) -> String {
        result.expect("resolves").id.clone()
    }

    #[test]
    fn an_exact_id_wins_even_when_it_is_also_a_prefix_or_a_title_word() {
        let mut threads = sample();
        threads.push(thread("a1", "notes", "2026-01-01T00:00:00+00:00"));
        // "a1" is a prefix of two other ids, and an exact id.
        assert_eq!(id(resolve(&threads, "a1")), "a1");
        // "notes" is an exact id and another thread's exact title.
        assert_eq!(id(resolve(&threads, "notes")), "notes");
    }

    #[test]
    fn a_unique_id_prefix_matches_and_a_shared_one_is_ambiguous() {
        let threads = sample();
        assert_eq!(id(resolve(&threads, "a1b")), "a1b2c3d4");
        assert_eq!(id(resolve(&threads, "tele")), "telegram_42");
        let error = resolve(&threads, "a1").unwrap_err();
        let ResolveError::Ambiguous { matches, .. } = &error else {
            panic!("expected ambiguity, got {error:?}");
        };
        assert_eq!(matches.len(), 2);
        assert_eq!(
            error.to_string(),
            "2 threads match \"a1\": a1b2c3d4 Release notes, a1ffffff Tax return 2026. Use more \
             of the title or the id."
        );
    }

    #[test]
    fn an_ambiguous_prefix_is_not_rescued_by_a_title_match() {
        // Both ids start with "ta"; one title is exactly "ta".
        let threads = vec![
            thread("ta1", "x", ""),
            thread("ta2", "y", ""),
            thread("zz", "ta", ""),
        ];
        assert!(matches!(
            resolve(&threads, "ta"),
            Err(ResolveError::Ambiguous { .. })
        ));
    }

    #[test]
    fn an_exact_title_beats_a_substring_and_is_case_sensitive() {
        let threads = sample();
        // "Tax" is one thread's whole title and a substring of another's.
        assert_eq!(id(resolve(&threads, "Tax")), "b7");
        // Lower case is not an exact title, so the substring rule decides,
        // and two titles contain it.
        assert!(matches!(
            resolve(&threads, "tax"),
            Err(ResolveError::Ambiguous { .. })
        ));
    }

    #[test]
    fn a_title_substring_matches_without_regard_to_case() {
        let threads = sample();
        assert_eq!(id(resolve(&threads, "RETURN")), "a1ffffff");
        assert_eq!(id(resolve(&threads, "checklist")), "notes");
        let error = resolve(&threads, "release").unwrap_err();
        assert!(matches!(error, ResolveError::Ambiguous { ref matches, .. } if matches.len() == 2));
    }

    #[test]
    fn an_untitled_thread_is_found_by_its_placeholder_title() {
        let threads = sample();
        assert_eq!(id(resolve(&threads, "New Chat")), "telegram_42");
        assert_eq!(id(resolve(&threads, "new ch")), "telegram_42");
    }

    #[test]
    fn whitespace_in_the_reference_is_collapsed() {
        let threads = sample();
        assert_eq!(id(resolve(&threads, "  Tax   return\t2026 ")), "a1ffffff");
    }

    #[test]
    fn nothing_matching_and_blank_references_are_missing() {
        let threads = sample();
        let error = resolve(&threads, "zebra").unwrap_err();
        assert_eq!(
            error.to_string(),
            "No thread matching \"zebra\". `nym list` shows them."
        );
        assert!(matches!(
            resolve(&threads, "   "),
            Err(ResolveError::Missing { .. })
        ));
        assert!(matches!(
            resolve(&[], "a1"),
            Err(ResolveError::Missing { .. })
        ));
    }

    #[test]
    fn a_refusal_is_one_clean_line_whatever_was_typed_or_the_titles_hold() {
        let clears = "\u{1b}[2J";
        let missing = resolve(&sample(), &format!("ze{clears}\nbra")).unwrap_err();
        assert_eq!(
            missing.to_string(),
            "No thread matching \"ze bra\". `nym list` shows them."
        );
        let threads = ["one", "two"].map(|name| {
            let title = format!("Job{clears}\n{name}");
            thread(&format!("id-{name}"), &title, "")
        });
        assert_eq!(
            resolve(&threads, &format!("job{clears}"))
                .unwrap_err()
                .to_string(),
            "2 threads match \"job\": id-one Job one, id-two Job two. Use more of the title or the id."
        );
    }

    #[test]
    fn an_ambiguity_names_at_most_five_candidates_but_counts_all() {
        let threads: Vec<ThreadRef> = (0..8)
            .map(|n| thread(&format!("job-{n}"), &format!("Job {n}"), ""))
            .collect();
        let message = resolve(&threads, "job-").unwrap_err().to_string();
        assert!(message.starts_with("8 threads match \"job-\": job-0 Job 0, "));
        assert!(message.contains("job-4 Job 4. Use more"), "{message}");
    }

    #[test]
    fn continue_picks_the_latest_update_falling_back_to_creation() {
        let threads = sample();
        assert_eq!(id(most_recent(&threads)), "telegram_42");

        let never_updated = ThreadRef {
            id: "fresh".into(),
            title: String::new(),
            updated_at: String::new(),
            created_at: "2026-12-19T05:00:00+00:00".into(),
        };
        let mut threads = sample();
        threads.insert(0, never_updated);
        assert_eq!(id(most_recent(&threads)), "fresh");
    }

    #[test]
    fn continue_with_equal_stamps_takes_the_first_listed() {
        let threads = vec![
            thread("one", "", "2026-12-19T00:00:00+00:00"),
            thread("two", "", "2026-12-19T00:00:00+00:00"),
        ];
        assert_eq!(id(most_recent(&threads)), "one");
    }

    #[test]
    fn continue_without_threads_says_so() {
        assert_eq!(
            most_recent(&[]).unwrap_err().to_string(),
            "There is no thread to continue yet."
        );
        let unaddressable = vec![thread("", "ghost", "2026-12-19T00:00:00+00:00")];
        assert_eq!(most_recent(&unaddressable), Err(ResolveError::NoThreads));
    }
}
