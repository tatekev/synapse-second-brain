# Capture, share links, and login

Three things move at once. A note is private until you ask for a link. Stopping the link, or deleting the note, retires that id. A login link signs you in only while it is live. Setup does not move the bot unless the caller has the server secret.

The checked chart is the fixed behavior. TLC found 258 states. The drawing has 13 states and 22 arrows. It hides 121 steps that stay on the same labels, including opening an expired or logged-out link. That step does not sign you in, so the session label does not change. A visitor opening setup is not an arrow. The action is off unless they know the server secret, and the model does not give them one.

Deleting a shared note moves Share and Note together. The link is revoked and the note is gone in one step.

```mermaid
stateDiagram-v2
  direction LR
  state "Legend" as legend {
    lg0: Signed in
    lg1: Private
  }
  class lg0 blue
  class lg1 teal
  state "At the same time" as all {
    state "Share" as r0 {
      s0: Nothing shared
      s1: Note link live
      s2: Draft link live
      s3: Link revoked
      s4: Note and draft both shared
      [*] --> s0
      s0 --> s1: you create a public link [when Note is Note saved]
      s0 --> s2: you share a draft
      s1 --> s3: you stop sharing the note or you delete the note
      s2 --> s3: you stop sharing the draft
      s3 --> s1: you create a public link [when Note is Note saved]
      s3 --> s2: you share a draft
      s1 --> s4: you share a draft
      s2 --> s4: you create a public link [when Note is Note saved]
      s4 --> s1: you stop sharing the draft
      s4 --> s2: you stop sharing the note or you delete the note
    }
    --
    state "Note" as r1 {
      s5: Nothing saved
      s6: Note saved
      s7: You deleted the note
      [*] --> s5
      s5 --> s6: you send a thought
      s6 --> s7: you delete the note
      s7 --> s6: you send a thought
    }
    --
    state "Session" as r2 {
      s8: Signed out
      s9: Login link waiting
      s10: Login link expired
      s11: Signed in
      s12: Logged out
      [*] --> s8
      s8 --> s9: the bot sends a login link
      s9 --> s10: the login link expires
      s9 --> s11: you open the login link
      s10 --> s9: the bot sends a login link
      s11 --> s9: the bot sends a login link
      s11 --> s10: the login link expires
      s11 --> s12: you log out
      s10 --> s12: you log out
      s12 --> s9: the bot sends a login link
    }
  }
  class s8 teal
  class s9 teal
  class s10 teal
  class s11 blue
  class s12 teal
```

## What the first model broke

The first model was the code before the fixes, with only two possible share ids so a collision or a reused id was reachable. Source: `docs/statechart/before/`. Its report is `docs/statechart/before-report.md`. These are the shortest paths TLC printed. Each one was replayed against the running app and failed until the fix.

**WebhookStaysOnOurHost.** A stranger must not be able to point the bot at another host. One step.

0. Nothing shared, nothing saved, signed out.
1. A visitor opens setup. The bot sends thoughts elsewhere.

**OnlyTheOwnerRemovesTheNote.** Another allowed Telegram account must not delete your note. Two steps.

0. Nothing shared, nothing saved, signed out.
1. You send a thought.
2. Someone else deletes the note.

**RevokedLinkStaysDead.** A link you stopped must not open a document again. Four steps.

0. Nothing shared, nothing saved, signed out.
1. You send a thought.
2. You create a public link.
3. You stop sharing the note.
4. You create a public link. The new draw reuses the revoked id, and the old URL opens the note.

**OneLinkOneDocument.** One public id is one document. Four steps.

0. Nothing shared, nothing saved, signed out.
1. You send a thought.
2. You write a draft.
3. You create a public link.
4. You share the draft. Both documents get the same id. The page shows the note and hides the draft. Revoking the note would then reveal the draft.

**ExpiredLinkDoesNotSignYouIn** held in that model too. An expired or logged-out link does not sign you in.

## What the model leaves out

Telegram media, reminders, and the offline composer are not in the chart. The share-id pool in the model is two strings. The app draws a long random id, keeps a tombstone of revoked ids, and prefixes note ids with `n` and draft ids with `o`. The model also has one note and one draft, and one session.

## Run it again

From a shell that has `tla2tools.jar` and Java 11 or newer. Use a new output folder.

```bash
export TLA2TOOLS=/path/to/tla2tools.jar
export JAVA=/usr/bin/java
statechart docs/statechart/Synapse.tla \
  --config docs/statechart/Synapse.cfg \
  --view docs/statechart/view.mjs \
  --out /tmp/synapse-statechart-rerun
```

`statechart` is the pstack statechart script. The pre-fix model is the same command with `docs/statechart/before/Synapse.tla`.
