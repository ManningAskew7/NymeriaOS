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
//! - a run that holds [`MIN_KEYS`] keys, a key's back-to-back repeats
//!   counted once, is a paste: what it held becomes the paste's text, and
//!   from then on every key that adds text adds to it (Enter as a line
//!   break) until [`QUIET`] passes without one. So a paste that starts with
//!   a blank line is one paste, and a held key's repeats never make one
//!   however fast they come;
//! - a key that adds no text (an arrow, Backspace, a Ctrl or Alt chord)
//!   pressed within [`KEY_GAP`] of the paste's last key came with it and is
//!   dropped, as cleaning drops its bytes from a bracketed paste; one
//!   pressed later ends the paste, which is handed on first, and then
//!   counts. A dropped key does not keep the paste open;
//! - a run that ends short, by a gap or by a key that adds no text, is
//!   handed on key by key, in order, so fast typing followed by Enter still
//!   submits;
//! - a [`Key::Paste`] means the terminal delivers pastes itself: the
//!   detector hands on what it holds and switches off for good.
//!
//! The cost is a delay of [`KEY_GAP`] on every typed key, and three limits:
//! a paste of fewer than [`MIN_KEYS`] different keys is typed (a short one
//! ending in a line feed submits, and so does one that is nothing but one
//! key repeated, such as a few blank lines), a paste delivered slower than
//! [`KEY_GAP`] per key from its start is typed too, and keys typed while the
//! caller was busy reach it together and can make a paste.

use std::time::Duration;

use super::keymap::{self, Key, KeyCode};

/// Keys this close together are faster than typing: Codex's
/// `PASTE_BURST_CHAR_INTERVAL`. A terminal writes a paste in one read, so
/// its keys arrive microseconds apart; the fastest key repeat a desktop
/// offers is about 15 ms, and real typing is slower still.
pub const KEY_GAP: Duration = Duration::from_millis(8);
/// How many fast keys make a paste: Codex's `PASTE_BURST_MIN_CHARS`. Two
/// keys can land together when one is pressed before the last is let go.
/// A key's back-to-back repeats count once, so a held key is never a paste.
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
    /// `count`: how many differ from the key before them.
    Run {
        keys: Vec<Key>,
        count: usize,
        last: Duration,
    },
    /// A paste being collected: `last` is when its latest key came, `prev`
    /// that key.
    Paste {
        text: String,
        prev: Key,
        last: Duration,
    },
}

/// What a key hands on, by when it was typed.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Released {
    /// Keys held back before it, in order: typed earlier, so meant for
    /// whatever took the keys then.
    pub held: Vec<Key>,
    /// The key itself, when it is not held: it comes after them.
    pub key: Option<Key>,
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

    /// Takes a key as it arrives at `now`: what was due before it, what it
    /// released, and the key itself when it is not held.
    pub fn key(&mut self, key: Key, now: Duration) -> Released {
        let mut held = self.due(now);
        if !self.on {
            return Released {
                held,
                key: Some(key),
            };
        }
        if let Key::Paste(_) = key {
            self.on = false;
            held.extend(self.release());
            return Released {
                held,
                key: Some(key),
            };
        }
        let text = text(&key);
        let mut passed = None;
        match &mut self.state {
            State::Paste {
                text: pasted,
                prev,
                last,
            } => match text {
                Some(c) => {
                    if !ends_line_break(prev, &key) {
                        pasted.push(c);
                    }
                    *prev = key;
                    *last = now;
                }
                // Pressed with the paste: part of it, and dropped.
                None if now < *last + KEY_GAP => {}
                // Pressed after it: the paste is over.
                None => {
                    held.extend(self.release());
                    passed = Some(key);
                }
            },
            State::Run { keys, count, last } => {
                if text.is_none() {
                    held.extend(self.release());
                    passed = Some(key);
                } else {
                    if keys.last() != Some(&key) {
                        *count += 1;
                    }
                    *last = now;
                    if *count < MIN_KEYS {
                        keys.push(key);
                    } else {
                        keys.push(key.clone());
                        let text = paste_text(keys);
                        self.state = State::Paste {
                            text,
                            prev: key,
                            last: now,
                        };
                    }
                }
            }
            State::Idle if text.is_some() => {
                self.state = State::Run {
                    keys: vec![key],
                    count: 1,
                    last: now,
                };
            }
            State::Idle => passed = Some(key),
        }
        Released { held, key: passed }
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
}

/// The text `keys` add as a paste, in order: a [`Key::Paste`]'s own text,
/// and what each key that adds text types ([`text`]), a line feed that
/// only ends the line break an Enter began left out.
#[must_use]
pub fn paste_text(keys: &[Key]) -> String {
    let mut out = String::new();
    let mut prev: Option<&Key> = None;
    for key in keys {
        match key {
            Key::Paste(text) => out.push_str(text),
            Key::Press { .. } => {
                if let Some(c) = text(key)
                    && !prev.is_some_and(|prev| ends_line_break(prev, key))
                {
                    out.push(c);
                }
            }
        }
        prev = Some(key);
    }
    out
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

/// Whether `key`, right after `prev` in a paste, only ends the line break
/// `prev` began: a plain Enter followed by Ctrl+J or Ctrl+Enter. The
/// Windows console may type a pasted CRLF that way, which would double
/// every line break (a guess, written blind: D140). A blank line is still
/// two Enters, or two such pairs.
fn ends_line_break(prev: &Key, key: &Key) -> bool {
    let plain_enter = *prev == Key::plain(KeyCode::Enter);
    let line_feed = match key {
        Key::Press {
            code: KeyCode::Char('j'),
            mods,
        } => mods.ctrl && !mods.alt,
        Key::Press {
            code: KeyCode::Enter,
            mods,
        } => mods.ctrl,
        Key::Press { .. } | Key::Paste(_) => false,
    };
    plain_enter && line_feed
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

    /// What a key handed on, in order: what it held before it, then itself.
    fn flat(released: Released) -> Vec<Key> {
        released.held.into_iter().chain(released.key).collect()
    }

    /// Feeds `keys` with their arrival times in ms, then runs the clock to
    /// `end`, the way the session drives it; returns what was handed on.
    fn run(keys: &[(u64, Key)], end: u64) -> Vec<Key> {
        let mut bursts = PasteBursts::new(true);
        let mut out = Vec::new();
        for (at, key) in keys {
            out.extend(flat(bursts.key(key.clone(), ms(*at))));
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
            assert_eq!(bursts.key(key, ms(at)), Released::default(), "held");
        }
        // A second piece of the same paste, just inside the quiet time.
        assert_eq!(bursts.key(enter(), ms(2 + quiet - 1)), Released::default());
        assert_eq!(
            bursts.key(Key::char('d'), ms(2 + quiet)),
            Released::default()
        );
        let last = 2 + quiet;
        assert_eq!(bursts.deadline(), Some(ms(last + quiet)));
        assert!(bursts.due(ms(last + quiet - 1)).is_empty());
        assert_eq!(bursts.due(ms(last + quiet)), [paste("abc\nd")]);
        // The Enter after it, at a typing pace, is a real Enter.
        assert_eq!(
            bursts.key(enter(), ms(last + quiet + 40)),
            Released::default()
        );
        assert_eq!(bursts.due(ms(last + quiet + 100)), [enter()]);
    }

    #[test]
    fn a_held_key_is_never_a_paste_however_fast_it_repeats() {
        let keys: Vec<(u64, Key)> = (0..10).map(|i| (i, Key::char('x'))).collect();
        assert_eq!(run(&keys, 1_000), vec![Key::char('x'); 10]);
        // Held Enter: every one is a real Enter, each submits.
        let enters: Vec<(u64, Key)> = (0..4).map(|i| (i, enter())).collect();
        assert_eq!(run(&enters, 1_000), vec![enter(); 4]);
        // Held Tab, then a second key at once: still typing.
        let keys = [
            (0, Key::plain(KeyCode::Tab)),
            (1, Key::plain(KeyCode::Tab)),
            (2, Key::plain(KeyCode::Tab)),
            (3, Key::char('a')),
        ];
        assert_eq!(
            run(&keys, 1_000),
            [
                Key::plain(KeyCode::Tab),
                Key::plain(KeyCode::Tab),
                Key::plain(KeyCode::Tab),
                Key::char('a')
            ]
        );
    }

    #[test]
    fn a_paste_that_starts_with_a_repeated_key_is_one_paste_from_its_first_key() {
        // A blank first line: no Enter leaves the detector as a key.
        assert_eq!(
            run(&typed("\n\nERROR one\nERROR two\n", 0), 1_000),
            [paste("\n\nERROR one\nERROR two\n")]
        );
        // Tab-indented code keeps both tabs.
        let keys = [
            (0, Key::plain(KeyCode::Tab)),
            (0, Key::plain(KeyCode::Tab)),
            (0, Key::char('i')),
            (0, Key::char('f')),
        ];
        assert_eq!(run(&keys, 1_000), [paste("\t\tif")]);
        // A repeat further in counts once too.
        assert_eq!(run(&typed("aa\nbb", 0), 1_000), [paste("aa\nbb")]);
    }

    #[test]
    fn a_key_that_adds_no_text_ends_a_run_and_is_dropped_only_with_the_paste() {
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
            (3, left.clone()),
            (4, Key::alt('x')),
            (5, Key::plain(KeyCode::Backspace)),
            (6, Key::char('d')),
        ];
        assert_eq!(run(&keys, 1_000), [paste("abcd")], "they came with it");
        // At a whole gap after the paste's last key it is over: the paste
        // first, then the key.
        let gap = KEY_GAP.as_millis() as u64;
        let mut keys = typed("abc", 0);
        keys.push((gap - 1, Key::plain(KeyCode::Backspace)));
        keys.push((gap, left.clone()));
        assert_eq!(run(&keys, 1_000), [paste("abc"), left]);
    }

    #[test]
    fn stop_and_leave_keys_pressed_after_a_paste_are_never_lost() {
        for late in [Key::ctrl('c'), Key::plain(KeyCode::Escape), Key::ctrl('d')] {
            let mut bursts = PasteBursts::new(true);
            for (at, key) in typed("abc", 0) {
                bursts.key(key, ms(at));
            }
            assert_eq!(
                bursts.key(late.clone(), ms(30)),
                Released {
                    held: vec![paste("abc")],
                    key: Some(late.clone()),
                },
                "{late:?} 30 ms after the paste"
            );
            assert_eq!(bursts.deadline(), None);
        }
    }

    #[test]
    fn a_dropped_key_does_not_keep_the_paste_open() {
        let quiet = QUIET.as_millis() as u64;
        let mut bursts = PasteBursts::new(true);
        for (at, key) in typed("abc", 0) {
            bursts.key(key, ms(at));
        }
        assert_eq!(
            bursts.key(Key::plain(KeyCode::Right), ms(1)),
            Released::default()
        );
        assert_eq!(bursts.deadline(), Some(ms(quiet)), "from the last text");
        assert_eq!(bursts.due(ms(quiet)), [paste("abc")]);
    }

    #[test]
    fn a_held_arrow_after_a_paste_ends_it_and_every_press_counts() {
        let left = Key::plain(KeyCode::Left);
        let mut bursts = PasteBursts::new(true);
        for (at, key) in typed("abc", 0) {
            bursts.key(key, ms(at));
        }
        let mut out = Vec::new();
        // Key repeat every 33 ms.
        for step in 1..=5 {
            out.extend(flat(bursts.key(left.clone(), ms(step * 33))));
        }
        assert_eq!(
            out,
            [
                paste("abc"),
                left.clone(),
                left.clone(),
                left.clone(),
                left.clone(),
                left
            ]
        );
        assert_eq!(bursts.deadline(), None);
    }

    #[test]
    fn a_crlf_typed_as_two_keys_inside_a_paste_is_one_line_break() {
        let ctrl_enter = Key::new(KeyCode::Enter, Modifiers::CTRL);
        let keys = [
            (0, Key::char('a')),
            (0, enter()),
            (0, Key::ctrl('j')),
            (0, Key::char('b')),
            (0, enter()),
            (0, ctrl_enter.clone()),
            // A blank line: two pairs.
            (0, enter()),
            (0, Key::ctrl('j')),
            (0, Key::char('c')),
        ];
        assert_eq!(run(&keys, 1_000), [paste("a\nb\n\nc")]);
        // A blank line typed as two Enters, or as two line feeds, stays two
        // line breaks.
        for line_break in [enter(), Key::ctrl('j')] {
            let keys = [
                (0, Key::char('a')),
                (0, line_break.clone()),
                (0, line_break),
                (0, Key::char('b')),
            ];
            assert_eq!(run(&keys, 1_000), [paste("a\n\nb")]);
        }
        // The pair right where the run becomes a paste, and in held text.
        let keys = [(0, Key::char('a')), (0, enter()), (0, Key::ctrl('j'))];
        assert_eq!(run(&keys, 1_000), [paste("a\n")]);
        assert_eq!(paste_text(&[enter(), ctrl_enter, paste("x")]), "\nx");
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
        assert_eq!(bursts.key(Key::char('a'), ms(0)), Released::default());
        assert_eq!(
            bursts.key(paste("real"), ms(1)),
            Released {
                held: vec![Key::char('a')],
                key: Some(paste("real")),
            }
        );
        assert!(!bursts.on());
        let out: Vec<Key> = typed("abc\n", 0)
            .into_iter()
            .flat_map(|(at, key)| flat(bursts.key(key, ms(at + 10))))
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
        assert_eq!(flat(bursts.key(Key::char('a'), ms(0))), [Key::char('a')]);
        assert_eq!(flat(bursts.key(enter(), ms(0))), [enter()]);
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
        assert_eq!(
            bursts.key(enter(), ms(late)),
            Released {
                held: vec![paste("abc")],
                key: None,
            }
        );
        assert_eq!(bursts.due(ms(10_000)), [enter()]);
    }
}
