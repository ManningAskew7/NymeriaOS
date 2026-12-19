# D44: the shell environment wins over an install env file

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 1. `nym-cli` `config.rs` (`EnvFiles`, `parse_dotenv`); tests there (`the_shell_beats_an_env_file`, `only_connection_keys_are_taken_from_env_files`, `a_later_env_file_wins_and_a_blank_never_replaces_a_value`, `flags_beat_everything`).

## Python client

The launcher loads the install root's `.env`, `config.env` and `.env.docker` into the process environment with override, so a connection variable set in one of those files replaces the same variable exported in the shell. `NYMERIA_API_URL=http://other:8000 nymeria cli` still connects to the address in the file.

## Rust client

The files are read for five connection keys only (`NYMERIA_API_URL`, `API_PORT`, `NYMERIA_CLI_API_KEY`, `NYMERIA_SERVICE_TOKEN`, `NYMERIA_API_KEY`) and nothing is put into the environment. For each key, a value exported in the shell wins over the same key in a file. The order is: flag, shell, env file, saved login, default. Every resolved value names where it came from. Within the files, a blank value never replaces a set one, and `${VAR}` references are not expanded.

## Why

The override order is right for the backend, whose env files are its configuration. For a client it inverts the usual rule that the setting closest to the command wins, and it is why the Python client needs special messages telling the user which file a rejected token came from and how to stop it being used. The two clients differ only when the same key is set in both places with different values.
