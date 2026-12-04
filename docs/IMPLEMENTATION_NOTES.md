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
The history recorder then reads the provider home from the process and records
`agent.config_dir`.

A resumed conversation must reopen in the home it was recorded in, not in the
directory's current binding. `herdr-resume` passes `HERDR_AGENT_HOME` with the
recorded directory, or empty for the CLI default when no directory was
recorded, and the Codex wrapper applies it instead of the binding and removes
it from the agent's environment. Claude resumes start the CLI directly with
the recorded `CLAUDE_CONFIG_DIR`. Tests cover bound, unbound, null, pinned,
`-C` and broken bindings, the template rewrite and the resume environment.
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

Herdr checks upstream main at most once per five minutes after a successful check. Pending receiver reloads and failed checks are retried on the next invocation. Removing .last-update-check in the install directory forces a refresh. Launch codex-review for a read-only shell or codex-writer from a linked feature worktree for workspace-write. These shell modes do not restrict independently authorized connectors. Herdr resume preserves the role. The tree reads full terminal records and matches spawn labels against older parents. A parent's creation timestamp distinguishes identical addresses on different machines for new cross-machine spawns.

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
kernel frees it when the holder dies (`gate run` also closes it as soon as its
command ends and its record is removed); the matching `.json` records the holder's
terminal (`HC_TERMINAL_ID`), name, command summary and start, and `gate status`
deletes any record whose process is gone. There is no daemon and no queue:
`gate run --wait` polls every five seconds.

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

## Gate memory: reserve, job limit and observed peaks (Linux)

On 2026-12-02 mmc-bot (8 CPUs, 32 GB, no swap) was OOM-killed: a background
`gate job` running Blender grew to 9.7 GB while four heavy slots (`npm test`,
`tsc`, 1 to 3 GB per worker) ran. The gate checked memory only as a share at
admission and counted slots, not memory. Everything below is Linux only; on
macOS the gate behaves as before.

Admission now also needs free memory per new run: `MemAvailable` from
`/proc/meminfo` must be at least the pool's reserve, or the `--mem` size when
one is given. The reserve is the smaller of `mem.admit_gb.<pool>` (`heavy` 4,
`job` 8 GB; other pools 0) and `mem.admit_share.<pool>` of `MemTotal` (12.5%
and 25%). That is 4 and 8 GB on a 32 GB host, and 0.5 and 1 GB on slam-bot
(3.8 GB; refusals round the reserve up), where a fixed 4 GB would refuse
everything. `admit_gb` is in GB (`4` or `"4"`) or a size with a unit (`"4G"`, `"512M"`). The `mem`
section is parsed once when the config is read; a value that does not parse
falls back to its default, with one warning naming it. The refusal shows the
effective number: `memory 3.1 GB available (a new heavy run reserves 4 GB,
mem.admit_gb.heavy)` or `(... reserves 0.5 GB, 12.5% of 3.8 GB RAM)`. It is
one more reason in `overloads`, so waiters keep waiting on it, and the hook's
advice and `gate status` report it. Admission compares raw values (bytes, and
for the existing 10% check the percentage `memory()` returns: the byte ratio
on Linux, the `kern.memorystatus_level` float on macOS); messages round
available memory down and the reserve up.

A reserve at or above the host's total memory (say `--mem 64G` on 32 GB), or
a `--mem` reserve above `mem.max_reserve_share` of it (default 50%), is
refused at once, before a waiter marker exists: as the oldest waiter it would
block every later request. Each waiter writes why it waits into its marker,
so a request queued behind a head waiter blocked on memory says so (`1
earlier request is waiting to start heavy work (first in line: memory ...)`)
rather than blaming a slot. `gate off` releases waiters at their next poll:
they run the command directly, as `gate run` does when the gate is off. `gate job` checks this before starting its unit,
unless the gate is off. `--mem` must be above 0.

A refusal or a waiter's timeout from `gate run` says, in words, "To queue
instead, run the same gate command again with --wait added (keep any
--mem)." It does not rebuild the command. After a `--wait` timeout it
suggests a longer `--max-wait` instead. The hook's refusal of an unwrapped
command still suggests `gate run --wait '<cmd>'`.

`gate run` now starts its command in the scope under a small wrapper
(`resource-gate.py inscope SIDECAR -- CMD`). The wrapper writes the scope's
cgroup path to `~/.local/state/resource-gate/scopes/<gate pid>.json`, runs the
command, and after it exits writes `memory.peak` (Linux 5.19 and later; older
kernels record no peak) and the `oom_kill` count from `memory.events`. The
scope's cgroup is removed as soon as its last process exits, so these numbers
can only be read from inside it. The gate appends `{ts, host, pool, terminal,
cwd, summary, peak_bytes, duration_s, exit, limit_bytes, oom_kill}` to
`memory.jsonl` in the state directory (trimmed to its newer half past 4 MB).
`gate mem-report` prints runs, p50, p95 and max peak per directory and
command summary, highest p95 first. `gate status` adds each lease's `memory.current`
as a column (and `mem_bytes` in `--json`). Heavy runs are only observed. When
`oom_kill` is above 0 the gate prints one neutral line, `gate: a process in
<summary> was killed for memory (peak X, limit L).`, and the run keeps its own exit status. The gate removes any scope file
left under its pid before launching and reads it only when the run used a
scope.

`gate job` scopes can be limited: with `"mem_enforce": true` in
`config.json`, the job's scope gets `MemoryMax=mem.job` (default 8G),
`MemoryHigh` at 7/8 of that, `OOMPolicy=stop` and `MemorySwapMax=mem.swap_max`
(default 1G; 0 allowed; `null` for none). The bots now have swap (mmc-bot and
lovely-bot 8G, slam-bot 4G); without a swap limit a leaking job would spill
into swap instead of being stopped. `mem_enforce` defaults to false and no
host has it on. `--mem SIZE` on `gate run` or `gate job` sets the limit for
that run (only while `mem_enforce` is on) and is always the admission
reserve. If systemd refuses `OOMPolicy` (scopes before v253) or
`MemorySwapMax`, the limit applies without the refused one (the probe tries
both, then each one left out, then neither). Every Linux path that runs a
requested limit unlimited warns (`could not apply the 8G memory limit`): no
`systemd-run`, no `gate.slice`, or every probe refused, failed to start or
timed out (10 s). A run that gets its limit says `gate: memory limit 8G
applied.`, and `gate job` reports the limit as "requested" because only its
inner run, in the journal, learns whether it applied.

Memory telemetry never changes a run's outcome: sidecar and `memory.jsonl`
writes are best effort, the command's exit status is returned as is, and the
lease is released in a `finally`.

The wrapper outlives the command so it can read the numbers: a scope stopped
by `OOMPolicy=stop` sends SIGTERM to every process, and the wrapper forwards
it instead of dying. Before exec, the command's process raises its own
`oom_score_adj` by 100 (capped at 1000; raising needs no privilege), so the
kernel's OOM killer picks the command, not the ~10 MB wrapper. Like `gate run`
itself, the wrapper forwards SIGINT, SIGTERM and SIGHUP to the command; it
blocks them before starting the command, which starts with the signal mask
the wrapper found (see "Gate run records" below for how forwarding works on
Linux). A command that cannot be executed exits 126, one that is not
found 127. `gate install` now copies the gate beside its target and renames
it into place, so a running or waiting gate never reads a half-written file.

A `gate job`'s command previously ran in a scope in `gate.slice`, because the
inner `gate run` created its scope there; only the waiting gate process sat in
`gate-background.slice`. Job scopes now go to `gate-background.slice`, where
the docs above already placed them.

Scope was reduced after review rounds 1 to 3 found defects concentrated in the
extras. Removed: rebuilding a retry command in refusals (argv quoting and
`--` handling bugs), the hidden `--job` flag, the limit-versus-host OOM
diagnosis with its exit code 76 and `--mem` rerun hint, and the sampled
`memory.current` fallback for kernels without `memory.peak`.

Tested with fakes for `/proc/meminfo`, `sysctl`, `/proc/self/cgroup`, the
cgroup files and `systemd-run` (a recording stub and a shell script that runs
the command after `--`), in `tests/test_resource_gate.py`. Not yet run on a
Linux host: the real `memory.peak` path, `OOMPolicy` and `MemorySwapMax` on
the bots' systemd versions, and a real limit kill.

## Gate run privacy: scope descriptions, file modes, command summaries

The mmc-bot canary showed three ways a gated command line left the account.
systemd-run names a transient unit after its command line when no
`--description` is given, and the user manager logs "Started run-rN.scope -
<description>", so every `inscope ... -- <command>` argv reached the user
journal and `/var/log/syslog` (readable by root and adm, kept for weeks).
`memory.jsonl` was created with the process umask (0664 on mmc-bot). And the
command was stored as typed in `memory.jsonl`, lease files and wait markers,
and shown by `gate status`.

Every systemd-run the gate starts now passes a fixed description: `gate run
<terminal>` for a run's scope (and its probe), `gate job <terminal>` for a
`gate job` service. The terminal is `HC_TERMINAL_ID` only when it is shaped
like a terminal id (`[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,63}`), else left out.
The run or job name is free text, so it is not in the description either.
systemd keeps its generated unit name, and a job's unit stays
`gate-job-<name>`. Not checked
on a Linux host yet: whether any other journal line carries the argv. A
`gate run` scope inherits the caller's terminal and writes nothing to the
journal.

A `gate job` unit used to start `resource-gate.py run ... -- <command>`.
Known from systemd's behavior, not observed here: systemd stores that argv
as the unit's `ExecStart` (shown by `systemctl --user status` and `show`),
and journal entries for the unit's output carry the trusted field
`_CMDLINE` of the process that opened the stream, that same inner run, so
the command reached the user's journal file (`journalctl --user -o
verbose`; readable by root, adm and systemd-journal readers). `gate job`
now writes the command as a JSON list to a new 0600 file,
`~/.local/state/resource-gate/jobs/<name>.<random>.cmd` (`mkstemp` in the
0700 `jobs/`), and the unit runs `resource-gate.py run --wait --pool job
--name <name> [--mem N] --command-file <path>`. The inner run reads the
file and deletes it when the run ends, whatever its outcome (also when it
is refused, times out waiting, or the file is unreadable); a failure to
delete it never changes the exit code. SIGTERM, SIGHUP or SIGQUIT while it
waits ends it through the same cleanup (exit 128+N), except a signal it
inherited as ignored (`nohup`), which stays ignored; while the command
runs TERM and HUP are forwarded to it, as before, and the file is deleted
when the run then exits.

A run that dies without unwinding (SIGKILL, also with the gate off, where
no lease exists, or before it wrote its lease or wait marker) leaves the
file, so cleanup goes by liveness, not by a lease's reference: the inner
run holds an exclusive `flock` on its file for its whole life, and every
`gate status`, admission check (`leases()`) and `gate job` sweeps
`jobs/*.cmd` files whose lock is free and whose mtime is over 60 s old
(`COMMAND_FILE_GRACE`, so a file just written for an inner run that has
not started yet is kept). A waiter that re-executes after a gate update
drops its lock at `exec`; it touches the file first, so no sweep takes it
before the new process holds it again, and a rollback to a gate that does
not lock the file has read it by then. `gate run --command-file` refuses
any path that is not a regular file `<state>/jobs/<name>.<random>.cmd`
after resolving it (a symlink is refused), and refuses it without deleting
it; a sweep deletes only a path that passes the same check. A waiter that
re-executes after a gate update keeps the file, because `exec` skips the
cleanup and the new process reads the same path from `sys.argv`. When the
gate is off, the inner run starts the command as a child instead of
`exec`ing it, so the process journald attributes the output to never
becomes the command; a plain `gate run` still `exec`s. If `systemd-run`
(or, on macOS, starting the background process) fails, the file is
deleted before the error propagates.

What changes for operators: `systemctl --user status gate-job-<name>`
shows `--command-file <path>` where the command was, though its process
tree (read live from `/proc`, as `ps` does) still lists the running
command. `gate status` shows the job's summary, and while the job runs the
owner can read the full command with `cat` on its `.cmd` file. A unit is
transient with no `Restart=`, so systemd never restarts a job on its own;
`systemctl --user restart gate-job-<name>` while it runs now fails, since
the stopped inner run deletes the file, with "no command in <path>; start
the job again with gate job". A `.cmd` file stays behind only while no
gate command has run for a minute after its inner run died without
unwinding (SIGKILL, the host losing power); it is readable only by the
owner and safe to delete.

`memory.jsonl` is opened with mode 0600, and a file wider than that (one an
older gate created) is narrowed with `fchmod` on the next write; a failed
`chmod` is ignored so the record is still written. Lease files, wait markers
and scope sidecars were already 0600 (`mkstemp`). State directories the gate
creates (the state directory itself, `scopes/`, `jobs/`) are now 0700;
existing directories keep their mode until `gate install`, which sets the
state directory and every directory in it to 0700. A job's log
(`jobs/<name>.log`, macOS and hosts without systemd-run) is created 0600
and narrowed to 0600 when an older one is reopened.

The gate stores and shows a command only as a summary, never with an
argument's value. Pattern redaction came first and kept missing shapes: an
`sh -c` string quoted inside another, `-e "DB_PASSWORD=correct horse"`,
Telegram bot tokens in `api.telegram.org/bot<id>:<token>` URLs, Stripe,
Google, Hugging Face, npm and PyPI keys, JWTs, `curl -uuser:pw`, `redis-cli
-a`, `zip -P`, and every refusal printed other processes' raw `ps` arguments.
`redact` and its pattern table are deleted.

A summary is `program [verb] (+N args)`, built by `summarize` only from
two fixed lists in the code, `PROGRAMS` and `VERBS`, plus a count: the
program is the last path part of the first word if it is in `PROGRAMS`,
else `other`; the next argument is shown if it is in `VERBS`; every other
argument is only counted. The first argument is split at spaces, tabs and
newlines only, and nothing else is parsed, so a one-string `gate run 'npm
test'` is `npm test`, `gate run 'PORT=1 pnpm run build'` is `other (+4
args)` and `cd app && npm test` is `other (+4 args)`. A process with no
command line is `[comm]` if its name is in `PROGRAMS`, else `[other]`. No
word of a summary can come from a command line. It replaced a parser that
named an interpreter's script, a runner's subcommand and option names; each
round of review found another shape that named a value (a leading
redirection such as `2>/tmp/NAME sleep 2`, `K+=`, `arr[0]=`, a command
substitution, a non-ASCII space inside an assignment), so the parser,
its launcher tables and their tests are deleted.

`summarize` is a copy of the one in `deploy/runaway-watch.py` (the
runaway watcher's notes in `docs/runaway-watch.md` describe the same
rule). The two copies must stay identical, and a change goes into both:
each program installs as one file, so neither imports the other.
`tests/test_resource_gate.py` loads `deploy/runaway-watch.py` when the
checkout has it, compares the source text from `PROGRAMS = frozenset(` to
the end of `summarize` in both files byte for byte, and compares both on
the case table, the leak shapes and 2000 seeded random argvs; it skips
when the file is absent. A property test checks that every summary of the
secret corpus, the adversarial shapes and 4000 random command lines is
made of listed words and a count.

The summary is what lease files, wait markers and `memory.jsonl` store
(field `summary`; lease files and wait markers also write `command` as the
same summary, so an older gate that reads `lease["command"]` after a
rollback does not crash, and never the command itself), what `gate status`
and `--json` (`leases[].summary`) and refusals' holder lines show, and what
the "killed for memory" line names. A stored summary is used only if it has
the shape `summarize` writes and every word in it is listed: `[name]`, or a
program, an optional verb and `(+N args)` (`(+1 arg)` for one), where a
name is in `PROGRAMS` or is `other` and the verb is in `VERBS`. Any other
summary is summarized again from the record's `command` when it has one,
and is otherwise shown as `other`. That covers records an older gate wrote,
which carry `command` (raw, or pattern-redacted by the canary build), and
the parser's summaries that builds a0c270e..e99b73d stored in leases,
markers and `memory.jsonl`, which could name a script, a module or an
option. Leases and markers are checked when read and `gate mem-report`
checks each line, so nothing shows them as they were; old lines stay on
disk until trimmed or deleted. `gate mem-report` groups by directory and
summary, so runs that differ only in arguments share one row; that is
accepted.

`busiest()` in a refusal shows each process as a summary too: on Linux its
argv from the first 4 KB of `/proc/<pid>/cmdline`. Else (macOS, or `/proc`
unreadable) it shows only `[name]` from `ps -o ucomm=`, the kernel's short
process name, and only if that is in `PROGRAMS`, else `[other]`. It does
not use `comm`: on macOS that is the process title, which a process can
set to its arguments (`npm run build /Users/x/clients/NAME`). macOS pads
`ps` columns, so each row is split on whitespace and stripped, and a row
that does not parse is skipped. The in-scope wrapper reports a start
failure the same way as below. A `gate run` whose program is
missing prints `gate: program not found` and exits 127, and one whose
program cannot be executed prints `gate: program cannot be run` and exits
126, as a shell does; neither names the path, with the gate off or on, and
for a job's inner run.

`HC_TERMINAL_ID` is stored in leases, wait markers and `memory.jsonl`,
passed to a job's unit with `--setenv`, and read from other processes'
environments by `busiest()` only when it is shaped like a terminal id;
any other value becomes `?`. An environment value that is not valid UTF-8
is decoded with replacement characters first, so it cannot stop a refusal.
Lease files are checked again when read, so one an older gate wrote shows
`?` too. An empty value stays empty, and `gate status` then names the pid.

A scope file of any shape (not an object, a `cgroup` that is not a string,
JSON nested past the parser's depth, a `peak_bytes` that is not an integer)
reads as no memory number: `gate status` and refusals leave the column
blank and a finished run logs nothing. A failure of any kind while logging
the peak is ignored, so the run's exit code is returned as is.

The raw command stays in memory where it is needed: `gate run` executes its
own argv, a waiter that re-executes after a gate update reuses `sys.argv`,
nested-run detection reads `GATE_LEASE` and lease pids, and queue order
compares start times and pids. The hook's own messages still suggest `gate
run '<cmd>'` and `gate run --wait '<cmd>'` with the command as typed; that
text goes to the agent that typed it and the gate writes it nowhere. A
`gate run` refusal and a waiter's timeout suggest the rerun in words and
never print the command.

### Upgrade and rollback

- Builds c8b1fbd..e99b73d pass a `gate job`'s command in a
  `jobs/*.cmd` file but do not lock it, and this build sweeps an unlocked
  file over 60 s old. Upgrade a host that ran one of them only when `gate
  status` shows no `wait:job` marker, or a queued job loses its command.
- On a rollback to main, run `rm ~/.local/state/resource-gate/jobs/*.cmd`.
  main neither reads nor removes these files, so any left behind keep their
  commands on disk.
- A host that ran a PR build keeps `memory.jsonl` lines with a raw or
  pattern-redacted `command`, or a parser summary. This build never shows
  them, but they stay on disk until trimmed. Such a host should delete or
  rewrite `memory.jsonl` at install; whether `gate install` does that is an
  owner decision still pending.

## Gate run records: lost wrappers, signal senders, gone callers (Linux)

Two scoped runs on mmc-bot on 2026-12-02 left no `memory.jsonl` line: the
gate read and deleted the scope file, found no `peak_bytes` (the `inscope`
wrapper writes it only after its command exits, so a wrapper killed first
never does) and returned without logging. Separately, an agent's shell got
exit 143 while the gate logged exit 0 for the job: the shell above `gate run`
was killed and the gate kept running, and nothing recorded either the dead
caller or who sent the signal.

The change only logs. It never stops, refuses or delays a run, the exit code
is unchanged, and SIGINT, SIGTERM and SIGHUP still reach the command as
before.

- Every run that used the scope wrapper now logs exactly one record. The
  wrapper's last write always carries `peak_bytes` and `oom_kill` (null
  without a memory cgroup or on kernels before 5.19). When that write never
  happened, the record has `peak_bytes: null`, `oom_kill: null` and a
  `wrapper_lost` string (absent otherwise): `"never_started"` when there is
  no scope file the wrapper wrote (missing, unreadable, nested past the
  JSON parser's depth or not a JSON object; the wrapper writes its first one as it starts, before the
  command), `"killed"` when its start note is there but not its numbers.
  `gate mem-report` skips null peaks. A scope file of the wrong shape never
  costs the run its record or its exit code: a `peak_bytes` that is not an
  integer is logged as null, `signal_from` entries that are not objects
  (or a `signal_from` that is not a list) are dropped, an entry whose
  `signal` is not a string is kept as a wrapper entry, and a failure to
  print the "killed for memory" line is ignored. If the record still cannot
  be built or written, `finish_run` skips it and returns the run's exit
  code, and a reclaim that cannot log a dead gate's run still reclaims the
  lease.
- A `gate run` killed outright (SIGKILL) never reaches its own logging, but
  its wrapper's scope file is still there. When any later gate call
  reclaims the dead lease, it logs one record for that run from the scope
  file instead of just deleting it: `"exit": null`, `"gate_lost": true`,
  `duration_s` and `limit_bytes` null (unknown), and the wrapper's
  `peak_bytes`, `oom_kill` and `signal_from` as far as it wrote them. The
  reclaimer first renames the scope file to a name of its own, and only
  the one whose rename succeeds logs it, so several processes reclaiming
  the same lease log it once. Only a lease claims the scope file, never a
  wait marker: a gate removes its marker before it writes its scope file,
  so a marker is no run. A gate killed between admission and that removal
  leaves both, and when the marker could also claim, the logged pool was
  whichever reclaimer renamed first (`wait:heavy` instead of `heavy`): the
  eight-thread test failed about one run in ten on Python 3.12 and 3.13
  alike, and on both sides of the gate-run-records merge.
  A dead gate's wrapper and command usually keep running; if they still do
  at reclaim time, the record has the wrapper's start note only, and its
  final numbers land in a new scope file that nothing logs (a later run
  that gets the same pid removes it).
- Where `signal.sigtimedwait` exists (Linux), `gate run` and the wrapper
  block the three signals and SIGCHLD before starting their child and keep
  them blocked until they exit: `run_forwarded` returns with them still
  blocked. Once the child is gone there is nothing to forward to, and a
  signal delivered then would kill the gate before it logs the record or
  the wrapper before it writes its numbers; blocked, it stays pending and
  is dropped when the process exits. In the child, before exec, any Python handler
  for the three is reset to the default (exec would reset it anyway; an
  ignored signal stays ignored) and the original mask is restored, so a
  SIGINT that arrives between fork and exec ends the command as a SIGINT
  (exit 130) instead of failing the start in Python. A thread takes each
  signal, reads the sender's name, forwards the signal, then notes the
  sender. SIGCHLD only wakes the thread, so it ends as soon as the child
  exits (it does not wait out its 0.2 s poll) and the gate waits for it
  before going on. SIGCHLD is unblocked in the command, like the three.
- As before this change, one Ctrl-C in a terminal can reach a wrapped
  command more than once: the terminal sends SIGINT to the whole
  foreground process group (gate, wrapper and command), the gate forwards
  its copy to the wrapper, and the wrapper forwards both copies it got.
- Forwarding never stops after a failure. A signal that cannot be passed on
  (the child runs as another user, as under `sudo`) is reported on stderr
  as `gate: could not pass SIGTERM on to pid N: PermissionError (errno 1)`
  and its entry gets `forward_error`; later signals are still forwarded. If
  naming the sender fails, the signal is still forwarded and its entry is
  `{"signal", "sender_error"}`. Both errors are `{"type", "errno"}`: a
  builtin exception's name (else `"other"`) and its errno, never the
  message. A failure to note a sender is ignored. If
  the thread cannot start (no pids left) or dies, the gate says so on
  stderr (a stderr that cannot be written is ignored, so this never fails
  the run or reads as a command that could not start), installs the
  handlers that forward on macOS,
  restores its signal mask (pending signals are then forwarded by those
  handlers) and waits for the child.
- Each `signal_from` entry is `{"layer", "signal", "pid", "uid", "si_code",
  "comm"}`. `layer` is `"gate"` (sent to `gate run`) or `"wrapper"` (sent to
  the `inscope` wrapper); the gate's lists come first. The wrapper's copy of
  a signal the gate forwarded (its sender pid is the gate's own) is
  dropped when the gate named that signal itself, one copy per entry the
  gate has for it, so each signal is named once, by the layer it was sent
  to. A gate forwarding with handlers names nothing, so then the wrapper's
  copy is kept: a 143 record still says a SIGTERM came through the gate.
  A record rebuilds every entry, and `oom_kill` and `scope_left_running`,
  from the scope file as it logs the run, keeping only these: a signal
  name Python knows (else `"?"`), int ids, a `comm` in `PROGRAMS` (else
  `"other"`), an int `oom_kill` (else null), and of the leftovers an int
  count, int pids and summaries that pass the stored-summary check (else
  `"other"`). A scope file anything else wrote cannot add a word.
  `comm` is `/proc/<pid>/comm` read before forwarding, decoded with
  replacement characters (the kernel cuts it at 15 bytes, possibly inside a
  UTF-8 character), kept only if it is in `PROGRAMS` (a process sets its
  own comm, so `rotate-acme.sh` would name a client) and else `"other"`, or
  null when it cannot be read; the pid and uid are kept as they are. `si_code` tells a pid of 0 apart: 128
  (`SI_KERNEL`) is the kernel, as for a terminal's Ctrl-C, while 0
  (`SI_USER`, a `kill`) with pid 0 is a sender in another pid namespace.
  The wrapper rewrites its scope file at each signal, so its senders survive
  a later SIGKILL of the wrapper. On macOS no senders are recorded.
- `gate run` notes its parent pid at start, in its lease record. A queued
  run that re-execs itself after a gate update keeps the first one, read
  back from its wait marker like its start time. If the parent differs when
  the command exits (the caller's shell died and the gate was reparented),
  the record gets `"caller_gone": true`.

Tested in `tests/test_resource_gate.py`. Unit tests cover the record shapes
(each `wrapper_lost` case, a non-object scope file, wrong-shaped
`signal_from` and `peak_bytes`, a "killed for memory" line to a dead
stderr, layer tags and when the forwarded copy is dropped or kept, a
caller gone before a queued re-exec) and a dead gate's lease reclaimed by
eight threads at once, with a wait marker beside it, logging one
`gate_lost` record in the lease's pool and leaving no scope file, and a
lone dead wait marker beside a scope file logging nothing. `ForwardTest` runs the Linux
forwarding path in-process on macOS too, by
passing an emulated `sigtimedwait` (built on `sigwait`, so senders are not
known): a signal is forwarded and named, a failed send is reported and the
next signal still forwarded, a sender that cannot be named is still
forwarded, forwarding falls back to handlers when the thread cannot start
(also with a dead stderr) or dies, a SIGINT before exec ends the command with
-2/130, and no forwarding thread outlives its command. The command starts
with INT, HUP and SIGCHLD unblocked. Real-CLI tests
(`SignalTest`) on macOS and Linux prove INT, TERM and HUP each reach the
command and a double Ctrl-C (two SIGINTs 0.5 s apart) reaches it twice, with
the command's own exit code returned. On Linux only: a sender whose `comm`
is cut inside a UTF-8 character is still recorded, as `other`, and
`run_forwarded(["true"])` with the default SIGCHLD disposition returns in
under 0.15 s
(`ForwardTest`), and,
through a stub `systemd-run` so the wrapper sits in between, the forwarding
cases again, a TERM from the test process logged once as
`{"layer": "gate", ..., "si_code": 0}`, a SIGKILLed wrapper leaving a
`"wrapper_lost": "killed"` record (exit 137, as before), and a SIGKILLed
caller shell leaving `caller_gone` while the job finishes with exit 0.

### Processes left running in a scope

Two gated runs on mmc-bot on 2026-12-02 were logged with exit 143 at
23:13:32 and 23:16:06, but their scopes ended only at 23:15:00 and 23:16:32.
The `inscope` wrapper waits only for its direct child (a shell running
node). That child died with 143 and was logged, while its own children kept
running in the same scope, and nothing said so. The change below only
reports this. It never waits for, signals, refuses or delays anything, and
exit codes are unchanged.

- Right after its command exits, the wrapper reads the `cgroup.procs` of
  its scope and of the cgroups below it (`cgroup.procs` is not recursive;
  at most 64 directories are read), leaving out its own pid. It finds its
  scope from the `0::` line of `/proc/self/cgroup`, with or without the
  memory controller. If any processes remain, its last scope-file write
  adds `"scope_left_running": {"count", "pids", "commands"}`: the count,
  the first five pids and the command lines of those of the five that
  have one, at most three. Each is the summary of the first 4 KB of
  `/proc/<pid>/cmdline`. These are the processes in the scope at the
  moment the command exited. No delay is added, so some may already have
  been exiting. When `cgroup.procs` cannot be read the field is left
  out, and an error anywhere in this check leaves it out too: it can never
  change the exit code.
- The command lines and the run's own command are stored and shown only
  as summaries (see "Gate run privacy"): records, leftover notes and
  `gate status` carry `summary`, and a note an older gate wrote with a
  `command` is summarized when read.
- Only a transient `run-*.scope` directly under `gate.slice` or
  `gate-background.slice` counts as the run's own scope. A wrapper
  started some other way (the tests' stand-in `systemd-run`) sits in its
  caller's cgroup, such as an ssh session's `session-5.scope`, whose
  processes are not the run's. For any other cgroup the wrapper writes
  no field, a record drops a field it was given, a dead gate's scope
  gets no note, and `gate status` removes such a note without showing
  it.
- The run record copies the field (one of the wrong shape is dropped), and
  `gate run` prints `gate: N process(es) from this run were still running
  in its scope at the moment the command exited (some may have been
  exiting): <pids>; they are not stopped.` (a stderr that cannot be
  written is ignored). When the wrapper was killed on its own (its scope
  file has no numbers, `"wrapper_lost": "killed"`), the gate reads the
  scope itself, so the command it may have left running is not hidden:
  the same field, note and line, ending `at the moment its wrapper was
  killed`. The whole leftover step runs under `except Exception`, so it
  never changes the exit code `gate run` returns.
- The gate then notes the scope in `leftovers/<scope>.json` in the state
  directory (cgroup path, terminal, name, command summary, start and end times). A
  dead gate's lease reclaimed while its scope still has processes gets the
  same note, so a run whose gate was killed is not hidden either. `gate
  status` lists each noted scope that still has processes, under "Still
  running after their gate run ended", with the time since the run ended
  and the process count (`"leftovers"` in `--json`), and removes a note
  that cannot be parsed or whose scope is empty, gone or not a gate scope.
  A scope that cannot be read for another reason (a transient error) keeps
  its note and shows `? processes`; a note without a numeric end time
  shows `?` for the time since. Removal tolerates a note another status
  call removed first.
- Leftover scopes are not counted against slots or admission. They are
  shown, not enforced: admission still sees their CPU and memory through
  the host's load, pressure and available memory.
- Known limits, not fixed. A note names a scope by its name, so a stale
  note can attach to a new run's scope that reuses the name until `gate
  status` sees it empty. Reading `/proc/<pid>/cmdline` has no time bound
  under memory pressure (it reads the process's memory). Work handed to
  another cgroup (a docker container, a tmux server, a `systemd-run`
  unit) leaves the scope and is out of scope here.

Tested in `MemoryTest` against fake `cgroup.procs` and `/proc/<pid>/cmdline`
files (`CGROUP_ROOT` and `PROC` are patched), so these run on macOS: the
wrapper names leftovers (pid list cut at five, commands as summaries,
a process without a command line counted but not named) and leaves the
field out with no other process, an empty or garbled `cgroup.procs`; the
stderr line, record field and note, also with a dead stderr and with more
processes than pids shown; wrong-shaped fields dropped; `gate status`
listing a leftover scope outside the slot counts and dropping it once
empty; eight concurrent callers removing notes of gone scopes; and a dead
gate's still-running scope shown after its lease is reclaimed. The same
fakes with the cgroup at `session-5.scope`, an `app.slice` run scope and
`gate.slice` itself give no field, stderr line, note or status line, and
a table of command lines checks their summaries. On Linux
with a systemd user manager only, `RealScopeTest` runs the wrapper in a
real scope in `gate.slice` with `sh -c 'sleep 5 & exit 0'` and checks it
names `sleep (+1 arg)`.
It skips where `systemd-run --user --scope` does not work or the wrapper
finds no cgroup. It passed on a Linux bot at 5ea5c7c, in `gate.slice`;
its cleanup ignores a `sleep 5` that already ended.

Further `MemoryTest` cases (macOS too): a 2 MB command line named under
0.2 s (it takes 0.27 s with the 4 KB read limit lifted); the run's own
command as a summary in the record, note, stderr line and both status
forms, also for a note an older gate wrote; `memory.jsonl` at 0600 when
created and after a 0644
file is written; a wrapper killed on its own leaving its scope's
processes in the record, note and stderr line; a NUL in the cgroup path,
a failing leftover check and a garbled `memory.events`, each keeping the
exit code; notes with a missing, null, string or list end time; a note
kept while `cgroup.procs` cannot be read and removed once the scope is
empty; processes in cgroups below the scope counted; and the wrapper
finding its scope without memory files.

On that bot `GateProcessTest.test_crashed_holder_lease_is_reclaimed`
failed because `gate status` listed the killed holder under "Still
running". `GateProcessTest` keeps the real `HOME`, so where the host's
`gate.slice` is installed the holder runs in a real gate scope, and its
`sleep 30` and wrapper (2 processes) do outlive the SIGKILLed gate. That
reading comes from the code, not a rerun there: the line was correct, so
the test now checks only that the lease is gone.
