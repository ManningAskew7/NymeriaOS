# D185: prompt_toolkit's rarer emacs keys are not carried over

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 7. `nym-core` `composer/keymap.rs` (`map_ctrl`, `map_char`: a key not named there does nothing), `composer/buffer.rs` (`case_word`, `capitalized`). Tests: `composer/tests.rs` (`ctrl_t_swaps_the_graphemes_around_the_caret`, `alt_u_l_and_c_change_the_case_to_the_end_of_the_word`, `alt_less_shows_the_oldest_entry_and_alt_greater_the_draft`), `composer/keymap.rs` (`the_ends_of_history_have_a_spelling_for_every_terminal`, `typed_characters_insert_but_alt_and_ctrl_letters_do_not`), `nym-cli` `tests/keys_pty.rs`.

## Python client

The composer inherits prompt_toolkit's whole emacs set (`key_binding/bindings/emacs.py`). Besides the keys this client has, that is:

- Alt+\ (delete the spaces around the caret), Alt+. and Alt+_ (insert the last word of an earlier entry), Alt+Ctrl+Y (its first argument), Alt+# (put `#` before each line and send), Alt+* (insert every completion) and Alt+/ (open the completions).
- Ctrl+O (send, then load the next history entry), Ctrl+Q (insert the next key as it is), Ctrl+] and Alt+Ctrl+] with a character (go to it), Ctrl+X Ctrl+X (jump between the ends of the line), Ctrl+X r y (a second spelling of Ctrl+Y).
- Keyboard macros: Ctrl+X (, Ctrl+X ) and Ctrl+X e.
- Counts before a command: Alt+digit and Alt+-.
- The mark and what works on a selection: Ctrl+Space, Alt+W, Ctrl+X r k, Ctrl+C > and Ctrl+C < (D169). Alt+Left and Alt+Right are plain word motions, there and here.

Alt+C turns a word into Python's title case, which starts anew after a digit (`3rd` becomes `3Rd`). A word is letters of `a` to `z`, digits and `_`; any other run of characters is a word of its own.

## Rust client

- The keys above are not commands here. A single one does nothing; of a sequence the plain characters are typed (Ctrl+X ( types `(`, Ctrl+] x types `x`, and Ctrl+C > clears the draft and types `>`). Carried over since milestone 7: Ctrl+T, Alt+U, Alt+L, Alt+C, Alt+< and Alt+>, and Page Up and Page Down for the history. A kitty key report names the key without its Shift, so Alt+Shift with `,` and `.` count as Alt+< and Alt+> (a US keyboard), and Alt+Shift with `<` as Alt+> (a German one and its kin, where Shift and the `<` key make the `>`).
- Alt+C leaves the letters after a digit lower-case (`3rd` stays), as readline does. A word is the one Alt+F and Alt+D already take: letters of any script, digits and `_`.
- Alt+C on a letter whose upper case is two letters makes only the first a capital (`ß` becomes `Ss`, as in Python).
- A large paste (D29) is one element for Ctrl+T, and Alt+U, Alt+L and Alt+C leave its text as it is.
- The page keys act only without a modifier: with Shift or Ctrl they often scroll the terminal.

## Why

They came with the library; no Nymeria document names them, and most act on things a chat message rarely has (macros, counts, a mark, a shell command's arguments). Each is one more key that cannot be given a meaning of this client's own later. A key someone misses is one line in the key map.
