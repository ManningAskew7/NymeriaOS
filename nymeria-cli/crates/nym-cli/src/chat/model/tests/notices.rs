//! Notices the bar cuts: what does not fit there is written to the
//! transcript, once, so what to do about it can be read.

use nym_render::status::notice_is_cut;

use super::steering::{holding, steer};
use super::*;

/// 60 cells is the bar's room for a notice, `Warning: ` included.
const FITS: &str = "Forty and eleven cells, the most a warning can hold";
const LONG: &str =
    "It may have been delivered already: open the thread and check before resending.";

fn warning(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Warning,
    }
}

#[test]
fn a_notice_the_bar_cuts_is_written_to_the_transcript_whole_and_once() {
    let mut chat = ready();
    chat.warn(LONG, at(10));
    assert_eq!(chat.notice(at(11)), Some(warning(LONG)), "in the bar still");
    assert_eq!(notices(&chat), [LONG]);
    // Said again while it shows, and right after it went.
    chat.warn(LONG, at(20));
    chat.warn(LONG, at(20) + NOTICE_TTL + at(1));
    assert_eq!(notices(&chat), [LONG]);
    // Something else came between: it is news again.
    submit(&mut chat, "hello", at(30_000));
    complete_turn(&mut chat, at(30_010));
    chat.warn(LONG, at(30_020));
    assert_eq!(notices(&chat), [LONG, LONG]);
}

#[test]
fn said_again_while_it_shows_it_is_not_written_again_below_what_came_since() {
    // A key pressed twice while a reply streams.
    let mut chat = ready();
    submit(&mut chat, "hello", at(1));
    chat.turn(reply("one "), at(2));
    chat.warn(LONG, at(10));
    chat.turn(reply("two "), at(20));
    chat.warn(LONG, at(1000));
    assert_eq!(notices(&chat), [LONG]);
}

#[test]
fn said_again_with_only_another_notice_between_it_is_not_written_twice() {
    let mut chat = ready();
    chat.warn(LONG, at(10));
    chat.warn(FITS, at(20));
    chat.warn(LONG, at(30));
    assert_eq!(notices(&chat), [LONG]);
    assert_eq!(chat.notice(at(31)), Some(warning(LONG)));
}

#[test]
fn a_notice_that_fits_the_bar_stays_out_of_the_transcript() {
    let mut chat = ready();
    assert!(!notice_is_cut(&warning(FITS)));
    chat.warn(FITS, at(10));
    assert_eq!(chat.notice(at(11)), Some(warning(FITS)));
    assert_eq!(notices(&chat), Vec::<String>::new());
    // One more cell and it is cut: `Warning: ` takes nine of the sixty.
    let over = format!("{FITS}.");
    assert!(notice_is_cut(&warning(&over)));
    chat.warn(&over, at(20));
    assert_eq!(notices(&chat), [over.as_str()]);
    // The same words without that lead have the room.
    let mut chat = ready();
    chat.say(&over, at(10));
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn before_the_connection_a_long_notice_is_one_of_the_launchs_notes() {
    let mut chat = chat();
    chat.warn(LONG, at(10));
    chat.warn(LONG, at(20));
    assert_eq!(chat.notes(), [said(LONG)]);
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn a_stream_errors_copy_in_the_bar_is_not_written_a_second_time() {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    let words = format!("The provider refused the request. {LONG}");
    chat.turn(
        wire(json!({"type": "error", "content": words, "code": "http_400", "thread_id": THREAD})),
        at(20),
    );
    assert_eq!(chat.notice(at(21)).map(|notice| notice.text), Some(words));
    assert_eq!(notices(&chat), Vec::<String>::new(), "the turn shows it");
}

/// The case the rule is for: resending a message that did arrive makes two.
#[test]
fn a_message_that_may_have_arrived_comes_back_with_the_advice_to_check_first() {
    let mut chat = holding();
    let id = steer(&mut chat, "and the logs", at(20));
    chat.stream(id, ended(Delivery::Unanswered), at(30));
    assert_eq!(chat.composer.text(), "and the logs");
    let shown = chat.notice(at(31)).expect("a notice");
    assert!(notice_is_cut(&shown), "the bar cannot hold it");
    assert_eq!(notices(&chat), [shown.text.as_str()]);
    assert!(
        shown.text.ends_with("Check the thread before resending."),
        "{}",
        shown.text
    );
}
