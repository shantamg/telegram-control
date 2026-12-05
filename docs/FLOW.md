# Binding a registered group

A group whose folder is known ahead of time is **registered** on the receiver.
When that group is set up, the owner confirms the folder with one tap instead
of typing a path. A registration never binds anything by itself. Every bind
still goes through the owner's own confirmation button, which only his paired
Telegram account can press.

## Register (on the receiver)

```sh
./telegram_control.py register-group --name "Water" --folder ~/telegram/water [--provider codex] [--chat-id -100…]
./telegram_control.py register-group --list
```

- The folder must exist, lie inside the discovery roots (`discovery_roots` in
  the private config; the home folder by default), and pass the same workspace
  check as `/bind`. Git metadata is recorded only when the folder is exactly a
  repository root.
- The registration is a `controller_state` row (`forum_registration:<title>`).
  There is no schema change, and older code ignores the row.
- Registering the same title again replaces an unbound registration. A bound
  one can only be repeated unchanged: moving it means revoking the group first.

## Which group matches

1. A registration pinned to the group's chat ID (`--chat-id`, or pinned by an
   earlier confirmed bind) matches that chat only, whatever its title.
2. Otherwise, an unpinned registration whose name equals the group's title
   matches. Case and spacing are ignored.
3. There is no match, and the owner gets today's typed-path flow, when:
   - no registration fits;
   - the folder is already another active group's workspace;
   - the folder no longer validates or has left the discovery roots;
   - the title matches a registration that is pinned to a different chat.

## When the prefilled confirmation appears

| Owner action | What he sees |
| --- | --- |
| Adds the bot to the group (the `new_chat_members` service message he sent) | "Set up <group> for this workspace?" with the registered folder and **Authorize and bind**: one tap authorizes and binds |
| Sends any first message in an unauthorized registered group | The same card |
| Taps **Authorize forum** on the generic welcome card | "✅ <group> is authorized.", then "Bind <group> to this workspace?" with the folder |
| Sends a bare `/bind` in an authorized group with no folder | "Bind <group> to this workspace?" with the folder |
| `/bind <path>` | Today's flow with that path; the registration is not used |

The card says "This folder was registered for this group with register-group."
After the tap, the bind is the ordinary one (`authorize_and_bind_forum_workspace`),
and the registration is pinned to the group's chat ID, so a later rename or a
lookalike group cannot claim it.

## Not supported, and why

- **`my_chat_member`** (the bot being added or promoted) is not collected. It
  would need `allowed_updates` in the collector and a new `inbox_jobs.kind`,
  and that column has a CHECK constraint, so it is a table-rebuild migration.
  That is the mixed-version schema change the repository rules warn about.
  The owner's own "added the bot" service message arrives as an ordinary
  message already, so it covers the add case without that change.
  **Promoting** the bot posts no service message; the owner sends a bare
  `/bind` instead.
- **Binding without a tap** (on the add alone) is not done. Adding a bot is not
  the owner confirming a folder, and the registration may have been written by
  an agent.

## How it is verified

`tests/test_forum_registration.py`:

- Store: title matching, the chat-ID pin, a folder already bound elsewhere,
  pin-on-bind and refusing to move a bound registration, invalid input.
- Handler:
  - Bot added → prefilled card → the owner's tap binds and pins the chat.
  - Bare `/bind` after authorization → prefilled card.
  - An unregistered group keeps the typed path.
  - A folder outside the discovery roots is not offered.
- CLI: `register-group` writes and lists, and refuses a folder outside the
  roots.

The full suite (`python3 -m unittest discover -s tests`) shows the same 4
speech-runtime failures as `main` and no new ones.
