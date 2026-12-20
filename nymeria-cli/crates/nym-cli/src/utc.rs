//! UTC calendar time without a time library: the few stamps the client
//! writes (`cli.json`'s, an export's) and reads (a token's expiry).

use std::time::{SystemTime, UNIX_EPOCH};

/// A moment as civil UTC fields.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Civil {
    pub year: i64,
    pub month: u32,
    pub day: u32,
    pub hour: u32,
    pub minute: u32,
    pub second: u32,
}

impl Civil {
    /// `time`, to the second (a time before 1970 counts as 1970).
    pub fn of(time: SystemTime) -> Self {
        let seconds = time
            .duration_since(UNIX_EPOCH)
            .map_or(0, |elapsed| elapsed.as_secs());
        Self::from_unix(i64::try_from(seconds).unwrap_or(i64::MAX))
    }

    /// Seconds since 1970 to civil fields (Howard Hinnant's algorithm).
    pub fn from_unix(seconds: i64) -> Self {
        let (days, rest) = (seconds.div_euclid(86_400), seconds.rem_euclid(86_400));
        let shifted = days + 719_468;
        let era = shifted.div_euclid(146_097);
        let day_of_era = shifted.rem_euclid(146_097);
        let year_of_era =
            (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
        let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
        let month_index = (5 * day_of_year + 2) / 153;
        let day = day_of_year - (153 * month_index + 2) / 5 + 1;
        let month = if month_index < 10 {
            month_index + 3
        } else {
            month_index - 9
        };
        let field = |value: i64| u32::try_from(value).unwrap_or_default();
        Self {
            year: year_of_era + era * 400 + i64::from(month <= 2),
            month: field(month),
            day: field(day),
            hour: field(rest / 3_600),
            minute: field(rest % 3_600 / 60),
            second: field(rest % 60),
        }
    }

    /// `2026-12-19T07:20:00+00:00`, Python's `isoformat()` without fractions.
    pub fn iso(&self) -> String {
        format!(
            "{}T{:02}:{:02}:{:02}+00:00",
            self.date("-"),
            self.hour,
            self.minute,
            self.second
        )
    }

    /// The date with `separator` between its parts: `2026-12-19`, `20261219`.
    pub fn date(&self, separator: &str) -> String {
        format!(
            "{:04}{separator}{:02}{separator}{:02}",
            self.year, self.month, self.day
        )
    }
}

/// Days from 1970-01-01 to a civil date (the inverse of [`Civil::from_unix`]).
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year.rem_euclid(400);
    let month_index = if month > 2 { month - 3 } else { month + 9 };
    let day_of_year = (153 * month_index + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

const fn days_in_month(year: i64, month: i64) -> i64 {
    match month {
        2 if year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// An ISO 8601 stamp as Python's `datetime.fromisoformat` takes the
/// server's (`2026-12-19T07:20:00`, with fractions, `Z` or an offset; no
/// offset is UTC, as the Python client reads it), as seconds since 1970.
/// `None` for anything else.
pub fn parse_iso(text: &str) -> Option<i64> {
    let text = text.trim();
    let digits = |part: &str| -> Option<i64> {
        (!part.is_empty() && part.bytes().all(|b| b.is_ascii_digit()))
            .then(|| part.parse().ok())
            .flatten()
    };
    let (date, time) = text.split_once(['T', ' ']).unwrap_or((text, "00:00:00"));
    let mut parts = date.split('-');
    let (year, month, day) = (
        digits(parts.next()?)?,
        digits(parts.next()?)?,
        digits(parts.next()?)?,
    );
    // The years and dates Python's `datetime` holds, which also keeps the
    // arithmetic below far from overflowing.
    if parts.next().is_some()
        || !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || !(1..=days_in_month(year, month)).contains(&day)
    {
        return None;
    }
    // The offset: `Z`, `+HH:MM` or `-HH:MM` after the time, else none.
    let (clock, offset) = match time.find(['Z', 'z', '+', '-']) {
        Some(at) => {
            let (clock, zone) = time.split_at(at);
            let offset = match zone {
                "Z" | "z" => 0,
                _ => {
                    let sign = if zone.starts_with('-') { -1 } else { 1 };
                    let (hours, minutes) = zone[1..].split_once(':').unwrap_or((&zone[1..], "00"));
                    let (hours, minutes) = (digits(hours)?, digits(minutes)?);
                    if hours > 23 || minutes > 59 {
                        return None;
                    }
                    sign * (hours * 3_600 + minutes * 60)
                }
            };
            (clock, offset)
        }
        None => (time, 0),
    };
    let clock = clock.split('.').next()?;
    let mut fields = clock.split(':');
    let hour = digits(fields.next()?)?;
    let minute = fields.next().map_or(Some(0), digits)?;
    let second = fields.next().map_or(Some(0), digits)?;
    if fields.next().is_some() || hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    Some(days_from_civil(year, month, day) * 86_400 + hour * 3_600 + minute * 60 + second - offset)
}

/// Seconds since 1970, now.
pub fn now_unix() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| {
            i64::try_from(elapsed.as_secs()).unwrap_or(i64::MAX)
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn civil_fields_round_trip_through_unix_seconds() {
        // 2024-02-29 23:59:58 UTC, a leap day.
        let leap = Civil::from_unix(1_709_251_198);
        assert_eq!(leap.iso(), "2024-02-29T23:59:58+00:00");
        assert_eq!(leap.date(""), "20240229");
        assert_eq!(Civil::from_unix(0).iso(), "1970-01-01T00:00:00+00:00");
        for seconds in [0, 951_782_400, 1_709_251_198, 4_102_444_800] {
            let civil = Civil::from_unix(seconds);
            let back = parse_iso(&civil.iso()).expect("its own stamp reads");
            assert_eq!(back, seconds);
        }
    }

    #[test]
    fn the_servers_stamps_read_as_python_reads_them() {
        let base = 1_766_128_800; // 2025-12-19T07:20:00Z
        assert_eq!(
            parse_iso("2025-12-19T07:20:00"),
            Some(base),
            "no offset is UTC"
        );
        assert_eq!(parse_iso("2025-12-19T07:20:00Z"), Some(base));
        assert_eq!(parse_iso("2025-12-19T07:20:00.123456+00:00"), Some(base));
        assert_eq!(parse_iso("2025-12-19T17:20:00+10:00"), Some(base));
        assert_eq!(parse_iso("2025-12-18T21:20:00-10:00"), Some(base));
        assert_eq!(parse_iso("2025-12-19 07:20:00"), Some(base));
        assert_eq!(parse_iso("2025-12-19"), Some(base - 26_400));
        for bad in [
            "",
            "never",
            "2025-13-01T00:00:00",
            "2025-12-19T25:00:00",
            "12/19/2025",
        ] {
            assert_eq!(parse_iso(bad), None, "{bad}");
        }
    }

    #[test]
    fn a_stamp_outside_pythons_calendar_is_refused_never_a_panic() {
        // Python's `datetime` holds years 1 to 9999 and real dates only.
        assert_eq!(parse_iso("9999-12-31T23:59:59Z"), Some(253_402_300_799));
        assert_eq!(parse_iso("0001-01-01T00:00:00Z"), Some(-62_135_596_800));
        assert_eq!(parse_iso("2024-02-29T00:00:00Z"), Some(1_709_164_800));
        for bad in [
            "999999999999999999-01-01T00:00:00",
            "9223372036854775807-12-31",
            "10000-01-01",
            "0000-12-31",
            "2025-02-29",
            "2025-02-31",
            "2025-04-31",
            "2025-12-19T07:20:00+24:00",
            "2025-12-19T07:20:00+99999999999999:00",
            "2025-12-19T07:20:00+05:60",
        ] {
            assert_eq!(parse_iso(bad), None, "{bad}");
        }
    }
}
