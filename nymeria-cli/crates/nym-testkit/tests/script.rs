//! Stand-in programs for the client's tests.

#![cfg(unix)]

use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};

use nym_testkit::script::executable;

#[test]
fn a_script_can_be_started_at_once_whatever_other_tests_are_starting() {
    // Tests run beside each other in one process. Each of these threads
    // starts programs, as they do.
    let directory = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("scripts");
    let _ = std::fs::remove_dir_all(&directory);
    std::fs::create_dir_all(&directory).expect("a directory");
    let done = AtomicBool::new(false);
    let started: Vec<Result<String, String>> = std::thread::scope(|scope| {
        for _ in 0..4 {
            scope.spawn(|| {
                while !done.load(Ordering::Relaxed) {
                    let _ = Command::new("true").status();
                }
            });
        }
        let started = (0..600)
            .map(|number| {
                let path = directory.join(format!("say-{number}"));
                executable(&path, &format!("#!/bin/sh\nprintf '%s' \"{number} $1\"\n"));
                match Command::new(&path).arg("it's").output() {
                    Ok(output) => Ok(String::from_utf8_lossy(&output.stdout).into_owned()),
                    Err(error) => Err(error.to_string()),
                }
            })
            .collect();
        done.store(true, Ordering::Relaxed);
        started
    });
    for (number, said) in started.iter().enumerate() {
        assert_eq!(said, &Ok(format!("{number} it's")));
    }
}
