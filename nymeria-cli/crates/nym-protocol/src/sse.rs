//! Framing of the backend's event streams.
//!
//! The backend writes one JSON object per `data: ` line and nothing else of
//! substance: keepalives are comment lines, and `event:`, `id:` and `retry:`
//! are never used. A resume position is the `seq` field inside the JSON, not
//! an SSE id. So this decoder is deliberately not a general SSE parser: it
//! turns a byte stream, cut at arbitrary points, into payload lines.
//!
//! Liveness is the caller's business: every chunk that arrives, keepalive or
//! not, proves the connection is alive.

/// The longest line the decoder will buffer. Tool results travel inside
/// events, so lines can be large, but a line without end must not be allowed
/// to take the process down.
pub const DEFAULT_MAX_LINE: usize = 32 * 1024 * 1024;

/// One thing the decoder found in the stream.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Frame {
    /// The text after `data:` on one line: a JSON document, not yet parsed.
    Payload(String),
    /// A line longer than the limit was dropped. The stream stays usable;
    /// the caller should surface a diagnostic, since an event was lost.
    Oversized,
}

/// Incremental decoder. Feed it the response body as it arrives.
#[derive(Debug)]
pub struct Decoder {
    line: Vec<u8>,
    /// The current line already exceeded the limit; skip to its end.
    discarding: bool,
    max_line: usize,
}

impl Default for Decoder {
    fn default() -> Self {
        Self::new()
    }
}

impl Decoder {
    #[must_use]
    pub const fn new() -> Self {
        Self::with_max_line(DEFAULT_MAX_LINE)
    }

    #[must_use]
    pub const fn with_max_line(max_line: usize) -> Self {
        Self {
            line: Vec::new(),
            discarding: false,
            max_line,
        }
    }

    /// Consumes a chunk of the body and returns the frames it completed.
    pub fn push(&mut self, chunk: &[u8]) -> Vec<Frame> {
        let mut frames = Vec::new();
        let mut rest = chunk;
        while let Some(newline) = rest.iter().position(|byte| *byte == b'\n') {
            let (head, tail) = rest.split_at(newline);
            rest = &tail[1..];
            self.extend(head, &mut frames);
            self.end_line(&mut frames);
        }
        self.extend(rest, &mut frames);
        frames
    }

    /// Call when the body ends. A last line without a line break is returned
    /// as it stands; if the stream was cut mid-event, parsing the payload
    /// fails and the caller treats it like any other malformed event.
    pub fn finish(&mut self) -> Vec<Frame> {
        let mut frames = Vec::new();
        self.end_line(&mut frames);
        frames
    }

    fn extend(&mut self, bytes: &[u8], frames: &mut Vec<Frame>) {
        if self.discarding {
            return;
        }
        if self.line.len() + bytes.len() > self.max_line {
            self.line = Vec::new();
            self.discarding = true;
            frames.push(Frame::Oversized);
            return;
        }
        self.line.extend_from_slice(bytes);
    }

    fn end_line(&mut self, frames: &mut Vec<Frame>) {
        let line = std::mem::take(&mut self.line);
        if std::mem::take(&mut self.discarding) {
            return;
        }
        let line = line.strip_suffix(b"\r").unwrap_or(&line);
        let Some(value) = line.strip_prefix(b"data:") else {
            // Blank separators, `: keepalive` comments and unused fields.
            return;
        };
        // One optional space after the colon, as the SSE format defines it.
        let value = value.strip_prefix(b" ").unwrap_or(value);
        if value.is_empty() || value.starts_with(b":") {
            return;
        }
        frames.push(Frame::Payload(String::from_utf8_lossy(value).into_owned()));
    }
}

#[cfg(test)]
mod tests {
    use proptest::prelude::*;

    use super::*;

    fn payloads(frames: Vec<Frame>) -> Vec<String> {
        frames
            .into_iter()
            .map(|frame| match frame {
                Frame::Payload(text) => text,
                Frame::Oversized => "<oversized>".to_string(),
            })
            .collect()
    }

    fn decode_all(body: &[u8]) -> Vec<String> {
        let mut decoder = Decoder::new();
        let mut frames = decoder.push(body);
        frames.extend(decoder.finish());
        payloads(frames)
    }

    #[test]
    fn data_lines_become_payloads_and_everything_else_is_ignored() {
        let body =
            b"data: {\"type\":\"token\",\"seq\":1}\n\n: keepalive\n\nevent: x\nid: 7\nretry: 5\n\
                     data: {\"type\":\"done\",\"seq\":2}\n\n";
        assert_eq!(
            decode_all(body),
            [r#"{"type":"token","seq":1}"#, r#"{"type":"done","seq":2}"#]
        );
    }

    #[test]
    fn carriage_returns_and_a_missing_space_are_tolerated() {
        assert_eq!(
            decode_all(b"data: {\"a\":1}\r\n\r\ndata:{\"b\":2}\r\n"),
            [r#"{"a":1}"#, r#"{"b":2}"#]
        );
    }

    #[test]
    fn only_one_leading_space_is_removed() {
        assert_eq!(decode_all(b"data:  {\"a\":1}\n"), [r#" {"a":1}"#]);
    }

    #[test]
    fn empty_and_comment_payloads_are_skipped() {
        assert!(decode_all(b"data: \n\ndata:\n\ndata: : not an event\n\n").is_empty());
    }

    #[test]
    fn a_line_is_held_until_its_line_break_arrives() {
        let mut decoder = Decoder::new();
        assert!(decoder.push(b"data: {\"type\":\"tok").is_empty());
        assert!(decoder.push(b"en\"}").is_empty());
        assert_eq!(payloads(decoder.push(b"\n")), [r#"{"type":"token"}"#]);
    }

    #[test]
    fn a_cut_off_last_line_is_returned_at_the_end_of_the_stream() {
        let mut decoder = Decoder::new();
        assert!(decoder.push(b"data: {\"type\":\"don").is_empty());
        assert_eq!(payloads(decoder.finish()), [r#"{"type":"don"#]);
        assert!(decoder.finish().is_empty(), "nothing is returned twice");
    }

    #[test]
    fn multibyte_characters_survive_a_cut_between_their_bytes() {
        let body = "data: {\"t\":\"日本語 🙂\"}\n".as_bytes();
        for cut in 0..body.len() {
            let mut decoder = Decoder::new();
            let mut frames = decoder.push(&body[..cut]);
            frames.extend(decoder.push(&body[cut..]));
            assert_eq!(payloads(frames), ["{\"t\":\"日本語 🙂\"}"], "cut at {cut}");
        }
    }

    #[test]
    fn an_oversized_line_is_dropped_once_and_the_stream_recovers() {
        let mut decoder = Decoder::with_max_line(16);
        let mut frames = decoder.push(b"data: 0123456789");
        frames.extend(decoder.push(b"0123456789"));
        frames.extend(decoder.push(b"0123456789\ndata: ok\n"));
        assert_eq!(payloads(frames), ["<oversized>", "ok"]);
    }

    #[test]
    fn a_line_of_exactly_the_limit_is_kept() {
        let mut decoder = Decoder::with_max_line(8);
        assert_eq!(payloads(decoder.push(b"data: ab\n")), ["ab"]);
        assert_eq!(payloads(decoder.push(b"data: abc\n")), ["<oversized>"]);
    }

    proptest! {
        #![proptest_config(ProptestConfig {
            failure_persistence: None,
            ..ProptestConfig::default()
        })]

        /// However the body is cut into chunks, the frames are the same.
        #[test]
        fn chunking_never_changes_the_frames(
            lines in prop::collection::vec(
                prop_oneof![
                    "[ -~]{0,40}".prop_map(|text| format!("data: {text}")),
                    Just(String::new()),
                    Just(": keepalive".to_string()),
                    "[a-z]{1,5}: [ -~]{0,10}",
                ],
                0..20,
            ),
            crlf in any::<bool>(),
            cuts in prop::collection::vec(any::<prop::sample::Index>(), 0..12),
        ) {
            let ending = if crlf { "\r\n" } else { "\n" };
            let body: Vec<u8> = lines.iter().flat_map(|line| format!("{line}{ending}").into_bytes()).collect();
            let expected = decode_all(&body);

            let mut points: Vec<usize> = cuts.iter().map(|cut| cut.index(body.len() + 1)).collect();
            points.sort_unstable();
            let mut decoder = Decoder::new();
            let mut frames = Vec::new();
            let mut start = 0;
            for point in points {
                frames.extend(decoder.push(&body[start..point]));
                start = point;
            }
            frames.extend(decoder.push(&body[start..]));
            frames.extend(decoder.finish());
            prop_assert_eq!(payloads(frames), expected);
        }
    }
}
