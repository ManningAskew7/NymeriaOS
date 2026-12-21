# D176: what a login save does not own in `cli.json`'s profiles is kept

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 1. `nym-cli` `config.rs` (the save merges into the profile entry as read, touching only its five fields). Tests: `config.rs` (`save_keeps_everything_it_does_not_own`, which asserts a profile's `future_field`, a written-by-a-newer-client key in the saved profile, and a profile Python cannot load all survive).

## Python client

`load_cli_config` (`credentials.py` lines 58 to 91) reads each profile into five fields and skips an entry without `api_url`; `_config_to_json` (lines 219 to 231) writes the profiles back from those five fields. So every login save, `/logout` and `local_auto_login` change drops any other key inside a profile entry, and drops a profile entry it could not load.

## Rust client

A save changes only `api_url`, `api_key`, `user_id`, `created_at` and `updated_at` of the profile it writes. Other keys inside that entry, other profile entries (one without `api_url` included) and their keys are written back as they were read.

## Why

`cli.json` is shared with the Python client and with whatever writes it next (D75): a key a newer client added, or an entry the user is still editing, should not vanish because another client signed in.
