# Implementation notes

This is the accumulated, stage-by-stage record of how Telegram Control was
built and what was verified live at each step. It is written in the order the
work happened, so it is the place to look for the precise behavior, invariants,
and failure semantics of a specific mechanism — not the place to start.

- New here, or setting the project up? Read [../README.md](../README.md).
- Looking for the original design and its acceptance gates? Read
  [BUILD_PLAN.md](BUILD_PLAN.md).

Two reading notes: shell examples are relative to the repository root, so run
them from a checkout (`cd /path/to/telegram-control`), and **Slam Paws** is
simply the author's bot — read it as "your bot" throughout. Nothing in the code
depends on that name.

Telegram Control is a phone-to-Mac control plane for local Codex and Claude
agents. Its current default experience is:

1. Bind a private Telegram forum group to an exact local workspace.
2. Send text, a photo, a document, or an optional voice note in one of its
   topics.
3. Route the request directly to that topic's persisted Claude or Codex agent.
4. Receive a formatted text answer with contextual controls and optional
   spoken replies.

The central conversational Control router remains available as an opt-in
feature for natural-language discovery and delegation; it is disabled by
default. The sections below are chronological, so an earlier mechanism may be
explicitly superseded by a later section.

## Allowlisted local-action callbacks

Reusable `local_action_run` callbacks can invoke owner-configured commands from
`~/.config/telegram-control/local-actions.json`. The callback remains subject
to the durable action table's chat, topic, owner, expiry, and replay checks.
The handler resolves only a short allowlist key; executable arguments and the
working directory stay in the owner-only local configuration.

The runner does not invoke a shell, requires an absolute executable and
working directory, limits execution to 120 seconds, bounds returned stdout,
and reports failures without echoing command output. A callback payload may set
`suppress_output: true` for commands that update an existing Telegram message;
successful stdout is then discarded while failures still produce an error
message. Focused tests cover successful execution, unknown keys, unsafe
configuration permissions, and callback output suppression.

## Stage 0 baseline

- Computer → phone text messages.
- Phone → computer text messages that invoke a fixed local Python handler.
- Phone → computer voice notes transcribed locally with Parakeet V3.
- A macOS LaunchAgent that starts the listener at login and restarts it if it
  exits.
- Bot token storage in macOS Keychain.
- Authorization restricted to the Telegram user confirmed during pairing.
  That owner may use the paired bot chat or private groups that contain the
  bot; other users and public groups are ignored.

Stage 0 intentionally does not yet route messages into Codex, create agents,
send synthesized voice responses, provide buttons, or guarantee durable job
processing. Those are staged in the build plan.

## Stage 1 development path

The first durable-transport slice is now implemented alongside Stage 0. It
adds:

- a versioned SQLite store using WAL, foreign keys, full synchronization, and
  an integrity check;
- atomic update ingestion and polling-offset advancement;
- post-commit mirroring of the offset for a safe fallback to Stage 0;
- message and callback-query jobs with expiring leases, retry backoff, and a
  dead-letter state;
- an idempotent outbox for Telegram API calls;
- separate collector, inbox-worker, and outbox-sender loops;
- deterministic tests for duplicate ingestion, transaction rollback, worker
  death, stale leases, and durable handler replies.

Initialize a development database and inspect it:

```sh
./telegram_control.py init
./telegram_control.py status
./telegram_control.py doctor
```

Run the durable transport in the foreground:

```sh
./telegram_control.py run
```

After the live foreground smoke test passes, migrate the existing LaunchAgent
in place:

```sh
./telegram_control.py install
```

The durable installer retains the existing LaunchAgent label so the Stage 0
poller is unloaded before Stage 1 starts. Do not run Stage 0 `listen` alongside
the Stage 1 collector because Telegram permits only one long poller for a bot.
Restore Stage 0 at any time with:

```sh
./telegram_bridge.py install \
  --handler ./on_message.py
```

The active installation was migrated to the durable controller on July 23,
2026. A forced LaunchAgent restart recreated the supervisor and all three
workers, preserved the polling offset and queue state, and successfully
processed a new Telegram message after restart.

A full reboot/login test also passed on July 23, 2026. launchd started the
durable supervisor and all three workers automatically after login. A brief
post-boot network failure was retried automatically, and the first Telegram
message after reboot was committed, handled, and delivered without a queue
retry.

## Stage 2 callback checkpoint

Schema version 2 adds durable opaque callback actions. Text acknowledgments now
include an **Inspect transport** button whose compact `a:<token>` callback data
contains no command, path, prompt, or privileged payload. SQLite holds the
actual action and validates its chat, topic, authorized user, expiry, and
one-time state.

The live button test passed on July 23, 2026. The first tap resolved and
consumed the stored action and returned its routed response. A second tap
created a separate durable callback update but returned only “This button was
already used” without executing the action again.

Schema version 3 adds durable outbound-message return routes. After Telegram
confirms a `sendMessage` call, the outbox sender atomically binds the returned
Telegram message ID to its local target, chat, topic, policy, and expiry. Reply
messages resolve that binding from SQLite; none of those internal target
details appear in Telegram.

The live reply-routing test passed on July 23, 2026. The route was created,
survived a forced LaunchAgent restart, and then routed a Telegram reply back to
the controller. The routed response received its own return route.

Schema version 4 adds durable surface bindings keyed by Telegram chat and
optional topic. `/status` binds the current private chat to the Control target
and sends an editable status card with a reusable opaque Refresh action.

The live status-card test passed on July 23, 2026. Two consecutive Refresh taps
edited the same Telegram message ID in place, kept the same active action and
return route, and created no duplicate card.

Schema version 5 persists one singleton card record per surface and card type.
Repeated `/status` commands edit the registered Telegram message instead of
creating additional cards. If Telegram reports that the message was deleted or
can no longer be edited, the record becomes stale and the next `/status`
creates and registers a replacement.

The live singleton test passed on July 23, 2026. The first `/status` registered
Telegram message ID 40 and the second `/status` edited message 40 in place
without creating another status card.

Check whether BotFather's Threaded Mode is enabled before provisioning private
chat topics:

```sh
./telegram_control.py topic-capability
```

Create and durably bind a managed project topic:

```sh
./telegram_control.py \
  provision-topic "Project Name"
```

Provisioning the same name again returns its existing binding instead of
creating a duplicate topic. Ordinary top-level topic messages ignore
Telegram's automatic reply link to the topic-creation service message, while
explicit replies to bot messages continue through their stored return routes.

The live topic test passed on July 23, 2026. The controller created and bound
**Stage 2 Test** as topic ID 62. A direct message, an explicit reply, and an
opaque callback button all routed successfully within that topic. Repeating
the provisioning command returned the same binding without creating another
topic. `/status` in the project topic created its own singleton card while
preserving the separate main Control card.

## Stage 3 agent registry checkpoint

Schema version 6 adds a provider-neutral managed-agent registry. Logical
identity uses random immutable `agent_id` values; display and tmux names use the
validated hierarchy `tc--root--<slug>`. Register an existing managed project
topic against a local Git repository with:

```sh
./telegram_control.py \
  register-agent "Project Topic" project-slug /absolute/project/path
```

Registration atomically creates the project agent and changes the topic binding
from `controller/control` to `agent/<agent_id>`. Repeating the same registration
returns the existing agent; mismatched registrations and invalid slugs fail
closed. Send `/agent` inside the topic for a path-safe registry, session,
console, and latest provider-usage summary. Send `/teardown` inside an active
managed topic to open its durable cleanup confirmation without invoking an
LLM. Send `/help` anywhere Control is
available to open an editable, button-driven guide to commands, managed
agents, detached workers, voice updates, installed skills, and topic teardown.
Setup and introductory messages include the same `/help` hint.

The live registry test passed on July 23, 2026. **Stage 2 Test** is bound to
`tc--root--telegram-control` using the Codex provider and reports `registered`
with no provider session started.

Schema version 7 adds a serialized durable mailbox per managed agent and a
provider-neutral execution contract. The first adapter uses structured JSONL
from `codex exec --json`, checkpoints `thread.started` before turn completion,
parses the final public agent message and usage metadata, and resumes the stored
session ID. Managed project and topic agents now run with
`danger-full-access` and approval policy `never` by default. This is the Codex
equivalent of the user's normal `--yolo` workflow. The central conversational
router remains explicitly read-only.

The Stage 5 provider expansion adds Claude Code behind that same contract.
Claude runs in non-interactive stream-JSON mode, checkpoints its session UUID
before completion, normalizes the final result and usage, and resumes the same
conversation on later mailbox turns. Managed Claude agents default to
`bypassPermissions` plus `--dangerously-skip-permissions` because unattended
turns cannot answer permission prompts; set `provider_config.permission_mode`
to `acceptEdits`, `auto`, `dontAsk`, or `plan` for a more restrictive agent.
The explicit tmux console can resume either a Codex or Claude session without
changing its logical agent identity. The `/agent` card also exposes the same
provider-neutral lifecycle directly in Telegram. **Change model / effort**
uses choices owned by the active Codex or Claude adapter and applies them to
subsequent turns while preserving the current provider session. Reconfiguration
waits for any active structured turn or tmux console to become idle. The topic
can also switch between Codex and Claude after confirmation, start a fresh
conversation, or choose a recent dormant session from its exact working
directory. Switching providers starts a fresh conversation but does not delete
the previous local session.

Eight supervised agent workers may lease different agents concurrently. The
mailbox still serializes turns for each individual agent, so two topics can
work at once without allowing two processes to mutate the same persisted
conversation concurrently. The foreground `run --agent-workers` option accepts
1 through 16 when a different local resource limit is appropriate.

Each accepted agent turn immediately sends a compact queued receipt. When the
current provider session has reported context metadata, that first receipt and
the generic working states include a `Context before this turn` snapshot with
the percentage used and token/window counts. Those transient states also show
the effective provider, model, and effort so inherited defaults are visible
before streamed output replaces the card. Progress edits that same Telegram
message while the provider runs. Completion sends the final answer as a new
routed message so Telegram can notify the user, then durably queues deletion of
the progress receipt only after Telegram acknowledges the last final-response
chunk. The receipt and completion paths are race-safe if the provider finishes
first, and a failed final send retains the progress card while the response
retries.

The live adapter test passed on July 23, 2026. Two read-only Telegram turns
completed through the serialized mailbox on their first attempts. The
controller was restarted between turns, both used the same persisted Codex
session ID, and the second turn produced an immediate receipt followed by the
final response.

Schema version 8 adds an optional interactive tmux console. Structured adapter
turns remain the normal control path; the console is an explicit takeover of an
already-persisted session:

```sh
./telegram_control.py \
  console-open tc--root--telegram-control
./telegram_control.py \
  console-status tc--root--telegram-control
tmux attach-session -t '=tc--root--telegram-control'
./telegram_control.py \
  console-close tc--root--telegram-control
```

Opening fails unless the agent has a persisted provider session and an idle
mailbox. The reservation prevents the mailbox worker from controlling the same
agent concurrently. New Telegram turns may still queue durably during takeover
and are claimed after the console closes. Existing unmanaged tmux sessions are
never adopted or killed, and the console retains the agent's configured
permission mode.

Project-creation requests may explicitly name `codex` or `claude`. The
controller validates that provider and shows it in the existing confirmation
card before enrolling the repository, creating its topic, or attaching its
agent.

Model and effort are also conversational, durable agent settings. A creation
request can name them directly, and an existing project agent can be updated
with a request such as `Use gpt-5.6-sol with high effort for TC`. Omitted
settings retain the provider default; explicit `null` resets a setting. The
controller validates provider-specific effort levels, requires model names to
be explicit, lets the installed harness reject unavailable models, carries the
settings through structured and tmux turns, and displays them in `/agent`.
Subjective requests such as “use the best model” are routed to clarification
instead of silently choosing a potentially expensive model.

`/agent` also displays the current session's latest occupied-context percentage
and token/window counts. Codex supplies both values through app-server token
usage notifications; Claude supplies its model context window and the latest
main-message usage through Agent SDK events. The controller does not hard-code
model limits, and it suppresses old context metadata after a new session or
provider switch until the replacement session completes a turn.

The live console test passed on July 23, 2026. The real Codex TUI resumed the
same conversation in tmux, `/agent` reported `Console: running`, and a Telegram
turn remained queued until `console-close`. It then completed on its first
mailbox attempt with the expected response.

The original live self-editing turn test passed on July 23, 2026. The completion
policy now deliberately uses a new final message followed by acknowledged
progress-card cleanup so completion can produce a Telegram notification without
leaving status noise behind. One observed slow receipt was traced to an isolated
8.9-second delay before the Telegram update reached the controller; the
controller queued the receipt within 0.46 seconds of ingestion.

While a managed Codex or Claude turn is running, that same receipt now shows
the provider's user-facing commentary and response text as it streams. Codex
`commentary` and `final_answer` agent-message phases and Claude text content
blocks are accumulated incrementally; reasoning, tool inputs, and other
non-user-facing events remain generic status updates. Rapid deltas are bounded
and coalesced in the durable outbox so they do not create a Telegram edit
backlog. The completed answer then cleanly replaces the intermediate text on
screen as a new message, after which the original receipt is deleted.

Voice notes sent inside a managed agent topic use that same turn card. The
`🎙️ Transcribing…` receipt is queued before local download, ffmpeg conversion,
and Parakeet V3 transcription. The same message then shows `📤 Sending:` with
the transcript, changes to `🧠 Codex is working…` or
`🧠 Claude is working…`. The agent response is sent as a new message and the
progress receipt is deleted after that send succeeds. Durable outbox ordering
prevents a delayed progress edit from racing the final answer or its cleanup.
Voice notes outside a managed agent surface retain the original transcript-only
behavior.

The live managed-voice test passed on July 23, 2026: one voice note progressed
through every status stage and returned the requested exact Codex response.

Transient Telegram transport failures during voice download use a dedicated
handler exit status rather than publishing `❌` from an attempt that the inbox
will retry. Nonterminal failures leave the idempotent transcribing receipt in
place. If all five durable inbox attempts fail, the same receipt is edited to a
terminal request to resend the voice note (or a new terminal message follows it
if Telegram never acknowledged the receipt). This prevents a recovered retry
from leaving a contradictory internet-connection warning above successful
agent work. Verified on July 26, 2026 with tests for silent failure followed by
success, receipt editing only after dead-lettering, transport-error
classification in the handler, and preservation of the retryable subprocess
exit across the bridge.

Controller-owned progress text uses Telegram HTML formatting with escaped
dynamic content: stage labels are bold and voice transcripts are block quotes.
Provider output uses a tested Markdown-to-entity renderer with a documented
subset and plain-text fallbacks; arbitrary model text is never passed directly
to a Telegram parse mode.

`/agent` includes one-time, topic-bound lifecycle buttons. **Pause** prevents
new mailbox claims while allowing Telegram inputs to queue durably; **Resume**
drains them again. **New session…** requires a second confirmation, an idle
mailbox, and a stopped console before clearing the controller's session pointer.
The prior Codex conversation is retained by Codex and is not deleted.

The live lifecycle test passed on July 23, 2026. A paused turn remained durably
queued with zero attempts and completed after Resume. Opening New Session
displayed its second confirmation without changing the current session.

Schema version 9 adds a path-safe managed-project catalog. A local Git
repository must first be explicitly enrolled from the terminal:

```sh
./telegram_control.py \
  enroll-project project-slug /absolute/project/path --name "Project Name"
```

Telegram exposes only the catalog slug and display name through `/projects`;
it never accepts or displays an arbitrary filesystem path. Within an existing
provisioned project topic, `/agent create project-slug` atomically attaches the
enrolled project and is idempotent when the correct agent is already present.

The live catalog test passed on July 23, 2026. Control listed the enrolled
`telegram-control` slug without its path, and the topic creation command
recognized the existing matching agent without creating a duplicate.

## Stage 4 router contract

The main-router boundary now has a small typed controller-tool vocabulary:
list or inspect projects, send work to an existing agent, propose creating a
project agent, rename a managed Telegram topic, ask a concise question, or
respond directly. The prompt includes only active project slugs, display names,
providers, compact agent state, and managed topic names/IDs—never catalog
filesystem paths or chat IDs. Every tool call is strict JSON and is validated
again by the controller. Unknown tools, projects, topics, arguments, extra
fields, and oversized values fail closed; project-agent creation and topic
renaming always require controller-enforced confirmation.

Ordinary messages in the root Control chat now enter a dedicated durable
router mailbox. A supervised worker invokes the main Codex agent with the
path-safe catalog, persists its provider session, validates the selected tool,
and replaces a `🧭 Routing…` receipt with the selected action. A validated
`send_to_agent` call is atomically appended to the project agent's durable
mailbox. The root receipt briefly reports the destination, then is replaced by
the project agent's eventual response. Project-agent creation remains
confirmation-gated.

The read-only `list_projects`, enrolled-project `inspect_project`, and
`respond` tools also execute directly. Project inspection reports compact
agent, provider-session, console, branch, and working-tree state without
exposing the enrolled filesystem path. An unenrolled Git root can also be
inspected read-only when its path appears explicitly in the current user
request; invented, missing, nested, and non-Git paths still fail closed.

The `ask_user` tool renders its bounded choices as authorized, one-time
Telegram buttons. Selecting one expires the sibling choices and queues a new
durable router turn containing the original request, question, and answer.
Typed replies to controller-routed messages also re-enter the main router
instead of falling back to a transport-test acknowledgment.

Conversational project creation accepts either an enrolled slug or a local Git
repository path that appears explicitly in the user's request. The controller
re-resolves and validates the repository root, derives a safe catalog entry,
and shows the proposed provider and Telegram topic behind **Create project
agent** and **Cancel** buttons. Only the authorized confirmation enrolls the
project, creates its private-chat topic, and attaches the managed agent.

Conversational topic renaming uses the managed binding's stable
`message_thread_id`; the requested name must appear explicitly in the current
message. The controller presents the current name, new name, and topic ID
behind authorized one-time **Rename topic** and **Cancel** buttons. Confirmation
revalidates the binding, calls Telegram `editForumTopic`, then atomically
updates and audits the durable display name. Cancellation and unconfirmed
proposals do not call Telegram.

Enrolled projects can also have durable conversational aliases. Natural
requests can add or remove an alias when the alias is stated explicitly in the
current message. Aliases are globally unique, survive restarts and router
rotation, appear in the path-safe router catalog, and always resolve back to a
canonical project slug before work is dispatched.

The main router rotates before the next fresh turn after either 12 completed
turns or 180,000 cumulative input tokens reported by Codex. Rotation clears
only the controller's active session pointer; the old Codex conversation is
retained. The next ordinary turn starts a new read-only Codex session from the
tool protocol, current catalog and agent state, and current request—there is no
extra summarization turn. Crash-recovery attempts always resume their attached
session instead of rotating mid-recovery. CLI and Telegram status expose the
current counters and durable rotation count.

Voice notes sent to the root Control chat now enter the same durable router
mailbox as text. One Telegram message progresses through local transcription,
escaped transcript display, main-router work, and the final routed response.
The router session, validation, clarification, confirmation, and project-agent
relay rules are identical for text and voice input.

The router contract has a repeatable ten-case quality gate covering every
controller tool. The offline run validates the fixtures and parser without
calling a model:

```sh
/usr/bin/python3 router_eval.py
```

The optional live run sends the same cases through isolated Codex sessions,
without changing the bot's durable router session:

```sh
/usr/bin/python3 router_eval.py --live
```

Pass `--model MODEL` to compare a candidate model. A router or model change is
ready only when all cases pass. The default model passed 6/6 on July 23, 2026,
then 8/8 after aliases and 9/9 after model/effort configuration was added.

The earlier strict `route`, `clarify`, or `reject` schema remains as a compact
classification and evaluation primitive. It is not intended to become a
user-facing command language.

For controlled debugging, each loop can run separately:

```sh
./telegram_control.py collect
./telegram_control.py work
./telegram_control.py work-router
./telegram_control.py work-agents
./telegram_control.py send-outbox
```

Use `--once` on any individual loop to handle at most one polling request or
queued item. Dead items are explicitly requeued with
`telegram_control.py retry inbox`, `telegram_control.py retry router`, or the
corresponding agent/outbox queue name.

## Durable reply continuity

When the main router dispatches a root Control request to a managed project
agent, the dispatch preview and then the agent's final response replace the
root `🧭 Routing…` receipt in place. That single card carries durable reply
continuity:

- Once Telegram acknowledges the dispatch-preview edit, the receipt's stored
  reply route
  is retargeted, in the same completing transaction, from the main router to
  the exact project agent that owns the now-running turn. This makes the live
  card steerable before the final answer exists. Route ownership never switches
  before the visible dispatch acknowledgment; the transition is idempotent,
  crash-safe, and scoped to the exact `(chat, topic, message)`.
- Replying to that edited final message therefore continues the same managed
  agent conversation—using its persisted provider session—directly from the
  root Control chat. A new turn gets its own `📨 Queued…` receipt in the
  Control chat, the response arrives as a new routed message, and the receipt
  is deleted only after that response succeeds, so follow-up replies chain
  indefinitely.
- The reply route is revalidated durably at enqueue time: a reply from the
  wrong chat or topic, to the wrong message, after route expiry, or against a
  different agent fails closed.
- If Telegram rejects a direct agent final send, the response retries and its
  progress receipt remains visible. The receipt cleanup is not created until
  the last final chunk has been acknowledged, so nothing is lost.
- Delivery order is enforced, not hoped for: every sender process wraps the
  actual Telegram call in one exclusive, non-reentrant kernel advisory lock
  (an owner-only flock file derived from the canonically resolved controller
  database path, single-host by design), atomically revalidating and
  renewing its lease — sized to outlive the API call's hard 180-second
  whole-operation deadline, enforced by running every Telegram request in a
  killable helper subprocess: killing the child bounds every phase of the
  operation, including macOS DNS resolution, which no in-process signal or
  socket teardown can reliably interrupt. The helper inherits the sender's
  locked delivery descriptor (`pass_fds`), so the kernel keeps the flock
  held until the helper itself exits — even if the sender is SIGKILLed
  mid-call or the helper resumes from macOS sleep before any of its threads
  are scheduled — which makes inherited lock ownership the ordering
  guarantee; the helper's self-termination (wall-clock deadline or parent
  death) is cleanup, not the proof. The bot token reaches the helper on
  stdin, never in process arguments, reflected error descriptions are
  token-redacted, and standard urllib proxy handling is retained — and
  re-checking
  supersession inside the critical section before calling Telegram, then
  recording the durable outcome before releasing. A retried edit answered
  with “message is not modified” (a lost acknowledgment) completes normally
  so the retarget still runs, a stale `Waiting for the agent…` preview edit
  is superseded durably once the agent-outcome edit exists, and edits of the
  same routing receipt carry a typed serialization key so they are never
  claimed concurrently. Two residual windows remain and both degrade to the
  documented at-least-once duplicate-delivery semantics, never to
  reordering: a sender process dying — and the deadline expiring — at an
  instant when Telegram had accepted but not yet applied a request. Neither
  can be fenced without server-side compare-and-swap.
- Multi-chunk responses send every chunk as a routed final message in order.
  Acknowledgment of the last chunk queues deletion of the `⏳ Working…`
  receipt, so cleanup cannot run after only a partial response.
- Voice replies follow the same durable routes as text replies. A voice note
  recorded as a reply to a retargeted agent answer continues that exact agent
  and persisted provider session: the reply surface gets the usual
  `🎙️ Transcribing…` receipt, the local transcript becomes the agent input,
  the agent's final response arrives as a new message, and the receipt is then
  removed. The stored route is revalidated durably before any mailbox work is
  created, so foreign, stale, or mismatched voice replies fail closed exactly
  like text.
- Completed managed-agent answers include a one-time
  **🔊 Listen via Microsoft TTS** button.
  It synthesizes that already-stored answer on demand with `edge-tts`, encodes
  it as a bounded OGG/Opus Telegram voice note, and keeps the complete text as
  the canonical fallback. The voice note and its **Replay** button are bound
  to the same authorized user, chat, topic, and durable agent reply route.
  Generation is network-dependent and sends the bounded speakable text to
  Microsoft’s Edge TTS service only after the owner taps the button; a failure
  leaves the text untouched and offers **Try voice again**. Private temporary
  speech files are published atomically and removed only after confirmed
  delivery or terminal failure. Stale cleanup consults queued and leased
  outbox references before removing completed audio.

Managed Codex and Claude turns can also send an update before their final
answer through the implicitly triggered `telegram-voice-message` and
`telegram-text-update` skills. Natural requests such as “send me a voice
message when you finish” or “keep me updated in Telegram” are sufficient; the
user does not need to name a skill. The provider-neutral `agent_telegram.py`
helper accepts concise text or voice on standard input, verifies the caller's
active mailbox lease, resolves that turn's owning Telegram topic, and writes
to the durable outbox. It does not receive the Telegram bot token. Stable
caller-provided keys and a content hash make retries idempotent. Canonical
skill definitions live under `skills/` and are installed in both the Codex and
Claude user skill directories. Voice messages send their bounded text to
Microsoft Edge TTS.

The repo also owns the implicitly triggered `telegram-group-icon` skill.
Inside an active managed turn it can create or select a square PNG/JPEG and
apply it only to the group that owns that turn; the scoped helper accepts no
chat ID, refuses private chats, revalidates the live mailbox lease, and checks
the bot's **Change group info** administrator permission before changing the
photo. The Telegram bot token remains in macOS Keychain.

The `telegram-topic-teardown` skill gives an active managed topic a formal,
owner-confirmed shutdown path. A natural request to tear down the current
topic asks the scoped helper to post a permanent-deletion confirmation card;
the direct `/teardown` command opens the same card without an agent turn.
Confirmation refuses active turns, running consoles, and detached workers that
still report to the topic. Once idle, it archives the managed agent and
subject, revokes routes and callbacks, frees the project slug for reuse, and
durably queues deletion of the exact Telegram topic. The provider performs no
direct database, tmux, or Bot API deletion.

Install or refresh repo-owned shared skills without reinstalling the
controller:

```sh
./telegram_control.py install-skills
```

The version-controlled source remains under `skills/`. Installation copies
the runtime skill into `~/.agents/skills/`, which Codex discovers directly,
and creates the per-skill relative Claude link under `~/.claude/skills/`.
Because skill metadata is loaded when a provider session starts, restart an
existing Codex or Claude session before expecting a newly installed skill to
appear.

### Agent-created conversational topics

The implicitly triggered `telegram-create-topic` skill lets any active managed
topic create another ordinary conversational topic in its own bound private
forum. This is deliberately separate from `telegram-detached-worker`: the new
topic has a normal managed-agent mailbox, accepts user messages directly, and
starts an independent provider conversation rather than a report-only tmux
worker.

`agent_telegram.py topic-create` accepts a stable key and topic name, plus
optional provider, model, and effort overrides. Omitting them inherits the
forum workspace's exact defaults. Standard input is optional; when present, it
is a self-contained first prompt that is queued immediately after the topic is
attached, so the new session can begin while the originating turn is still
running. The provider session itself remains lazy until that mailbox item is
claimed. Empty standard input creates a ready-to-chat topic without starting a
provider.

The helper accepts no Telegram coordinates. It validates the originating
mailbox lease, follows the agent's durable home binding rather than any
temporary reply route, requires an active bound forum, resolves the authorized
owner from the source inbox job, and checks the bot's **Manage topics**
administrator permission immediately before `createForumTopic`. The durable
subject stores the creation operation and canonical plan digest in its existing
memory JSON. Replaying the same key and plan reuses the attached topic; a
different key, prompt, provider configuration, or pre-existing topic with the
same name fails closed.

First prompts preserve the existing agent-mailbox provenance invariant without
a schema change. A deterministic negative update ID — a namespace Telegram
updates never use — records a completed internal inbox source whose payload
contains the owner, target topic, exact prompt, and originating operation.
`source_inbox_job_id` therefore remains a real foreign key, stop controls
remain owner-bound, and ordinary receipt, progress, steering, response, and
retry paths need no special case. The opening topic-intro card uses the already
supported `topic_intro` outbox kind, so no new mixed-version sender payload was
introduced and no controller restart is required.

Verified with a helper-level integration test that creates a bound forum and
leased originating agent, mocks the Bot API permission and topic-creation
calls, asserts inherited provider settings, the managed subject and route,
opening intro card, negative internal source job, and queued first prompt, then
replays the same request and proves that neither the Telegram mutation nor the
mailbox turn is duplicated. The final repository-wide run passed all 359 tests
on July 27, 2026.

### Restarting the controller safely

This subsection originally documented the delayed `restart` helper. It is
superseded by the database-backed idle-restart request described later in
[Restarts are queued, not timed](#restarts-are-queued-not-timed). For a live
controller, use:

```bash
./telegram_control.py request-restart --reason "Apply updated worker code"
```

The supervisor claims the request only when inbox, router, agent, and outbox
leases are all idle, then exits so launchd's existing `KeepAlive` policy loads
the new code. The older `restart` command remains for compatibility, but it is
not the documented live-update path. Do not use `launchctl submit` directly for
controller reloads.

## Native Claude compaction survives empty results and hostname changes

Claude Code's native `/compact` command is a successful state-changing command,
but its stream-JSON result intentionally contains no final assistant message.
The generic Claude adapter previously interpreted that empty result as a failed
turn. A retry was worse: recovery wrapping turned the slash command into prose,
so Claude described prior work instead of compacting the session. The adapter
now recognizes an exact, standalone `/compact`, sends it unchanged even during
turn recovery, and converts only a successful empty provider result into a
short Telegram confirmation. The provider session ID is preserved.

Worker leases also no longer treat macOS's current hostname as durable machine
identity. macOS can change its hostname after a network transition while old
leases still contain the previous value. Because Telegram Control supports one
local Mac, worker and provider recovery now use the PID encoded in the standard
lease owner as the liveness identity and retain the hostname for diagnostics.
This lets startup and supervisor recovery clear or retry the exact orphaned
turn instead of leaving it leased until the two-hour timeout.

Verified with Claude event-consumer coverage for a successful empty native
command and durable-store coverage that recovers a worker lease created under
a previous hostname. The live Lovely / Big Picture session was then compacted
in place, its stale mailbox completed without changing the topic's provider
session ID, and a resumed health-check turn confirmed the compacted session.

## Live Codex worker control

Schema v17 persists the provider turn ID separately from the provider session
ID and adds a durable control queue for active worker turns:

- A turn card progresses from `📨 Queued` through bounded Codex-authored
  or Claude-authored user-facing updates and exposes a one-time `⏹ Stop`
  button while work is active.
- Replying to the exact active turn card queues guidance for that exact
  provider turn. Text and transcribed voice replies use the same durable
  control path; only the Codex or Claude adapter that transports the steer is
  provider-specific. Replying to any other agent message starts an ordinary
  follow-up turn instead.
- Stop is durable before and after the provider turn ID becomes available. It
  is delivered through app-server `turn/interrupt`; a cancellation is terminal
  and is never retried as a failed turn. If Stop can prove that a standard
  same-host lease owner process no longer exists, it atomically clears that
  orphaned turn instead of waiting for lease expiry; ambiguous, remote, or
  permission-denied process checks retain the durable interrupt path. Clearing
  releases the per-agent mailbox immediately so the next queued message can
  start, and the terminal card says that the worker exited rather than claiming
  that the provider acknowledged an interrupt. The clear is recorded as an
  `agent_turn_orphan_cleared` event with the mailbox, agent, and former lease
  owner. Verified on July 26, 2026 with regression tests for a dead same-host
  worker immediately releasing the next queued turn, a live same-host worker
  retaining the native Stop path, and all three existing crash/Stop recovery
  states.
- Controls are tied to the active mailbox lease and expected provider turn.
  Lease recovery rejects uncertain in-flight controls instead of replaying
  them against a replacement turn.
- Status, terminal, voice, and router-card edits share per-turn serialization
  keys. Terminal completion supersedes queued status edits and removes the
  inline keyboard, preventing an old `Working` or `Stop` state from
  overwriting a final response.

### Agent worker exits are isolated and reconciled

The Reservations incident on July 27, 2026 exposed three interacting failure
paths. A manual rescue correctly closed one stale lease, then used the global
`retry agent` command. That requeued two unrelated dead turns from July 24 and
reset their attempt counters. One replay therefore reused
`agent-mailbox:42:retry-1` after status-card formatting had changed; the
outbox's strict idempotency check correctly rejected the changed payload. The
error escaped the agent worker, and the supervisor's original all-or-nothing
policy terminated every sibling worker. Two newly leased Reservations turns
were left owned by dead worker PIDs. Claude's provider CLI runs in its own
process group, so one provider survived as useful but untrackable orphaned
work, while the other turn had only a stale database lease.

The repair has four layers:

- Provider adapters report their process-group leader immediately after
  launch. The durable event log ties that PID to the exact mailbox lease and
  worker owner without a schema change.
- Each supervised child is now its own process-group leader. An unexpected
  child exit terminates the provider process groups recorded for that worker,
  releases only that worker's leases, and restarts only that child. Other
  active topics continue uninterrupted. Supervisor startup performs the same
  reconciliation for same-host lease owners proven to be gone.
- Manual agent retries preserve the monotonic attempt counter, so retry status
  and failure operations receive a fresh attempt namespace. The CLI requires
  either `retry agent --id MAILBOX_ID` or an explicit `retry agent --all`, and
  stopped agents are not resurrected by a bulk retry.
- Agent heartbeats extend the Stop callback beyond the renewed worker lease.
  If an old Stop callback is tapped while its mailbox is still queued or
  leased, callback consumption renews it instead of reporting a false expiry.
  Terminal recovery edits remove the keyboard normally.

The live repair left the working Postmortem provider untouched, cleared the
dead Watch Monday lease and the two unrelated replays, expired their callback
actions, and queued terminal Telegram edits. Three visible stale keyboards
were removed; the fourth target message was already absent in Telegram.

Verified on July 27, 2026 with 403 passing tests, including new coverage for
monotonic manual retry operation IDs, long-turn Stop renewal, consumption of an
expired-but-still-live Stop callback, exact worker/provider PID recording,
single-worker lease recovery, explicit agent retry scope, and supervised
process-group creation.

## One bot across private forum groups

Slam Paws is the single Telegram identity. The paired owner may add it as an
administrator to private forum groups without creating another BotFather token
or controller process. Administrator status matters: Telegram's default Group
Privacy hides ordinary topic text and voice from non-admin bots. The
transport accepts an update only when:

- it comes from the original paired user;
- it is in the paired private bot chat or a private forum supergroup topic
  without a public username; and
- every later callback still matches its stored chat, topic, and authorized
  user.

Messages from other group members, non-forum groups, public groups, channels,
and unrelated private chats are discarded before their content enters SQLite.
A first text or voice message in a new private forum normally produces one
owner/topic-bound **Authorize forum** button and does not reach Control. A
first text message that explicitly asks to set up or bind the forum and
includes a discoverable local path instead offers one combined
**Authorize and bind** confirmation. The callback revalidates the path and
atomically creates both the Control surface and forum workspace; there is no
resend between those steps. Consequential topic-agent creation remains lazy
and separately bounded. Multiple bot tokens are not required.

An authorized forum can then be bound conversationally to one existing local
workspace, including a non-Git notes tree. Control resolves the user-stated
path or an enrolled project, validates the workspace and optional working
directory, and presents a one-time **Bind forum workspace** confirmation. The
durable forum record stores the realpath-resolved boundary, optional exact Git
root, and Codex model/effort defaults. Repeating the same confirmation is
idempotent; silently rebinding an active forum to another directory is
rejected.

After a forum is bound, Telegram's topic-creation service message prompts the
owner to choose Codex or Claude, then a provider-specific model and effort.
Each model and effort menu starts with **Default**. Setup confirmations and
`/agent` status resolve a Default selection to the concrete value currently
inherited from the local Codex or Claude configuration, while retaining the
Default label. The final choice atomically creates one durable subject, one
topic route, and one managed worker without starting a provider session; the
first ordinary text or voice request starts that session. If the creation
service update was missed, `/agent` or the first ordinary request presents the
same chooser, and an already-sent request must be resent after setup. Later
messages reuse that subject and its persisted provider session; topic renames
update the user-facing subject label without changing its identity. The worker
inherits the forum's exact workspace boundary, working directory, and optional
Git metadata, plus the selected provider configuration. Existing managed agent
mailboxes provide receipts,
editable progress, provider-neutral text/voice reply-to-steer, Stop,
pause/resume, and explicit new-session controls—no new daemon or actor runtime
is introduced. Read-only commands such as `/status` do not create a subject,
and exact replies to earlier Control messages keep their durable Control route
for both text and voice even after the topic becomes a subject.

Live setup:

1. Create a private Telegram group and enable Topics.
2. Add Slam Paws and promote it to administrator so Group Privacy does not
   suppress ordinary text and voice.
3. In General, send `Set up this group for /absolute/workspace/path using
   Codex` (or `Claude`) and tap **Authorize and bind**. If the first message
   does not include an explicit setup request and path, use the existing
   authorize-then-bind flow instead.
4. Create a topic and use its automatic buttons to choose the provider, model,
   and effort. Then send an ordinary request to start the selected provider
   session; later requests continue it. Send `/status` in that topic to inspect
   or control its managed agent.

For clean removal, send `/teardown` in the managed topic and confirm its
Telegram card, or use `/removegroup` for the whole project group. Telegram's
Bot API emits no ordinary topic-deletion update and exposes no read-only topic
lookup. An earlier daily reconciler tried both a send-and-delete probe and a
rejected edit of each topic's root service message; in practice these calls
could still create notification or unread activity in Telegram clients. The
supervisor and CLI therefore perform no proactive topic-existence probes.
Deleting a topic directly in Telegram may leave harmless stale local routing
metadata and its provider-session pointer until a later explicit group
removal. This is an intentional tradeoff to keep inactive topics completely
quiet. The additive `last_probe_*` schema columns remain for compatibility and
for recording explicit missing-topic retirement details; no schema downgrade
is required.

Replies that legitimately remain with the main router (receipts, direct
responses, relayed continuation chunks, fallback deliveries) now carry bounded
reply context, for voice replies exactly as for text; voice status edits
display only the user's transcript, never the composed context. The durable router input embeds up to 1,000 characters of the
replied-to bot message between explicit delimiters, plus a provenance label
derived from the durable outbox operation that produced the message—never from
message content. Deictic follow-ups such as “why did that happen?” therefore
reach the router with trustworthy context. Quoted text is explicitly marked as
data, delimiter spoofing inside the quote is stripped, stored filesystem paths
and secrets are never included, and controller validations that require a
value to appear explicitly in the user's request ignore the quoted context
entirely—including when a clarification button resumes the original request.

Quoted context is additionally fenced by a deterministic dispatch guard: on a
reply-context turn, `send_to_agent` executes directly only when the
user-authored reply itself names the destination by canonical slug, display
name, or durable alias. Otherwise the controller converts the model's
selection into a one-time authorized confirmation question (`Yes, send it` /
`No, cancel`) instead of dispatching, so instructions hidden in quoted bot
text can never reach a project agent without an explicit user action.
Consequential tools keep their existing controller-enforced confirmations.

## Conversational Control agent

The main Control chat is no longer a one-shot intent classifier. Each turn is
a bounded, durable multi-step investigation:

- Control can call two read-only discovery tools — `find_directory` and
  `inspect_directory` — as many as six times per turn before committing to
  exactly one terminal outcome. Discovery is confined to the configured
  discovery roots (`discovery_roots` in the bridge config, defaulting to your
  home directory), skips hidden directories, follows symlinks only inside the
  roots, and reports Git-root status and subdirectories with hard result
  caps. Completed steps persist on the turn, so a crash-recovery retry
  resumes from recorded history, and step/time/path bounds end a runaway
  investigation with a precise message.
- Every discovered directory receives a controller-issued opaque ref ID.
  A creation proposal may identify its workspace root and working directory
  only by those refs or by text you yourself wrote; a model-invented path or
  forged ref fails closed, and confirmation payloads carry full
  `{value, source, derived_from}` provenance.
- Managed agents attach to an arbitrary existing workspace directory; Git is
  optional metadata, not an enrollment requirement. The agent runs
  (structured turns and tmux console alike) in a working directory that must
  stay inside the confirmed workspace through symlink-resolved containment
  checks at proposal, confirmation, and every launch. A notes directory such
  as `~/life` is therefore a valid workspace. If the workspace itself is a Git
  root, branch and cleanliness metadata remain available without widening the
  authorized boundary to a containing parent repository.
- Mutations stay confirmation-gated behind authorized one-time buttons, now
  including agent model/effort configuration changes. So a request like
  “add a project called Lovely, the Peter app subdirectory of the lovely
  repo in software inside my user directory” resolves the repository and
  `peter-app` working directory by discovery and produces a validated,
  confirmation-backed proposal — without requiring you to type absolute
  paths. Schema v15 additionally records project-topic creation and topic
  renaming as durable mutation sagas. A compare-and-set claim gives exactly
  one concurrent confirmation permission to cross the Telegram API boundary;
  durable external results resume local application after a crash, while an
  ambiguous lost API result enters explicit reconciliation instead of
  repeating a possibly successful Telegram mutation.
- Every Control-chat turn identifies its speaker: `🎛 Control` for the
  Control agent, `🎛 Control → Project` on dispatch handoffs, and the
  project's name on relayed or reply-continued agent responses. The old
  “Router preview / Would inspect…” fallbacks are gone; responses state
  exactly what was done or found, and topics still bound to the controller
  converse with Control directly.

## Durable inbound attachments

Authorized Telegram photos and arbitrary documents up to 20 MB are valid
agent input. The inbox handler selects Telegram's largest photo rendition or
accepts any document regardless of MIME type, downloads it
through the token-isolating bridge, and atomically publishes it at a private
mode-0600 path under the database sibling `attachments/inbox-<job-id>/`
directory. The job ID and Telegram `file_unique_id` make the path stable across
inbox retries, and incomplete `.part` files are removed before a retry.

The normalized prompt contains the absolute attachment path and optional
Telegram caption, then follows the same durable routing, reply continuation,
and active-turn steering paths as text. This is deliberately provider-neutral:
Codex and Claude receive ordinary text pointing to a local file they can
inspect with their built-in filesystem/image tools. The full Telegram update
was already persisted before the download, so this feature requires no schema
migration.

Before making Telegram's `getFile` request or downloading any bytes, the inbox
handler queues the eventual router or agent turn receipt with
`📎 Attachment received. Downloading securely…`. Routing later reuses that
operation ID and card instead of sending a second message, so the independent
sender can acknowledge a slow attachment immediately and the same Telegram
message becomes the normal progress and response card.

Verified with unit coverage for Telegram rendition selection, arbitrary
documents and safe filename retention, deterministic private persistence,
retry reuse, acknowledgement-before-download ordering, prompt construction,
single-receipt reuse, and the focused attachment suite.

## Fewer steps to a working group

Setting up **Meet Without Fear** on July 25, 2026 took eleven Control messages
and seven taps before any work ran, and asked the owner to send the same request
twice. The durable record of that setup drove four changes.

**A new group is asked for its folder instead of waiting to be told.** The
authorize card and the post-authorize confirmation both end with the same
question (`WORKSPACE_QUESTION` in `on_message.py`), because the workspace is the
one thing the controller cannot infer. The card only asks it when the forum is
still unbound; a re-authorized bound forum keeps the old "send your request
again" wording.

**A message in an authorized, unbound forum is framed as that answer.**
`compose_forum_setup_input` prefixes a controller-authored note saying the owner
was just asked which folder to use, and that the message below answers it. The
note never contains a path, and it is separated by the same marker convention as
reply context, so `extract_user_request` still returns only the user's own
words — path, alias, model, and effort containment checks are unchanged. Unlike
quoted bot text, this framing is trusted controller output, so
`has_reply_context` explicitly reports `False` for it and the reply-context
dispatch guard does not misfire. A bare description such as `the meet without
fear repo in Software` therefore reaches Control as a bind request, and
discovery resolves it to a ref before the usual confirmation.

**A topic starts with its group's provider in one tap.** `bind_forum_workspace`
already records the provider and any model/effort defaults, and
`ensure_forum_subject` already inherits them, so asking provider → model →
effort again re-asked a question the binding had answered. The card now states
the inherited configuration and offers **▶️ Start \<provider\>**, with
**Choose a different agent…** opening the previous three menus for a topic that
should differ from its group. The start action re-reads the forum record at
confirmation time rather than trusting its stored payload, so a stored button
can never widen the provider it was issued against. `bind_forum_workspace` also
accepts `claude` now; restricting it to Codex made the recorded default
misleading for a Claude group.

**An interrupted request is held, not discarded.** Setup carries the pending
text (bounded at 4,000 characters) through the start, customize, provider,
model, and effort payloads, and enqueues it to the new agent's mailbox as the
topic's first turn once the subject exists. Voice notes are transcribed before
the setup card appears so the transcript can be carried the same way — a few
seconds of transcription is cheaper than asking someone to re-record. An
attachment's generated prompt carries identically, so an image sent into a fresh
topic also survives setup.

Verified with the reworked topic-creation integration test (default card, the
customize path, and per-topic Claude/sonnet/high still landing on the agent),
a new one-tap test asserting the held request becomes the first mailbox item and
that no setup buttons stay active, a new framing test asserting the router input
starts with the controller note while `extract_user_request` returns only the
owner's sentence, the full 331-test suite, and the offline router eval gate at
14/14.

## Direct tmux access from a detached worker topic

When a user messages a report-only topic, the fresh handler reads the worker's
stored tmux session name and adds the exact `tmux attach-session` command to its
reply as Telegram code. The same shell-quoted command is printed by
`worker-start`. The reply also points to the main agent topic when available.

The inbound integration test verifies the rendered command in the outbox, the
main topic link, and the absence of a router turn. An isolated tmux server with
two similarly named sessions verified that the command attaches to the exact
target. The reply uses the existing outbox send path and needs no restart.

## Reboot recovery for detached workers

Schemas v22–23 turn a detached worker into a durable logical session rather than
equating it with its tmux process. The worker row now stores the exact provider
session ID, provider configuration, working directory, durable recovery-file
path, recovery prompt, generation, handshake state, timestamps, and last
failure. Claude sessions receive a harness-assigned UUID at launch. Codex
sessions choose their own ID, so startup snapshots the exact-directory session
set and persists the one new ID before `worker-start` succeeds.

Every worker receives a private
`<database directory>/detached-workers/<name>/RECOVERY.md` and a standing
provider prompt before its task brief. The prompt requires the worker to keep
that file sufficient to restore active goals, provider-native wakeups and
scheduled tasks, background agents, monitors, processes, durable identifiers,
verification steps, and idempotency constraints. It explicitly preserves the
provider's native scheduling and teamwork mechanisms; Telegram Control does not
become a task scheduler.

The supervised `maintain-workers` loop compares durable intent with exact tmux
existence. An intended-running worker whose tmux session vanished is resumed
with the provider adapter's ordinary persisted-session command. The injected
recovery turn tells the same conversation to read its recovery inventory,
reconcile current external state, reactivate its own native background work,
and call a generation-bound success or failure command. Recovery remains
`starting` until that explicit confirmation. Started, verified, failed,
timed-out, missing-session, and exhausted-retry messages are written through
the durable outbox and serialized per worker. Attempts back off, time out after
30 minutes without confirmation, and stop automatically after three failed
launches while preserving the session record for manual repair.

Existing pre-v22 workers can be attached to a known exact-directory provider
conversation with `worker-adopt-session`; ordinary new workers persist the ID
automatically. `worker-status` exposes whether the session ID and recovery file
are present, the handshake state, and the last recovery error. `worker-stop`
removes the exact harness-owned `RECOVERY.md` along with the worker row, but
will not recursively delete unexpected companion files; the report topic still
follows the existing explicit `--delete-topic` choice.

The live controller opened schema v22 during the mixed-version development
window before `recovery_file_path` had landed in that migration. Schema v23 is
a conditional additive repair: it inspects `detached_workers`, adds only the
missing column, and is a no-op for clean v22 databases that already have it.
This exact partial-v22 shape has a migration regression test.

Verified with store tests for recovery metadata and stale-generation rejection,
provider launch tests for Claude's preassigned session identity, recovery-file
contract and teardown tests, and lifecycle tests covering exact-session
relaunch, explicit agent confirmation, durable success/start reporting, brief
submission ordering, and safe refusal when no session ID exists. The final full
suite passed at 345 tests and the offline router gate passed at 14/14.

Live activation adopted the existing reservations `release-monitor` Claude
conversation, created its durable recovery directory, and had the worker write
and reread a 250-plus-line inventory covering its two native wakeups, independent
backstop, runbook and analyzer copies, completed side effects, time-dependent
recovery rules, and verification criteria. The original tmux session was then
killed while its independent backstop remained alive. One reconciliation cycle
resumed the exact Claude session and delivered the recovery prompt. Claude read
the inventory, found both original wakeup IDs still present, avoided duplicates,
verified scheduler liveness with a disposable native wakeup, checked the
backstop, Git, production revision, and artifacts, updated the inventory with
what the test proved, and invoked the generation-1 success handshake. SQLite
ended at `recovery_state=succeeded`, `observed_state=running`, and retry count
zero; both the started and verified-success outbox messages reached `sent`.

### The contract is a launch prompt, not a per-brief header

`worker-brief` used to prepend the entire recovery contract to every brief it
delivered, including relays of the owner's follow-up instructions. Reading the
`journey-story` transcript showed what that cost over a seven-hour run: seven of
its thirty-seven messages carried the full block, and each one closed with "Wait
for the task brief after applying this contract" sitting directly above the
brief it was telling the worker to wait for. The same transcript ruled out the
worse failure mode — the repeats did not make the worker re-read `RECOVERY.md`,
which it opened three times all night.

The token cost was never the point; roughly 290 tokens a repeat is noise in a
200k window, and none of it deduplicates, since each copy extends the
conversation prefix and is billed once at full input price before becoming a
cache read. The cost was salience. Repetition is how a model decides what
matters, so restating the bookkeeping contract seven times weighted it against
the actual work.

`create_worker` still appends the full contract to the launch command, so every
brief that reaches `worker_brief_command` is necessarily after it. Briefs now
carry `recovery_file_reminder` instead: two lines naming the worker and its
recovery-file path, ending by pointing at the instruction below rather than
asking the worker to wait for it. Verified with the 29 detached-worker tests.

### Then the premise turned out to be wrong

The contract existed to answer a question nobody had tested: what does a resumed
worker come back knowing? The assumption was "nothing" — hence an inventory the
worker hand-maintained so it could rebuild itself from notes.

A direct experiment says otherwise. A throwaway Claude session was launched with
a fixed `--session-id`, told to schedule a recurring job, and killed at the tmux
level. Resuming that session ID and calling `CronList` returned the job, and the
raw transcript confirms the call was made by the new process rather than
summarized out of replayed history. A fresh session in the same directory
returned nothing, ruling out a global scheduler. `CronCreate`'s own description
("dies when Claude exits") describes process exit — accurate for `--print`
turns, wrong for a resumed interactive session.

So the inventory was a hand-kept copy of state the harness already restores, and
maintaining it was the expensive half of the design: `journey-story` grew a
14.7 KB `RECOVERY.md` rewritten by shell heredoc roughly twenty times a session,
an order of magnitude more context than the contract repeats ever cost.

`recovery_file_contract` and `recovery_file_reminder` are therefore gone.
`launch_preamble` tells a worker only that it is detached and should keep using
its native scheduling, wakeup, loop, and background features; briefs are
delivered verbatim; and `DEFAULT_RECOVERY_PROMPT` asks the resumed worker to
check its scheduled work is still active, recreate what is missing, and confirm.

The durable-store plumbing is deliberately untouched — `recovery_file_path`,
generations, and the confirm/fail handshake all stay. Removing them means a
schema migration on a live system for no behavioral gain, so the columns simply
go quiet and `RECOVERY.md` is created but never mentioned to the worker.

### Delivering a brief is verified, not assumed

`send_brief` sends the text and the Enter as separate `send-keys` calls, because
combining them swallows the Enter and parks the whole brief in the composer. It
turns out separating them is necessary but not sufficient: interactive providers
process bracketed paste asynchronously, so an Enter can arrive before the paste
is submit-ready and be lost the same way. The old code slept 0.2 s and returned,
printing "Brief delivered" whether or not anything had been.

It now checks. `pane_text` captures the pane and `_still_in_composer` looks for a
prompt line (`❯` or `>`) whose typed text matches the opening of the brief —
comparing on whatever both actually have, since a long brief wraps and the
prompt line holds only its start, with an eight-character floor so a short
unrelated line cannot match by accident. While the brief is still sitting there,
another bare Enter goes out, up to four times; if it never clears, `send_brief`
raises instead of claiming a delivery that did not happen.

The same trap catches agents steering a pane by hand, so the skill now
documents the send / Enter / verify sequence and `C-u` for clearing a stale
composer.

### Recovery needs no agent

A longer experiment removed the remaining reason to prompt on recovery. A worker
was launched, given a cron job writing a timestamp every two minutes and a
`/loop` writing another every three, and left alone for six minutes: four cron
lines, three loop lines, all on schedule. Killing its tmux session froze both
files for four minutes — the control that distinguishes recovery working from
something else doing the writing. Resuming the session ID **with no prompt at
all** restarted both within seconds, and they kept firing correctly for another
seven minutes. `ps` confirmed the original process was gone and the resumed one
was doing the work. The loop is the sharper case: Claude Code prints "Runs until
you close this session" when one starts, and it came back anyway.

So `recover_worker` now calls `resume_command_for(worker)` with no prompt,
checks the tmux session came up, calls `complete_detached_worker_recovery`, and
posts one message. It returns `"recovered"` instead of `"started"`; there is no
`awaiting_confirmation` phase in the normal path and nothing waits on
`RECOVERY_CONFIRM_TIMEOUT_SECONDS`. Dropping the prompt is also marginally
*better* than keeping it: scheduled jobs fire only while the session is idle, so
asking the worker to narrate its own recovery briefly delays what recovery is
for.

`_recovery_prompt` is deleted. `DEFAULT_RECOVERY_PROMPT`, the `recovery_prompt`
column, and the `worker-recovery-confirm` / `worker-recovery-fail` commands stay
in place but dormant, as does the `recovery_state == "recovering"` branch, which
is now reachable only if a process dies between starting and being checked.

Two limits worth stating. This was verified for scheduled jobs and `/loop`, not
for background subagents or monitors — those are child processes rather than
schedule entries, and a replayed transcript can describe them but cannot re-run
them. And a process check is a weaker signal than an agent's confirmation about
*what* was restored, though a confused agent could always confirm success just
as easily as a healthy one, so little was actually given up.

## File handoffs for detached worker briefs

`worker-brief <name> --file <path>` copies the UTF-8 brief byte for byte to a
private, uniquely named Markdown file in the worker's managed state directory.
The provider composer receives only a short instruction with the absolute
path. The copy survives the parent turn, a failed send, and a worker restart.
Worker teardown removes managed copies and preserves other files.

The sender serializes deliveries per worker and pins the launch pane before
sending any keys. It waits for an empty Codex or Claude composer, types the
reference literally, and submits only after seeing the exact reference in the
composer. It retries Enter a bounded number of times while that same draft is
still visible. Success requires the unique reference in the provider's
submitted messages above the composer. An unconfirmed send exits with an error
and the handoff path so the caller can inspect the pane before retrying.

Verified with regression tests for wrapped Codex drafts, Claude submit retries,
an occupied composer, a vanished draft, and teardown. Isolated tmux sessions
running Codex and Claude each received and acted on a multi-line file handoff.

## Startup-dialog unwedging and the running-worker cap

Two failure modes surfaced together on August 28, 2026, after the machine had
been up for two weeks following its August 14 reboot.

First, a resumed provider CLI can stall on an interactive startup dialog
instead of reaching its composer: Claude offers "Resume from summary
(recommended)" before opening a large session, and Codex offers to update
itself. Recovery declares success the moment the tmux session is up, so the
worker *looked* recovered while doing nothing. Nine workers sat at these
dialogs from the reboot until they were found — each one pinning a full
provider process, which is what drove the machine to 28 GB of swap, starved
disk I/O, and produced the "database is locked" convoy that stalled inbox
turns.

`answer_startup_dialog` in `detached_worker.py` now recognises the known
dialogs by pane text and answers them: Enter for Claude's resume dialog (the
recommended option is already highlighted), Down + Enter for Codex's update
offer (landing on "Skip" rather than running an npm install inside a worker).
`recover_worker` calls it on every maintenance pass over a live session, so a
dialog that renders after recovery completes is still caught on the next
cycle, and a one-line report is posted to the worker's topic when one is
dismissed. The dialog table is additive — an unrecognised pane is left alone.

Second, nothing ever reaped a worker whose task had finished: workers whose
final report had been delivered stayed `intended_state = running`
indefinitely, and reboot recovery faithfully resurrected all of them.
`create_worker` now refuses to create a new worker while `MAX_RUNNING_WORKERS`
(16) are already intended running, and the error names the running workers and
`worker-stop` so the caller can clean up. `worker-status` also reports
`created_at` and `age_days` per worker so staleness is visible at a glance.

Verified with the detached-worker suite (39 tests, including the new dialog,
recover-path, and cap tests) and the full 435-test run. The cap and
`worker-status` fields are handler-side and live immediately; the dialog
answering runs inside `maintain-workers`, so it takes effect at the next
supervisor restart.

Agents could send text, voice, group icons, detached workers, and teardown
cards, but they could not ask a question with choices — only Control could,
through `ask_user`. The `telegram-ask-owner` skill closes that gap with
`agent_telegram.py ask --key <key> --option <label> …`, question on standard
input.

A managed turn is one-shot, so the answer cannot return to the process that
asked. `enqueue_agent_choice_prompt` therefore mirrors the router's
clarification behavior: it validates the live mailbox lease, requires the
agent's own topic, resolves the authorized user from the originating inbox job,
and creates one opaque one-time callback action per option, all inside one
transaction with the outbox message that carries the keyboard. Tapping an option
expires its siblings and queues a **new turn for the same agent** containing the
question and the chosen label, with the ordinary `📨 Queued` receipt. Options are
bounded at 2–5 distinct plain-text labels of at most 64 characters, the question
at 1,000; the callback data still carries only a token.

The skill instructs agents to ask and then finish the current turn rather than
waiting, because nothing will arrive before the process is torn down.

Verified with a new test that runs the helper against a leased turn, asserts the
queued keyboard and one-time owner-bound actions, taps the second option through
`handle_callback`, and asserts the answering mailbox turn plus the expired
sibling. Full suite green at 333 tests.

## One tap to add the bot to a new group

Standing up a project group meant five manual steps: create the group, enable
Topics, add the bot, promote it to administrator, then create a topic. Telegram's
Bot API can remove exactly one of them — a bot cannot create a group, add
itself, promote itself, or toggle forum mode, and no method exists for any of
that. Only a user-account (MTProto) client could, which was considered and
deliberately not built: it would add the project's first third-party dependency
and a stored session equivalent to full account access.

What is possible is collapsing *add* and *promote* into one confirmation.
`/newgroup` replies with a card whose inline URL button is
`https://t.me/<bot>?startgroup=true&admin=change_info+delete_messages+manage_topics`,
built by `bridge.group_setup_link` from the paired `bot_username`. Telegram then
adds the bot to the chosen group and asks the owner to grant those three rights
in the same step. The rights are the ones actually used: admin status at all is
what defeats Group Privacy, `change_info` sets the group icon,
`delete_messages` retires progress cards, and `manage_topics` creates and
deletes managed and worker topics. An unusable or missing username fails closed
rather than producing a broken link.

Telegram delivers `/start <payload>` into the group once the link finishes
adding the bot. That is an arrival rather than a request, so `/start` in a
supergroup only ever runs the authorization prompt — which now also asks which
folder the group works in — and is never routed to Control as work. The card is
explicit that creating the group and enabling Topics remain manual.

The handler also stopped re-reading `config.json` to name the bot: the worker
passes `TELEGRAM_BOT_USERNAME` in the handler environment, with the config as a
fallback, so user-facing copy and the link share one source of truth. Control's
prompt now states that a bot cannot create a group and that the owner should be
pointed at `/newgroup`, so a request for a separate group is no longer answered
with a private-chat topic.

Verified with unit coverage for the link's exact rights and its fail-closed
paths, and an integration test asserting `/newgroup` queues the URL button
without creating a router turn while `/start true` in an unauthorized forum
produces the authorize-and-folder prompt and no router work. Full suite green at
336 tests; offline router eval 14/14.

## Every topic opens with one intro message

Telegram pins nothing on its own, and the controller never pinned anything
either — the only pin in the whole durable record was made by hand from the
owner's account, which is why topics looked inconsistent. A topic's commands
were reachable only by scrolling back to whichever message last mentioned
`/help`.

Each topic now opens with one intro that states the agent, model, effort, and
context, and lists the commands. It replaces the previous confirmation rather
than adding a message, and it is sent on both setup paths — the one-tap start and
the per-topic customize chain — including when a carried request runs
immediately, where it says so instead of asking for a first message.

That message was briefly pinned as well, and the pinning was then removed: the
registered command menu (below) makes every command reachable from the compose
field in every chat and topic, which is what pinning was for. `pinChatMessage`,
`unpinAllForumTopicMessages`, the `pin_messages` right in the `/newgroup` link,
and the sender's pin-specific failure handling are all gone. What remains of the
mechanism is the part that earns its keep: the intro carries a `topic_intro`
card, and the outbox completion transaction records the message ID Telegram
assigned so later turns can edit that same message in place.

Verified with an integration test that drives topic creation through the one-tap
start, asserts the intro lists the commands and carries the record card, drains
the outbox, and asserts that no pin or unpin call is queued while the
acknowledged message ID is stored on the subject.

### What the first live rollout broke

The first topic to reach this code (**Prompt improvements**, July 26, 2026)
exposed a mixed-version fault, not a pinning fault. The sender still held code
from before the commit, claimed the intro row, delivered it to Telegram, then
could not interpret its unfamiliar `topic_intro` card kind and raised
`Outbox surface card metadata is invalid.` The child exited, the supervisor
restarted the whole controller two seconds after the intro was queued, and the
orphaned lease held the row until it expired ten minutes later — at which point
the new sender redelivered the intro (so that topic has two copies of it) and
pinned it — the one pin this feature ever performed, since removed.

`complete_outbox` now treats an unrecognized card `kind` as "no follow-up work I
know about": it records the delivery and returns, instead of raising. Known kinds
with malformed fields still fail closed. A regression test completes a row
carrying an invented kind and asserts the row reaches `sent`.

The same rollout also proved that editing `on_message.py` is a live deploy: a
mid-refactor save left the file unparseable and three turns died with
`IndentationError` before the next save. Both hazards are now recorded in
`CLAUDE.md`.

### A command menu, which replaced pinning entirely

Telegram has a native affordance that is simply better: `setMyCommands` puts
every command in the compose field's menu, in every chat and topic, with no pin,
no scrolling, and no admin right. `telegram_help.COMMANDS` is now the single
source of truth — the `/help` home page is rendered from it — and
`telegram_control.py sync-commands` publishes it. `install` runs it too, warning
rather than failing if the network call does not land. A test asserts the
registered list matches the help copy and Telegram's name and description limits.
Registered live and confirmed with `getMyCommands` on July 26, 2026.

### The intro header is live, not a snapshot

A message that states a model, an effort, and a context measurement is only
useful if those stay true, so the intro is edited in place rather than left as a
record of the moment a topic was created.

`topic_intro_text` in `durable_store.py` is the single renderer for that message
— provider, model, effort, the current session's context snapshot (or "no turn
completed yet"), a paused marker when the agent is paused, and the command list —
so the message a topic is created with and every later refresh cannot drift.
`record_topic_intro_message` stores the intro message's ID in the forum
subject's existing `memory_json`, which deliberately avoids a migration:
`surface_cards.card_type` is constrained by `CHECK (card_type IN ('status'))`, and
a schema bump is exactly what breaks daemons still running older code.

`enqueue_topic_intro_refresh` re-renders, compares a hash of the text against the
stored `intro_revision`, and enqueues an `editMessageText` only when something
actually changed — a quiet turn costs no Telegram call and never provokes
"message is not modified". Refreshes carry their own `topic-intro:<chat>:<topic>`
serialization key so they never queue behind, or ahead of, a live turn card. It
runs in the same transaction that records a completed turn's usage, and on
model/effort reconfiguration, pause, resume, and new-session reset.

The refresh edit carries no `card_json` on purpose. An older sender interprets
`topic_intro` cards strictly enough to reject a non-`sendMessage` method, so a
carded edit would have crashed the very daemons this rollout has to survive.

Verified with a test that leases a real forum-subject turn, completes it with
provider-reported context, and asserts the queued edit targets the intro message
ID, reports `41% used · 82,500 / 200,000 tokens`, keeps the commands, uses the
intro serialization key, and enqueues nothing at all on a second unchanged
refresh. Full suite green at 350 tests.

Until the daemons restart, a new topic still gets its intro but no refreshes:
recording the message ID and queueing edits both live in worker code that the
running processes predate.

## The surface is the label

Every agent-authored message repeated the topic's own name — `📨 Queued for
Prompt improvements`, `🎙️ Prompt improvements is transcribing…`, and the name
above each answer — while Telegram already shows that name at the top of the
screen. The label is now conditional on where the message lands.

`agent_surface_header(agent_id, chat_id, message_thread_id)` returns an empty
string when those coordinates are the agent's own bound surface, and the durable
project name otherwise; `label_text` joins a header to a body, or returns the
body untouched when there is none. `agent_card_header(mailbox_id, agent_id)`
answers the same question for a turn card by resolving where that card actually
lives, which matters because a turn dispatched from the root Control chat keeps
its card there.

So inside a topic the messages are now `📨 Queued`, `🎙️ Transcribing…`,
`🧠 Codex is working…`, `⏹ Cancelled.`, and bare answers. In the root Control
chat — relayed answers, dispatch previews, replies continued from there, and the
fallback resend — the project name is retained, because there it is the only
thing identifying who is speaking. `labeled_agent_chunks` takes optional
delivery coordinates for exactly this reason: the same response is labeled when
relayed and unlabeled in its own topic. `agent_voice_status_text` treats an empty
speaker as "no speaker line" rather than defaulting to `Agent`.

Verified by updating every affected assertion in both directions — the in-topic
receipts, transcribing notices, working cards, voice status, scoped skill
updates, and final answers lost their labels, while the two root-chat cases kept
theirs, which is what proves the discriminator works rather than a blanket
removal. Full suite green at 350 tests.

## Pinning removed, command menu kept

Once the command menu was registered, pinning had no job left: typing `/` shows
every command in any chat or topic, which is what the pin was reaching for. So it
was taken out rather than maintained — `pinChatMessage`,
`unpinAllForumTopicMessages`, the `pin_messages` right in the `/newgroup` link,
the sender's pin-specific failure classification and its `outbox_pin_skipped`
event, and the test that covered a rights failure.

The `topic_intro` card survives with mode `record`: it exists only so the outbox
completion transaction can store the message ID Telegram assigned, which is what
lets later turns edit the topic's opening message in place. Its integration test
now asserts the opposite of what it once did — that no pin or unpin call is
queued, and that the acknowledged ID lands on the subject.

The lesson worth keeping is in `CLAUDE.md`: `telegram_help.COMMANDS` is the one
source of truth for the menu and the `/help` page, and adding a command means
updating that tuple, handling it, and running `sync-commands` — because the menu
is published, not derived, so an unregistered command is effectively hidden.

Full suite green at 349 tests.

### Restarts are queued, not timed

Applying worker-side code meant a choice between aborting live turns and
babysitting a retry loop: `restart-if-idle` refuses while anything is leased, and
the turn asking for the restart is itself a leased row, so it can never succeed
from inside that turn. On July 26, 2026 the only way through was a detached tmux
watcher polling every fifteen seconds; it worked — the restart landed on attempt
four, once the asking turn had replied — but nothing about it belonged in a
durable system.

`request-restart` writes the intention into `controller_state` instead. The
supervisor checks every five seconds and applies it by exiting, which launchd's
`KeepAlive` turns into a full reload onto current code. `claim_idle_restart`
takes and clears the request in one transaction, and only while
`leased_work_counts()` is empty across the inbox, router, agent, and outbox
queues — so a turn beginning a moment later is never caught by a restart that had
already decided the system was quiet, and a relaunched supervisor cannot loop on
a request it already consumed. Claims are recorded as
`controller_restart_claimed` events, and `status` reports a pending request
alongside whatever is currently blocking it.

The asking turn no longer has to wait, watch, or hand the job to tmux: it queues
and finishes, and its own completion is what unblocks the restart.

Verified with a test that queues a restart while a turn holds a lease, asserts it
cannot be claimed, drains the turn and its outbox, then asserts a single claim
succeeds, clears the request, records one event, and cannot be claimed twice.
Full suite green at 351 tests.

### Menu taps in a group carry the bot's username

Registering the menu exposed a second bug immediately: in a group, tapping a
command inserts `/agent@yourbot`, because a group can hold several bots and
Telegram disambiguates. Every command comparison in the handler was against the
bare string, so a tapped command missed all of them, fell through to
`route_user_input`, and the agent answered a message that was meant for the
controller. In the private bot chat there is no suffix, which is why this only
showed up once the menu existed.

`addressed_command(text)` now strips a trailing `@<bot_username>` from the first
token — case-insensitively, preserving arguments, so `/agent@bot create foo`
becomes `/agent create foo` — and the whole dispatch chain matches on its result.
A command addressed to a *different* bot is returned untouched, so it is not
claimed as ours. The bot's own username comes from `TELEGRAM_BOT_USERNAME` in the
handler environment, with `config.json` as the fallback.

Verified with an integration test that sends `/projects@example_bot` into a group
topic and asserts the catalog reply with no router turn, then sends
`/projects@someone_else` and asserts it is routed as ordinary text instead.
Because `on_message.py` is re-read per turn, this fix was live without a restart.

Handling it correctly still left the suffix on screen, which is Telegram's client
writing into the input field — no Bot API call influences that, and
`setMyCommands` has no flag for it. The one real lever is BotFather's Group
Privacy setting: `getMe` reports `can_read_all_group_messages: false`, meaning
privacy mode is on, so a bare `/status` would not be delivered to this bot in a
group and the client addresses it explicitly to compensate. Turning Group Privacy
off is the owner's call in BotFather; nothing here changes behavior when it does,
because promoting the bot to administrator already gives it the same visibility
and the transport still discards every message that is not from the paired owner.

Independently of that setting, `remove_addressed_command_message` deletes the
command message once the command has been handled, but only when the text
actually carried the mention — a command the owner typed reads cleanly and is
left in place. The reply is what conveys the outcome, so the disposable half is
the request. Its test asserts the tapped form queues exactly one `deleteMessage`
for that message and the typed form queues none. Full suite green at 351 tests.

## Stage 0 legacy bridge commands

The original non-durable bridge remains in `telegram_bridge.py` and is still
useful for isolating the transport from the controller. Do not run it at the
same time as the durable collector: Telegram permits only one long poller per
bot.

The commands in this section are historical diagnostics and rollback tools,
not the supported live-update procedure. Current installations should use
`telegram_control.py bootstrap` for first installation and the queued
`request-restart` workflow for worker reloads.

Computer to phone:

```sh
./telegram_bridge.py send "Hello from my Mac"
```

Phone to computer, foreground:

```sh
./telegram_bridge.py listen
```

Send the bot either text or a Telegram voice note. Text is acknowledged by the
Mac-side handler. Voice is downloaded into a private temporary directory,
converted to 16 kHz WAV, transcribed locally, returned as text, and deleted.

Install or update the Stage 0 per-user LaunchAgent, inspect it, or remove only
the listener while retaining pairing and the Keychain token:

```sh
./telegram_bridge.py install --handler ./on_message.py
./telegram_bridge.py status
./telegram_bridge.py uninstall
```

The legacy `telegram-bridge` names remain in the runtime paths so the working
pairing and Keychain entry continue to work. A later migration will rename
runtime components only if it can do so without losing queued messages.

Prerequisites, first-time setup, runtime state locations, the test command, and
the security boundary are documented in [../README.md](../README.md).

## Direct mode is the default

The conversational Control agent is no longer part of the required request
path. Built-in settings disable it by default, and the supervisor omits
`work-router` unless `telegram_control.control_agent.enabled` is explicitly
true. The router schema, worker, and confirmation machinery remain available
for installations that still want natural-language discovery and delegation.

The paired private bot chat is now a deterministic setup and administration
home in direct mode. It exposes commands but does not turn arbitrary text,
voice, or attachments into Codex router work. An authorized group that still
needs a workspace accepts `/bind <exact-path>` or an exact path as its next
message. The handler resolves symlinks, enforces configured discovery roots,
validates the workspace, detects installed Claude and Codex CLIs, and presents
only locally available providers in a one-time confirmation card. A descriptive
folder answer continues to use the old discovery router only when Control is
opted in.

Once a group is bound, its provider choice is sufficient authorization to
create topic agents. New Telegram topics now inherit the group default
automatically; their first ordinary message creates the durable subject and is
queued directly as the first agent turn. The former per-topic confirmation card
is available through `telegram_control.topics.confirm_agent`, while `/agent`
continues to expose provider, model, effort, permission, and session changes at
any time.

Provider discovery is shared by setup and adapters, so Claude and Codex are
reported independently instead of constructing the wrong adapter to discover a
missing binary. Non-secret Telegram Control settings are passed from the
worker's already-loaded config into each fresh handler process, avoiding
per-turn configuration drift.

Verified with direct-mode tests covering the private admin home, exact-path
binding with Claude and no router mailbox, provider capability discovery,
automatic first-message startup, opt-in topic confirmation, and the complete
legacy Control path when explicitly enabled. The 174 durable-store and
integration tests pass after both modes were separated.

## Readiness is capability-based

`doctor` now defines one core: local macOS, Python 3.9 or newer, a valid paired
handler and Keychain token, a healthy SQLite store, and at least one runnable
Claude Code or Codex CLI. It reports the two providers separately and rejects a
configured default that is not installed. Enabling the optional conversational
Control agent adds Codex to the core requirements because that legacy router is
still a Codex agent.

Handy, its Parakeet model, ffmpeg, edge-tts, and tmux are reported as optional
capabilities. Missing voice input, spoken-reply, console, or detached-worker
support no longer makes a text-only installation look broken. The report also
states the authentication boundary precisely: it verifies that a provider CLI
runs, while the provider's own terminal login remains the source of truth.

After Telegram pairing, `telegram_control.py bootstrap` runs the readiness
check, installs the durable controller and shared skills, publishes the command
menu, and prints live status. It is the single installation entry point for a
person or coding agent; the lower-level `init`, `doctor`, `install`, and
`install-skills` commands remain independently useful.

Verified with readiness tests for a Claude-only text installation, the
Control-without-Codex rejection, executable version reporting, and bootstrap
ordering.

## Customization is layered, scoped, and subordinate to safety

Behavior settings now resolve in a fixed order: built-in defaults, the
per-install `telegram_control` object in private `config.json`, shared
`.telegram-control.json` workspace settings, then the ignored
`.telegram-control.local.json` personal workspace override. Unknown keys,
invalid enum values, conflicting inline/file prompts, oversized prompts, and
relative prompt files that escape their workspace all fail with a specific
configuration error. `telegram_control.py config show --effective
--workspace <path>` prints the merged result and every participating path.

The customizable prompt surface has two intentionally separate fields:
`preamble` supplies standing user or project context and `response_style`
describes how the agent should communicate. Each can instead name a Markdown
file. These sections are appended after the non-replaceable Telegram Control
turn contract; they cannot delete or replace its lifecycle, capability, or
background-work safety instructions. Both the Claude system-prompt adapter and
Codex developer-instruction adapter receive the same effective guidance.

`presentation.status_style` controls the durable topic header. `compact` keeps
only the topic, provider/model/effort, context, and immediate state;
`standard` preserves the normal command-oriented header; `detailed` adds the
workspace, permission mode, provider-session state, and lifecycle. Rendering
reads the same install and workspace layers, so a personal local override
changes one person's installation without changing repository defaults.

Verified with configuration precedence and validation tests, contained
Markdown prompt-file tests, byte-for-byte preservation of the default core
guidance, custom-guidance ordering, compact topic rendering, and effective
configuration inspection.

## Documentation follows the supported user journey

The root README is now an orientation and quick-start page rather than the only
manual. `docs/README.md` indexes focused local-Mac installation, Telegram group
setup, provider/capability, customization, configuration, security, and
architecture documents. The supported path is explicit: pair the bot, run
`bootstrap`, bind a private topic-enabled group to an exact local folder, and
start an agent conversation by sending the first message in a topic.

The requirements table distinguishes the one-provider core from optional local
voice input, external spoken replies, and tmux features. It states that a
Claude-only direct-mode installation does not require Codex, while the opt-in
conversational Control agent does. Linux, EC2, containers, and multi-host
operation are recorded as deferred rather than implied variants of the
LaunchAgent/Keychain design.

Telegram group documentation distinguishes enabling Topics from the
per-account **View as Topics** versus **View as Messages** display choice and
strongly recommends topic view. Screenshot slots are documented with a
sanitization checklist; no image from the maintainer's live bot, groups, local
paths, or provider sessions was committed.

The in-Telegram Projects & topics help page now describes the same direct
workflow, `/bind` requirement, automatic topic startup, optional Control
agent, and Claude-only behavior. The registered command list remains the
single source of truth and all 174 durable-store/integration tests pass with
the updated help copy.

## The repository carries an explicit collaboration contract

The project now includes Apache-2.0 licensing and notice files, contribution
and governance policies, a security reporting path, a code of conduct,
CODEOWNERS, structured bug and feature forms, and a pull-request checklist.
Governance gives the lead maintainer final responsibility for the canonical
project while making a clear distinction between personal configuration,
ordinary pull requests, and deliberately divergent forks.

The macOS CI workflow compiles the tree and runs the complete dependency-free
test suite on the oldest supported Python line (3.9) and a current line (3.13).
Both third-party actions are pinned to full commit SHAs, the workflow token is
read-only, concurrent superseded runs are cancelled, and each job has a
bounded timeout.

The first hosted run exposed three tests that accidentally depended on the
maintainer Mac's paired config or installed Codex binary. The voice-handler
tests now supply the same serialized settings environment as the real worker,
and the tmux collision test injects its provider adapter. The workflow uses the
current Node 24/ESM GitHub-owned actions with checkout credentials explicitly
disabled after checkout, so the dependency-free claim is exercised on a clean
runner rather than masked by the live installation.

Repository files cannot enforce GitHub permissions. The maintainer guide
therefore records the owner-only work: confirm the proposed license; audit the
complete history before changing visibility; create an active `main` ruleset
requiring pull requests, resolved conversations, both CI checks, and protected
history; keep required approvals at zero while there is only one reviewer;
raise it to one with CODEOWNER review when a second maintainer exists; restrict
Actions and collaborator access; and enable the available security features.

## Workspace inventory spans projects and bound groups

The original `/projects` implementation read only the `managed_projects`
catalog. Private group setup later introduced `forum_workspaces` and
`forum_subjects`, so a valid group bound directly to a folder could own many
persisted topic sessions without appearing in `/projects` or in the optional
Control agent's workspace context.

`DurableStore.list_workspace_inventory()` now builds a path-free read model
across both storage systems. It deduplicates an enrolled project and a bound
forum only when their validated workspace-root and working-directory pair both
match, aggregates active topic and provider-session counts across every forum
using that workspace, and never exposes either stored path. It does not copy
forum rows into `managed_projects`, assign unstable synthetic slugs, or require
a schema migration.

The direct `/projects` command and Control's `list_projects` response render the
same connected-workspace inventory. Control's prompt also receives this
inventory separately from the enrolled-project tool catalog: forum-only
workspaces are visible with a null project slug, while slug-gated project tools
remain limited to actual `managed_projects` rows. This preserves validation and
avoids implying that Control can dispatch to an arbitrary topic in another
group.

Verified with store coverage for project/forum deduplication and active session
aggregation, path-safe rendering coverage, router-prompt coverage for
forum-only workspaces, and an end-to-end `/projects@bot` group-command fixture
whose only workspace is a bound forum.

The catalog is rendered as escaped Telegram HTML rather than MarkdownV2.
Workspace names are bold, providers and durable slugs use code styling, a
single summary line reports total workspaces/topics/sessions, and blank space
separates entries. Every database-derived label is HTML-escaped before it
reaches Telegram. Both the direct command and Control router set
`parse_mode=HTML`; router fallback sends infer that formatting from the durable
`list_projects` tool name, so a late receipt or failed edit cannot expose raw
tags.

## Telegram messages share one safe formatting boundary

`telegram_formatting.py` now centralizes the Control speaker label, controller
HTML escaping and balanced chunking, semantic status icons, and provider
Markdown rendering. Help pages and the workspace catalog use the shared
controller boundary: authored structure may use Telegram HTML, while every
dynamic value is escaped. Long HTML messages close and reopen active tags at
chunk boundaries rather than risking a split tag or entity. Literal controller
messages keep their bodies unchanged and use an explicit entity only to bold
the trusted speaker label.

Claude and Codex output is compiled to explicit Telegram `MessageEntity`
objects, never passed through a Telegram parse mode. The documented subset
supports headings, emphasis, inline and fenced code, safe links, lists, task
markers, quotes, and dividers. Unsupported inline syntax stays literal; an
invalid fenced document falls back to its exact source. Entity offsets use
UTF-16 code units and are recomputed after speaker labeling and chunking, so
emoji and spans crossing message boundaries remain valid. Provider source text
continues to be stored unchanged for retries, session history, and TTS.

The durable sender also has a delivery fallback: if Telegram rejects a message
entity payload, it atomically removes the entities and immediately retries the
same visible text. This needs no schema migration and is compatible with older
workers because outbox parameters were already forwarded generically.

Verified with focused renderer tests for Markdown constructs, ambiguous
underscores, malformed fences, non-BMP UTF-16 offsets, cross-chunk spans,
escaped controller content, and balanced HTML. Durable integration coverage
asserts formatted provider final edits, immediate entity-rejection fallback,
formatted `/help` sends and edits, and unchanged multi-chunk delivery
semantics.

The direct `/agent` status command now follows the same controller hierarchy
instead of emitting one dense plain-text field list. Its escaped HTML card has
separate **Runtime**, **Workspace**, and conditional **Usage** sections;
provider, model, effort, workspace, and working-directory identifiers use code
styling, while labels and section headings provide the scan hierarchy. The
existing lifecycle, session, model, effort, and provider buttons are unchanged.
Because `/agent` is handled by a fresh `on_message.py` process, this presentation
change takes effect on the next command without waiting for the long-running
workers to reload.

## Confirmed group teardown removes the workspace and every topic

`/removegroup` is the group-level counterpart to `/newgroup`. The owner can
send it in any ordinary topic of a bound private forum. The handler creates a
30-minute, owner/chat/topic-bound confirmation card directly, without starting
a Claude or Codex turn. Its summary includes the active managed-topic and
detached-worker counts and explains that Telegram Control cannot delete the
Telegram group itself.

Confirmation re-resolves the exact active root binding inside an immediate
transaction. A queued or leased topic turn, active console, Control router
turn, or intended-running detached worker blocks removal and leaves the
repeatable confirmation available. Stopped workers have only their exact
controller-owned recovery file removed; unexpected companion files are
preserved.

Successful teardown atomically expires every callback in the group, revokes
reply routes, stales surface cards, archives forum subjects and their managed
agents, clears provider-session pointers, removes stopped worker records,
revokes every topic and root surface, and marks the forum workspace revoked.
One idempotent `deleteForumTopic` call is queued for every managed and
report-only topic under a shared serialization key. Already-missing topics use
the sender's existing idempotent success path. A final unthreaded message lands
in General and tells the owner that the bot or Telegram group can now be
removed. Historical inbox, outbox, agent, subject, and event rows remain as an
audit trail.

Verified with durable-store coverage for active-worker blocking, complete
multi-topic/agent/worker archival, serialized Telegram deletions, and callback
expiry; handler integration coverage exercises the direct command and its
confirmed end-to-end teardown without creating an agent or router turn.

## Spoken replies have a preview-first configuration flow

`/voice` opens an owner/chat/topic-bound inline picker for the installation's
global spoken-reply voice and speed. The curated choices cover British,
American, Australian, and Indian English voices plus four speaking rates.
Selecting either value stages a complete configuration and edits the same card
into a review screen; it does not mutate live settings. **Preview** is reusable
for the life of the card and generates a real Microsoft TTS OGG/Opus sample,
**Confirm** persists the staged values, and **Back** returns to fresh choices
without applying anything. Opening a new picker or navigating between screens
expires older voice-configuration callbacks on that exact surface.

The confirmed configuration is stored as validated JSON in the existing
`controller_state` table, so no schema migration or worker restart is needed.
It is read at synthesis time by completed-answer Listen actions, scoped agent
voice updates, and detached-worker voice reports. The built-in fallback
remains Sonia at +10%; invalid stored or callback values fail closed rather
than reaching `edge-tts`.

Verified with focused tests for configuration validation and persistence,
voice/rate command arguments, command registration, and the complete
picker → staged review → preview → back → confirm flow. Preview coverage also
asserts that the stored setting remains unchanged until confirmation.

## Documentation audit against current direct-mode behavior

After merged pull requests #1–#4, the public documentation and `/help` copy
were checked against the current command dispatcher, configuration validator,
provider/session controls, detached-worker recovery path, teardown planners,
CLI rollout commands, and schema v23 store.

The audit corrected several historical statements that had outlived their
implementation: provider choice happens at `/bind`, `doctor` checks CLI
executability rather than authentication, command-menu publication is
best-effort and retriable, detached workers no longer maintain a recovery
inventory, busy agent reconfiguration is rejected rather than deferred, and
the repository is already public under Apache 2.0. It also documents all nine
registered commands, the current module map, machine-local configuration keys,
the older `/agent create <slug>` catalog path, uninstall retention semantics,
and the requirement to wait for durable topic deletions before removing the bot
from a group.

The `/newgroup` card now includes Telegram's separate **View as Topics** choice
and gives the current direct-mode next step: authorize the forum, then send
`/bind` with an exact existing folder. The private `/start` response likewise
points to `/newgroup` and `/projects` instead of implying that ordinary private
text will reach a disabled Control router. These are fresh-handler copy changes;
they need no schema migration, command-menu republish, skill installation, or
worker restart.

Verified on July 27, 2026 with all 398 unit and integration tests,
`python -m compileall`, a local Markdown-link resolution check, and
`git diff --check`.

## Claude steering survives long foreground tool calls

The July 27 Reservations release-watch setup exposed a second live-control
failure after worker-exit recovery was deployed. The managed parent Claude turn
started a foreground `until tmux capture-pane ...` loop waiting for text that
the detached worker never printed. Claude and its controller worker remained
healthy, and the detached worker reported successfully, but the Claude SDK did
not echo a later steering message while the Bash tool call was still active.
The adapter treated the missing echo after 30 seconds as a rejection even
though the message had already been written to Claude's input stream and could
still be processed after the tool returned.

Claude steering is now tracked by message UUID for the lifetime of the provider
turn. It no longer expires on the interrupt timeout: each steer remains
`delivery_in_flight` until Claude echoes that exact UUID or the turn finishes.
Multiple pending steers do not prevent Control from claiming a later Stop;
interrupts retain their 30-second process-group fallback. This keeps the
Telegram receipt truthful during a long tool call and preserves independent
Stop delivery.

The detached-worker skill also forbids parent-turn polling. After
`worker-start` and `worker-brief` succeed, the parent may take one immediate
pane snapshot but must finish instead of waiting for a milestone. Durable
`worker-report` messages provide progress, and later corrections are relayed
with another file-backed `worker-brief`.

For the live incident, the release-watch correction was delivered directly to
the healthy detached worker. Only the parent turn's polling shell process group
was terminated; the Claude provider, detached worker, and its scheduled work
were left running.

Verified with two new Claude adapter regressions covering delayed steering
acknowledgment and Stop delivery behind an unacknowledged steer, the complete
405-test suite, Python compilation, and `git diff --check`.

## Install-time workspace seed and General-topic onboarding

Installation now stores one `install_workspace` record in the existing
`controller_state` table. It contains the symlink-resolved checkout,
working-directory and optional Git-root paths for the repository that ran
`bootstrap`, the portable display name **Telegram Control**, and the absolute
path to the bundled 🎛 group avatar inside that checkout. No chat ID is
hardcoded: if an active forum already uses that exact workspace the seed adopts
its chat ID, otherwise the first matching private forum can claim it only after
the paired owner confirms the setup card. A newly added private forum named
**Telegram Control** therefore offers the cloned checkout and provider choices
immediately instead of requiring the owner to type `/bind`.

Telegram's General topic is normalized to reserved topic ID 1 when a private
forum update omits `message_thread_id`. General remains the root setup and
administration surface rather than a `forum_subject`: Telegram exposes special
General lifecycle methods and does not allow deleting it through the ordinary
`deleteForumTopic` contract used by agent teardown. `/bind`, authorization,
`/help`, `/status`, `/projects`, and `/removegroup` consequently work from
General without placing it in the managed-topic deletion set.

After a workspace binding succeeds, the handler reuses the ordinary topic
where binding happened. If binding happened in General and the database has no
ordinary topic surface yet, it calls `createForumTopic` once for **Start Here**,
creates the normal durable subject/agent route, and queues its standing intro.
Installations that require per-topic confirmation receive the normal
first-request prompt instead. A Telegram creation failure does not roll back
the already-confirmed workspace binding; the General response explains that a
normal topic must be created manually.

The add-to-group `/start` arrival now produces an explicit welcome card in
General without waiting for another owner message. It explains General's
administrative role, the authorization → `/bind` → provider-confirmation
sequence, and the automatic **Start Here** result. For the install-seeded
Telegram Control group, the same card includes the resolved checkout and
provider choices, so confirmation replaces the manual `/bind` step. That
confirmation also queues `setChatPhoto` with
`assets/telegram-control-group-icon.png`; ordinary project groups do not inherit
the product avatar. The private `/newgroup` card tells the owner to expect this
automatic General message.

This uses existing tables and outbox card variants, so there is no schema
migration. General normalization runs in the long-lived inbox worker and
therefore needs one idle-safe controller reload; checkout seeding and the
remaining onboarding behavior need no new daemon protocol.

Verified on July 27, 2026 with focused seed, General-normalization,
starter-topic, and matching-group tests. The complete 409-test run passed every
feature test and exposed one pre-existing concurrent-first-open locking flake;
that isolated test passed immediately on rerun.

The bundled avatar was applied successfully to the live Telegram Control group,
and the current install seed was refreshed with its checkout-derived path.
Focused seed-claim and confirmation tests verify that the path survives the
durable callback and produces the existing multipart `setChatPhoto` outbox
call. Compilation and `git diff --check` pass. The full 413-test run passes 403
tests and still exposes ten pre-existing reaction-outbox ordering assertions
from the native UI change; none exercise the icon-bearing seed or group-photo
path.

## Native Telegram UI showcase and scoped composer menus

`/showcase` exercises Telegram-native UI without a Mini App. Its first message
uses `sendRichMessage` with headings, a striped table, a divider, and a
collapsible details block, plus side-effect-free copy buttons using Telegram's
`primary`, `success`, and `danger` styles. A rejected rich-message call falls
back to ordinary HTML. In a group, the command also tries an owner-only
ephemeral hint, reacts to the command with 👀, and opens a selective ForceReply
composer with a descriptive placeholder. In the paired private chat, where
ephemeral group messages do not apply, it instead offers Telegram's native
forum-group picker with the bot's required administrator rights.

The same primitives improved normal setup and lifecycle flows. Unbound-group
path prompts use ForceReply with a folder-path placeholder, add/bind actions use
the primary button style, and destructive group/topic teardown confirmations
use Telegram's red danger style. This release also initially queued a 👀
reaction on ordinary text accepted by an agent or the optional Control router;
that automatic reaction was later removed. Styling adds no callback authority:
every mutating button still resolves its existing
owner/chat/topic-bound durable action.

The composer menu is now scoped with `all_private_chats` and
`all_group_chats`. Private chat omits group-only lifecycle commands, while
groups omit `/newgroup`; Telegram does not expose a forum-topic command scope,
so General and ordinary topics still share the group list.

No schema migration or new outbox card variant is involved. The showcase is
also available as the scoped `agent_telegram.py ui-showcase` helper so a live
managed turn can render the exact preview in its current topic.

Verified live on July 27, 2026: Telegram accepted the rich message, all three
button styles, copy actions, reaction, ephemeral group hint, and ForceReply in
the current managed topic. `getMyCommands` returned the intended private and
group scopes after publication. All 413 tests passed with the repository's
`/usr/bin/python3` interpreter, followed by compilation and `git diff --check`.

## Remove automatic eyes reactions

Ordinary accepted messages no longer receive an automatic 👀 reaction. This
applies to agent turns, active-turn steering, optional Control-router input, and
messages accepted by report-only detached-worker topics. Their durable progress
cards and queue receipts remain unchanged. `/showcase` still demonstrates an
explicit reaction because reactions are part of that opt-in UI preview.

This is a fresh-handler-only change: it adds no schema migration or daemon-side
protocol variant, so it does not require a controller restart.

Verified on July 28, 2026 with a regression assertion that accepted agent
messages queue only their durable receipt, the complete 413-test suite, Python
compilation, and `git diff --check`.

## Configurable local Ollama backend

Codex topic agents can now select **Ollama local** as a model backend from
`/agent` without introducing a third database-level provider. The persisted
agent remains `provider = "codex"` and stores
`model_provider = "ollama"` plus the selected model in its existing
`provider_config_json`. The model picker queries Ollama's bounded local
`/api/tags` endpoint each time it opens, sorts the installed results by size,
and renders one full-width button per model so names remain distinguishable on
narrow Telegram clients. It stores the exact selected name; no local model
identifier is hardcoded. Selecting an Ollama model applies it immediately
instead of opening a redundant one-option effort screen.
`OLLAMA_HOST` can override the default loopback endpoint.

Codex app-server receives `modelProvider: "ollama"` on both `thread/start` and
`thread/resume`, so local turns retain the provider-neutral thread checkpoint,
incremental visible-text events, usage accounting, steering, interruption, and
console contract. Interactive and detached Codex commands carry the equivalent
`--oss --local-provider ollama` flags. An Ollama-backed topic defaults to the
read-only sandbox unless its provider configuration explicitly selects another
mode.

Changing between OpenAI cloud and Ollama clears Telegram Control's session
pointer and starts a fresh conversation; changing a model within the same
backend preserves the current session. `/agent`, topic intros, and transient
turn cards identify the runtime as **Codex (Ollama)**. The dormant-session
picker is hidden for local topics because the current Codex session index does
not expose enough model-provider metadata to safely distinguish cloud and
Ollama candidates.

This adds no schema migration, command, or outbox card variant. The fresh
handler exposes the picker immediately, while the long-running agent workers
need one idle-safe controller reload before they can pass the new backend field
to Codex.

Verified on July 28, 2026 against the live Ollama 0.32.4 service. The picker
discovered eight installed models dynamically. A real `llama3.2:1b` turn ran
through `CodexExecAdapter`, checkpointed a thread, reported usage, and emitted
two incremental response callbacks before completion; a second turn resumed
the same thread ID. The 1B model did not follow exact-output instructions
reliably, confirming that small-model quality remains experimental even though
transport and streaming work. All 422 unit and integration tests passed,
followed by Python compilation and `git diff --check`.

## Pinned Claude Opus 4.8 model choice

Claude topic model pickers now offer **Opus 4.8** with the full Claude Code
model identifier `claude-opus-4-8`. The existing **Opus** choice remains the
moving `opus` alias, so users can deliberately choose either the pinned 4.8
release or Claude Code's current Opus default. The selected identifier flows
through the adapter's existing `--model` argument for streamed turns,
interactive consoles, and detached launches.

This is a fresh-handler catalog change with no schema migration, Telegram
command change, new outbox variant, or worker protocol change, so no controller
restart is required.

Verified on August 18, 2026 with focused adapter and durable Telegram-menu
tests, the complete 425-test suite, Python compilation, and
`git diff --check`.

## Current-schema opens do not take the migration lock

On August 26–27, 2026 the live controller entered a SQLite lock convoy. Each
collector, worker, sender, handler, and supervisor connection called the schema
migrator, which unconditionally took `BEGIN IMMEDIATE` and ran
`PRAGMA foreign_key_check` even when `user_version` was already current. Every
ordinary open then ran `PRAGMA quick_check` as well. Under heavy disk I/O, one
startup scan held SQLite's single writer slot long enough for the other
controller children to exhaust their five-second busy timeout. The supervisor
restarted those children together, creating another simultaneous-open wave.
Telegram collection and delivery repeatedly disappeared even though an
isolated CLI `status` could still report a healthy database.

`DurableStore` now reads `user_version` before entering migration machinery and
returns immediately for the current schema. Actual migration contenders still
take the writer lock, re-read the version after acquiring it, apply any missing
migrations, and audit foreign keys before committing. A contender that waited
while another process completed the migration commits without repeating the
full audit. Ordinary `open_store` calls no longer run a database-wide
`quick_check`; explicit `status`, `doctor`, and initialization paths retain
their health checks.

This changes worker startup behavior without changing the schema or durable
payload formats, so existing database contents remain compatible. It requires
one idle-safe controller reload for the long-running supervisor and workers to
pick up the fix.

Verified on August 27, 2026 with regressions proving that a current-schema open
succeeds while another connection owns the SQLite writer lock, ordinary opens
do not invoke the full health scan, and concurrent first opens still migrate
exactly once. All 427 tests passed, followed by Python compilation and
`git diff --check`.

## Isolated Codex app-server state for managed turns

On August 27, 2026 a managed Telegram topic turn failed three times while
Codex app-server initialized. Its stderr reported that Codex could not
initialize its SQLite state runtime under `~/.codex`. Multiple Telegram turns,
detached workers, terminals, and the desktop app were opening the same large
Codex state database, so a transient failure in that shared runtime could make
an otherwise healthy controller mark a mailbox message dead.

Codex app-server processes launched for controller and managed-agent mailboxes
now receive a controller-owned `CODEX_HOME` beside the durable controller
database. Authentication, configuration, session transcripts, memories,
plugins, rules, and skills remain symlinked to the user's canonical Codex home,
so existing sessions still resume and capabilities remain available. Mutable
Codex runtime databases are not linked and are therefore isolated from desktop
and detached-worker state. Controller app-server startup and initialization
also take a short process-safe lock in that isolated home; the lock is released
before thread resume and turn execution, so independent turns still run
concurrently.

The isolated directory and lock fail closed on unexpected ownership, symlinks,
or unmanaged shared entries. The behavior is enabled only when Telegram
Control supplies `TELEGRAM_CONTROL_CODEX_HOME`, leaving direct adapter callers
and detached workers unchanged.

This changes long-running agent and router worker behavior without changing the
database schema or durable payload formats. It requires one idle-safe
controller reload. Verified with isolated-home, session-input linking, launch
environment, and mailbox-runtime regressions; the adapter and durable-store
test suites pass with `/usr/bin/python3`. All 430 tests passed, followed by
compilation and `git diff --check`.

## Spoken replies use macOS `say` (October 14, 2026)

On October 14, 2026 an agent voice update failed with "Speech synthesis
failed." because `edge-tts` (the external Microsoft text-to-speech service)
could not produce audio. A macOS `say` voice was used as a one-off fallback, and
the owner preferred it, so `edge-tts` was removed entirely.

`voice_responses.synthesize_voice` now runs `say [-v VOICE] -r RATE -f TEXT -o
AIFF` and encodes the AIFF with the same `ffmpeg` OGG/Opus step as before, so
the durable outbox, file validation, retry idempotency and deterministic paths
did not change. Synthesis is on-device; nothing is sent to an external service.
`say_binary` replaces the `edge_tts_binary` config override, and `doctor` now
reports "Spoken replies need macOS say and ffmpeg."

`voice_settings` now lists macOS voices. The special `system` voice passes no
`-v` flag, so it uses the Mac's own system voice, and it is the default. Rates
are `say` words per minute (165/185/205/225), with 185 as the default. Stored
configurations from the edge-tts era (neural voice names, percentage rates)
are mapped to the defaults by `voice_settings.upgrade_legacy` when read, so an
existing install keeps speaking instead of failing closed. User-facing "via
Microsoft TTS" labels became plain "Listen" / "Replay" / "Try voice again".

No schema or durable payload change. Handlers pick this up on their next turn.
Detached workers import the synthesizer at start, so they use `say` once the
controller reloads. Verified with the full suite under `/usr/bin/python3`
(435 tests) and a real `say` synthesis for both the `system` and `Daniel`
voices.

## Project account bindings

The `ai-accounts` wrapper, maintained in its own repository and vendored as
the `vendor/ai-accounts` submodule, resolves the nearest private
`.ai-account.local` file from the working directory. A Git root ends the
ancestor search. Linked worktrees can inherit the primary checkout's root
binding. Only a company label is stored in the binding. Separate owner-only
profile mappings under `~/.config/ai-accounts/profiles/` select the native
Claude and Codex directories. The wrapper writes bindings atomically, adds a
local Git exclusion, and requires a choice from the launched provider's
profiles on the first interactive launch; choosing one that is not signed in,
or adding a new one, runs the provider's sign-in before launching. Existing CLI defaults
can be selected explicitly per provider.

Managed turns, the session picker, console takeover, and detached worker
launch and recovery resolve the same binding. A present but invalid binding
raises an error. Unbound workspaces retain their existing launch behavior.
Bound Codex turns keep their native profile home for credentials and
transcripts and set `sqlite_home` to controller-owned state. Non-default homes
get separate SQLite directories and startup locks. The optional router
continues to use the controller's default runtime. No schema or queue payload
changes are required. Long-running workers pick up the resolver after an
idle-safe reload.

Verification covered Git exclusion and worktree inheritance, private binding
validation, tmux environment changes, and separate Codex profile
authentication and SQLite launch arguments. All 440 tests passed. A real
terminal smoke test selected the existing Personal login through Codex and
reused it from Claude in the same temporary directory.

## Preserve the approved detached-worker capacity

The running checkout's September 3 capacity increase from 12 to 16 intended
running detached workers is now recorded in Git. The guard still rejects new
workers at the limit and names the existing workers to stop. No schema or queue
payload changes. Verified with the full 441-test suite, including the capacity
guard test, before committing this existing runtime change.

## Native context compaction for Codex topics

A standalone `/compact` is now a registered Telegram command for managed Claude
and Codex topics. `addressed_command` normalizes the menu's `/compact@botname`
form before queuing the exact native command. It queues on the topic agent
behind active work, including when sent as a reply to a progress card, rather
than becoming steering input. Other surfaces receive an explanation.

The Codex adapter resumes the existing thread and calls `thread/compact/start`
instead of sending `/compact` as model input through `turn/start`. Its empty
RPC acknowledgment is not completion: the adapter consumes `turn/started`,
compaction item progress, and `turn/completed`, preserving events even when
they arrive before the RPC acknowledgment. Only a successful completed turn
produces the same-session confirmation. RPC failures, failed or interrupted
turns, EOF, and timeouts remain failures or cancellations. Stop uses the native
compaction turn ID; steering during compaction is rejected with guidance to
queue a new topic message. Recovery also retains the native operation.

No schema or durable payload variants change. Existing long-running Codex
workers need an idle-safe reload to pick up this adapter change. The completed
live feature branch was reconciled into main first, retaining main's supported
CI runner and the existing native Claude compaction behavior.

Verification: all 447 tests passed, including both RPC/event orderings, session
preservation, recovery, errors, Stop, command normalization, queueing, and scope.
A real installed Codex app-server smoke test created a disposable thread,
compacted it, and resumed that same thread with its earlier instruction intact.

GitHub's clean-runner checks also exposed an older forum-binding fixture that
read the developer's installed Telegram configuration during its callback.
The fixture now supplies the same explicit settings environment as a real
handler, so it passes without local pairing.

## ai-accounts as a submodule

The account switcher moved to https://github.com/shantamg/ai-accounts and is
pinned here as the `vendor/ai-accounts` submodule. The root `ai_accounts.py` is
a shim that loads the submodule's module and registers it under the
`ai_accounts` name, so existing imports and `mock.patch.object(ai_accounts, …)`
calls reach the real module. A checkout without the submodule fails at import
with an instruction to run `git submodule update --init`. `SETUP.command` runs
that, and CI checks out submodules and runs both test suites. Tests for the
module itself live upstream. `tests/test_ai_accounts.py` keeps only the
Telegram-facing integration tests. Long-running workers load the shim after an
idle-safe reload. Verified with the full suite under `/usr/bin/python3` and the
submodule's suite.

## Continue a Herdr conversation in Telegram

The shared `herdr-telegram-handoff` skill starts in a running local Herdr
agent. The helper checks `HC_TERMINAL_ID` against the terminal and the
caller's process ancestry. It selects the workspace's bound private
Telegram forum or accepts an explicitly chosen bound group. Git worktrees
can match the group's main checkout. Repeating the handoff for the same
live agent returns its existing topic link.

The topic uses the existing `surface_bindings` table with a Herdr destination
and no managed agent or provider mailbox. The handler processes it before
regular topic provisioning. Text and Handy's whole-file voice transcript
go through `hc send` when the agent is ready. The route pins the Core,
terminal creation, and agent process and includes the provider session ID
when it can be read directly from that process or its metadata. Agents
without that metadata are identified by their process lifetime.
Process start times use UTC and the C locale so a terminal and the receiver
derive the same identity even when their environments differ. The regression
test inspects the same process under Pacific time and UTC. An existing link
hashed with a different timezone or locale needs to be verified against the
live process before updating its target, or linked again from Herdr.

Each forwarded prompt includes a scoped reply command. The agent supplies
its final text to that command, which validates the linked process and
queues the reply in the existing outbox. Voice turns also queue on-device
speech using the configured /voice settings. An inbox retry reuses its
record and does not send a second terminal prompt. A Telegram topic
creation whose outcome is unknown is held for inspection rather than
retried. Confirming /teardown revokes the route and queues deletion of the
Telegram topic.

From Herdr, the same skill can preview and confirm deletion in the current
conversation. The preview returns only the linked topic and its confirmation ID.
The confirmation checks the calling agent again, pins the chosen binding, and
uses the same durable deletion operation as /teardown. Repeating a confirmation
checks the existing operation. Focused tests covered preview without deletion,
confirmation against a different agent, and repeated confirmation.

The tests covered topic creation and reuse, replay of an inbox job, reply
routing and deduplication, replacement of the running agent, and teardown.
An isolated Herdr Core run verified Handy transcription of a sample
recording, real terminal delivery, a reply from a simulated agent process,
and generation of playable OGG audio. Telegram API calls were mocked.

## Linux Herdr handoff

The Linux receiver uses a private token file, the existing durable supervisor
under a systemd user unit, sherpa-onnx Parakeet V3 for voice input, and Piper with
FFmpeg for voice output. One receiver can relay via restricted SSH commands to
another Herdr host. Peer-qualified terminal identities pin the remote Core,
terminal and agent just as local identities do. A linked Herdr agent can queue
an explicit voice note from the terminal, independently of Telegram-originated
voice turns. See the Linux Herdr setup guide for service and relay configuration.

Herdr voice notes now have a durable receipt for each inbox job. The sender
edits that message with the transcript preview during handoff, the working
status, and the first chunk of the final reply. The whole transcript goes to
Herdr. Longer replies continue in separate messages and audio uses the existing
voice reply path. Empty recordings and terminal transcription or handoff
errors update the receipt. Pending edits survive a controller reload using
the existing controller state table. The sender waits for the receipt ID
and for preceding edits, including edits waiting for retry.

The Herdr regression test exercises a transcription that finishes before
Telegram acknowledges the receipt, inbox replay, concurrent sender claims,
a final reply while the working edit is leased, and a late status after
completion. It checks the same Telegram message ID throughout and one audio
reply. Telegram and the Herdr terminal are mocked in this test.

Herdr host installations track origin/main on use. The installed launchers
and direct relay and receiver entries run through the stable app symlink,
which preserves pinned relay routes. The updater serializes installations
and checks out the fetched revision and its pinned submodules in a separate
release directory. Receiver activation queues the supervisor’s idle reload.

A live Mac-linked voice turn reached the Linux receiver after the fleet update
but used an older inbox handler pinned in its pairing configuration. The receipt
was sent as an ordinary controller message and the reply arrived separately.
The fleet installer now moves packaged handler paths to the stable app link,
and host checks detect a pinned handler even when the installed SHA matches.
The installer regression test starts with a stale release path, verifies that
the check flags it, installs twice, and checks that other settings survive.

Herdr replies to incoming voice notes synthesize the substantive answer once.
For typed requests the same reply ticket accepts a `:voice` suffix to request
audio. Both forms consume the same turn, so a later completion message cannot
enqueue another reply. During an open turn the standalone voice command
directs the agent to its reply ticket. Independent posts initiated in Herdr
can use an explicit `standalone-` key. Tests cover both input types, an
attempted standalone post, and a repeated final confirmation.

A Herdr-linked topic accepts images. Before December 10, 2026 its handler
read only `text` and `voice`, so a photo, whose words are in `caption`, got
"Send text or a voice note to this Herdr topic." The handler now takes a
photo, or a document whose Telegram MIME type is `image/*`, of up to 10 MB.
The receiver downloads it once to the job's attachment folder, checks that
the bytes are PNG or JPEG, and puts a copy on the host where the linked
session runs: `herdr-inbound/<sha256>.<ext>` in that host's configuration
folder, private to the user. For a session on a peer it sends the bytes over
the relay with the new peer action `stage-image`, which returns the path on
the peer; only that action may exceed the relay's text size limit. The agent
then gets the usual handoff prompt with that path and the caption. Staging is
keyed by content, so a retried job reuses the file, and images older than
seven days are removed when the next one arrives. Other documents, stickers
and larger images are refused with one message.

Telegram sends an album as one message per image, and the inbox handles them
one at a time. The first image actually delivered opens the turn and carries
the reply ticket. An image of the same `media_group_id` that arrives while
that turn is delivered and unanswered is a follow-up: it names its path, asks
for one answer on the earlier ticket, and never counts as an open turn. It
still carries a ticket of its own, for the case where the answer went out
while the image was on its way. An image refused as busy holds no claim, so one that overtakes it
gets the ticket, and an image that arrives after the reply opens its own turn. Its receipt ends at
"Delivered to Herdr with the rest of the album."

Mixed versions: a peer that has not yet updated refuses `stage-image` (or
the request's size), and the receipt shows that refusal; nothing reaches the
agent. `tests/test_herdr_inbound_images.py` covers a captioned photo, an
image document without a caption, the refusals, a peer session, the peer's
`stage-image`, and an album including a retried first image. Telegram, Herdr
and the relay are mocked in these tests.

Herdr voice status edits display the transcript preview as `You said: “…”`.
The routing test verifies the quoted preview in the sending and working edits
and the original words at the start of the agent prompt.

## Herdr child placement and tab moves

`herdr-spawn` passes the caller's terminal address to `herdr-show` for
same-machine space inheritance. An explicit `--space` takes precedence.
`herdr-show` finds the caller and the target in the Herdr layout document.
Moving a placed terminal carries its whole tab, including the pane IDs. If
another screen writes the layout first, the helper reads the latest version
and resolves placement again. `herdr-tree` uses the core's parent links, so
moving a tab preserves the hierarchy available to the parent.

Tests cover space inheritance from a split pane, overrides, full-tab moves,
version conflicts and nested reports. An isolated Herdr core confirmed
child and grandchild placement, a tab move, and a report to the immediate
parent through `hc send`.

## Closed Herdr session history

The host recorder uses the same PID ownership checks as the Herdr handoff. Claude
publishes per-PID metadata, including under a custom `CLAUDE_CONFIG_DIR`. Codex
can publish a PID-tagged `codex.session` label or expose one open rollout file in
the CLI process. Only verified UUIDs are saved. The recorder stores the exact space
and tab IDs and names from that host's app layout and updates them on subsequent
passes. It writes only live local terminals and never prunes their records.

`herdr-tree --all` reads the full core registry to show closed terminal titles
and UTC closing times. `herdr-resume` dispatches a qualified address to its
original host. It starts the installed provider launcher with the verified ID
and restores the working directory and saved provider configuration. It restores
the original app tab, preserving any other panes, and restores the terminal
name and its live parent link. Closed parents remain linked in history. A host
lock protects concurrent resumes and a retry can redisplay a terminal created by
the first attempt. Legacy records without an exact ID remain browsable.

Tests cover exact ID capture and replacement, and use an isolated core with
provider fixtures to close and reopen both kinds of terminal, restore a whole
tab or one split pane, retain live and closed parents, check the saved provider
configuration, and retry without spawning a duplicate.

### Resuming under a parent on another machine

A core can attach a new terminal only to its own terminals or to ones on
machines it reaches. A Codex child that the Mac started on mmc-bot records its
parent as `mac/t33` there, and mmc-bot cannot reach `mac`, so passing that
parent to `terminal.run` failed with `unknown machine "mac"`. For a qualified
address, `herdr-resume` now asks the remote host to plan the resume with
`--defer-foreign-parent`. When the live parent sits on another machine the
remote returns the run instead of starting it. The caller starts it with
`on=<machine>` and its own parent address when its local terminal is live and
has the same `created_ms` the remote saw, so the child is attached and can
report back as before. Otherwise the remote resumes with `no_parent`. Both
paths keep `agent.parent` and fall back cleanly against an older remote
release. Tests cover the planned hand-off, the identity check and both
fallbacks with a stubbed core.

## Herdr launches use the workspace account

Herdr launches now honor `.ai-account.local` the way `ai-accounts run` does.
The installed Codex wrapper and a new `herdr-account` launcher pass through
`herdr_accounts.bound_launch`, which resolves the binding from the launch
directory, or Codex's `-C`, then sets the profile's `CLAUDE_CONFIG_DIR` or
`CODEX_HOME`. It clears the inherited provider credentials and adds Codex's
file credential store option after any `--herdr-review` or `--herdr-writer`
role flag. A null profile directory means the CLI default. Unbound directories
and hosts without profiles, such as the bots, launch as before, and a broken
binding refuses the launch with the ai-accounts error. Templates run on the
target host, so `herdr-spawn`, including `--on`, gets the same behavior. `install`
prefixes the host's own `claude.md` template command with `herdr-account
claude`, once, and saves the original as `claude.md.before-herdr-account`.
The history recorder reads the provider home from the process and records
`agent.config_dir`. For Claude, an unset configuration override is recorded
as empty, clearing any stale directory label while retaining
`agent.personal_home` for the verified session. Explicit overrides (including
`~/.claude`) carry `agent.config_dir_explicit` with the verified session ID,
so they can be distinguished from paths inferred by older recorders. An
unreadable environment does not erase a known override for the same session.

A resumed conversation must reopen in the home it was recorded in, not in the
directory's current binding. `herdr-resume` passes `HERDR_AGENT_HOME` with the
recorded directory, or empty for the CLI default when no directory was
recorded. Legacy Claude directory labels that resolve to the CLI default
without a matching explicit-override marker are treated as empty as well.
New explicit overrides retain their directory and marker on resume. Explicitly setting
`CLAUDE_CONFIG_DIR` to `~/.claude` changes its global configuration file from
`~/.claude.json` to `~/.claude/.claude.json`. Both provider launchers apply the
pin instead of the current binding and remove it from the agent's environment.
Named account homes retain their explicit provider overrides. Codex default
home records still retain their explicit pin and file-backed credential store
option, preserving existing resume behavior. Focused recorder and resume tests
verify Claude default and account homes, including legacy default labels, and
explicit default-path round trips and the unchanged Codex resume environment
and flags. Tests also cover bound, unbound, null, pinned, `-C` and broken
bindings, the template rewrite and the resume environment.
Checked by hand in the HFS-bound scheduler4 and plate-capture checkouts and an
unbound directory.

## Herdr photo delivery

The `herdr-telegram photo` command reads a local PNG or JPEG up to 10 MB.
For a peer, image bytes travel on the existing restricted SSH relay. The
receiver verifies the peer's live agent, derives the destination from its
active topic binding, and stages the bytes privately with its durable
outbox entry. Peers use their existing SSH identities and the receiver
uploads through Telegram's `sendPhoto` API.

Matching image bytes and caption produce one operation per binding.
An explicit key can identify a deliberate resend or a retry. Repeating
the command reports the existing delivery state and returns the Telegram
message link once sent. The sender checks the binding again before upload
and removes staged images after successful or terminal delivery.

Focused tests cover the multipart request, large peer requests, receiver
scope, duplicate submissions, stale identities, revoked topics, and cleanup.

An outbound-only Herdr peer can use the same outbox over its dedicated
SSH key. The receiver scopes new links to the peer's configured private
forum and posts to its precise active agent binding. The sender checks
the agent locally. Incoming Telegram messages to those topics direct the
owner back to Herdr. Tests verify delivery scope, configured-group
restriction, and that the receiver skips reverse SSH for these peers.

### Linked Herdr receipts, navigation and explicit session teardown

The collector queues an owner-authorized typed message's receipt in the same
transaction as its inbox job and polling offset. The handler also ensures the
receipt exists for jobs collected by an older release. The outbox operation
ID and ordered voice-receipt edit stages are shared by both input types.
A definite busy refusal releases the send reservation for another attempt.
An ambiguous send retains the reservation. An acknowledged send records the
Core send result, including whether the agent started working. Older peers
can acknowledge delivery without reporting a start. A reply ticket can still
complete a turn after an ambiguous result.

Herdr for Mac 0.1.18 registers no external URL scheme or associated domains.
Its local `herdr-app do pane.focus --terminal tN` command focuses an existing
pane. The paired iPhone reported Herdr 1.0.7. Herdr's mobile guide describes
selecting agents on already connected machines from the Inbox. We found no
documented incoming URL for an exact session on iOS. New topic introductions
and `/status` identify the terminal without adding an inbound Mac connection.
See the [desktop project](https://github.com/herdrdev/herdr-app) and
[mobile guide](https://herdr.dev/mobile/).

The in-agent `end-session` command previews the exact binding. Confirmation
revokes it, marks that terminal identity as ending and queues its existing
binding-scoped delete operation in one transaction. After Telegram reports
`sent`, the originating host rechecks the full terminal fingerprint and
caller lineage before invoking Core's local kill command. A retry can finish
an interrupted confirmation. An outbound-only peer uses the same forced SSH
command and peer namespace. The receiver never sends a kill request to it.
Window closes, connection loss, service restarts and raw Core kills do not
invoke this workflow. Existing bindings require no migration.

Disposable SQLite and mocked transport tests cover duplicate intake, busy
redelivery, uncertain delivery, exhausted retries, ordered receipt edits,
duplicate replies, exact-topic revocation and local session termination.
A disposable sleep terminal on Core 0.1.22 also returned `finished` with the
reason `killed` before its test record was removed.

Herdr checks upstream main at most once per five minutes, whether the last check succeeded or failed. Pending receiver reloads are retried on the next invocation. Removing .last-update-check in the install directory forces a refresh. Launch codex-review for a read-only shell or codex-writer from a linked feature worktree for workspace-write. These shell modes do not restrict independently authorized connectors. Herdr resume preserves the role. The tree reads full terminal records and matches spawn labels against older parents. A parent's creation timestamp distinguishes identical addresses on different machines for new cross-machine spawns.

## Standalone Herdr text and button questions

A linked Herdr session could post only voice notes and photos outside a
Telegram turn. On 2026-12-01 an orchestrator sent its plan as a PNG of text
(captions stop at 1,024 characters) and a decision question as a voice note.
`herdr_telegram.py text --key KEY` and `herdr_telegram.py ask --key KEY
--option A --option B` close the gap. Both read their body from stdin.

`text` accepts up to 40,000 characters. It renders them with the same plain
chunker as turn replies (3,800 per part, under Telegram's 4,096 limit) and
queues each part as `herdr-text:<binding>:<key>:<index>` with one serialize
key, in one transaction with the binding lookup. A repeated key finds the
existing parts and only reports their state: `dead` if any part died, else
`leased` or `queued` while any is pending, else `sent` with the first
part's message link. Like `voice`, a key that does not start with
`standalone-` is refused while the topic has an open Telegram turn, so an
agent cannot answer a prompt with `text` instead of its reply ticket. The
outbound relay accepts `text`, so outbound-only hosts such as the Mac use it.

`ask` takes 2 to 5 distinct plain-text options of up to 64 characters. It
creates one-time callback actions (`herdr_choice`, valid for 7 days) bound
to the topic and the paired owner (`owner_user_id`, else the paired chat),
and queues one `herdr-ask:<binding>:<key>` message. A tap runs
`answer_question`: it expires the sibling buttons and hands the question and
choice to `forward_input` as a new linked turn under the callback's inbox
job. Busy panes, relays to peers, ambiguous delivery and the reply ticket
therefore behave exactly as for a typed message, and a busy retry replays
the same update against the already-consumed action. The handler then
clears the keyboard. An outbound-only host refuses `ask` before anything is
posted, because Telegram cannot deliver the answer to it. No schema or
outbox kind changed. A tap that reaches a handler older than this change
gets its generic "Unsupported callback action" reply.

`agent_telegram.py` outside a managed turn now names both commands.

Verified on 2026-12-01 against the live hub, with the branch's code run
directly on the hub over its database, from throwaway linked sessions on
the Mac (outbound-only) and on mmc-bot. A 7,339-character text arrived as
two parts and a short text as one in each topic. Each key was submitted
twice and produced exactly one outbox row per part, all `sent`, with
message links. `ask` on the Mac was refused without posting. On mmc-bot the
question was posted once across three submissions. A synthesized owner tap
of "Wait", run through the branch's callback handler, expired "Now", cleared
the keyboard, and delivered the question and answer into the mmc-bot pane.
The agent answered through its reply ticket, and that reply was `sent`.
Unit tests cover chunking, idempotency, an open-turn refusal, outbound
relay scope, owner-bound buttons, busy retry, sibling expiry and the
outbound refusal.

## Resource gate for heavy agent work

`deploy/resource-gate.py` is installed on every host by `herdr-host.py install`
as `~/.local/share/herdr-tools/resource-gate.py`, with `~/.local/bin/gate` and a
PreToolUse hook on `Bash` in every Claude config directory (`settings.json`) and
Codex home (`hooks.json`), including the per-account directories that
ai-accounts profiles name. Codex 0.172 accepts the same PreToolUse output as
Claude Code, so one hook serves both.

Admission has four pools. `heavy` (test suites, `tsc`, lint, builds, installs,
Playwright, Blender, training) takes one of `heavy_slots` (1 on two-CPU hosts,
otherwise 2). `narrow` (a test runner given test files) takes no slot. `job`
(`gate job NAME CMD`) takes the single background slot and runs, on Linux, in
`gate-background.slice` at `CPUWeight=20`, so it yields to agents. `spawn`
(`herdr-spawn`, or `hc run TEMPLATE` from an agent) takes no slot. Every pool
except `job` is refused while the host is overloaded: CPU pressure of the
user's `app.slice` (where agent terminals run) at or above 40% on Linux, load
above 1.5 per CPU on macOS, available memory under 10%, or disk 90% used.
`git worktree add` is refused only on the disk limit. Limits are overridable in
`~/.config/resource-gate/config.json`.

A slot is an `flock` on `~/.local/state/resource-gate/<pool>-<n>.lock`, so the
kernel frees it when the holder dies; the matching `.json` records the holder's
terminal (`HC_TERMINAL_ID`), name, command and start, and `gate status`
deletes any record whose process is gone. There is no daemon and no queue:
`gate run --wait` polls every five seconds (`wait_poll_s`), and a waiter that
has not polled for 30 s (`stale_wait_s`, a suspended or hung one) loses its
place in the queue. Both must be positive numbers with the poll below the stale
limit; otherwise the gate warns on stderr and uses 5 and 30.

A lease or wait marker, and so every `gate status` line and refusal that shows
another run, stores no command text, only `command_summary`, built from
allowlists rather than secret shapes: `npm run test fp:0123456789`. The parts:

- The program: the basename of the first word, kept only if `shutil.which`
  finds it on this machine (a bare name on `PATH`, or a path that exists and is
  executable) and it matches `^[a-z][a-z0-9._+-]{0,30}$`; anything else is `?`.
  So a token, `$TOKEN`, a word that is not installed, or an absolute path whose
  basename is not a plain lowercase name, never shows.
- Up to three more words, only from `SUMMARY_WORDS`: test, run, build, install,
  ci, lint, check, fmt, typecheck, start, dev, serve, push, pull, fetch, clone,
  status, diff, log, -m, -p, -k, -x, unittest, pytest, jest, vitest, tsc. Every
  other word is dropped, wherever it is, so `make -j4 test` is `make test` and
  `npm run test:unit` is `npm run` (a script name shows only if it is in the
  list). `sh`/`bash -c SCRIPT` keeps `-c` and the script's own summary words;
  echo and printf keep none.
- Leading `NAME=value` words and the wrappers in `WRAPPERS` (env, sudo, nice,
  time, nohup, setsid, exec, command, caffeinate, stdbuf, ionice, `timeout N`,
  `flock LOCK`, heavy.sh) are skipped, with the options each is known to take.
  A wrapper option not in that table (`env -P x`, `flock -c '…'`) makes the
  whole summary `?`, because its value would otherwise be read as the program.
  Segments starting with cd, pushd, popd, export, source, `.`, set, unset,
  shopt, umask or ulimit are skipped. `$(…)` and backticks are replaced by `_`
  first, in one linear pass (the previous loop was quadratic in the nesting:
  16 KB of nested `$(` took up to 7.8 s and now takes 0.01 s; 160 KB takes 0.15 s).
- `fp:` and the first 10 hex digits of HMAC-SHA256 of the whole command line
  under this machine's key, `~/.local/state/resource-gate/summary.key`: 32
  random bytes, created mode 0600 on first use (written to a private temporary
  file and hard-linked into place, so concurrent first uses agree on one key),
  never printed or logged. A plain hash would let anyone who reads a lease
  confirm a guessed password when the rest of the line is known; without the
  key the fingerprint confirms nothing. Runs that differ only in a secret show
  the same words and different fingerprints, and the fingerprint still matches
  a run against a command line its author still has, on the same machine.
  Fingerprints from different machines are not comparable. If the key cannot
  be read or created, the summary has no fingerprint.

`busiest()`, the "Busiest processes" list in every refusal (which the hook
returns to the agent's transcript), shows each process as its
`command_summary` without a fingerprint, never its `ps` arguments: before
round three a busy `sh -c 'GH_TOKEN=… …'` showed its token there.

Why not redact: the earlier version replaced secret-shaped values with
`[redacted]`. Two adversarial rounds found 21 of 50 new shapes leaking
(`PASSPHRASE`, JSON arrays, `$(…)`, token prefixes, …) and inputs that took
16 s, so on 2026-12-05 the gate stopped storing the text. Classification and the refusal's suggested `gate run` line still
use the raw command, in memory and on the caller's own stderr. What still holds
the raw command while a run lives: the process's own argv; for `gate job`, its
transient systemd unit under `/run/user` (mode 0700, removed with the unit);
for a remote run, its `spec.json` (mode 0600, removed with the run directory)
and the holder's `GATE_REMOTE_COMMAND` environment. `gate job` names its unit
`gate job <name>`, because systemd-run's default description, the full command
line, goes to the journal.

`scripts/redact-gate-memory.py <file>` is the one-time cleanup of a
`memory.jsonl` written by an earlier gate (run on mmc-bot, owner-approved,
2026-12-05: 142 of 2296 lines changed). It holds the old `redact`, now only
there: in place, atomically, mode 0600, printing only how many lines changed;
a backup only with `--backup`. Lines end at `\n` only (`splitlines()` also
split a line at a raw U+2028). Each field is cut to 4 KB, then a pass of every
pattern and the cut repeat until neither changes anything, so a second run
changes 0 lines; a cut can expose a new partial match such as
`Authorization:Be`, which the earlier fixed four passes left for the next run.
A field still changing after 8 passes becomes `[redacted]` whole. Speed: the
quote scan jumps between quote characters with a regex instead of stepping
through every character, and the two patterns keyed on a secret name
(`NAME=` and `Name: value` headers) find each candidate name in one linear
pass and test the name once, instead of trying every secret word at every
character. Round two added `$(…)` and backticks running to the
end of the word, an empty URL user (`redis://:…@`), and `npm_`, `hf_`,
`AIza`, `sk_live_`/`rk_test_`, `xapp-`, `pypi-`, `xoxe-`/`xoxs-`. Documented
limits, not fixed: unknown names (`PASSPHRASE`, `SIGNING_KEY_PEM`,
`DB_PASS_PLAIN`, `-P`), JSON arrays, nested escapes and `\u`-escaped keys,
userinfo without a scheme, the `'"'"'` trick inside `bash -c`, positional
secrets and heredocs; and over-redaction of `cargo test -p crate`,
`TOKENIZERS_PARALLELISM=false` and `name:value` words whose name holds auth or
token. Verified with `tests/test_resource_gate.py`: `SummaryTest` runs the
verifier's two harnesses (130 commands, invented secrets) through
`lease_record`, with and without `GATE_REMOTE_COMMAND`, a written wait marker
and the `gate status` line, and finds none of their secrets; a real `gate run`
reads its own lease and sees only `sh -c cat fp:…`. Round three adds the
verifier's third harness (lowercase positional passwords, unknown wrapper
options, a token as the program) to the same test, and checks `busiest()`
against a fake `ps` line holding an invented token.

The hook denies an unwrapped heavy command with the exact `gate run '<cmd>'`
to run instead; when the host is full it returns the refusal: host numbers,
slot holders, busiest processes with their terminals, and the options (wait,
narrower command, `hc send` the holder, another host). It never answers
`allow`, so it cannot approve anything the user's permission mode would ask
about. A shell prefilter generated from the classifier's tables skips Python
for commands naming no heavy tool: measured 2-4 ms per light call on the bots,
against 70-120 ms when Python runs. Any hook error allows the call.

`gate off "reason"` is the per-host kill switch; `gate uninstall` removes the
hook entries and the command, and every edited config was first copied to
`<file>.before-resource-gate`. Verified with `tests/test_resource_gate.py` on
the Mac and on mmc-bot, lovely-bot and slam-bot against a sandboxed state
directory: refusal with holders, `--wait` proceeding once a slot frees, a
killed holder's lease reclaimed, kill switch, light commands never blocked,
and a real `claude -p` run following the deny message to `gate run`.

## Re-approving pstack's Codex hooks after plugin updates

Codex pins a plugin hook's approval to two hashes in `config.toml` under
`[hooks.state."<plugin>:hooks/hooks.json:<event>:<group>:<handler>"]`:
`trusted_hash`, sorted compact JSON of the normalized declaration, and
`trusted_content_hash`, a fingerprint of the whole plugin bundle (ports of
`hook_hash` in `codex-rs/hooks/src/engine/discovery.rs` and
`plugin_content_hash` in `plugin_fingerprint.rs`). Codex updates plugins
itself, so every pstack release made each Codex home show "Hooks need review"
again at the next start.

`deploy/codex-plugin-trust.py` runs from `deploy/codex-herdr` before every
Codex start, for whatever `CODEX_HOME` the launch uses (Herdr, ai-accounts
profiles and plain `codex` all go through that wrapper). It rewrites the trust
section only for plugins in `ALLOWED` (`pstack@open-pstack`), only for handler
shapes it models, and never for a hook whose record says `enabled = false`.
The write is atomic, skipped if `config.toml` changed while computing, and the
first one copies `config.toml` to `config.toml.before-plugin-hook-trust`. A
hash computed wrongly trusts nothing: Codex compares it with its own and shows
its review screen. Any error leaves the approvals unchanged. It costs about
100 ms per launch.

Verified on the Mac: both hashes equal a record Codex wrote when Shantam
approved pstack 1.22.0 by hand. A fresh default-home start went straight to
the prompt after the refresh. In the Lovely home, a simulated update (a stale
content hash) brought back the review screen, and after the refresh the next
start had none. Not verified: whether the one launch during which Codex
itself downloads a new pstack version still shows the review before this
runs again.

## Gated work runs below the agents (Linux)

Slots alone did not keep mmc-bot responsive. Two gated `npm run test` runs
each fan out to several workers, and they ran in the calling agent's unit
inside `app.slice`, at the same CPU weight as herdr-core and every agent TUI.
On 2026-12-01 that left `app.slice` CPU pressure at 64 to 78% and stretched
every 20 ms burst of foreground work to 2.3 to 2.7 times its CPU time.

`gate install` now writes `~/.config/systemd/user/gate.slice` (`CPUWeight=20`)
and `gate-background.slice` (`CPUWeight=10`). Weight is only relative to
siblings, so the earlier `CPUWeight=20` on each `gate job` service, inside an
unweighted slice, did nothing. `gate run` starts its command with
`systemd-run --user --scope --slice=gate.slice` after a cheap probe. If the
user manager refuses, it runs the command directly. Gated work still uses idle
CPUs at full speed and yields when agents or Herdr need them. On macOS the
child runs at `nice 10`.

Measured on lovely-bot (8 CPUs), with two loads of 8 busy processes for 25 s
and the probe in `app.slice` (`burst stretch` = wall/CPU time of 20 ms bursts):
in `app.slice`, p50 2.45 and p90 3.12, app pressure 50%. Through `gate run`,
p50 1.08 and p90 1.62, app pressure 16%.

The classifier also drops heredoc bodies before reading commands and
substitutions: an edit script whose heredoc mentioned `systemd-run` was
denied as a background job.

A process waiting in `gate run --wait` keeps the code it loaded. After this
change was installed, runs queued before it were admitted on the old code and
ran in `app.slice` (on mmc-bot one held a slot for 20 minutes with agents'
CPU pressure at 72%). A waiter that runs the installed file now checks that
file's mtime and size every poll. If they change, it re-executes the installed
gate with the same arguments before taking a slot. A run that is already
executing is not moved.

## Gate queue order, nested gates and long holders

Three problems showed up once agents queued on the gate. A gated script that
called `gate run --wait` again waited for a slot its own parent held, so with
every slot held that way it never ran. Waiters polled independently and the
first poll after a slot freed won, so one waiter sat 12 minutes while newer
requests went ahead. And a refusal gave no hint which holder had been running
too long to be worth asking.

`gate run` now starts its command with `GATE_LEASE=<pool>-<slot>:<pid>`. A
nested `gate run` or `gate job` that finds it runs the command directly, with
no slot and no wait, but only when that pid is an ancestor of the current
process (one `ps -A -o pid=,ppid=` walk) and the named lease file still names
that pid. A value set by hand for a holder outside the process tree is
ignored. A nested `gate job` runs in the foreground inside the parent's slot
rather than starting a detached unit that would outlive it.

Admission to a slot pool is first come, first served. Only the oldest live
`wait-<pid>.json` marker for the pool (start time, then pid) may take a freed
slot; dead markers are removed as before. A plain `gate run`, and the hook's
advice for a heavy command, are refused while anyone waits. A waiter that
re-executes after a gate update passes its start time in `GATE_WAIT_SINCE`
and keeps its marker, and the new image trusts the time only when it matches
that marker, so it keeps its place.

Holders running longer than `long_hold_minutes` (config, default 30) are
marked `LONG` in `gate status` and in refusals, which name a long holder first
in the `hc send` option. `gate status --json` adds `age_s` and `long` to each
lease; no existing key changed. A timed-out waiter no longer lists its own
marker among the holders, and ages under a minute print in seconds.

A waiter touches its marker on every poll. Queue order skips any waiter whose
marker is older than 30 s, so a waiter that is suspended (Ctrl-Z, SIGSTOP) or
hung loses its place instead of blocking everyone behind it. When it resumes,
its next touch puts it back at its original position.

## The gate's hook is approved in Codex at install

Codex runs a hook from a home's `hooks.json` only when that home's
`config.toml` has a table `[hooks.state."<hooks.json path>:<event>:<group>:<handler>"]`
whose `trusted_hash` matches the handler. The hash is the sha256 of the
normalized hook as sorted, compact JSON (`hook_hash` in
`codex-rs/hooks/src/engine/discovery.rs`, the same as
`deploy/codex-plugin-trust.py` and `desk install-hooks`). Codex writes the
table when the owner approves a hook in its `/hooks` screen. Before this change
`gate install` never wrote it, so on a new host every Codex session ran without
the gate until the owner approved it by hand in each Codex home.

`gate install` now writes that table for the gate's own `PreToolUse` entry in
every Codex home it edits. The key uses the resolved path of `hooks.json`,
because Codex resolves it too (`/tmp` became `/private/tmp` on the Mac). Rules:

- Only an entry equal to the gate's entry is trusted, at its current position,
  with handler index 0. No other hook is ever trusted.
- A table at that key with another hash belongs to an earlier gate command at
  the same position. It trusts nothing, so its `trusted_hash` is replaced and
  its other lines, such as `enabled = true`, are kept.
- A table at that key with `enabled = false` is left alone.
- A table under the same `hooks.json` prefix that holds only the gate's
  current hash, at another position, is removed. The gate's entry moved.
- Every other table is left byte for byte.
- The first change copies `config.toml` to `config.toml.before-resource-gate`.
  The write is atomic and is skipped if Codex changed the file meanwhile.

Codex keys trust by position, so the installer now replaces an existing gate
entry in place. It used to remove the entry and append a new one at the end.
On hq-bot, where `PreToolUse` holds the gate and then desk's lead guard, the
old installer would move the gate to the end at the next deploy. Desk's
approval at index 1 would then sit on the gate's position, and neither hook
would be trusted.

`gate uninstall` removes the tables that hold only the gate's current hash
under each home's `hooks.json` prefix. It deletes `config.toml` if install
created the file and nothing else was added to it since. A table that Codex
also marked `enabled = true` is kept. It trusts no handler once the entry is
gone.

Verified on the Mac with Codex 0.172, in throwaway homes that had their own
`HOME`, so no real gate was touched:

- The app-server's `hooks/list` reported the gate's hook as `trusted` after
  install. With main's installer it was `untrusted`.
- `codex exec` asked to run `npm test` got the gate's denial, without any
  approval by hand. With main's installer, `npm test` ran.
- In a home shaped like hq-bot's, the branch installer kept both hooks
  `trusted`. Main's installer left the other hook `untrusted` and the gate
  `modified`.
- A second install changed nothing. Uninstall removed the hook and the
  trust record, and `hooks/list` then listed no hooks.

## The voice skill names the Herdr route

`skills/telegram-voice-message/SKILL.md` now reads like
`telegram-text-update`: it keeps the managed-turn `agent_telegram.py voice`
command, whose `{{TELEGRAM_CONTROL_ROOT}}` placeholder stays in the source and
is rendered by `install_managed_skills`, and says that a Herdr session linked
to a topic uses `herdr-telegram voice` from the herdr-telegram-handoff skill.
The managed-turn command fails outside a managed turn, and the skill used to
give no other route.

A Mac copy of this skill was found holding the placeholder literally. The
installer cannot leave one, so the copy came from elsewhere; the repair there
is by hand. To keep the source side honest, `tests/test_durable_store.py`
installs the repository's real `skills/` into a temporary home and asserts that
no installed file of any managed skill contains `{{`, that every
`skills/*/SKILL.md` carrying a placeholder is in `MANAGED_SHARED_SKILLS`, and
that the installed voice skill names both `agent_telegram.py voice` and
`herdr-telegram voice`. Verified with the durable-store module and the full
suite under `gate run`.

## Host check reports broken and legacy skills

`herdr-host.py check` (and the report `install` prints) adds a `skills` object:
`unrendered_skills` lists every installed `SKILL.md` directly under
`~/.agents/skills/*/` or `~/.claude/skills/*/` that still contains `{{`, as a
`~/`-relative path (a Claude link to a shared skill is listed under both
folders); `legacy_skills` lists the installed `telegram-*` skill names, which
belong to the managed-turn model and fail in a Herdr session.
`herdr-telegram-handoff` is never legacy. `ok` is false when either list is
non-empty. The scan only reads; unreadable or dangling entries are skipped.

A finding fails only `check` itself: after the existing codes (1 for a missing
tool, 2 for a revision that differs from `--compare-branch`) it exits 3 and
names the findings on stderr. `install` and `enable-history` report the same
object but keep their exit codes, so the self-updater (`herdr-run.py`, which
runs `install` with `check=True`) is never blocked by a skill finding.

Verified with `tests/test_herdr_host.py` (findings in a temp HOME, a clean and
a missing skill folder, exit 1 still wins over 3, `check` exits 3 while
`install` exits 0 on the same findings) and a real `check` with `HOME` set to
a temp folder holding one unrendered and one legacy skill.

## Codex template commands are unquoted shell lines

Herdr does not YAML-parse a template's front matter. Its own reader takes the text after `command: ` as it is, quotes included, and starts it as a shell line (`sh -c`). On hq-bot, `hc templates` showed the installed review command as `"/home/ubuntu/.local/bin/codex --herdr-review"`, with the quotes. `sh -c '"/bin/echo hi"'` exits 127 because the shell looks for one program named `/bin/echo hi`. TIMEZONE.md recorded the same failure when a Claude template was quoted. `codex.md` worked only because its quoted value was a single word.

`deploy/herdr-codex-template.md` now holds `command: {{CODEX_COMMAND}}` without quotes. `herdr-host.py install` fills it with `template_command(argv)`. That function backslash-escapes every character outside `[\w@%+=:,./-]` instead of wrapping words in quotes. The value then never starts with a quote, has no `: ` or ` #`, and reads the same as a YAML plain scalar and as a shell line. A home folder with a space gives `/home/a\ b/.local/bin/codex --herdr-review`. Control characters, including newlines, and empty words raise `ValueError`. The Claude template is still left alone: `wrap_claude_template` only adds a prefix to it, and refuses quoted values and launcher paths that need quoting.

Verified in `tests/test_herdr_host.py`. The tests install into a temporary HOME, once plainly and once under a folder named with a space, `#` and `: `. For each Codex template they check that `shlex.split` of the command gives `[wrapper]`, `[wrapper, "--herdr-review"]` or `[wrapper, "--herdr-writer"]`, and that PyYAML reads the same command value as the raw line. A separate test runs a `template_command` line through `sh -c` and checks the arguments the program receives. Without PyYAML, the test skips only the YAML assertions. hq-bot has PyYAML, but CI does not install it yet, so on CI only the shell checks run. Hosts pick up the fix the next time the Herdr host installer runs. Until then they keep the quoted review and writer templates.

## Ended sessions close their topics: `prune` and `unlink`

A binding's target is tied to one agent process
(`address:sha256(core, address, created_ms, pid, start, app, session)`), so
a resume, restart or `/clear` left the old binding active and pointing at
nothing, and nothing removed a binding when its session ended. On 2026-12-04
12 of 14 checkable bindings on the receiver pointed at dead terminals. The
only cleanup was the confirmed delete (`teardown`, `end-session`, `/teardown`).

A session's end now **closes** its topic: one line, "This session ended; the
topic is closed.", then `closeForumTopic`. The history stays and the close is
reversible. Deleting stays `teardown`, `end-session` and the owner's
`/teardown`. `close_topic` revokes the binding (guarded on `state = 'active'`
and the exact target, like `tear_down_topic`) and queues
`herdr-topic:<binding>:ended` and `herdr-topic:<binding>:close` in the same
transaction, sharing one serialize key, the close one second later so the
line is claimed first. Both go through the generic outbox: the running sender
sends any method (only `herdr-photo` rows are checked against the binding),
so no card kind, route shape or schema changed. If the group is no longer
bound, the binding is revoked and nothing is queued.

`herdr-telegram prune [--address M/tN] [--dry-run] [--outbound-idle-days 7]`
runs on the receiver. It refuses on a host whose `herdr-relay.json` names a
`hub`, and on a host with no store, so it never creates one. For each active
Herdr binding (or those of the named terminal) it checks the terminal itself
through `inspect_terminal` or the peer's `inspect` relay, exactly as delivery
does; the caller's word is never used, so any machine may ask for a prune.
Only Herdr's own answer that the session ended (`STALE_LINK`) or a different
target id counts as gone. A timeout, an ssh failure, a Herdr Core error, or a
peer missing from `herdr-relay.json` keeps the binding ("unknown"):
`linked_terminal` maps `OSError` and timeouts to `STALE_LINK` for delivery,
which prune deliberately does not reuse. Outbound-only bindings cannot be
checked; they close only after `--outbound-idle-days` without a post (the
latest of the binding's own times and its `herdr-topic`, `herdr-text`,
`herdr-photo`, `herdr-voice` and `herdr-ask` outbox rows) or when the session
unlinks itself. The JSON lists every binding checked with its action and
reason, and `revoked` (or `would_revoke` under `--dry-run`, which writes
nothing). Undo, on the receiver: `UPDATE surface_bindings SET state='active'
WHERE binding_id IN (…)` and `reopenForumTopic` for each topic.

`herdr-telegram unlink` closes the calling session's own bindings (exact
target id) with no confirmation, since nothing is deleted. The outbound relay
accepts it, so the Mac can close its own topic; it never touches another
binding, even one at the same address from an earlier process. A two-way
peer whose session has already ended by the time the hub inspects it gets a
prune of that address instead, which the hub checks itself. Mixed versions:
a hub older than this change answers "Unsupported Herdr action." (two-way)
or its outbound refusal; the caller turns either into "The Telegram hub runs
an older Telegram Control without unlink. The topic stays open until the hub
is updated and prunes it." and exits 1. Old peers never send `unlink`. The
Mac's `mac-relay-entry.py` (outside the repo) must pass `unlink` through.

Verified with unit tests only (`tests/test_herdr_telegram.py`,
`HerdrPruneTests`): a gone and a changed terminal are closed and a live one
kept, with the line queued before the close and no delete; unreachable,
erroring and unconfigured checks keep the binding; `--address` checks only
that terminal through the peer's `inspect`; `--dry-run` changes nothing;
outbound bindings close only past the idle days; outbound `unlink` revokes
only its own binding and is idempotent; a two-way `unlink` of an ended
session is checked by the receiver; both refusals of an older hub become the
clean error; the CLI `prune` refuses on a host that relays to a hub. Nothing
was run against a real receiver.

## Herdr spaces choose the topic's group

Every link used to open in the receiver's one bound group: `select_group`
matched only an explicit name or the cwd, and the relay filled a missing
group from the peer's `group` before `select_group` ran, so a peer never
reached the cwd match at all. On 2026-12-04 all three peers named "Lovely".

`Terminal.space` comes from the Herdr labels `space`, else
`agent.space_name` (whitespace collapsed, 1 to 64 characters, else `None`).
The relay's `inspect` returns it, and `peer_terminal` reads it, so the
receiver learns a two-way peer's space itself. The receiver's
`herdr-relay.json` may carry `"spaces": {"<space>": "<group display name>"}`
(exact key first, then case-insensitive). `select_group(store, cwd, name, *,
space, default)` tries, in order: the exact `name`; the mapped group, when
exactly one bound group has that name (a mapped group not bound yet falls
through); the cwd match (project path, then git common dir), as before; the
exact `default`. Errors are unchanged.

Space routing applies only when the receiver has a `spaces` dict **and** the
session has a space (`routes_by_space`). Otherwise `serve_relay` still puts
the peer's `group` into the request as before, so a hub without `spaces` and
a peer that reports no space choose exactly as today. The peer default
reaches `select_group` as `handle_action(default_group=...)`, a keyword the
receiver fills from its own peer config; a request field of that name is
ignored.

Outbound-only peers cannot be inspected, so their space is a claim. The peer
entry may list `"groups": [...]`. `outbound_terminal(peer, request, group,
groups)` accepts an explicit group equal to `group` or on `groups`
(case-insensitive). With no explicit group, a claimed `space` is honoured only
if its mapped group is on that list: the terminal carries the space and the
request's group is cleared, so `select_group` tries the mapped group, then
`group`. Otherwise the group is forced to `group` as before. `end-session`
resolves its scope the same way, so it finds a topic opened in a mapped
group. The CLI on a host with a `hub` now sends `space` with each request;
older hubs ignore unknown fields, and a two-way hub uses its own `inspect`.
The Mac's `mac-relay-entry.py` (outside the repo) must pass `space` for Mac
sessions to use a mapped group. Mixed versions: an old peer's `inspect` lacks
`space` (routes as before); an old receiver ignores `space` in requests and in
`inspect` replies. No schema, card kind or worker-side code changed.

Verified with unit tests only (`tests/test_herdr_telegram.py`,
`HerdrSpaceGroupTests`): labels give the space; `inspect` returns it and
`peer_terminal` reads it; space Akasha maps to "Scheduler 4" over a matching
cwd and the peer default, and an explicit `--group` still wins; `link_topic`
creates the topic in the mapped group; an unmapped space (or a mapped group
not bound) falls back to the cwd, then to the peer default; an outbound peer
cannot claim a group outside `groups`, cannot pass `default_group`, and with
only `group` keeps today's behaviour; outbound `end-session` finds the topic
in its mapped group; a hub without `spaces` and a peer that sends no space
choose as before. Nothing was run against a real receiver. To deploy: bind
the target groups in Telegram, then add `spaces` (and the Mac's `groups`) to
the receiver's `herdr-relay.json`, keeping a `.before-spaces` copy; undo by
restoring it.

## Outbound topics say "posts only" in their name

A topic linked from an outbound-only peer (the Mac) looked conversational:
the owner typed or spoke into it and got only the fixed notice back (inbox
jobs 32, 33, 41, 42, 56 and 84 on lovely-bot). The limit now shows before
anyone types. `link_topic(..., outbound_only=True)` names the topic through
`outbound_topic_name(name, peer)`: the base name plus `" · <peer>, posts only"`,
where `<peer>` is the receiver's config key for the peer, taken from the
terminal address `<peer>/<tN>` (so the Mac's topics read "· mac, posts only").
The peer name is used rather than a fixed "Mac" so the label is true for any
outbound peer. A peer key over 32 characters falls back to `" · posts only"`.
The whole name stays within Telegram's 128 characters: the base name is cut
(and right-stripped) before the suffix, never the suffix. The user's own name
is still checked against 1 to 128 characters first, so the error is unchanged.
The binding's `display_name` and the reserved `herdr-topic:` state carry the
suffixed name. Two-way links are unchanged. The outbound intro ("receives
photos and voice notes") and the receiver's notice for typed messages are
kept.

Only new links get the suffix; existing Mac topics keep their names until they
are re-linked. No schema, card kind or worker-side code changed: the name is
chosen in the relay call on the receiver, which runs per request.

Verified with `tests.test_herdr_telegram`: an outbound link's topic name is
"Plates · mac, posts only", within 128 characters, with the outbound intro; a
128-character name is cut to fit the suffix exactly; an oversized peer key
falls back; a two-way link of 128 characters keeps its name and the two-way
intro.

## Desk leads keep one durable topic

The owner wants every desk lead reachable from Telegram through one topic in
the group for its project, kept across the lead's restarts. A binding's
target id is tied to one process, so before this change every resume,
`/clear` or desk renewal left the lead with a dead topic and a new one.

**Identity.** `inspect_terminal` now reads the labels `desk` sets on a
terminal: `desk` (an absolute folder; relative paths, `..` and control
characters are dropped), `role` (`[a-z][a-z-]{0,31}`), the session name
(Herdr's `name`, else the part of `where` after " / ") and `created_ms`. The
relay's `inspect` returns them and `peer_terminal` reads them, so for a
two-way peer they come from the receiver's own inspect; an older peer
returns none and its sessions stay ordinary. `outbound_terminal` sets none:
the receiver cannot check an outbound host, so a Mac lead links an ordinary
"posts only" topic, and `link --lead` or `handover` from it is refused.

**Binding.** A lead's binding is an ordinary Herdr `surface_bindings` row
plus a `controller_state` row `herdr-lead:<machine>:<desk>` (machine "" on
the receiver itself) holding `{binding_id, machine, desk, lead}`. No schema
changed and nothing a running daemon reads changed shape: older code sees a
normal Herdr binding and ignores the new state key (only
`herdr-voice-pending:*` is enumerated elsewhere).

**`link`** in a lead terminal (automatic for `role=lead`; `--lead` makes it
an error otherwise) goes through `link_lead_topic`: an active lead binding
already on this target is returned; one on another target is taken over;
otherwise a topic this session already had becomes the lead topic, or a new
one is created (name defaults to `<desk folder name> lead`, never the
session's name, so a renewal's "-renew" never shows; group as for any link). The CLI fills the default name itself, so
an older hub, which requires one, links an ordinary topic and the CLI adds a
`note` saying so.

**Takeover** (`take_over_lead_topic`) rewrites the row's `target_id` in one
guarded `UPDATE` (exact old target, `state = 'active'`) and queues one line,
`herdr-topic:<binding>:lead:<sha256(new target)[:16]>`, naming the new
terminal. The topic, its history and the binding id stay. Before moving, the
receiver checks the terminal that holds it: ended or changed is fine; a live
lead of the same desk with a later `created_ms` keeps it ("A newer lead
session of this desk … holds the lead topic"), so an old session cannot take
it back from a renewal; a check that fails for another reason refuses. A
session that already has a different topic is refused until it unlinks.

**`handover --from tN`** names the previous lead's terminal on the caller's
machine. Its single active binding moves to the caller when it is already
this desk's lead topic, or, for a topic linked before lead topics existed,
when the receiver finds that terminal live and labelled a lead of the same
desk. An ended terminal holding an ordinary topic cannot be checked and is
refused. A hub without `handover` gives its usual refusal, which the CLI turns
into "The Telegram hub runs an older Telegram Control without lead topics.
Nothing was moved."

**`unlink`** keeps a lead binding (`"unlink": "kept"`), closing any other
binding of the session as before. **`prune`** does not check a lead
binding's terminal; it asks whether the desk still exists: on the receiver
`<desk>/DESK.md`, on a two-way peer the new relay action `desk`, which
answers `{"exists": bool}` for an absolute folder and reads nothing else.
Only "does not exist" closes it; an older peer (which refuses the action), an
unreachable one, or an unconfigured one keeps it. Owner's ad-hoc topics,
`teardown` and `/teardown` are unchanged; a deleted lead topic leaves a
revoked binding, and the desk's next lead link opens a new one.

Not done here: the owner writing into a lead topic while no lead runs still
gets `STALE_LINK`; `desk`'s renewal and session start do not yet call
`link`/`handover` (workflow-design); hq-bot has no receiver config, so its
leads (HQ, Tooling) cannot link until the hub moves there.

**Explicit lead-topic calls from `desk`.** `desk` renews and starts leads
from outside the agent, so it cannot pass the agent-ancestry check
(`agent_process` with a caller). Two calls name the terminal instead:
`link --lead --terminal tN` and `handover --from tOld --to tNew`. For these
only, the CLI inspects the named terminal with `same_user=True` instead of
`from_agent=True`: the terminal's root process and its agent must run as the
caller's Unix uid (`ps -o uid=`). Nothing else is relaxed: the request still
carries the inspected `target_id`, and the receiver inspects the new terminal
and the previous holder itself and checks `role=lead` and the same desk, as
above. Every other command, and `link` without `--lead`, refuses `--terminal`
before inspecting anything. On a host with neither a relay hub nor a
`controller.sqlite3` in the Telegram config folder (hq-bot today), `link
--lead` and `handover` print `Telegram is not configured on this host;
nothing to do` and exit 0, so `desk renew` does not fail there. An older
build rejects `--terminal`/`--to` in argparse (exit 2); handling that is
`desk`'s concern.

Verified with unit tests: explicit link (through a hub and locally) and
handover never call `current_terminal_address` and inspect with
`same_user=True`, the receiver still inspects the previous holder; a worker
terminal, a lead of another desk (both as `--from` holder and as `--to`) are
refused; `--terminal` on `link` without `--lead`, `text`, `unlink`, `reply`,
`teardown` is refused, and a malformed address too; the four lead calls exit 0
with the one-line message and send nothing when Telegram is not configured;
`same_user_processes` refuses another uid or a vanished process, and
`inspect_terminal(same_user=True)` refuses such a terminal without a caller
check. Nothing was run against a real receiver.

Verified with unit tests only (`tests/test_herdr_telegram.py`,
`HerdrLeadTopicTests`): labels parsed and carried through `inspect` and
`peer_terminal`, an older peer stays ordinary; a lead link creates the
topic in the space's group and re-linking reuses it, another desk gets its
own; a resumed session and a renewal take the topic over, an older session
cannot take it back; `handover` moves an ordinary topic from a live lead of
the same desk and refuses a worker, another desk's terminal, an ended
terminal and bad addresses; `unlink` keeps a lead topic and still closes a
worker's; `prune` keeps a lead topic while `DESK.md` exists and closes it
once removed, after which the next lead gets a new topic; a peer desk is
checked through the relay and kept when the peer is old or unreachable; the
relay `desk` action answers only for absolute folders; a peer lead is keyed
by its machine; outbound and worker sessions cannot claim a lead topic; the
CLI defaults the lead's name, adds the older-hub note, and refuses `--lead`,
a missing `--name` and `handover` outside a lead. Nothing was run against a
real receiver.

**`rename`** (2026-12-11, owner's request from Lovely's topic) renames a
session's topic. `topic_name` folds whitespace and refuses 0 or more than 128
characters and any other control character (Unicode `Cc`), in the CLI before
the hub is asked and again on the receiver. `rename_topic` then reads no
token and calls no API: one `rename_surface_binding` transaction records the
name (guarded on the old name; a `surface_renamed` event) and, through its
`on_renamed` hook, queues `editForumTopic` in the outbox (operation
`herdr-topic:<binding>:rename:<ns>`, serialized with the topic's other calls).
The running sender, which already holds the token, makes the edit, so the
name and the queued edit commit together or not at all, and nothing can reach
Telegram that the store refused. The sender counts `TOPIC_NOT_MODIFIED` as
done, like "message is not modified"; an older sender retries it and then
dead-letters it, which leaves the right name. The same name again queues
nothing. With `lead` (`--lead`, or no `--name`, since the default name is the
lead topic's) the receiver renames only the binding recorded as that desk's
lead topic (`active_lead_binding`), and only for the session holding it;
otherwise it refuses with "does not hold the desk's lead topic … link --lead
first", even when that terminal holds an ordinary topic. Without `lead` it
renames the session's one linked topic. `rename --lead --terminal tN` is the
explicit path `desk` uses, refused for a non-lead like the others.
Outbound-only sessions are refused. A hub without the action answers
"Unsupported Herdr action.", which the CLI turns into "an older Telegram
Control without rename. Nothing was renamed." Takeover and `handover` keep
the topic's current name.

Verifier t2pt's three findings on bd6f69f (`--lead` renamed an ordinary topic
held by the lead terminal; the receiver read the bot token itself; a control
byte reached the API before the store refused it) each have a test that
failed on bd6f69f: `HerdrLeadTopicTests` (`rename` patches `read_token` and
`api_call` to raise, so any token read or direct call fails), and
`DurableStoreTests.test_topic_rename_already_applied_completes_instead_of_retrying`
for the sender. Also covered: the queued edit's chat, thread and name,
back-and-forth renames each queued, the name surviving a takeover, the no-op,
name limits, the CLI's desk-name default, `lead` in the hub request, a control
byte stopping before the hub, a hub-less CLI rename reading no token, the
older-hub message and `--terminal` refusals. Fake Bot API only; not run
against the real bot.

Verifier t2q4's finding on aac06bf: the holder check was a read, and the
write checked only chat, thread and old name, so a former lead whose takeover
committed between its read and its write still recorded the name and queued
the edit. `rename_surface_binding` now takes `expected_target_id`, and its
UPDATE matches only while the binding is still held by the target the caller
read; zero rows refuses with "Another session took over this topic; the
rename was not recorded." and nothing is queued. With `lead`, the `on_renamed`
hook also re-reads the desk's lead record inside the same transaction and
refuses if it no longer names this binding. The router's rename (`on_message`)
passes no target and is unchanged.
`test_a_takeover_between_read_and_write_refuses_the_old_holders_rename`
commits a real takeover after the lookup (`active_lead_binding` for `--lead`,
`find_linked_topic` without) and failed on aac06bf; the new holder then
renames the topic.

**Why Lovely's topic stayed on the old session (2026-12-11).** Not `desk
renew` (its last Lovely renewal was 2026-12-05, t3t to t54, and that one runs
`handover` itself). A host restart resumed t54 as t129 (`agent.resumed_from`,
`lead_proof=pending`), so its start hook left the link to the proof. HQ's
watch proved it and ran `desk lead-proven` on lovely-bot through `hc exec`,
which started `link --lead --terminal t129` detached; `hc exec` ends
everything its command started, so the link died with it (reproduced on
mmc-bot: a `start_new_session` child is gone once `hc exec` returns; a
`systemd-run --user` unit survives). The fix is in workflow-desks
(`start_lead_link` runs the link in its own `systemd-run --user` unit).

## Pull relay: a hub no peer can reach (hq-bot)

The hub moves to hq-bot, which accepts no inbound connections (PLAN.md
defect 2, PRs 10 and 11, built together on `tooling/telegram-hub-pull`). The
peer-to-hub push is turned around; the hub-to-peer `inspect` and `deliver`
are unchanged.

**Peer side (`herdr_telegram.py`).** Every peer-to-hub request now goes
through `hub_call()`. With `{"hub_mode": "pull"}` in `herdr-relay.json`,
`pull_call()` writes the request to `CONFIG_DIR/relay-spool/<id>.json`
(mode 0600, written to a temp name and renamed in; the 32-hex id starts with
the time so names sort in request order) and polls for `<id>.answer` for
`PULL_WAIT` (30 s). An answer with `error` raises the same `StoreError` a
push would; no answer returns `{"queued": true, "request_id": …}`, and the
CLI adds a note and exits 0 (and skips `end-session`'s local kill, which
needs `deletion: sent`). `sweep_spool()` drops answers nobody collected after
an hour and unanswered requests after a day. Without `hub_mode`, `hub_call`
is the old `relay_call(hub, …)`. `telegram_configured()` and `run_prune`
treat a pull peer like a push peer (`hub_configured()`).

**The peer's forced command.** `serve_relay(None)` now serves only
`PEER_RELAY_ACTIONS` = `inspect`, `deliver`, `desk`, `watch`, `answer` and
refuses anything else before inspecting a terminal (before, an unknown action
inspected the address and failed as `STALE_LINK`). `read_relay_request` reads
the first line and, if it is `watch`, returns without waiting for EOF; every
other request is still read to EOF, so a pushed request with embedded
newlines is unaffected. `watch` (`serve_watch` over `LineChannel`, raw
descriptors and `select`, newline-delimited JSON) sends `{"watch": "ready",
"protocol": 1}`, then each unanswered spooled request once per session as
`{"request", "id", "created"}`, a `ping` after 20 s of quiet, and ends after
15 minutes (so the next session runs the current release) or at EOF. It
accepts only `{"action": "answer", "id", "result"}` lines; anything else gets
an error line and is ignored. `store_answer` writes the answer with
`os.link` from a temp file, so a second answer for the same id (or for an
unknown or collected id) is `ignored`, then removes the request file. The
protocol relies on the hub sending nothing after `watch` until `ready`
arrives: the first line is read through Python's buffered stdin and the rest
through the raw descriptor.

**Hub side (`relay_poll.py`, `deploy/telegram-relay-poll.service`).** One
thread per peer marked `"pull": true` (two-way only; outbound-only peers are
skipped) holds `ssh … <alias> telegram-control` with `ServerAliveInterval`
and sends `watch`. Each request runs through
`herdr_telegram.serve_peer_request(peer, request)`, the body of the old
peer-key branch of `serve_relay`, split out: the peer's name comes from the
hub's config, never the request, and two-way requests still inspect the live
terminal through the relay first. The result (or `{"error": …}` for a
`StoreError`, OS, SSH or malformed request) is recorded under
`controller_state` `herdr-pull:<peer>:<id>` before it is sent back, so a
request streamed again after a dropped session is answered from the record
and runs once; rows older than 7 days are deleted at start. A peer that
answers `watch` with nothing in 20 s gets its stdin closed; an older relay
then fails on the missing `address`, and the poller logs it and retries in 10
minutes. Other failures back off 2, 5, 15, 30, 60 s; silence over 60 s ends
a session. The process exits after 6 hours (`Restart=always` starts the
current release) and idles, rather than exiting, when no peer is marked pull.
It is a separate user unit, outside the controller's supervisor: installing
or restarting it never restarts the controller. No schema change, no card
kind, and nothing the running daemons read.

Delivery is at least once between "ran" and "recorded": a hub crash after
`handle_action` and before the `controller_state` write runs the request
again on the next session. The keyed actions (`text`, `voice`, `photo`
with their keys; `link` reusing the active binding) are idempotent; a
`reply` would be queued again.

**alert-owner (merged from tooling/owner-alert, #50).** `serve_owner_alert`
is registered as `PEER_REQUEST_HANDLERS["owner-alert"]`, so a pushed alert
and one pulled by `watch` are served by the same code with the peer name the
hub supplies. `send_owner_alert` calls `hub_call(request, timeout=40)`
whenever `hub_configured()`: a pull peer spools the alert and, if the hub
has not answered in 30 s, `alert()` records it as sent with the outcome
`queued for the hub`; its event id makes the receiver's
`owner-alert:<source>:<key>:<event>` operation deliver it once. The peer's
forced command now refuses an `owner-alert` sent into it with the generic
"supports only …" (the #50 test asserting its own wording was updated).

**Hub cutover: delete every topic, keep the icons** (owner, 2026-12-04:
fresh start, option B). `herdr-telegram retire-topics --dry-run` (in
`topic_icons.py` and `retire_topics`) lists every topic the receiver knows
in its active bound groups: every `surface_bindings` thread above 1 in any
state, plus threads seen only in `telegram_updates` (topics made by hand),
minus those whose `deleteForumTopic` the outbox already sent. The Bot API
cannot read a topic's icon, so the icon comes from the receiver's stored
updates: `forum_topic_created` (on the service message, or as
`reply_to_message` of ordinary messages in the topic) gives name,
`icon_color` and `icon_custom_emoji_id`; the latest `forum_topic_edited`
wins for the emoji (`""` = removed) and name. A topic with no such message
is `icon_known: false`. Each entry also has `kind` (`lead` from the
`herdr-lead:*` rows, `herdr`, or `other`), `machine` (the peer, or
`--machine`/the hostname for the receiver's own terminals), `desk`, and
`space` (inverse of the receiver's `spaces` map). The dry run writes this to
`topic-icons.json` (0600) and queues nothing. `--delete` refuses without
that record or if a topic appeared since, then in one transaction revokes
every active binding on those threads and queues `deleteForumTopic` as
`retire-topic:<chat>:<thread>` (plain outbox calls the running sender
already handles; a missing topic converges). It is its own command: no
install or other command runs it. Group photos are not touched.

On the new hub, `link_topic` passes `topic_icons.icon_for(group, name,
machine, desk)` to `createForumTopic`: a lead topic takes the recorded lead
icon of the same desk (same machine first, else the only one), any topic the
recorded icon of the same name in the same group. If Telegram rejects the
icon (a bot may only use the forum-topic icon stickers; `icon_color` is one
of six values), the topic is created without it. This replaces the earlier
`prune --all` (close), which is gone.

Runbook: [docs/guides/hub-cutover.md](guides/hub-cutover.md).

Verified with unit tests (`tests/test_relay_pull.py`, 23;
`tests/test_topic_icons.py`, 10): no hub returns `queued` within the wait, exit 0, the
request kept; an answer reaches the waiting caller and is cleaned up; an
error answer raises; a duplicate, unknown, collected or malformed answer is
ignored or refused; the sweep; push unchanged without `hub_mode`; prune
refused on a pull peer; the peer refuses `link`, `text`, `reply`,
`owner-alert`, `prune` and no action without inspecting; a real
`herdr_telegram.py relay` process streams a request, refuses a `deliver`
line inside `watch` and stores the answer; `pull_peers` takes only two-way
peers marked pull with a valid alias; a repeated request runs once per peer;
errors become error answers; the handler hook; against real peer processes,
five requests answered in order, a session killed mid-request resumes
without loss or a second run, a crashed caller's request answered once over
two sessions, an older peer recognised and backed off; a pull peer's
`alert-owner` spooled, collected by a real watch session and queued once to
the owner's chat on the hub, and with no hub reported `queued for the hub`.
Icons: the latest edit wins and an empty edit clears; lead, Herdr and
hand-made topics are listed with icons, space and desk, already-deleted and
unbound-group topics left out, unseen ones `icon_known: false`; the dry run
writes a 0600 record and queues nothing; `--delete` refuses without the
record or with a new topic, then revokes and queues one delete per topic;
refused on a relaying host and absent from `herdr-host.py`; `icon_for`
matches a lead by desk and a topic by group and name; a link passes the icon
to `createForumTopic` and retries without it when Telegram rejects it. Nothing was run
against a real hub, peer or Telegram.

## Owner alerts from unattended jobs (December 2026)

Every `herdr-telegram` command needed a live Herdr agent, so a systemd timer
could not tell the owner a website was down (the 2026-12-03 reservations
outage went unnoticed for 6 h 20 min). `herdr-telegram alert-owner --key K
--state down|up [--text T] [--remind-minutes N]` (`owner_alert.py`) is
dispatched before `main` inspects a terminal, so it needs none.

**Sender.** One JSON record per key under
`$XDG_STATE_HOME/telegram-control/owner-alerts/` (default
`~/.local/state/…`), updated under an `flock` on `.lock`. `transition`
starts a new record on each state change and `due` decides what to send:
an un-notified `down` sends the down alert, a notified `down` sends a
reminder once `last_sent` is `--remind-minutes` old, an un-notified `up`
that follows a notified outage sends the recovery with
`since - down_since`. A first `up`, or an `up` after an outage the owner
never heard about, is recorded as already notified. The record keeps the
last hour of send times across changes, so a flapping key stays limited (6
per key per hour); `.overall.json` limits all keys to 20 per hour. A
message that is limited or fails is not marked notified and is retried on
the next run. Each message gets an event id stored in the record before
sending and reused on retries.

**Transport.** With `hub` in `herdr-relay.json` (or `hub_mode: pull`, see
the pull relay notes), `send_owner_alert` calls `hub_call(…, timeout=40)` with `{"action":"owner-alert","key","event","text"}`.
Without a hub but with a paired `config.json`, the host is the receiver and
the message is queued locally under the short hostname. Otherwise it raises
`NotConfigured`.

**Receiver.** `serve_relay` handles `owner-alert` before it reads
`address`, so the action needs no terminal. `serve_owner_alert` refuses
the hub→peer direction (no `--peer`) and peers not in `peers`.
`queue_owner_alert` accepts exactly the four keys, a key matching the
text-key pattern and an event id of `[a-z0-9-]{1,40}`, and sends to
`config["chat_id"]` only if it is positive and equals `owner_user_id`
(a private chat with the owner, never a group). It cleans the text
(printable characters only, no bidi overrides, whitespace collapsed),
prefixes the authenticated peer name, caps it at 1,000 characters, sends
no `parse_mode`, and disables link previews. Operation id
`owner-alert:<peer>:<key>:<event>` makes a retry a no-op. A
`controller_state` row `owner-alert-rate:<peer>` caps each peer at 30 per
hour. Opening the action to outbound-only peers does not change
`outbound_terminal`'s list: the other actions still go through it.

**Failure semantics.** `owner_alert.run` catches everything and exits 0
with one `alert-owner: …` line on stderr. Only argparse errors (bad key,
state, missing flag, non-positive interval) exit 2.

**Mixed versions.** No schema change, no new card kind and no worker-side
code: the receiver handles the action in the per-call relay process, and
the outbox carries an ordinary `sendMessage`. An older receiver fails the
request with a `KeyError` on `address`; the sender logs it, keeps the alert
pending and retries each run until the receiver is updated.

**Example.** `docs/examples/owner-alert/` has `owner-alert-check KEY
COMMAND...` (exit 0 is up; the last five output lines become the detail)
and a 60 s user service and timer. `docs/guides/owner-alerts.md` explains
installation. Verified with `tests/test_owner_alert.py`: change-only
alerts, reminder spacing and its option, recovery duration, no recovery
for an unreported outage, retry with the same event id, per-key and
overall limits, text cleaning and caps, the receiver's owner-only chat and
field allow-list, peer relay from two-way and outbound-only peers, refusal
of unknown peers and the hub direction, and the not-configured exit 0 via
a real subprocess.

## Desk groups: a desk's own group before its space's (December 2026)

Owner decisions 2026-12-04 (`tc-water-group`: one Telegram group per MMC
project; `tc-hq-group`: HQ gets its own group) need a finer key than the
Herdr space: every MMC project desk runs in space "MMC". The receiver's
`herdr-relay.json` may carry `"desk_groups": {"<key>": <group>}`.

`desk_group_map()` reads and validates it on every load. A key is an absolute
desk folder (checked with `desk_path`, so no `..` or control characters) or
`<machine>:<folder>` with a host-name-shaped machine. A value is a non-empty
group display name (whitespace collapsed), or a chat id: an integer, or a
string of digits with an optional leading `-` (so a group literally named
"2024" must be given by chat id). A bad entry, a duplicate after
normalisation, or a `desk_groups` that is not an object is skipped and
returned as a problem line; each line is printed to stderr once per process.
Nothing is fatal. `desk_group(terminal)` tries `<machine>:<desk>` then the
bare desk, where the machine is `terminal_machine(address)` (the receiver's
peer key) or, for a local terminal, `topic_icons.local_machine()`.

`select_group(..., desk=, notes=)` now tries: explicit `name`; the desk group
when exactly one bound group matches (by chat id, else case-insensitive
name); the space group; cwd; `default`. A desk group that matches no bound
group, or several, falls through exactly like an unbound space group and
appends a sentence to `notes`. `link_topic` passes `desk_group(terminal)`
(never for an outbound-only terminal, which has no desk label the receiver
checked), and `handle_action`'s `link` returns the notes as `group_note`.
Lead topics go through `link_topic`, so they use it too; so does any session
whose terminal carries a `desk` label, lead or not. In `serve_peer_request`
the peer's `group` is filled in for `--group` only when `routes_by_map` is
false (no desk entry for the terminal and no space routing), so a mapped desk
on a hub without `spaces` still reaches its group. A desk with no entry, and
a hub with no `desk_groups`, route exactly as before.

`herdr-telegram check-groups` (receiver only, read-only) prints each
`desk_groups` and `spaces` entry with the bound group it resolves to, the
bound group names, and every problem (bad entries, groups not bound or
ambiguous, non-string space values). The additional `bound_group_rights`
list reports every bound group by name and chat ID, with the receiver bot's
`status`, `can_manage_topics` and `can_change_info` from Telegram's
`getMe` and `getChatMember` calls. Absent permission fields are JSON null,
not false. A failed lookup leaves that group's rights unknown and adds a
problem without printing the API error or token. It exits 1 when there are
problems. The mapping report remains unchanged. Focused tests cover member,
creator and administrator responses, omitted fields, a failed lookup and
continued reporting of other groups.

Mixed versions: the map lives only in the receiver's config, and no schema,
card kind or worker-side state changed. An older receiver ignores the key.
An older peer's `inspect` has no desk labels, so its sessions go by `spaces`.
`group_note` is a new reply field; older CLIs print the reply as JSON, so it
shows as is.

Verified with unit tests only (`tests/test_herdr_telegram.py`,
`HerdrDeskGroupTests`): the desk group wins over space, cwd and peer default
for a lead and for a worker with the label, an explicit `--group` still wins,
and an unlabelled session goes by space; a lead topic is created in the desk
group through `handle_action`; `machine:desk` beats the bare folder and a
local terminal uses the host's short name; a chat id (int or string) names
the group; an unbound desk group falls back to the space with a
`group_note`, and without `spaces` to cwd then the peer default; an unmapped
desk with no `spaces` still gets the peer's group; six kinds of bad entry are
reported and skipped while the good one routes, and a non-object map is
ignored; `check_groups` reports bound and unbound entries. Nothing was run
against a real receiver; the cutover runbook (`docs/guides/hub-cutover.md`)
carries the example map for hq-bot.

## Mac bot: a Mac-only receiver for Mac Herdr sessions

Owner decision 2026-12-04 (tooling ask `tc-mac-replies`, option B): a separate
Mac-only Telegram bot that the Mac itself polls, so Telegram, not a bot
machine, vouches that a reply came from the owner. Guide:
`docs/guides/mac-bot.md`.

A Mac bot is the ordinary receiver (`telegram_control.py run`: collector,
handler, store, outbox) on the Mac with its own token. It is on when the
private `config.json` says `"mac_bot": true`; without that key nothing
changes. `mac_bot.py` holds the differences; the shared modules call it at
four points:

- `telegram_bridge.read_token` / `store_token` use
  `mac_bot.token_service()`: the Keychain service named by the config key
  `token_keychain_service` (validated), else the legacy
  `telegram-bridge-bot-token`. A Mac bot's token lives in
  `telegram-control-mac-bot-token`, so a legacy item holding a token another
  receiver now polls is never used. The Linux `0600` file is unchanged.
- `telegram_bridge.update_authorization_failure`: after the shared chat and
  owner-id checks pass, a Mac bot also refuses (`mac_bot.update_refusal`)
  forwarded messages (`forward_origin` and the older `forward_*` fields,
  `is_automatic_forward`), `via_bot`, `sender_chat`, and any sender or tapper
  without `is_bot: false`. The collector stores only the id and the reason;
  the handler-side call refuses them again.
- `telegram_control.collect_once`: an authorized update reaches the handler
  only if `mac_bot.admit` says so: a Herdr-bound topic, a callback query
  (tokens are owner-bound and checked by the handler), or a `/` command in a
  forum's General topic (to authorize and `/bind` a group). The rest is
  stored under the existing `held_for_mac` key and never run.
- `herdr_telegram.relay_call` and `serve_relay` call `mac_bot.refuse_relay()`
  first, and `main` ignores `hub` on a Mac bot. No bot machine's relay
  request is handled, no relay is called (so a binding on a peer can never be
  delivered from the Mac), and session commands post through the Mac's own
  store.

`deploy/herdr-run.py` queues `request-restart` after a self-update on a Mac
with the Mac bot's LaunchAgent, as it already did for the Linux receiver
service, so worker-side code reloads once idle. `mac_bot.py setup` refuses to
run over an earlier install's `config.json` or store or a
`local.telegram-bridge` LaunchAgent; it then pre-writes the two config keys,
runs the shared `telegram_bridge.setup_command` pairing, and points
`handler_path` at the stable `app/on_message.py`. `launch-agent` renders
`deploy/local.telegram-control-mac-bot.plist` (label
`local.telegram-control-mac-bot`, logs `telegram-control-mac-bot*.log`).
`check` prints a secret-free JSON report.

Switching Mac posts over is the owner moving the Mac-only
`mac-relay-entry.py` aside: `herdr-run.py` then dispatches `herdr-telegram`
to the app's `herdr_telegram.py`, which on a Mac bot uses the local store.

No schema change, no new card kind, no new Telegram command. Hub and peers
are unaffected: every new branch is gated on `"mac_bot": true`, which only a
Mac bot's config holds. Mixed versions: an older release on the Mac ignores
`mac_bot` and `token_keychain_service`, so a Mac bot must not run older code
(it would read the legacy Keychain item and run held updates); the
LaunchAgent runs the stable `app` link, which only moves forward.

Verified with unit tests only (`tests/test_mac_bot.py`, with fakes for
Telegram, Herdr Core and the relay): only the owner's own messages are
ingested, and a non-owner, a forward (three forms), `via_bot`, `sender_chat`
and a bot sender are refused with their reason and no text stored; the
handler-side check refuses a forward and the hub's behaviour is unchanged;
button taps by others or by bots are refused; only Herdr topics, General
commands and taps reach the handler; relay requests (`deliver`, `inspect`,
a peer's `text`) are refused before Herdr Core, delivery or the store are
touched; a peer binding is never delivered or relayed; the CLI ignores a
configured hub; a typed reply, a transcribed voice note and a button answer
are each delivered into the local session through `hc send`; the Keychain
service switch, the setup refusal, and the rendered LaunchAgent. Nothing was
run on a Mac.

With the pull relay (`tooling/telegram-hub-pull`) on the same branch, the Mac
bot's guard sits in `hub_configured()`: on a Mac bot it is always false, so
posts, `alert-owner`, `prune`, `retire-topics` and `check-groups` all act on
the Mac's own receiver whatever `hub` or `hub_mode` says. `hub_call` (push or
pull spool) and the refactored `serve_relay` call `mac_bot.refuse_relay()`
first, as `relay_call` does. Resolved in the rollup branch
`tooling/rollup-2026-12-04`; verified by the full suite there, not on a Mac.

## Herdr terminals put `~/.local/bin` first on PATH (December 2026)

On mmc-bot, `desk spawn` failed with `herdr-spawn: 54: hc: not found`. A worker
there also decided that `gate` was not installed and skipped a heavy build. The
three files were in `~/.local/bin`, but terminals did not have that folder on
their PATH.

Cause: `herdr-core serve` runs as a transient systemd user unit
(`hc-serve-*.service`). Its environment comes from a file captured from whoever
first started it, and every terminal it starts inherits that environment. The
`PATH` that `hc exec /usr/bin/env` returned (read-only, 2026-12-04):

| Host | Server `PATH` |
| --- | --- |
| hq-bot | `~/.local/bin` first |
| lovely-bot | `~/.local/bin` first |
| mmc-bot | system default only: `/usr/local/sbin:…:/snap/bin:/snap/bin` |

On every host, `herdr-core connect` processes started by a peer's ssh have the
sshd default PATH, and so does the systemd user manager. A server started by
that path, not from a login shell, gets the default PATH. All three hosts run
the same templates and release (`9f5503a`): Claude through `herdr-account`,
Codex through `~/.local/bin/codex`. lovely-bot also has a host-only `fable.md`
template that starts `claude` directly.

Fix, in three places:

- `deploy/herdr-run.py` sets `PATH` to `~/.local/bin` first (deduplicated,
  `os.defpath` if unset) before it dispatches anything. That covers every
  agent a Herdr template starts: `herdr-account` for Claude and the Codex
  wrapper's Herdr branch both run through it. It also covers the installed
  `herdr-spawn`, `herdr-show`, `herdr-tree`, `herdr-resume` and
  `herdr-telegram` commands. Takes effect once a host self-updates. No
  reinstall and no restart.
- `herdr-spawn` calls `$HOME/.local/bin/hc` and falls back to `hc` on `PATH`.
  If neither exists, it exits 127 with a clear message before it starts
  anything. `resource-gate.py` resolves `hc` the same way for `gate check
  spawn --on` and the spawn hook.
- `herdr-host.py check` adds `terminal_path`. It runs `~/.local/bin/hc exec
  /usr/bin/env`, which reports the server's environment rather than the
  caller's, and sets `ok` to false when that `PATH` lacks `~/.local/bin`. A
  missing `hc`, an unreachable server, or output without `PATH=` is reported
  `checked: false` and passes. A finding fails only `check`, with exit 4 after
  codes 1–3. `install` keeps its exit code, so the self-updater is never
  blocked.

The server's PATH itself is set on the host. The launcher fix covers agents
but not a plain shell in a terminal. mmc-bot's server needs to be started again
from a login shell.

Verified: `tests/test_herdr_spawn.py` now runs herdr-spawn with
`PATH=/usr/bin:/bin` and `hc` only in a temporary `HOME/.local/bin`. A missing
`hc` exits 127 and never calls `herdr-show`. `tests/test_herdr_host.py` covers
`terminal_path` (missing, present, unreachable, empty), check's exit 4 against
install's 0, `local_bin_first`, and a dispatched command that receives
`~/.local/bin` first when it starts with `PATH=/usr/bin:/bin`. A real `check`
on hq-bot reports `terminal_path.ok: true`.

## Self-update stays quiet, borrows the installed release, leaves no downloads

Akasha's availability timer on mmc-bot runs `herdr-telegram alert-owner` every
five minutes, and its log showed `Cloning into
'.../.download-*/checkout/vendor/ai-accounts'`. alert-owner fetches nothing
itself. Every installed command goes through `deploy/herdr-run.py`, whose
`refresh` checks origin main at most every five minutes and, when main has
moved, clones the new release, ai-accounts submodule included, before it
dispatches. The log line came from the update to cd4bc2f at 12:28 PST on
2026-12-04. A clone happens once per new main, not on every call, and mmc-bot
had no `.download-*` directories left (260 MB in the install directory, 24
releases). What did need fixing:

- git's progress went to the dispatched command's stderr, so the clone looked
  like alert-owner's own output. `git()` now captures it and puts only the last
  line in the "update check failed" message.
- The new release was cloned from the network in full. It now clones with
  `--reference-if-able` the installed release, and submodules borrow from that
  release's own modules (`submodule.alternateLocation=superproject`,
  `alternateErrorStrategy=info`, so a release without them falls back to a
  plain clone). Before the rename, every repository is repacked and its
  `objects/info/alternates` removed, so deleting an old release never breaks a
  newer one.
- A failed check was retried on every call, paying the network timeouts each
  time. `.last-update-check` is now touched before the check, so a failure
  waits out the same five minutes. A pending receiver reload still retries
  on every call.
- A download killed mid-clone (a timer's stop timeout, for example) left its
  temporary directory behind. SIGTERM now unwinds through the
  `TemporaryDirectory` during the update. Each check also removes `.download-*`
  older than an hour, under the update lock, so only a dead updater's leftovers
  match.

Takes effect once a host self-updates. No reinstall and no restart.

Verified: `tests/test_herdr_host.py`. The existing update test now asserts an
empty stderr on the call that installs a new release, removal of a two-hour-old
`.download-*` while a fresh one stays, and no retry on the call after a failed
check. A new test builds an upstream with a real submodule. The update's stderr
is empty, the new release's submodule is checked out, no `alternates` remain,
and both repositories pass `git fsck` after the old release is deleted. Both
tests fail against the previous `herdr-run.py`, one with the same `Submodule
'vendor/ai-accounts' ... registered` text Akasha saw. A scratch run showed the
superproject and the submodule both pointing at the installed release's
objects before dissociation.

## Remote test runs: `gate run --remote` (December 2026)

hq-bot has one heavy slot, and test runs queued on it for most of a busy day,
while mmc-bot (8 CPUs, 4 heavy slots) and lovely-bot (8 CPUs, 2) sat idle. The
owner allowed agents to run tests on other machines.

`gate run --remote auto|<machine> [--wait] [--needs browser] [--time-limit MIN] CMD`, run
inside a git worktree, ships the working tree to another machine over `hc exec`
and runs CMD there, in that host's own gate:

- **What is shipped:** every file `git ls-files --cached --others
  --exclude-standard` lists that exists, recursing into checked-out
  submodules: HEAD plus uncommitted edits and new files, without ignored files,
  deletions applied. It goes as a tar.gz in chunks of 6 MB, because
  `hc exec -i` takes at most 8 MB. A submodule that is not checked out locally
  is not shipped. No `.git` is shipped; before the command, the sandbox turns
  the tree into a one-commit repo (`gate run --remote snapshot`), so tests that
  ask git about their checkout work, but its HEAD is not the caller's and
  uncommitted edits show as committed.
- **Where and how the command runs:** in the caller's directory relative to
  the repository root, as a local `gate run` does (so `--remote auto` behaves
  the same when it falls back to the local gate). The caller's first line says
  which: `the command runs in its root` or `the command runs in portal/ (the
  caller's directory, not the root)`. A caller in `portal/` therefore runs
  `npm test`, not `cd portal && npm test`. If nothing shipped lies in that
  directory, the run exits 1 with `the caller's directory (...) is not in the
  shipped tree`. The command runs under `bash -o pipefail` (plain `sh` only
  where the sandbox has no bash), so `failing-tests | tail` exits with the
  tests' status. Before 2026-12-09 it ran under `/bin/sh` and such a run
  exited 0; two failed runs were read as passes. Local `gate run '<cmd>'` had
  the same fault through `$SHELL -c` and now adds `-o pipefail` for bash and
  zsh, and uses bash when `$SHELL` is `sh`, `dash` or unset; another shell
  (fish) is left as it is. A consequence: a producer killed by SIGPIPE
  (`long-output | head -1`) now fails the run with 141. The pipefail part is
  destination-side code, so it applies on a machine once its installed gate
  is updated. Tests: a failing command piped to `tail` exits with its own
  status locally and through the fake transport; a subdirectory caller runs
  in that subdirectory and is told so.
- **Which repos:** only those whose remote URL names one of `remote_repos`
  (default: workflow-desks, telegram-control, resource-guard, herdr-flow,
  limits-dashboard); anything else exits 1 before contacting a machine.
- **Which machine:** `auto` probes every connected `hc machine` in parallel
  and picks the most guest-available heavy slots, then the most CPUs. A
  destination advertises zero guest slots when overloaded or when a local
  waiter has a fresh heartbeat. Otherwise it subtracts the held slots and
  the reserved slot from its capacity. A machine without a
  working sandbox or an installed gate is unusable. With `remote_order` set in the gate config (a
  list of machines; empty by default, because the repo names no machine),
  `auto` instead takes the first listed machine with a guest slot and
  otherwise tries the local gate. It reports each destination's refusal or
  lack of capacity. With `--wait`, a caller queued locally checks the listed
  machines again on each poll and leaves the local queue if one has a free
  slot. A `remote_order` naming only this machine means no remote machine.
  hq-bot sets `["mmc-bot", "lovely-bot"]`:
  the desk suite took 124 s on mmc-bot (m7i) against 321 s on lovely-bot
  (t3a). With no connected destination, or when every configured destination
  validates but is busy, `auto` can use the local gate. If destination checks
  fail and no compatible destination can take the job, it refuses. A named
  machine always refuses on failure. A host names itself by its desk machine
  name (`~/.config/desk/machine`) or its hostname.
  The fake-transport tests cover a remote slot opening during a local wait,
  a stale waiter on a destination, and separate busy and unreachable messages.
- **Browser jobs:** `--needs browser` with `--remote auto` first considers
  compatible hosts with both a free heavy slot and an executable Chromium or
  Chromium headless shell in their Playwright cache. It ranks those hosts by
  the usual rules, including `remote_order`. If none qualify, the usual host
  selection applies among runners that support the browser profile. Older
  probes omit the browser field and cannot take a browser-profile request.
  With a named destination, `--needs browser` uses the profile without changing
  host selection. The probe does not check the browser revision
  against the job's Playwright version. Bring the Playwright package with the
  worktree and use a compatible cached browser. Local admission and the
  standalone browser capture scripts' 4,718,592 kB memory floor are unchanged.
- **Use the installed destination runner.** Each call invokes
  `~/.local/bin/gate remote-v2` through the existing authenticated `hc exec`
  connection. The probe verifies protocol 2, an enabled gate, Linux systemd
  support and the sandbox. New callers also require the destination to
  advertise workspace and log limits. The request carries a bounded JSON spec and tar.gz
  data only. The destination validates the repository label, working-directory
  path, run duration, upload offsets, compressed and expanded sizes, file
  count and archive paths. It stages up to 16 jobs with up to 64 MiB compressed
  and 256 MiB expanded per job. If the destination lacks a compatible runner
  or the sandbox, it refuses.
- **The destination starts its own transient unit.** It uses
  `gate-remote-<run id>.service` in `gate-background.slice` with `Nice=10`,
  `RuntimeMaxSec` (time limit plus queue time), `MemoryMax=2G`,
  `MemorySwapMax=0`, `TasksMax=512`, and `OOMPolicy=continue`. The runner
  checks the unit's configured cgroup limits and acquires a host heavy slot
  before extracting the tree with tarfile's data filter. It launches the
  command through Bubblewrap. An OOM kill is reported to the caller from the
  unit's `memory.events`.
- **Upgrade callers and destinations together.** An older caller still
  has its old authenticated shell route. The v2 protocol changes how the
  supported command path runs and does not change the user's `hc exec`
  privileges. Avoid using it with a worktree containing secrets or files
  that should not leave the caller.
- **The command runs in that unit, not in the host's gate.** An installed gate
  runs what it admits as `systemd-run --user --scope --slice=gate.slice`, which
  moves it out of the caller's cgroup; a command run through it escaped the
  unit's limits (the first version did this: 600 processes and a 2.6 GB hog both
  ran on mmc-bot and lovely-bot). So the runner takes the slot by running
  `remote-v2 hold` through the host's `~/.local/bin/gate run --pool heavy
  --name <repo>@<caller host>`: the gate holds the slot's lock for as long as
  `hold` runs, `hold` writes `held` in the run dir and waits for `release`, the
  runner's exit, or the run dir's removal. Once `held` appears the runner
  starts the sandbox itself, as its own child, so `MemoryMax` and `TasksMax`
  cover it; when the command ends it writes `release` and the gate frees the
  slot. The destination owns admission and reports a capacity refusal as
  exit 75. Its `gate status` shows the lease while the command runs. If the
  gate lets go of the slot early, the runner ends the command.
- **Limits inside the sandbox too:** the command starts under `prlimit
  --as=<remote_memory_max> --nproc=<remote_tasks_max>`, so `RLIMIT_AS` and
  `RLIMIT_NPROC` apply inside the sandbox in addition to the unit limits. A single 2.6 GB allocation therefore fails with
  `MemoryError` before the cgroup sees it; two 1.3 GB processes reach the
  unit's `MemoryMax` and get the OOM note. `RLIMIT_NPROC` counts processes per user
  namespace, so the sandbox requires its own (`--unshare-user`, not `-try`);
  otherwise it would count every process of the user on the host: on
  mmc-bot, `prlimit --nproc=512 node -e ...` outside a sandbox aborts on its
  first thread. `RLIMIT_AS` counts reserved address space, not use; node 24
  can start under 2 GB there, but large virtual reservations can fail.
  `--needs browser` gives the remote job at least 2 TiB of virtual address
  space so Chromium can reserve space for V8. It does not change the unit's
  physical `MemoryMax`, swap cap, or process cap. Ordinary remote jobs still
  use the configured `remote_memory_max` for `RLIMIT_AS`.
- **Guest admission:** The destination reads the source host from the existing
  lease origin (`hq-bot/tNNN:/path/to/worktree`, or `hq-bot:/path/to/worktree`
  outside Herdr). The name still appears as `workflow-desks@hq-bot` in status.
  A foreign run needs two free heavy slot locks and no live, polling local
  waiter. Heavy admissions share a lock while the guest checks for a spare slot.
  The guest keeps one slot and releases the spare before the next admission. Guests that cannot enter receive a refusal even with `--wait`.
  Auto selection uses guest capacity when choosing a host and can fall back to
  its local gate. Local commands use the existing slot count and queue.
- **Output and exit code:** The caller uses the destination status and streams
  from the `hc exec --json` response. A transport success can carry a refused
  destination operation. A failed stage, launch, admission or sandbox setup
  exits nonzero with its diagnostic on stderr. The sandbox signals the
  supervisor just before it runs the command, so the caller can send setup
  diagnostics to stderr even when it reads them with command output. A runner
  that disappears before reaching that point exits nonzero.
  The caller polls (`remote-v2 poll <offset>`, 0.2–1 s) because `hc exec`
  buffers output and stops at 600 s. The supervisor limits the combined
  command log to 8 MiB including its final limit message. If output exceeds
  the budget, it stops the job and returns 125. The command's exit code is
  preserved. Gate returns 124 at the time limit (default 30 minutes,
  `remote_time_limit_minutes`) and 137 if the runner dies without reporting.
  The installed runner sends SIGTERM at the job time limit and SIGKILL ten
  seconds later if necessary.
- **A caller that goes away:** every poll touches the run dir's `heartbeat`.
  The runner checks it every 2 s; when no poll came for 60 s (a caller killed
  with SIGKILL, a lost machine), it logs that, sends SIGTERM down the chain
  (SIGKILL 20 s later) and cleans up.
- **Cleanup:** the runner removes the work dir in `finally`, writes the exit
  code, stays until the caller has removed the run dir after its last poll (or
  stopped polling for 60 s), then removes the run dir itself; the service's
  `ExecStopPost` removes the whole run dir if the runner was killed; every `prepare` sweeps run dirs older than
  two hours whose runner is gone. SIGINT, SIGTERM or SIGHUP to the caller stop
  the remote run (SIGTERM down the chain, `bwrap --die-with-parent`), clean up
  and exit 128+signal.

Gate tests on hq-bot cover a full staging area, a runner that never starts,
and a holder that exits before admission. They also exercise guest refusal,
local use of the reserved slot, and automatic local fallback.
Run them with `gate run --wait 'python3 -m unittest discover -s tests -p test_resource_gate.py -k RemoteRunTest -v'`.

### The sandbox

The bots host production desks and credentials, so the command runs in
`bwrap`, itself started under `env -i` so the sandbox's PID 1 (bwrap, whose
`/proc/1/environ` the command can read) carries nothing of the host unit's
environment, with new user, PID, IPC, UTS and network namespaces (no
network; `--unshare-all` less the cgroup namespace, so `/proc/self/cgroup`
inside shows the run's unit), `--clearenv` with
only `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME=/tmp/.gate/home`,
`TMPDIR=/tmp` and `LANG`, `/usr` read-only, `/proc` and `/dev` read-only,
a size-capped workspace and only these `/etc` entries: passwd, group,
hosts, resolv.conf, nsswitch.conf, localtime, ssl, ca-certificates,
alternatives, ld.so.*, os-release, mime.types. When `node` on that PATH
resolves outside `/usr` (mmc-bot: `/usr/local/bin/node` links to
`/opt/node-v24.22.3-linux-x64/bin/node`), only that install's directory (the
parent of its `bin`) is bound read-only, never the rest of `/opt`; on mmc-bot
it holds node, npm, corepack, pnpm, agent-browser and Claude Code, owned by
`ubuntu`, and no credentials (npm's own `.npmrc` is empty). lovely-bot's node
is `/usr/bin/node`. When the destination's `~/.cache/ms-playwright` directory
exists at its normal path (not redirected by a symlink), the sandbox binds
just that directory read-only at the same path and sets
`PLAYWRIGHT_BROWSERS_PATH` to it. No other host-home files are mounted, and
the job's `HOME` is still scratch space. If the directory is absent or
redirected, the mount and environment variable are both omitted. Nothing
else of `/home`, `/etc`, `/run` or `/var` exists inside. The staged tree is a
read-only mount at `/tmp/.gate/input`. The sandbox
copies it to `/tmp/.gate/tree` before initializing Git and running the command.

The worktree, Git data, HOME, and temporary files share one
768 MiB tmpfs mounted at `/tmp`. Temporary paths resolve directly under
`/tmp`, as they do outside the sandbox. The namespace root is read-only and nested user namespaces
are disabled. This replaces writable host scratch space with bounded memory
that counts toward the job's cgroup cap. Large tests may run out of workspace
or reach that combined memory cap sooner. Without a working `bwrap` with
size-limited tmpfs support a host refuses remote runs. Tests supply a separate
fake installed runner.
`gate run --remote --net` is refused ("remote runs have no network; run
locally if a test needs it"): `--share-net` would share the host's network
namespace, and with it the EC2 metadata service and the instance role's
credentials. `gate run --net` without `--remote` is refused too, rather than
ignored.

Before this change, the deployed Gate selected mmc-bot for
`gate run --remote auto --wait` with a scratch Playwright script. The launch
failed because the sandbox could not see the cached Chromium headless shell,
even though a read-only host check found it. The regression tests cover host
selection and the mount arguments. After deployment, rerun the invented-HTML
screenshot with `--needs browser`. Require a remote host, a successful
Chromium launch under the existing resource limits, and valid PNG output.

Probed read-only on mmc-bot and lovely-bot (Ubuntu 24.04, kernel 7.0,
systemd 255), as the unprivileged `ubuntu` user through `hc exec`:

- `kernel.apparmor_restrict_unprivileged_userns=1`: plain `unshare --user`
  fails (`write /proc/self/uid_map: Operation not permitted`).
- `systemd-run --user -p ProtectHome=tmpfs -p PrivateNetwork=yes` starts but
  enforces neither: `~/.aws` stayed visible and the network open. The user
  manager cannot make the namespaces, and says nothing.
- `bwrap` (`/usr/bin/bwrap`, allowed by AppArmor's `bwrap-userns` profile)
  works. Seen from inside a real run on both bots: environment `HOME LANG
  PATH PWD TMPDIR`; `/home/ubuntu/.aws`, `.ssh`, `.config`,
  `/etc/environment` and lovely-bot's world-readable
  `/etc/lovely-bot-autonomy-broker.env` absent; network unreachable;
  `CapEff 0`, `NoNewPrivs 1`, `nice 10`; no `/run`.
- hq-bot has no `bwrap`, so it cannot be a remote target until it is installed.

Verified: `tests/test_resource_gate.py` (`RemoteRunTest`, `SandboxTest`) with
a fake `hc` that runs `exec --on M` locally under M's own HOME: the shipped tree
(edits in, deletions and ignored files out), auto choosing the freest machine,
the lease's source, exit codes, a relayed refusal, the time limit, the clean
environment, fallback with no connected destination, refusal when probes fail, the repo
restriction, the stale-dir sweep, and SIGTERM to the caller stopping the remote
command and leaving no run dir. Real runs: `gate run --remote mmc-bot` and
`--remote lovely-bot` of `python3 -c 'print(1)'` printed 1 and exited 0; SIGINT
to a remote `sleep 40` on mmc-bot exited 130 and left no process, run dir or
unit; workflow-desks' desk suite (437 tests) passed remotely on mmc-bot.

Verified after moving the command into the unit (December 4, 2026), with the
gate installed on both bots unchanged: on mmc-bot and lovely-bot,
`/proc/self/cgroup` inside the run was
`.../gate-background.slice/gate-remote-<run id>.service`, with `RLIMIT_NPROC`
512 and `RLIMIT_AS` 2 GiB; 505 of 600 forks started before `EAGAIN`; a single
2.6 GB allocation raised `MemoryError` and two touched 1.3 GB children were
both killed by the OOM killer (SIGKILL), the run exiting normally; during a
run the host's `gate status` showed the heavy lease (`telegram-control@hq-bot`,
the `hold` command), and afterwards no lease, run dir, unit or process was
left, the timers unchanged. `RemoteRunTest` asserts the cgroup with a real
user manager and a fake host whose gate scopes into `gate.slice`, as an
installed one does; `SandboxTest` checks the rlimits and the cgroup inside a
real bwrap.

## Claude's auto-mode setup dialog: off in Herdr, reported as blocked (December 2026)

Claude Code 2.1.337 opens "Teach auto mode about your environment?" in an idle
`--permission-mode auto` session after a turn. It waits for a person, offers to
scan shell history (on by default on its second screen), and leaves the status
it reports to Herdr (OSC 7501) at `done`. `hc send` then types into the dialog
and the message is lost (`started: false`). It blocked a worker on mmc-bot and
three renewed leads on mmc-bot and lovely-bot.

**The setting.** Read from the 2.1.337 bundle
(`@anthropic-ai/claude-code/bin/claude.exe`), not from the docs, which do not
mention this dialog. The dialog shows only when `zB()` is true, and `zB()` first
requires `Ide()`:
`CTt() && Ct().skillOverrides?.["auto-mode-setup"] !== "off"`, where `Ct()` is
the merged settings from every source. Whether a session may show it at all is
also computed from `zB()` when the session starts. So
`{"skillOverrides": {"auto-mode-setup": "off"}}` in any settings source turns
it off. It also turns off the `/auto-mode-setup` command. It does not change
auto mode or any permission. The same code also skips the dialog when
`autoMode.environment` has entries, and when `autoModeEnvSetup.dismissed` is set
in `~/.claude.json`, which is what "Don't show again" writes. Checked: `claude
-p --settings '<that json>' /auto-mode-setup` prints `Skill "auto-mode-setup"
is disabled via skillOverrides`, so a `--settings` JSON reaches the same merged
settings.

**Where it is applied.** Every Herdr-launched Claude passes through this repo:
`desk spawn`, `desk renew` and `herdr-spawn` start `hc` with the `claude`
template, whose command `install` wraps as `herdr-account claude …`
(`deploy/herdr-run.py`). `herdr-resume` starts `~/.local/bin/claude --resume`.
Both now put `--settings '{"skillOverrides":{"auto-mode-setup":"off"}}'` right
after the claude executable (`herdr_accounts.unattended_claude`). The owner's
own `claude` in an ordinary terminal is unchanged. Machines pick this up when
`herdr-run` self-updates after the merge. Sessions already running keep the
dialog until they are restarted, unless the setting is also placed in a
machine's settings.

**Reporting it.** `herdr_screen.blocking_dialog` reads a screen: when the
bottom of the screen is a modal box (a row of `▔` with no prompt box below it),
it returns `setup dialog` for Claude Code's setup and onboarding titles and
`dialog: <title>` for any other modal. `inspect_terminal` reads the screen
(`hc read`) only for Claude Code (`claude-code`) and only when Herdr says
`idle` or `done`. Other agents' screens are never read: the check knows Claude's
prompt box, and an idle Codex screen with a row of `▔` above its composer was
read as a modal and became `blocked` (mmc-bot t5f, caught in review). A read that
fails or times out keeps Herdr's own status, so delivery, opening a topic and
teardown never fail on the screen check. When a modal is open, the
terminal's status becomes `blocked: setup dialog`. That status is not
deliverable, so the Telegram inbox retries quietly instead of typing into the
dialog. A peer's `inspect` relays the same status, and an older receiver also
treats it as not deliverable. `hc` itself (herdr-core, from releases.herdr.dev)
still reports `done`. `desk watch` lives in workflow-desks and needs the same
check there. The test fixture `tests/fixtures/claude-auto-mode-setup-dialog.txt`
is a screen captured read-only from a renewed lead (only the transcript above
the dialog is replaced). `tests/fixtures/codex-idle-composer.txt` is that
Codex terminal's screen, its transcript cut and the `▔` row restored;
`ScreenStatusTest` checks that it is never read, that a failed read (StoreError
or HerdrBusy) leaves `done`, and that a Claude setup dialog still reads
`blocked: setup dialog`.

### Host-capacity worker starts

A desk can opt in to `workers: capacity` after upgrading both `desk` and
`herdr-spawn`. That worker launcher requires `gate launch-spawn` on the
destination host. Gate holds a host-local startup lock while it checks CPU,
memory and disk and while Herdr starts the terminal. A busy or disabled gate,
another in-flight start, or a failed check stops the launch. The lock is
released after launch and uses neither a heavy slot nor a session-count limit.
Legacy launches retain their existing behavior.

This does not change isolation or stop behavior for jobs. A remote heavy run
still has a destination-host heavy slot, time and process limits, and the
systemd memory cap where supported. The remote runner streams an end reason
back to the invoking tool without ending the Herdr session.

## Registered groups: one-tap bind of a known folder (December 2026)

The owner asked not to look up or type known folders when binding groups.
`telegram_control.py register-group --name <title> --folder <path>` records a
`forum_registration:<title>` row in `controller_state`; there is no schema
change. The handler offers it through the existing confirmation card
(`send_forum_binding_prompt`, the same path as the installer's seed). Four
moments trigger it:

- the owner's `new_chat_members` service message that adds the bot;
- a first message in an unauthorized group;
- the `authorize_forum` tap;
- a bare `/bind`.

A registration pinned to a chat ID matches only that chat. An unpinned one
matches an exact title (case and spacing aside), unless its folder is another
active group's workspace or no longer validates within the discovery roots.
Anything else falls back to the typed path. The confirmed bind pins the
registration to the chat ID (`mark_forum_registration_bound`). The owner's tap
is still required.

`my_chat_member` was considered and left out. Collecting it needs a new
`inbox_jobs.kind`, which the column's CHECK constraint turns into a table
rebuild: a mixed-version schema change for the running daemons. Every change
here is handler-side or CLI-side and reaches no daemon code, so no restart is
needed. The flow and its verification are in `docs/FLOW.md`.

Review fixes (same month). The tap, not the prompt, is where a registration is
claimed: `authorize_and_bind_forum_workspace(registration=<snapshot>)` re-reads
the row inside its `BEGIN IMMEDIATE` and raises `ForumRegistrationConflict`
(rolling back the authorization too) when it is pinned to another chat,
changed since the card, or its folder is another active workspace. Two
same-title groups prompted together therefore cannot both bind it; the handler
also re-checks the discovery roots, says why nothing was bound, and re-offers
whatever is valid now. `teardown_forum_workspace` clears any pin on the
removed chat. `register-group` now needs `--replace` to change an existing
unbound registration, and refuses names with control or bidi characters. A
bare `/bind` offers a registered folder with the Control agent enabled too.
Callback payloads now carry the registration snapshot (a dict) instead of its
name; the branch was never merged, so no older payload exists.

Verified: `tests/test_forum_registration.py`, 20 tests, all OK, each new test
failing before its fix. The full suite
has 742 tests; the same 4 voice/speech failures occur on `main` (732) under a
temporary HOME without the speech runtime, and there are no new ones.

## A desk's account cutover is enforced by the launcher (December 2026)

`gate launch-spawn --account NAME` (and `herdr-spawn --account`) starts an
agent on a named ai-accounts profile: Core runs `[provider, task]` with the
profile's home pinned in `HERDR_AGENT_HOME`. `gate account-status NAME
PROVIDER` reports whether that home has a subscription sign-in, without the
identity.

The owner's rule that the tooling desk never runs on his Personal account,
once cut over, lives in `~/.config/desk/accounts.json` (`"cutover": true`)
and is enforced in one function, `herdr_accounts.launch_profile`. It finds the
launch directory's desk the way `desk` does (the nearest folder with
`DESK.md`, else a desk under `~/desks` whose `repo` link holds the directory or
shares its git repository), and at a cut-over desk refuses any provider home
that is not a signed-in profile the policy names: the CLI default (Personal),
an unknown directory, or a signed-out profile. A policy file that exists but
cannot be read refuses every launch at a desk. Every launch passes it:

- at exec, `herdr-account` and the Codex wrapper (`herdr-run.py`), so every
  Herdr template and every resume;
- before a terminal exists, `gate launch-spawn` (with and without
  `--account`), `herdr-spawn` through `herdr-account --check`, and
  `herdr-resume`. At a cut-over desk these also require the host's template
  to start through the launcher, since a bare CLI template would skip it.

`herdr-resume` now starts Claude through `herdr-account` and Codex through the
installed wrapper, always with a pinned home (empty for the CLI default), and
no longer falls back to a bare CLI. A launch into any profile clears every
variable in `herdr_accounts.PROVIDER_OVERRIDES` (API keys, OAuth tokens,
endpoint, Bedrock/Vertex and federation overrides of both providers), so the
profile's sign-in is the only identity the agent and its tools see. `desk
spawn` and `desk renew` keep their own check only as an earlier error. Tests
cover each path refusing Personal under cutover and leaving other desks and
`cutover: false` unchanged, the worktree-to-desk mapping, an unreadable
policy, and the template requirement.

## A native Claude install no longer blocks self-update, and a failed update is recorded (December 2026)

A host whose `~/.local/bin/claude` was the link of Claude's native installer
(to `~/.local/share/claude/versions/<version>`) stopped taking releases on
December 8, 2026: the launcher check added with the account cutover refused
that link, `install` exited before writing anything, and the only trace was a
line on the stderr of whichever terminal ran a launcher.

`herdr-host.py install` now classifies the path with `claude_launcher(home)`:
`missing`, `managed`, `legacy` (the old link to
`~/.local/share/herdr-tools/bin/claude`, which install replaces with the
managed launcher), `native`, or `custom`.
`legacy` and `native` are recognised by the link's target exactly as it is
written, absolute or relative to `~/.local/bin`, and `native` also needs that
target to be an executable regular file whose real path lies directly inside
the real `~/.local/share/claude/versions`: neither the file nor any folder on
the way to it may be a link. A chain, a dangling link, a folder, a path
through a linked folder, or a target written any other way (a trailing slash,
`missing/..`, `/./`) is `custom`.

- `native` without account routing: the link is left alone and no managed
  Claude launcher is written. Claude's installer makes that link again at each
  Claude update, so a file written there would not last. Everything else in
  the release installs. The report carries `"claude_launcher": "native"`.
- `native` on a host that routes accounts: refused, with the reason. A host
  routes accounts when `desk/accounts.json` exists under `XDG_CONFIG_HOME` or
  under `~/.config` (both are checked), or `~/.config/ai-accounts/accounts`
  holds a profile; ai-accounts reads that folder whatever `XDG_CONFIG_HOME`
  says. The refusal names the reason and the path that configures routing. There a bare `claude` in a
  Herdr terminal must go through the managed launcher to pass
  `herdr_accounts.launch_profile`.
- `custom` (any other link or file): refused as before.

`herdr-run.py` records a failed self-update in
`~/.local/share/telegram-control/.update-failed`, a JSON object with
`revision` (null when origin could not be read), `error`, `first_failed` and
`last_failed`. The updater captures the stderr of the installer and of the
restart request, so `error` holds their reason and a repeated failure prints
nothing. A failure is retried every five minutes as before; its
reason is printed once, when `revision` or `error` changes, and later
identical failures only move `last_failed`. The next successful check removes
the file. `herdr-host.py check` reports the record as `update_failed` and
exits 5, after its other findings: a missing tool (1), a revision that differs
from `--compare-branch` (2), a skill finding (3) or a terminal `PATH` finding
(4) is returned first, and the report carries `update_failed` either way.
The five-minute wait between checks is unchanged, including its exception: a
pending `.receiver-reload-pending` makes the next launcher call check at once.
An update the installed release cannot record (the running
`herdr-run.py` is the old release's) still installs normally.

Verified by `tests/test_herdr_host.py`: a native link with and without
account routing, the legacy link, a managed file, other custom launchers, and
an update that fails, is reported once, fails again silently, then succeeds
and clears the record.

## Config loaders fail closed

Four loaders used to read a config that exists but cannot be used as if it
were absent, and absent meant the loose default. Each now tells the two apart.
A valid config behaves as before.

| Loader | File absent | File there but unreadable, not JSON, not an object, or a value of the wrong kind |
| --- | --- | --- |
| `mac_bot.read_config`, `enabled` | Not a Mac bot. A Mac bot cannot exist without its `config.json`, and a peer that holds only `herdr-relay.json` must keep relaying. | `StoreError`. `refuse_relay`, `hub_configured`, `relay_call`, `hub_call` and `serve_relay` raise before anything is delivered or sent. `"mac_bot"` that is present and not `true` or `false` (`null` included) is the same error, and so is a `config.json` that is a link to a missing file. |
| `mac_bot.token_service` | The default Keychain item. | `StoreError`; `telegram_bridge.read_token` and `store_token` turn it into `BridgeError` and never run `security` against the legacy item. A `token_keychain_service` that is present but not a Keychain service name, and a Mac bot config without the key, are the same error; only a config that is not a Mac bot and has no key uses the default item. `mac_bot.py setup` and `check` exit 1 and leave the file alone. |
| `discovery.load_discovery_roots` | `StoreError`: an unpaired host binds nothing. | `StoreError`. Only a readable config without the `discovery_roots` key means the home folder. A `discovery_roots` that is not a non-empty list of non-empty strings refuses; this includes `[]` and `null`, which used to mean home. Entries that are relative or not a folder are still skipped. |
| gate `settings()` | The built-in `DEFAULTS`, and the gate says so: `gate run`, `gate launch-spawn` and `gate status` print "no <path>; using the built-in limits (...)". | `ConfigError`. Every action that needs the limits prints the reason and exits 78 (`CONFIG_ERROR`), not 75, so a caller that waits for room does not wait on a file that needs fixing. `gate hook` denies heavy, narrow, spawn and worktree commands with the same reason; commands it does not gate still pass, and `gate off` and `gate on` still work. A `config.json` that links to a missing file and a config folder that cannot be read (so the `off` switch cannot be checked) are the same error. |

The gate checks that the numeric limits are finite numbers, that
`remote_order` and `remote_repos` are lists of strings and that
`remote_memory_max` is a size. `wait_poll_s` and `stale_wait_s` keep their
earlier rule: a bad value falls back to the default with a warning. `gate run`
no longer reads the config while building its argument parser, so
`--time-limit` takes `remote_time_limit_minutes` when the run is shipped.

`leases()` keeps only state files with the shape `lease_record` writes
(`is_lease`: an integer `pid`, a string `pool` and `terminal`, a numeric
`started`, and the optional fields of their own kind) and skips the rest like
an unparsable file. The slot itself is held by the lock file, so this changes
only what the hook and `gate status` count; before, such a file raised.

`gate hook` no longer allows a command it gates when the gate fails. Once
`classify` says the command is heavy, narrow, a spawn, a worktree add, a job
or remote heavy work, any fault while deciding denies it with the fault and
the `gate off` hint. Before, the catch-all in `main` printed "gate hook error
(allowed)" and let it through. That catch-all now covers only what runs before
the command is classified, so a command the gate does not handle still passes
a broken gate. One case stays allowed: a spawn on another machine whose gate
could not be asked (the `hc exec` call fails or times out), because that
machine's own gate checks the launch.

`herdr-spawn`'s legacy path stops on exit 78 from `gate check spawn` as it
does on 75. Other exit codes still let the spawn proceed.

Not covered: a receiver reads `config.json` once at start. If the file is
removed under a running Mac bot, the receiver keeps running as a Mac bot while
`refuse_relay`, which reads the file fresh in other processes, finds it absent
and allows the relay. The documented rollback stops the receiver first. This
is unchanged from before.

Mixed versions: no schema or stored shape changed. The gate is a fresh process
per call, and the handler side of the receiver is re-read per turn, so both
take effect once installed. `mac_bot.py` and `discovery.py` are also imported
by the long-running workers, which use the new rule after their next restart.

Verified by `tests/test_mac_bot.py` (`MacBotSetupTests`),
`tests/test_discovery_roots.py`, `tests/test_resource_gate.py`
(`ConfigFailClosedTest`) and `tests/test_herdr_spawn.py`, each against a
temporary home. The new tests fail on
main `5a53c37`. The macOS paths (Keychain, `mac_bot.py setup`) are exercised
with fakes on Linux only.


## Tests never reach the live service manager (December 2026)

Some tests ran the real `systemctl --user daemon-reload` on the owner's
running user manager. `herdr_host.install` runs `resource-gate.py install`,
which writes the gate slices into the test's temporary HOME and then reloads
the manager; HOME does not scope `systemctl --user`, so the reload landed on
the live one. Eight `test_herdr_host.py` tests did this on every run. A reload
re-arms every path unit on the machine, and on 2026-12-07 one failed
`desk-deliver.path` for good. Separately, `GateProcessTest` ran the gate with
the real HOME, so on a host with `~/.config/systemd/user/gate.slice` each test
run started a transient scope on the live manager. One remote-run test started
a real `gate-remote-*` unit on purpose, after an import-time
`systemctl --user show-environment` probe.

`tests/live_manager_guard.py` closes the class, not only the cases. Every test
module imports it first, and `tests/test_live_manager_guard.py` fails a module
that does not. On import it:

- puts stand-ins for `systemctl`, `systemd-run`, `loginctl` and `launchctl` at
  the front of PATH. A stand-in records the call, prints it on stderr and
  exits 1;
- refuses, at `subprocess.Popen`, to start a real one however it is named. It
  resolves the program the way POSIX `Popen` does (`args` as a list, string or
  path; `executable=`; a relative path against `cwd`; a bare name through
  `os.get_exec_path(env)`, so `env={}` searches the default path) and refuses
  a real binary, or a manager CLI at a system path where the binary does not
  exist (`/bin/launchctl` on Linux, so a Linux run catches what a macOS run
  would reach). It records the call and raises `PermissionError`;
- points `XDG_RUNTIME_DIR` at an empty directory and `DBUS_SYSTEM_BUS_ADDRESS`
  at a socket that does not exist, and drops `DBUS_SESSION_BUS_ADDRESS`, so a
  real manager CLI that a child process starts by itself reports "Failed to
  connect to bus". A child started with an environment built from scratch has
  no `XDG_RUNTIME_DIR` and cannot connect either (systemd 255: "No medium
  found");
- wraps `unittest.TestCase.run`, so a test during which a stand-in ran or a
  real CLI was refused fails with the calls it made, whatever its own
  assertions said.

A test that needs one of these commands puts its own fake ahead on PATH. The
install tests now share `FakeSystemctl`; `GateProcessTest` gives the gate a
HOME of its own; the corrupt-database `status` test mocks
`bridge.launchctl`, which it used to reach as `/bin/launchctl print`. The live
remote-run test is replaced by
`test_a_linux_run_starts_in_its_own_limited_unit_of_gate_background_slice`: a
fake `systemd-run` records the unit gate asks for (its name, slice, MemoryMax,
MemorySwapMax, TasksMax, OOMPolicy and runner) and starts the runner
detached, and the run completes. The cgroup check itself keeps its fixture
tests. The test config flag is now `test_systemd_run`, and the unit check is
always stubbed, since no test has a real unit.

Known limits: the guard names only what goes through `subprocess.Popen` in
the test process. A child process that starts a real manager CLI by itself, a
shell string doing its own lookup, `os.exec*`, `os.posix_spawn` or a call
through `ctypes` is not named. Children inherit the scratch runtime directory
and system bus and reach no manager. The end-to-end check is the journal's
`Reloading requested` count, unchanged over a full suite run.

Verified on hq-bot (2026-12-10): the guard named the eight install tests and
fourteen gate tests before the fixes. After them, one full
`gate run 'python3 -m unittest discover -s tests'` (842 tests) left the
journal's `Reloading requested` count at 785 before and after, and the user
manager started no unit during the run besides the gate's own scope. The run's
three voice failures and one `test_ai_accounts` error fail the same way on
main `5f09733` on this host.

After the first independent review found the `/bin/launchctl` call, the full
suite (851 tests in `tests/` and the vendor suite, two parallel workers on
hq-bot's gate, 2026-12-10 21:26Z–21:44Z) again left `Reloading requested` at
785 before and after. mmc-bot's gate refused the run twice (its last heavy
slot is reserved for local work), so hq-bot ran it under the desk rule.

The second review found four `Popen` routes the first lookup missed: a
string or `Path` as the whole command, a program path relative to `cwd`, and
a bare name with `env={}`. All four were the same class: the guard
re-implemented the executable lookup and differed from `Popen`'s. It now
resolves the program as `Popen` does. `test_live_manager_guard` runs nine
routes with `Popen`'s own initializer mocked to fail, so a missed route fails
the test without starting anything. The full suite on this code (851 tests, two
workers on hq-bot's gate, 2026-12-10 21:56Z–22:13Z) left `Reloading requested`
at 785 before and after.
