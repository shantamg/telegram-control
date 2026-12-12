---
name: herdr-telegram-handoff
description: Open or remove a running Herdr session's linked Telegram topic, and send text messages, button questions, photos or voice notes from the session.
---

# Continue this Herdr conversation in Telegram

Use this skill inside a running Herdr agent when the user asks to link or remove its Telegram topic, explicitly end the linked session, or send a text message, button question, photo or voice note. Use it too when a long-running session (such as an orchestrator) needs to message the user or ask them a decision on Telegram. If a send you need is missing, fix this tool rather than working around it with images or voice notes.

## Open the linked Telegram topic

Choose a short topic name that describes the work and run:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" link --name "Project conversation"
```

The command identifies the agent from the terminal environment, checks its process, and chooses the private Telegram Control group: the group the receiver maps to this session's Herdr space if there is one, otherwise the group bound to the workspace. In a mapped space, leave out `--group`. If it asks for a group, use `--group "Exact group name"` once the user has chosen the destination. Reusing the skill for the same running agent returns the existing topic. Report the URL from the command so the user can open the topic on their phone.

Keep working in the current conversation. The Telegram topic routes text and transcribed voice notes back to this pane. A prompt delivered from the topic contains a reply command for that message. For a Telegram prompt, use its reply command once with the actual answer on stdin. An incoming voice note already receives a spoken answer. For typed input requesting audio, append `:voice` to the reply ticket. This completes the turn. Then give the same answer in Herdr. Report any delivery error in Herdr.

On a host whose hub collects requests instead of being called (a pull peer),
any command may print `{"queued": true, ...}` after about 30 seconds. That
means the hub has not answered yet and will carry the request out when it
next connects: report it as queued in one line and carry on. Do not repeat the
command to retry.

## A desk lead's topic

A session whose Herdr terminal carries the desk labels `role=lead` and `desk`
(set by `desk`) gets its desk's lead topic from `link`, with or without
`--lead`; `--name` is optional and defaults to the desk's name, `<desk> lead`
(never the session's, so a renewal named `…-renew` does not show):

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" link --lead
```

The topic belongs to the desk, not to this process. It survives a restart,
resume, `/clear` or renewal: the desk's next lead session runs `link` and
takes it over, and the topic gets one line naming the new terminal. A lead
renewing into a new terminal can also move it explicitly, naming the previous
lead's terminal on the same machine:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" handover --from t1b
```

The receiver checks both terminals itself; an older session cannot take the
topic back from a newer lead. `unlink` from a lead keeps the topic open for
the next lead, and `prune` closes it only once the desk is gone. A lead on an
outbound-only host such as the Mac cannot have a lead topic: replies cannot
reach it, so it links an ordinary "posts only" topic. If the result carries a
`note` that the hub has no lead topics yet, it linked an ordinary topic.

To rename the topic linked to this session (for a lead, after it has taken
the desk's topic over), with no `--name` a lead's goes back to `<desk> lead`:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" rename --name "lovely lead"
```

`desk` itself, which is not the agent, links, renames or hands over a lead
topic by naming the terminal: `link --lead --terminal tN`,
`rename --lead --terminal tN` and `handover --from tOld --to tNew`. Only these
accept a terminal other than
the caller's; the terminal must run as the same Unix user, and the receiver
checks the desk labels as above. On a host with no Telegram configuration both
print `Telegram is not configured on this host; nothing to do` and exit 0.

## Send a text message from Herdr

Use this for plans, status reports and anything the user should read. Open the
linked topic first if needed. Pick a stable lowercase key starting with
`standalone-` and pass the text on stdin:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" text --key standalone-plan <<'EOF'
Here is the plan for the afternoon...
EOF
```

Text of any length up to 40,000 characters is accepted. A message that fits is
sent as one Telegram message; longer text is split into ordered parts under
Telegram's limit. The command returns `queued`, `leased`, `sent`, or `dead`,
the number of parts, and once sent the link to the first part. Running the
same command again with the same key never posts twice; it reports the
delivery state. Use a new key for a new message. To answer a prompt that came
from Telegram, use that prompt's reply command instead.

## Ask the user a question with buttons

Use this when a decision blocks your work. Give 2 to 5 short, distinct options
(64 characters each) and put the detail in the question on stdin:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" ask --key export-timing \
  --option "Now" --option "Wait until tonight" <<'EOF'
The export is ready. Should I start it now or wait until tonight?
EOF
```

When the user taps an option, the other buttons expire and the answer arrives
in this pane as a new Telegram prompt naming the question and the chosen option,
with its own reply command. Do not poll; continue with other work or end your
turn. Reusing a key never posts the question twice. A host Telegram cannot
reach (an outbound-only host such as the Mac) refuses `ask`: ask in Herdr, or
post the question with `text`.

## Send a voice note from Herdr

Use this standalone command for messages requested directly in Herdr. If there is no linked topic, open one first. Then pick a stable, lowercase key
for the requested message and pass the spoken text on stdin:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" voice --key standalone-session-test <<'EOF'
This is a voice note from my Herdr session.
EOF
```

The helper returns the delivery state. Report queued or leased as pending and
sent as delivered. If a Telegram prompt supplied its own reply command, use
that command to answer the prompt.

## Send a photo from Herdr

Run this on the machine where the image the user wants to send is saved.
Open the session's linked topic first if needed.

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" photo /path/to/screenshot.png --caption "Kitchen kiosk"
```

Photos accept PNG or JPEG up to 10 MB. The Telegram receiver queues the
upload to the linked topic and returns `queued`, `leased`, `sent`, or
`dead`. Run the same command again to check delivery. It reuses the same
upload and returns a message link once sent. Use a distinct lowercase
`--key` when the user wants the same photo and caption posted again.
If a Telegram prompt supplied a reply ticket, answer it separately.

## Close the linked Telegram topic when the session is done

When the user asks to unlink, or this session's work is finished and its topic
should stop receiving messages, run:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" unlink
```

It posts "This session ended; the topic is closed." and closes the topic. The
history stays and nothing is deleted, so no confirmation is needed. It touches
only this session's own topic, and it works from outbound-only hosts such as
the Mac. The command returns `closed` with the revoked binding id, or `not
linked`. A later `link` opens a new topic. A desk lead's `unlink` returns
`kept`: its topic stays for the desk's next lead. If it reports that the hub runs an
older Telegram Control, the topic stays open until the receiver closes it;
nothing else is needed. Telegram is optional: report a failure in one line and
carry on.

## Remove the linked Telegram topic

When the user asks to remove the handoff, preview the linked topic:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" teardown
```

Name the topic and ask the user in Herdr to confirm permanent deletion of the topic and its Telegram history. Mention that the current Herdr conversation keeps running. After the user's confirmation, pass the preview's `confirmation_id`:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" teardown --confirm CONFIRMATION_ID
```

Report deletion when the command returns `sent`. If it returns `queued` or `leased`, say that removal is queued. The same confirmed command can check its status again. Report a `dead` result as failed Telegram delivery. If the preview or confirmation reports that the topic changed, get a fresh preview and confirmation.

## End this session and delete its linked Telegram topic

When the user explicitly asks to tear down the linked session, run the preview inside that agent:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" end-session
```

Show the topic name and URL. Ask for confirmation to permanently delete the topic and its history and end this running Herdr terminal. After confirmation, run:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" end-session --confirm CONFIRMATION_ID
```

If deletion is queued or leased, keep checking with the same confirmed command until it finishes. Once Telegram acknowledges deletion, the command ends this terminal and its own caller may exit before printing a result. A failed deletion leaves the terminal running. Window management, connection loss, restarts and topic-only removal have separate meanings and never authorize this command.
