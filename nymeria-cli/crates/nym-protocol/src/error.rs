//! The one error type of the API client.

use std::fmt::{self, Write as _};
use std::time::Duration;

use serde_json::Value;

/// The longest server message a [`Rejection`] keeps, in characters.
const MESSAGE_LIMIT: usize = 2000;
/// Ends a message that was cut, by [`MESSAGE_LIMIT`] or because its body
/// could not be read whole.
const CUT_MARK: &str = " [truncated]";
/// The longest `Retry-After` taken as given.
const RETRY_AFTER_LIMIT: Duration = Duration::from_secs(3600);

/// Why a call failed. Each class is one the caller acts on differently:
/// retry later (unreachable), fix the setup (TLS), show the server's reason
/// (rejected), give up on this response (protocol), or treat the exchange
/// as lost (timed out, transport). [`Error::delivery`] says whether the
/// request may have reached the server.
///
/// The text inside is the server's or the transport's, unsanitized; the
/// `Display` form drops control characters, so printing it cannot drive a
/// terminal.
#[derive(Debug)]
pub enum Error {
    /// Nothing was sent: an argument or setting cannot be put on the wire as
    /// given.
    Invalid(String),
    /// Nothing was sent: no connection (refused, name not resolved, connect
    /// timeout).
    Unreachable(String),
    /// Nothing was sent: the TLS handshake failed (a certificate the system
    /// does not trust, an `https` URL to a plain HTTP port). Retrying does
    /// not help.
    Tls(String),
    /// The server answered with a status outside 2xx.
    Rejected(Rejection),
    /// The server answered something this client cannot read, or more than
    /// it will hold.
    Protocol(String),
    /// A bound ran out (`after` is that bound): waiting for the answer to
    /// begin (`answer_began` false) or, once it had, for the rest of it.
    TimedOut { after: Duration, answer_began: bool },
    /// The connection failed, before any answer (`answer_began` false: the
    /// request may have gone out whole, in part, or not at all) or partway
    /// through one.
    Transport { reason: String, answer_began: bool },
}

/// What a failed call says about its request reaching the server: the one
/// thing to know before sending again something that must not run twice (a
/// message, a command).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Delivery {
    /// The request never left: sending it again cannot run it twice.
    NotSent,
    /// The request went out, whole or in part, and no answer began. The
    /// server may have it and may be running it: look (thread status,
    /// history) before sending it again.
    Unanswered,
    /// An answer began. A 4xx refusal did not run the request; a stream that
    /// was lost did. A 5xx may come from a proxy (502, 504) while the server
    /// behind it goes on with the request.
    Answered,
}

impl Error {
    #[must_use]
    pub const fn delivery(&self) -> Delivery {
        match self {
            Self::Invalid(_) | Self::Unreachable(_) | Self::Tls(_) => Delivery::NotSent,
            Self::TimedOut {
                answer_began: false,
                ..
            }
            | Self::Transport {
                answer_began: false,
                ..
            } => Delivery::Unanswered,
            Self::Rejected(_)
            | Self::Protocol(_)
            | Self::TimedOut { .. }
            | Self::Transport { .. } => Delivery::Answered,
        }
    }
}

/// A non-success answer, with the server's own words for it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Rejection {
    pub status: u16,
    /// The `detail` string, the `message` of a `detail` object, the messages
    /// of a validation list, a top-level `message` or `error`, else the body
    /// text. Empty when the body said nothing. Unsanitized: it can hold any
    /// character, control characters included (`Display` drops them). At
    /// most 2,000 characters; a longer message, or one from a body that
    /// could not be read whole, ends in ` [truncated]`.
    pub message: String,
    /// The `code` of a `detail` object (`turn_not_found`, ...). Unsanitized.
    pub code: Option<String>,
    /// The `Retry-After` header, when it held a number of seconds; at most
    /// an hour.
    pub retry_after: Option<Duration>,
}

impl Rejection {
    /// The token, or the user it acts as, was refused (401 or 403).
    #[must_use]
    pub const fn is_auth(&self) -> bool {
        matches!(self.status, 401 | 403)
    }

    /// `whole` is false when the body was not read to its end.
    pub(crate) fn new(status: u16, retry_after: Option<&str>, body: &[u8], whole: bool) -> Self {
        let (message, code) = match serde_json::from_slice::<Value>(body) {
            Ok(Value::Object(fields)) => message_of(&fields),
            Ok(Value::String(text)) => (text, None),
            _ => (String::from_utf8_lossy(body).into_owned(), None),
        };
        let message = message.trim();
        let (kept, cut) = match message.char_indices().nth(MESSAGE_LIMIT) {
            Some((end, _)) => (&message[..end], true),
            None => (message, !whole && !message.is_empty()),
        };
        Self {
            status,
            message: if cut {
                format!("{}{CUT_MARK}", kept.trim_end())
            } else {
                kept.to_owned()
            },
            code,
            retry_after: retry_after
                .and_then(|value| value.trim().parse().ok())
                .map(|seconds| Duration::from_secs(seconds).min(RETRY_AFTER_LIMIT)),
        }
    }
}

/// FastAPI puts the reason in `detail`: a string, an object with `message`
/// and `code` (the turn routes), or a list of `{msg}` (validation).
fn message_of(fields: &serde_json::Map<String, Value>) -> (String, Option<String>) {
    match fields.get("detail") {
        Some(Value::String(text)) => return (text.clone(), None),
        Some(Value::Object(detail)) => {
            let code = detail
                .get("code")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let message = detail
                .get("message")
                .and_then(Value::as_str)
                .map_or_else(|| Value::Object(detail.clone()).to_string(), str::to_owned);
            return (message, code);
        }
        Some(Value::Array(items)) => {
            let messages: Vec<&str> = items
                .iter()
                .filter_map(|item| item.get("msg").and_then(Value::as_str))
                .collect();
            return (messages.join("; "), None);
        }
        Some(Value::Null) | None => {}
        Some(other) => return (other.to_string(), None),
    }
    let message = ["message", "error"]
        .iter()
        .find_map(|key| fields.get(*key).and_then(Value::as_str));
    (message.unwrap_or_default().to_owned(), None)
}

/// A system error's words without the number the standard library puts after
/// them: `Connection refused`, not `Connection refused (os error 111)`.
#[must_use]
pub fn without_os_code(text: &str) -> &str {
    match text.rfind(" (os error ") {
        Some(at) if text.ends_with(')') => &text[..at],
        _ => text,
    }
}

/// Text as it may be printed to a terminal: line breaks and tabs become
/// spaces, other control characters are dropped.
struct Clean<'a>(&'a str);

impl fmt::Display for Clean<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for character in self.0.chars() {
            match character {
                '\n' | '\r' | '\t' => f.write_char(' ')?,
                _ if character.is_control() => {}
                _ => f.write_char(character)?,
            }
        }
        Ok(())
    }
}

impl fmt::Display for Rejection {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "HTTP {}", self.status)?;
        if !self.message.is_empty() {
            write!(f, ": {}", Clean(&self.message))?;
        }
        Ok(())
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(reason) => write!(f, "{}", Clean(reason)),
            Self::Unreachable(reason) => write!(f, "backend unreachable: {}", Clean(reason)),
            Self::Tls(reason) => write!(f, "TLS with the backend failed: {}", Clean(reason)),
            Self::Rejected(rejection) => rejection.fmt(f),
            Self::Protocol(reason) => {
                write!(f, "unreadable answer from the backend: {}", Clean(reason))
            }
            Self::TimedOut {
                after,
                answer_began: false,
            } => write!(
                f,
                "the backend did not answer within {} s",
                after.as_secs_f32()
            ),
            Self::TimedOut { after, .. } => write!(
                f,
                "the backend took longer than {} s to answer",
                after.as_secs_f32()
            ),
            Self::Transport {
                reason,
                answer_began: false,
            } => write!(
                f,
                "connection lost before the backend answered: {}",
                Clean(reason)
            ),
            Self::Transport { reason, .. } => write!(f, "connection lost: {}", Clean(reason)),
        }
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests {
    use super::*;

    fn rejection(body: &str) -> Rejection {
        Rejection::new(400, None, body.as_bytes(), true)
    }

    #[test]
    fn a_detail_string_is_the_message() {
        let found = rejection(r#"{"detail": "Invalid API key"}"#);
        assert_eq!(
            (found.message.as_str(), found.code),
            ("Invalid API key", None)
        );
    }

    #[test]
    fn a_detail_object_gives_its_message_and_code() {
        let found = rejection(
            r#"{"detail": {"code": "turn_not_found", "message": "No attachable turn."}}"#,
        );
        assert_eq!(found.message, "No attachable turn.");
        assert_eq!(found.code.as_deref(), Some("turn_not_found"));
    }

    #[test]
    fn a_validation_list_gives_every_message() {
        let found = rejection(
            r#"{"detail": [{"loc": ["body", "message"], "msg": "too short"}, {"msg": "missing"}]}"#,
        );
        assert_eq!(found.message, "too short; missing");
    }

    #[test]
    fn without_detail_message_then_error_are_used() {
        assert_eq!(rejection(r#"{"message": "m", "error": "e"}"#).message, "m");
        assert_eq!(rejection(r#"{"error": "e"}"#).message, "e");
        assert_eq!(rejection(r#"{"other": 1}"#).message, "");
    }

    #[test]
    fn a_body_that_is_not_json_is_the_message() {
        let found = rejection("<html>502 Bad Gateway</html>\n");
        assert_eq!(found.message, "<html>502 Bad Gateway</html>");
    }

    #[test]
    fn retry_after_is_read_as_seconds_up_to_an_hour_and_anything_else_is_dropped() {
        let with = |value| Rejection::new(429, Some(value), b"{}", true).retry_after;
        assert_eq!(with(" 10 "), Some(Duration::from_secs(10)));
        assert_eq!(with("3600"), Some(Duration::from_secs(3600)));
        assert_eq!(with("3601"), Some(Duration::from_secs(3600)));
        assert_eq!(
            with("18446744073709551615"),
            Some(Duration::from_secs(3600))
        );
        assert_eq!(with("Wed, 21 Oct 2026 07:28:00 GMT"), None);
        assert_eq!(with("-1"), None);
    }

    #[test]
    fn only_401_and_403_are_auth_failures() {
        let auth: Vec<u16> = [400, 401, 403, 404, 429, 500]
            .into_iter()
            .filter(|status| Rejection::new(*status, None, b"", true).is_auth())
            .collect();
        assert_eq!(auth, [401, 403]);
    }

    #[test]
    fn a_message_is_cut_at_two_thousand_characters_and_says_so() {
        let exact = "é".repeat(MESSAGE_LIMIT);
        let long = format!(r#"{{"detail": "{exact}é"}}"#);
        let cut = rejection(&long).message;
        assert_eq!(cut, format!("{exact} [truncated]"));
        assert_eq!(
            rejection(&format!(r#"{{"detail": "{exact}"}}"#)).message,
            exact
        );
    }

    #[test]
    fn a_body_not_read_whole_marks_its_message_cut() {
        let partial = Rejection::new(502, None, br#"{"detail": "gatew"#, false);
        assert_eq!(partial.message, r#"{"detail": "gatew [truncated]"#);
        assert_eq!(Rejection::new(502, None, b"", false).message, "");
    }

    #[test]
    fn display_never_carries_control_characters_and_the_fields_keep_them() {
        let hostile = "\u{1b}]52;c;AAAA\u{7}\u{1b}[2Jgone\r\nnext\u{9b}31m\ttab\u{7f}";
        let rejection = Rejection::new(
            403,
            None,
            serde_json::json!({ "detail": hostile })
                .to_string()
                .as_bytes(),
            true,
        );
        assert_eq!(rejection.message, hostile, "the field is the raw text");
        let errors = [
            Error::Rejected(rejection),
            Error::Invalid(hostile.to_owned()),
            Error::Unreachable(hostile.to_owned()),
            Error::Tls(hostile.to_owned()),
            Error::Protocol(hostile.to_owned()),
            Error::Transport {
                reason: hostile.to_owned(),
                answer_began: true,
            },
            Error::Transport {
                reason: hostile.to_owned(),
                answer_began: false,
            },
        ];
        for error in errors {
            let shown = error.to_string();
            assert!(!shown.chars().any(char::is_control), "{shown:?}");
            assert!(
                shown.contains("]52;c;AAAA[2Jgone  next31m tab"),
                "{shown:?}"
            );
        }
    }

    #[test]
    fn delivery_follows_the_class_and_whether_an_answer_began() {
        let after = Duration::from_secs(1);
        let reason = String::new;
        let cases = [
            (Error::Invalid(reason()), Delivery::NotSent),
            (Error::Unreachable(reason()), Delivery::NotSent),
            (Error::Tls(reason()), Delivery::NotSent),
            (
                Error::TimedOut {
                    after,
                    answer_began: false,
                },
                Delivery::Unanswered,
            ),
            (
                Error::Transport {
                    reason: reason(),
                    answer_began: false,
                },
                Delivery::Unanswered,
            ),
            (Error::Rejected(rejection("{}")), Delivery::Answered),
            (Error::Protocol(reason()), Delivery::Answered),
            (
                Error::TimedOut {
                    after,
                    answer_began: true,
                },
                Delivery::Answered,
            ),
            (
                Error::Transport {
                    reason: reason(),
                    answer_began: true,
                },
                Delivery::Answered,
            ),
        ];
        for (error, delivery) in cases {
            assert_eq!(error.delivery(), delivery, "{error:?}");
        }
    }
}
