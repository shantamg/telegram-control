---
name: herdr-telegram-handoff
description: Open or remove a running Herdr session's linked Telegram topic, and send photos or voice notes from the session.
---

# Continue this Herdr conversation in Telegram

Use this skill inside a running Herdr agent when the user asks to link or remove its Telegram topic, explicitly end the linked session, or send a photo or voice note.

## Open the linked Telegram topic

Choose a short topic name that describes the work and run:

```sh
/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py" link --name "Project conversation"
```

The command identifies the agent from the terminal environment, checks its process, and chooses the private Telegram Control group bound to the workspace. If it asks for a group, use `--group "Exact group name"` once the user has chosen the destination. Reusing the skill for the same running agent returns the existing topic. Report the URL from the command so the user can open the topic on their phone.

Keep working in the current conversation. The Telegram topic routes text and transcribed voice notes back to this pane. A prompt delivered from the topic contains a reply command for that message. For a Telegram prompt, use its reply command once with the actual answer on stdin. An incoming voice note already receives a spoken answer. For typed input requesting audio, append `:voice` to the reply ticket. This completes the turn. Then give the same answer in Herdr. Report any delivery error in Herdr.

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
