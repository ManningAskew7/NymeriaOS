//! The session's wait for its next deadline, on time on every platform.

use tokio::time::{Instant, sleep_until as wake_at};

/// The system timers behind tokio's tick this far apart on Windows, so a
/// wait there ends up to a tick late, or two for one that starts just after
/// one. The 8 ms every typed key is held (D139) came out as 17 to 35.
#[cfg(windows)]
const TICK: std::time::Duration = std::time::Duration::from_millis(16);

/// Waits until `at`: tokio's `sleep_until`, but on Windows not late by its
/// timers' ticks. The last of the wait is slept on a thread there, which has
/// a finer timer. Dropped early, that thread sleeps on, for a tick or two.
pub async fn sleep_until(at: Instant) {
    #[cfg(windows)]
    {
        if let Some(early) = at.checked_sub(2 * TICK)
            && early > Instant::now()
        {
            wake_at(early).await;
        }
        // Slept to the end, this is over: asked again, tokio rounds `at` up
        // and waits for one more tick. It fails only as the runtime shuts
        // down.
        let rest = at.saturating_duration_since(Instant::now());
        if tokio::task::spawn_blocking(move || std::thread::sleep(rest))
            .await
            .is_ok()
        {
            return;
        }
    }
    wake_at(at).await;
}
