# Moonlighting shift monitor

Checks the Hospital Medicine Moonlighting SignUpGenius sheet every ~5 minutes
(GitHub Actions) and sends a push notification through the ntfy app when a shift
opens up, whether it's a dropped shift or a newly released one.

- The ntfy topic is stored in the repo secret `NTFY_TOPIC`.
- `state.json` holds the shifts already seen, so you aren't alerted twice.
- To run it by hand, open the Actions tab, choose "Check moonlighting shifts", then "Run workflow".
- To watch another sheet, add its ID (the part after `/go/`) to `signup_urlids` in `config.json`.
