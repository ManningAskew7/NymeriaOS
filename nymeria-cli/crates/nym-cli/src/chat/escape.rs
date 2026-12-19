//! A lone Escape, told apart from the first byte of a key that arrived in
//! pieces.
//!
//! Arrow and function keys are sent as Escape followed by more bytes. Over a
//! slow link the Escape can arrive alone, and the input library then reports
//! it as the Escape key and the rest as typed characters (`[`, `A`). Acting
//! on that Escape would stop a running turn because the user pressed Up.
//!
//! So an Escape is held for a short moment. If the start of a key sequence
//! (`[` or `O`) follows inside it, the Escape and the rest of that sequence
//! are dropped: the key is lost, nothing is stopped and nothing is typed.
//! Any other key that follows is that key with Alt held: a person cannot
//! press two keys that close together, and a terminal that sends Alt as an
//! Escape prefix just did (Escape then Enter is Alt+Enter, a new line, not
//! a submit). Otherwise the Escape is released when the moment has passed.
//!
//! The Python client waits about a second for the same reason; this waits
//! [`ESCAPE_WAIT`].

use std::time::Duration;

use nym_core::composer::{Key, KeyCode};

/// How long an Escape is held to see whether more of a key follows.
pub const ESCAPE_WAIT: Duration = Duration::from_millis(50);
/// The longest key sequence swallowed after a held Escape, in characters.
/// Real ones are far shorter; this bounds what garbage could eat.
const SEQUENCE_MAX: usize = 16;

/// What became of a key.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Filtered {
    /// Handle this key now.
    Key(Key),
    /// Nothing to handle: the key is held or was swallowed.
    Nothing,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum State {
    Idle,
    /// An Escape is held until this time.
    Held(Duration),
    /// The rest of a key sequence is being dropped: characters seen so far,
    /// whether the sequence ends with its next character (`O` sequences),
    /// and when to stop waiting for more of it.
    Swallowing {
        seen: usize,
        single: bool,
        until: Duration,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EscapeFilter {
    state: State,
}

impl Default for EscapeFilter {
    fn default() -> Self {
        Self { state: State::Idle }
    }
}

impl EscapeFilter {
    /// Takes a key as it arrives.
    pub fn key(&mut self, key: Key, now: Duration) -> Filtered {
        // Whatever was waiting has run out by the time this key came.
        let released = self.due(now);
        debug_assert!(
            released.is_none(),
            "call `due` before `key` once the deadline has passed"
        );
        match self.state {
            State::Idle => {
                if is_lone_escape(&key) {
                    self.state = State::Held(now + ESCAPE_WAIT);
                    Filtered::Nothing
                } else {
                    Filtered::Key(key)
                }
            }
            State::Held(_) => match plain_char(&key) {
                Some(opener @ ('[' | 'O')) => {
                    self.state = State::Swallowing {
                        seen: 0,
                        single: opener == 'O',
                        until: now + ESCAPE_WAIT,
                    };
                    Filtered::Nothing
                }
                _ if is_lone_escape(&key) => {
                    // Two in a row: the first was real, the second is held.
                    self.state = State::Held(now + ESCAPE_WAIT);
                    Filtered::Key(escape())
                }
                _ => {
                    self.state = State::Idle;
                    Filtered::Key(with_alt(key))
                }
            },
            State::Swallowing { seen, single, .. } => {
                let Some(character) = plain_char(&key) else {
                    // Not part of a sequence: it ends here, and the key counts.
                    self.state = State::Idle;
                    return self.key(key, now);
                };
                // A sequence ends at its first byte from `@` to `~`.
                let last = single || ('@'..='~').contains(&character) || seen + 1 >= SEQUENCE_MAX;
                self.state = if last {
                    State::Idle
                } else {
                    State::Swallowing {
                        seen: seen + 1,
                        single,
                        until: now + ESCAPE_WAIT,
                    }
                };
                Filtered::Nothing
            }
        }
    }

    /// When [`Self::due`] has something to do, if ever.
    pub const fn deadline(&self) -> Option<Duration> {
        match self.state {
            State::Idle => None,
            State::Held(until) | State::Swallowing { until, .. } => Some(until),
        }
    }

    /// Call when the deadline has passed (and before each key): returns the
    /// Escape that was held, now known to have been pressed alone.
    pub fn due(&mut self, now: Duration) -> Option<Key> {
        match self.state {
            State::Held(until) if now >= until => {
                self.state = State::Idle;
                Some(escape())
            }
            State::Swallowing { until, .. } if now >= until => {
                self.state = State::Idle;
                None
            }
            _ => None,
        }
    }
}

const fn escape() -> Key {
    Key::plain(KeyCode::Escape)
}

/// The key as an Escape prefix makes it: with Alt held.
fn with_alt(key: Key) -> Key {
    match key {
        Key::Press { code, mut mods } => {
            mods.alt = true;
            Key::Press { code, mods }
        }
        other => other,
    }
}

fn is_lone_escape(key: &Key) -> bool {
    matches!(key, Key::Press { code: KeyCode::Escape, mods } if !mods.ctrl && !mods.alt && !mods.shift)
}

/// The character of a key typed without Ctrl or Alt.
fn plain_char(key: &Key) -> Option<char> {
    match key {
        Key::Press {
            code: KeyCode::Char(character),
            mods,
        } if !mods.ctrl && !mods.alt => Some(*character),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const fn at(ms: u64) -> Duration {
        Duration::from_millis(ms)
    }

    /// Feeds keys with their arrival times, releasing what is due before
    /// each and at the end; returns the keys the app would handle.
    fn run(keys: &[(u64, Key)], end: u64) -> Vec<Key> {
        let mut filter = EscapeFilter::default();
        let mut handled = Vec::new();
        for (time, key) in keys {
            handled.extend(filter.due(at(*time)));
            if let Filtered::Key(key) = filter.key(key.clone(), at(*time)) {
                handled.push(key);
            }
        }
        handled.extend(filter.due(at(end)));
        assert_eq!(filter.deadline(), None, "nothing is left waiting");
        handled
    }

    #[test]
    fn a_lone_escape_is_released_after_the_wait_and_not_before() {
        let mut filter = EscapeFilter::default();
        assert_eq!(filter.key(escape(), at(100)), Filtered::Nothing);
        assert_eq!(filter.deadline(), Some(at(150)));
        assert_eq!(filter.due(at(149)), None);
        assert_eq!(filter.due(at(150)), Some(escape()));
        assert_eq!(filter.deadline(), None);
        assert_eq!(filter.due(at(500)), None, "released once");
    }

    #[test]
    fn an_arrow_key_that_arrived_in_pieces_is_dropped_whole() {
        // Up as Escape, then `[A` a little later.
        let keys = [
            (0, escape()),
            (10, Key::char('[')),
            (11, Key::char('A')),
            (300, Key::char('x')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('x')]);
        // With parameters: `[1;5C` (Ctrl+Right).
        let keys = [
            (0, escape()),
            (5, Key::char('[')),
            (6, Key::char('1')),
            (7, Key::char(';')),
            (8, Key::char('5')),
            (9, Key::char('C')),
            (10, Key::char('y')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('y')]);
        // The application-mode form: `OA`.
        let keys = [
            (0, escape()),
            (5, Key::char('O')),
            (6, Key::char('A')),
            (7, Key::char('z')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('z')]);
    }

    #[test]
    fn a_sequence_that_arrives_slowly_byte_by_byte_is_still_dropped_whole() {
        // Each byte comes within the wait of the one before it; the whole
        // sequence takes longer than one wait.
        let keys = [
            (0, escape()),
            (5, Key::char('[')),
            (40, Key::char('1')),
            (80, Key::char(';')),
            (120, Key::char('5')),
            (160, Key::char('C')),
            (170, Key::char('y')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('y')]);
    }

    #[test]
    fn a_sequence_ends_at_an_at_sign_as_at_any_final_byte() {
        // `ESC [ 2 @`: final bytes run from `@` to `~`.
        let keys = [
            (0, escape()),
            (1, Key::char('[')),
            (2, Key::char('2')),
            (3, Key::char('@')),
            (4, Key::char('x')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('x')]);
    }

    #[test]
    fn an_opener_after_the_wait_is_typed() {
        let keys = [(0, escape()), (60, Key::char('['))];
        assert_eq!(run(&keys, 1000), vec![escape(), Key::char('[')]);
    }

    #[test]
    fn another_key_inside_the_wait_is_that_key_with_alt() {
        // A terminal that sends Alt as an Escape prefix, over a slow link.
        let keys = [(0, escape()), (10, Key::char('b'))];
        assert_eq!(run(&keys, 1000), vec![Key::alt('b')]);
        // Escape then Enter is Alt+Enter (a new line), never a submit.
        let keys = [(0, escape()), (10, Key::plain(KeyCode::Enter))];
        assert_eq!(run(&keys, 1000), vec![with_alt(Key::plain(KeyCode::Enter))]);
        assert_ne!(
            with_alt(Key::plain(KeyCode::Enter)),
            Key::plain(KeyCode::Enter)
        );
        // After the wait they are two keys.
        let keys = [(0, escape()), (60, Key::plain(KeyCode::Enter))];
        assert_eq!(run(&keys, 1000), vec![escape(), Key::plain(KeyCode::Enter)]);
    }

    #[test]
    fn a_sequence_that_never_ends_stops_swallowing_when_input_pauses() {
        let keys = [
            (0, escape()),
            (5, Key::char('[')),
            (6, Key::char('1')),
            // A pause longer than the wait: typing from here on counts.
            (200, Key::char('2')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::char('2')]);
    }

    #[test]
    fn a_runaway_sequence_is_bounded() {
        let mut keys = vec![(0, escape()), (1, Key::char('['))];
        keys.extend((0..40).map(|_| (2, Key::char('1'))));
        let handled = run(&keys, 1000);
        assert_eq!(handled.len(), 40 - SEQUENCE_MAX, "{handled:?}");
    }

    #[test]
    fn a_key_that_is_no_character_ends_a_sequence_and_counts() {
        let keys = [
            (0, escape()),
            (1, Key::char('[')),
            (2, Key::ctrl('c')),
            (3, Key::char('q')),
        ];
        assert_eq!(run(&keys, 1000), vec![Key::ctrl('c'), Key::char('q')]);
    }

    #[test]
    fn two_escapes_are_two_escapes() {
        let keys = [(0, escape()), (10, escape())];
        assert_eq!(run(&keys, 1000), vec![escape(), escape()]);
    }

    #[test]
    fn modified_escapes_and_pastes_pass_straight_through() {
        let alt_escape = Key::new(
            KeyCode::Escape,
            nym_core::composer::Modifiers {
                alt: true,
                ..Default::default()
            },
        );
        let paste = Key::Paste("\u{1b}[A".to_owned());
        let keys = [(0, alt_escape.clone()), (1, paste.clone())];
        assert_eq!(run(&keys, 1000), vec![alt_escape, paste]);
    }
}
