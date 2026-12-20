# D108: steering keeps its rules in three races the Python client loses

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 4. The machine's rules; since lane B the session takes every hand-back and send from it (`nym-cli` `chat/model/steer.rs`), so they hold on screen: `nym-core` `steering/mod.rs` (`hand_back` and `finish_recall` for recall reasons; `unclaimed`, `Sent::unseen`, `returned_by_stop` and `failed` for lost receipts; `render` for a late turn being stopped). Found by `steering/proptests.rs`. Tests: `steering/tests.rs` (`a_message_lost_sight_of_during_a_recall_comes_back_with_its_warning`, `a_stop_answer_then_a_stream_lost_before_its_receipt_return_the_text_once`, `a_stream_lost_before_its_receipt_then_a_stop_answer_return_the_text_once`, `nothing_is_sent_into_a_late_turn_shown_while_its_stop_is_out`); queue scripts `observer-lost-during-a-recall`, `recall-across-a-rendered-turn`, `stop-answer-before-a-lost-receipt`, `lost-receipt-before-the-stop-answer`, `typed-while-a-late-turn-shows` (each records Python's value as a `python` override with its `defect`).

## Python client

- A message that comes back while Down is gathering the queue (its stream dropped, or the backend refused it) loses its reason: the recall's line is shown, never "Check the thread before resending" (`steering.py` `_hand_back`).
- A stop's answer names a message whose receipt has not arrived, then that message's stream drops before the receipt: the answer returns the text and the dropped stream returns it again. The same happens in the other order.
- A late turn (a message that took the thread after a stop) is rendered once it shows output, while the stop sent for it is still out; a message typed then is sent into that turn.

## Rust client

- The recall says each reason after its own line, so the warning is the one left showing.
- A stop's prompt that no message claims by id is kept; a message whose stream dies before its receipt claims it by text, and a stop's answer that names the text of a message already returned that way is not returned again. The text comes back once.
- A rendered late turn is still being stopped: nothing is sent into it, and what waits comes back when it ends (D72).

## Why

The rules both clients' scripts hold: each queued message returns to the composer at most once, a warning to check the thread is never swallowed, and nothing is sent into a turn being stopped. These are fixes, not choices; the Python client could take the same ones.
