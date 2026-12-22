# D193: a write to the login file closes `.nymeria`, and no other directory

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `config.rs` (`close_home`, called by `update` before each write). Tests: `config.rs` (`every_write_closes_the_nymeria_directory_and_no_other`, `save_creates_a_private_file_and_directory`).

## Python client

`credentials.py` (`write_cli_config`, lines 186 to 187): a write of the login (a login, `/logout`) sets the mode of the directory the file is in to 0700, whichever directory that is. The commands that keep the look in the same file (`theme.py` lines 215 and 283, `statusbar_config.py` line 268) only create it when it is missing and leave its mode. With `NYMERIA_CLI_CONFIG=~/cli.json` that is the home directory; with `/tmp/cli.json` it is an attempt on `/tmp`.

## Rust client

On Unix every write of `cli.json`, a look command's too, first sets the directory it is in to 0700 when that directory is named `.nymeria`: the client's own, wherever it stands. One of any other name is left as it is; the file itself is 0600 either way, and a directory this client creates is 0700.

- `.nymeria` is a link to a directory: the directory it leads to is closed.
- `cli.json` is a link: the `.nymeria` it stands in is closed; the directory of the file it leads to is left alone, and the write goes through the link, as before (D75).
- A directory that cannot be changed (another owner) is not a reason to fail the save.

## Why

`.nymeria` holds the login, the history and the catalog, and is the client's to close. A directory the user chose for the file holds other things, and may have to be read by others.
