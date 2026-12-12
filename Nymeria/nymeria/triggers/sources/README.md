# sources/

Event trigger source implementations. Each source watches an external system and fires agent actions.

## Start here

`base.py`  -  `TriggerSource` interface that all sources implement.

## Contents

- `base.py`  -  abstract base class
- `webhook_source.py`  -  inbound webhook triggers
- `rss_source.py`  -  RSS feed polling
- `http_poll_source.py`  -  generic HTTP endpoint polling
- `outlook_email_source.py`  -  Outlook email triggers
- `slack_source.py`  -  Slack event triggers
- `teams_source.py`  -  Microsoft Teams triggers
- `binance_price_source.py`  -  Binance price alerts (cross a level, percent move)
- `binance_orders_source.py`  -  Binance order events (fills, optionally cancels and new orders)
- `_binance.py`  -  shared helper for the two Binance sources (not a source; `_` files are skipped by discovery)
