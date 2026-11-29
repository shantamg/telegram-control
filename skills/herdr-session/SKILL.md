---
name: herdr-session
description: Start, show, or resume a Claude Code or Codex session in Herdr, optionally with a Telegram topic. Use when the user requests a new Herdr session, wants an existing terminal shown in the app, or wants to browse closed sessions.
---

Use `herdr-spawn` when launching a new session that should appear in the Herdr app.

```sh
herdr-spawn --name review --agent codex --cwd /path/to/repo \
  --telegram "Review" -- "Review the changes and report the result."
```

- Use `--on <machine>` for a host listed by `hc machine ls`. Use `--no-report` to launch independently of the current Herdr terminal.
- On the same machine, a child opens in its parent's space. Use `--space "Space Name"` to choose another space and `--tab "Tab Name"` to name the tab.
- The launcher reports the terminal address, whether Herdr delivered the initial task, and whether the app can show the terminal. If delivery fails, inspect the pane with `hc read <terminal>` before retrying.
- Use `herdr-show <terminal|machine/terminal> --space "Space Name"` to show or move a terminal's tab. A split tab moves with all its panes.
- Use `herdr-tree` to see the parent and child terminals, or `herdr-tree --all` to include closed terminals with their titles and closing times. A child can use `herdr-spawn` again, and reports go to the immediate parent with `hc send`. Parents can use the terminal address with `hc read`, `hc send`, `hc interrupt`, and `hc kill`, or wait for their children with `hc wait --children all`.
- Use `herdr-resume <terminal>` or `herdr-resume <machine>/<terminal>` to continue the exact conversation in the Herdr app. Closing a tab retains its record. If the tree says `session ID unavailable`, that record is available to browse and has no verified provider ID to resume. Use the handoff skill in the reopened session to link it to Telegram.
- To end a linked session and delete its Telegram history, have the agent in that session use the confirmed `end-session` workflow in `herdr-telegram-handoff`. Raw `hc kill` bypasses the integration.
- To link an existing Herdr session to Telegram, use `herdr-telegram-handoff` in that session. Use its reply command for prompts forwarded from Telegram.
- The host's Codex wrapper uses `--no-daemon` in Herdr so Telegram Control can identify the terminal from the tool process. Keep the Codex template command as `codex` to avoid passing duplicate flags.
