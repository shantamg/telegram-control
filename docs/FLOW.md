# Binding a registered group

A group whose folder is known ahead of time is **registered** on the receiver.
When that group is set up, the owner confirms the folder with one tap instead
of typing a path. A registration never binds anything by itself. Every bind
still goes through the owner's own confirmation button, which only his paired
Telegram account can press.

## Register (on the receiver)

```sh
./telegram_control.py register-group --name "Water" --folder ~/telegram/water [--provider codex] [--chat-id -100…] [--replace]
./telegram_control.py register-group --list
```

- The folder must exist, lie inside the discovery roots (`discovery_roots` in
  the private config; the home folder by default), and pass the same workspace
  check as `/bind`. Git metadata is recorded only when the folder is exactly a
  repository root.
- The name is the group's title. Control characters (including NUL), DEL,
  C1 controls, and bidirectional embedding, override, isolate and mark
  characters are refused, as when a group is authorized.
- The registration is a `controller_state` row (`forum_registration:<title>`).
  There is no schema change, and older code ignores the row.
- Registering the same title again unchanged does nothing. Changing an unbound
  registration (another folder, provider or chat ID) needs `--replace`. A bound
  one (pinned to a chat that holds an active workspace on its folder) can only
  be repeated unchanged: moving it means removing that group first with
  `/removegroup`, which releases the pin.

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
| Sends a bare `/bind` in an authorized group with no folder | "Bind <group> to this workspace?" with the folder. This also works with the Control agent enabled; there, any other text (a path or a description) still goes to Control, and a bare `/bind` in an unregistered group gets today's reply. |
| `/bind <path>` | Today's flow with that path; the registration is not used |

The card says "This folder was registered for this group with register-group."
The card's buttons carry the registration exactly as it was shown.

## When the owner taps

1. The folder is validated again and must still lie inside the discovery roots.
2. In the one transaction that authorizes and binds the group
   (`authorize_and_bind_forum_workspace`), the registration is re-read and
   pinned to the group's chat ID. Nothing is bound, and the group is not
   authorized, when:
   - the registration is already pinned to another chat (two groups with the
     same title were both prompted, and the other was confirmed first);
   - the registration changed since the card was shown, or is gone;
   - the folder is meanwhile another active group's workspace;
   - the pin cannot be written.
3. On a refusal the owner reads "❌ Nothing was bound." and the reason, and the
   card's buttons are cleared. He is then offered what holds now: the current
   registration's card if there is one, otherwise the generic welcome card (for
   a group that was not yet authorized) or the typed-path request.

Once pinned, a later rename or a lookalike group cannot claim the
registration. Removing the group (`/removegroup`) releases the pin in the same
transaction that revokes it, so the title matches again.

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
  pin-on-bind and refusing to move a bound registration, invalid input and
  control or bidi characters in names, `--replace` for an unbound one, a bind
  refused when the registration is pinned elsewhere or changed, and
  `/removegroup` releasing the pin.
- Handler:
  - Bot added → prefilled card → the owner's tap binds and pins the chat.
  - Bare `/bind` after authorization → prefilled card, with or without the
    Control agent.
  - Two same-title groups both prompted, both tapped: only the first binds;
    the second is told why and offered the generic card.
  - A registration changed, or a folder that left the discovery roots, between
    the card and the tap: refused and re-offered.
  - An unregistered group keeps the typed path.
  - A folder outside the discovery roots is not offered.
- CLI: `register-group` writes and lists, refuses a folder outside the roots,
  needs `--replace` to re-point, and refuses a bidi-override name.

The full suite (`python3 -m unittest discover -s tests`) shows the same 4
speech-runtime failures as `main` and no new ones.
