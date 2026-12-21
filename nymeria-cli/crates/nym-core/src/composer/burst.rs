//! Paste bursts (D139): a paste told apart from typing by its speed, for
//! terminals that deliver a paste as plain key presses.
//!
//! Without bracketed paste a pasted line feed is the Enter key, and the
//! first line of a pasted block would be sent on its own. So keys that
//! arrive faster than anyone types are collected and handed on as one
//! [`Key::Paste`], which inserts as one edit (a large one as one element)
//! and never submits.
//!
//! The rule, on the arrival time the caller passes in:
//! - a key that adds text (a typed character, Enter, Ctrl+J or Tab) is held
//!   for [`KEY_GAP`], and each such key that follows sooner than that joins
//!   the run;
//! - a run of [`MIN_KEYS`] keys is a paste: what it held becomes the
//!   paste's text, and from then on every key adds to it (Enter as a line
//!   break) until [`QUIET`] passes without one. A key that adds no text (an
//!   arrow, Backspace, a Ctrl or Alt chord) is dropped there, as cleaning
//!   drops its bytes from a bracketed paste;
//! - a run that ends shorter, by a gap or by a key that adds no text, is
//!   handed on key by key, in order, so fast typing followed by Enter still
//!   submits;
//! - the same key again, while it is all the run holds, starts the run
//!   afresh, so a held key's repeats never make a paste however fast they
//!   come;
//! - a [`Key::Paste`] means the terminal delivers pastes itself: the
//!   detector hands on what it holds and switches off for good.
//!
//! The cost is a delay of [`KEY_GAP`] on every typed key, and two limits: a
//! paste of fewer than [`MIN_KEYS`] keys is typed (a short one ending in a
//! line feed submits), and a paste delivered slower than [`KEY_GAP`] per
//! key from its start is typed too.

use std::time::Duration;

use super::keymap::{self, Key, KeyCode};

/// Keys this close together are faster than typing: Codex's
/// `PASTE_BURST_CHAR_INTERVAL`. A terminal writes a paste in one read, so
/// its keys arrive microseconds apart; the fastest key repeat a desktop
/// offers is about 15 ms, and real typing is slower still.
pub const KEY_GAP: Duration = Duration::from_millis(8);
/// How many fast keys make a paste: Codex's `PASTE_BURST_MIN_CHARS`. Two
/// keys can land together when one is pressed before the last is let go.
pub const MIN_KEYS: usize = 3;
/// How long a paste stays open after its last key: Codex's Windows
/// `PASTE_BURST_ACTIVE_IDLE_TIMEOUT`, which covers a paste the terminal or a
/// remote link delivers in several pieces.
pub const QUIET: Duration = Duration::from_millis(60);

/// The detector. Off until the app knows the terminal sends no paste
/// events ([`Self::new`]).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct PasteBursts {
    on: bool,
    state: State,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
enum State {
    #[default]
    Idle,
    /// Fast keys held back until they make a paste or prove not to.
    Run { keys: Vec<Key>, last: Duration },
    /// A paste being collected.
    Paste { text: String, last: Duration },
}

impl PasteBursts {
    #[must_use]
    pub fn new(on: bool) -> Self {
        Self {
            on,
            state: State::Idle,
        }
    }

    /// Whether the detector is watching for pastes.
    #[must_use]
    pub const fn on(&self) -> bool {
        self.on
    }

    /// Takes a key as it arrives at `now`, and returns the keys to handle
    /// now, in order: what was due before it, then what it released.
    pub fn key(&mut self, key: Key, now: Duration) -> Vec<Key> {
        let mut out = self.due(now);
        if !self.on {
            out.push(key);
            return out;
        }
        if let Key::Paste(_) = key {
            self.on = false;
            out.extend(self.release());
            out.push(key);
            return out;
        }
        let text = text(&key);
        match &mut self.state {
            State::Paste { text: pasted, last } => {
                pasted.extend(text);
                *last = now;
            }
            State::Run { keys, last } => {
                let repeat = keys.iter().all(|held| *held == key);
                if text.is_none() || repeat {
                    out.extend(self.release());
                    self.start(key, text, now, &mut out);
                } else {
                    keys.push(key);
                    *last = now;
                    if keys.len() >= MIN_KEYS {
                        let text = keys.iter().filter_map(self::text).collect();
                        self.state = State::Paste { text, last: now };
                    }
                }
            }
            State::Idle => self.start(key, text, now, &mut out),
        }
        out
    }

    /// When [`Self::due`] next has something to hand on, if ever.
    #[must_use]
    pub fn deadline(&self) -> Option<Duration> {
        match &self.state {
            State::Idle => None,
            State::Run { last, .. } => Some(*last + KEY_GAP),
            State::Paste { last, .. } => Some(*last + QUIET),
        }
    }

    /// Hands on what has waited long enough at `now`: a run that ended
    /// short, key by key, or a paste that went quiet, as one
    /// [`Key::Paste`].
    pub fn due(&mut self, now: Duration) -> Vec<Key> {
        match self.deadline() {
            Some(deadline) if now >= deadline => self.release(),
            _ => Vec::new(),
        }
    }

    fn release(&mut self) -> Vec<Key> {
        match std::mem::take(&mut self.state) {
            State::Idle => Vec::new(),
            State::Run { keys, .. } => keys,
            State::Paste { text, .. } => vec![Key::Paste(text)],
        }
    }

    /// A key arriving with nothing held: one that adds text may start a run.
    fn start(&mut self, key: Key, text: Option<char>, now: Duration, out: &mut Vec<Key>) {
        if text.is_some() {
            self.state = State::Run {
                keys: vec![key],
                last: now,
            };
        } else {
            out.push(key);
        }
    }
}

/// The text a key adds to a paste: its character when it types one, a line
/// break for Enter (a pasted carriage return) and Ctrl+J (a pasted line
/// feed), a tab for Tab. Nothing for any other key.
fn text(key: &Key) -> Option<char> {
    let Key::Press { code, mods } = key else {
        return None;
    };
    match code {
        KeyCode::Char(c) if keymap::types(*c, *mods) => Some(*c),
        KeyCode::Char('j') if mods.ctrl && !mods.alt => Some('\n'),
        KeyCode::Enter => Some('\n'),
        KeyCode::Tab if !mods.ctrl && !mods.alt && !mods.shift => Some('\t'),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::composer::Modifiers;

    const fn ms(value: u64) -> Duration {
        Duration::from_millis(value)
    }

    fn enter() -> Key {
        Key::plain(KeyCode::Enter)
    }

    /// Feeds `keys` with their arrival times in ms, then runs the clock to
    /// `end`, the way the session drives it; returns what was handed on.
    fn run(keys: &[(u64, Key)], end: u64) -> Vec<Key> {
        let mut bursts = PasteBursts::new(true);
        let mut out = Vec::new();
        for (at, key) in keys {
            out.extend(bursts.key(key.clone(), ms(*at)));
        }
        out.extend(bursts.due(ms(end)));
        assert_eq!(bursts.deadline(), None, "nothing is left held");
        out
    }

    /// `text` typed one key per `gap` ms from time 0, Enter for a line feed.
    fn typed(text: &str, gap: u64) -> Vec<(u64, Key)> {
        (0..)
            .map(|i| i * gap)
            .zip(
                text.chars()
                    .map(|c| if c == '\n' { enter() } else { Key::char(c) }),
            )
            .collect()
    }

    fn paste(text: &str) -> Key {
        Key::Paste(text.to_owned())
    }

    #[test]
    fn keys_faster_than_typing_are_one_paste_and_enter_inside_is_a_line_break() {
        let out = run(&typed("one\ntwo\n", 0), 1_000);
        assert_eq!(out, [paste("one\ntwo\n")]);
        // A line feed arrives as Ctrl+J, a tab as Tab; both are text.
        let keys = [
            (0, Key::char('a')),
            (1, Key::ctrl('j')),
            (2, Key::plain(KeyCode::Tab)),
            (3, Key::char('b')),
        ];
        assert_eq!(run(&keys, 1_000), [paste("a\n\tb")]);
    }

    #[test]
    fn the_gap_between_keys_decides_at_the_boundary() {
        let just_under = KEY_GAP.as_millis() as u64 - 1;
        assert_eq!(run(&typed("abc", just_under), 1_000), [paste("abc")]);
        let at = KEY_GAP.as_millis() as u64;
        assert_eq!(
            run(&typed("ab\n", at), 1_000),
            [Key::char('a'), Key::char('b'), enter()],
            "keys a whole gap apart are typing, and Enter submits"
        );
    }

    #[test]
    fn a_run_shorter_than_min_keys_is_typing_so_fast_typing_then_enter_submits() {
        assert_eq!(MIN_KEYS, 3);
        let keys = [(0, Key::char('o')), (2, Key::char('k')), (200, enter())];
        assert_eq!(run(&keys, 1_000), [Key::char('o'), Key::char('k'), enter()]);
        // Two keys rolled together, then Enter at a typing pace.
        let keys = [(0, Key::char('h')), (1, enter())];
        assert_eq!(run(&keys, 1_000), [Key::char('h'), enter()]);
    }

    #[test]
    fn a_paste_ends_after_quiet_and_not_before() {
        let quiet = QUIET.as_millis() as u64;
        let mut bursts = PasteBursts::new(true);
        for (at, key) in typed("abc", 1) {
            assert!(bursts.key(key, ms(at)).is_empty(), "held while it grows");
        }
        // A second piece of the same paste, just inside the quiet time.
        assert!(bursts.key(enter(), ms(2 + quiet - 1)).is_empty());
        assert!(bursts.key(Key::char('d'), ms(2 + quiet)).is_empty());
        let last = 2 + quiet;
        assert_eq!(bursts.deadline(), Some(ms(last + quiet)));
        assert!(bursts.due(ms(last + quiet - 1)).is_empty());
        assert_eq!(bursts.due(ms(last + quiet)), [paste("abc\nd")]);
        // The Enter after it, at a typing pace, is a real Enter.
        assert_eq!(bursts.key(enter(), ms(last + quiet + 40)), []);
        assert_eq!(bursts.due(ms(last + quiet + 100)), [enter()]);
    }

    #[test]
    fn a_held_key_is_never_a_paste_however_fast_it_repeats() {
        let keys: Vec<(u64, Key)> = (0..10).map(|i| (i, Key::char('x'))).collect();
        let out = run(&keys, 1_000);
        assert_eq!(out, vec![Key::char('x'); 10]);
        // A repeat never holds more than the latest key back.
        let mut bursts = PasteBursts::new(true);
        for (at, key) in keys {
            bursts.key(key, ms(at));
        }
        assert_eq!(bursts.due(ms(10_000)), [Key::char('x')]);
        // Held Enter: each one submits.
        let enters: Vec<(u64, Key)> = (0..4).map(|i| (i, enter())).collect();
        assert_eq!(run(&enters, 1_000), vec![enter(); 4]);
    }

    #[test]
    fn a_repeated_key_inside_a_paste_still_counts() {
        let out = run(&typed("aa\nbb", 0), 1_000);
        // The first `a` starts over (it could have been a held key); the
        // rest is the paste.
        assert_eq!(out, [Key::char('a'), paste("a\nbb")]);
    }

    #[test]
    fn a_key_that_adds_no_text_ends_a_run_and_is_dropped_inside_a_paste() {
        let left = Key::plain(KeyCode::Left);
        let keys = [(0, Key::char('a')), (1, Key::char('b')), (2, left.clone())];
        assert_eq!(
            run(&keys, 1_000),
            [Key::char('a'), Key::char('b'), left.clone()],
            "held keys first, in order"
        );
        let keys = [
            (0, Key::char('a')),
            (1, Key::char('b')),
            (2, Key::char('c')),
            (3, left),
            (4, Key::alt('x')),
            (5, Key::plain(KeyCode::Backspace)),
            (6, Key::char('d')),
        ];
        assert_eq!(run(&keys, 1_000), [paste("abcd")]);
    }

    #[test]
    fn altgr_and_shifted_characters_are_typed_text() {
        let altgr = Key::new(KeyCode::Char('@'), Modifiers::CTRL | Modifiers::ALT);
        let upper = Key::new(KeyCode::Char('A'), Modifiers::SHIFT);
        let keys = [(0, altgr), (1, upper), (2, Key::char('b'))];
        assert_eq!(run(&keys, 1_000), [paste("@Ab")]);
    }

    #[test]
    fn a_paste_event_switches_the_detector_off_after_handing_on_what_it_held() {
        let mut bursts = PasteBursts::new(true);
        assert!(bursts.key(Key::char('a'), ms(0)).is_empty());
        assert_eq!(
            bursts.key(paste("real"), ms(1)),
            [Key::char('a'), paste("real")]
        );
        assert!(!bursts.on());
        let out: Vec<Key> = typed("abc\n", 0)
            .into_iter()
            .flat_map(|(at, key)| bursts.key(key, ms(at + 10)))
            .collect();
        assert_eq!(
            out,
            [Key::char('a'), Key::char('b'), Key::char('c'), enter()]
        );
    }

    #[test]
    fn off_it_passes_every_key_at_once() {
        let mut bursts = PasteBursts::default();
        assert!(!bursts.on());
        assert_eq!(bursts.key(Key::char('a'), ms(0)), [Key::char('a')]);
        assert_eq!(bursts.key(enter(), ms(0)), [enter()]);
        assert_eq!(bursts.deadline(), None);
    }

    #[test]
    fn a_new_key_first_hands_on_what_was_due() {
        let mut bursts = PasteBursts::new(true);
        for (at, key) in typed("abc", 0) {
            bursts.key(key, ms(at));
        }
        // No tick ran: the key itself closes the paste before it counts.
        let late = QUIET.as_millis() as u64 + 5;
        assert_eq!(bursts.key(enter(), ms(late)), [paste("abc")]);
        assert_eq!(bursts.due(ms(10_000)), [enter()]);
    }
}
