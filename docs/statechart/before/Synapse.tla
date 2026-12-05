---- MODULE Synapse ----
\* Model of the code as it behaves today, with a two-id pool so TLC can
\* reach a collision or a reissued id. Rules are what a reader expects,
\* not what the code currently guarantees.

EXTENDS FiniteSets

Ids == {"s1", "s2"}

VARIABLES
  noteExists, noteShare, outExists, outShare,
  revoked, removedBy, session, cookie, webhook

vars == <<noteExists, noteShare, outExists, outShare, revoked, removedBy, session, cookie, webhook>>

Init ==
  /\ noteExists = FALSE
  /\ noteShare = "none"
  /\ outExists = FALSE
  /\ outShare = "none"
  /\ revoked = {}
  /\ removedBy = "none"
  /\ session = "none"
  /\ cookie = FALSE
  /\ webhook = "ours"

Serves(id) ==
  IF noteExists /\ noteShare = id THEN "note"
  ELSE IF outExists /\ outShare = id THEN "output"
  ELSE "miss"

YouSendAThought ==
  /\ ~noteExists
  /\ noteExists' = TRUE
  /\ noteShare' = "none"
  /\ removedBy' = "none"
  /\ UNCHANGED <<outExists, outShare, revoked, session, cookie, webhook>>

YouMakeADraft ==
  /\ ~outExists
  /\ outExists' = TRUE
  /\ outShare' = "none"
  /\ UNCHANGED <<noteExists, noteShare, revoked, removedBy, session, cookie, webhook>>

\* Mint picks any id. It does not remember revoked ids and it does not look
\* at the other table. That is db.new_id with no tombstone.
YouCreateANoteLink ==
  /\ noteExists /\ noteShare = "none"
  /\ \E id \in Ids : noteShare' = id
  /\ UNCHANGED <<noteExists, outExists, outShare, revoked, removedBy, session, cookie, webhook>>

YouCreateADraftLink ==
  /\ outExists /\ outShare = "none"
  /\ \E id \in Ids : outShare' = id
  /\ UNCHANGED <<noteExists, noteShare, outExists, revoked, removedBy, session, cookie, webhook>>

YouStopSharingTheNote ==
  /\ noteExists /\ noteShare # "none"
  /\ revoked' = revoked \union {noteShare}
  /\ noteShare' = "none"
  /\ UNCHANGED <<noteExists, outExists, outShare, removedBy, session, cookie, webhook>>

YouStopSharingTheDraft ==
  /\ outExists /\ outShare # "none"
  /\ revoked' = revoked \union {outShare}
  /\ outShare' = "none"
  /\ UNCHANGED <<noteExists, noteShare, outExists, removedBy, session, cookie, webhook>>

YouDeleteTheNote ==
  /\ noteExists
  /\ noteExists' = FALSE
  /\ noteShare' = "none"
  /\ removedBy' = "owner"
  /\ revoked' = IF noteShare = "none" THEN revoked ELSE revoked \union {noteShare}
  /\ UNCHANGED <<outExists, outShare, session, cookie, webhook>>

\* Telegram callback del: and star: update by id only. A second allowed
\* account can remove the owner's note.
SomeoneElseDeletesTheNote ==
  /\ noteExists
  /\ noteExists' = FALSE
  /\ noteShare' = "none"
  /\ removedBy' = "other"
  /\ revoked' = IF noteShare = "none" THEN revoked ELSE revoked \union {noteShare}
  /\ UNCHANGED <<outExists, outShare, session, cookie, webhook>>

BotSendsALoginLink ==
  /\ session # "live" \/ cookie
  /\ session' = "live"
  /\ cookie' = FALSE
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, webhook>>

YouOpenTheLoginLink ==
  /\ session = "live" /\ ~cookie
  /\ cookie' = TRUE
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, session, webhook>>

YouLogOut ==
  /\ cookie
  /\ session' = "logged_out"
  /\ cookie' = FALSE
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, webhook>>

TheLinkExpires ==
  /\ session = "live"
  /\ session' = "expired"
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, cookie, webhook>>

YouOpenAnExpiredLink ==
  /\ session \in {"expired", "logged_out"} /\ cookie
  /\ cookie' = FALSE
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, session, webhook>>

\* GET /setup takes no secret. Any visitor can point the webhook elsewhere.
AVisitorRetargetsTheWebhook ==
  /\ webhook # "foreign"
  /\ webhook' = "foreign"
  /\ UNCHANGED <<noteExists, noteShare, outExists, outShare, revoked, removedBy, session, cookie>>

Next ==
  \/ YouSendAThought
  \/ YouMakeADraft
  \/ YouCreateANoteLink
  \/ YouCreateADraftLink
  \/ YouStopSharingTheNote
  \/ YouStopSharingTheDraft
  \/ YouDeleteTheNote
  \/ SomeoneElseDeletesTheNote
  \/ BotSendsALoginLink
  \/ YouOpenTheLoginLink
  \/ YouLogOut
  \/ TheLinkExpires
  \/ YouOpenAnExpiredLink
  \/ AVisitorRetargetsTheWebhook

Spec == Init /\ [][Next]_vars

RevokedLinkStaysDead ==
  \A id \in revoked : Serves(id) = "miss"

OneLinkOneDocument ==
  \A id \in Ids :
    ~(noteExists /\ noteShare = id /\ outExists /\ outShare = id)

OnlyTheOwnerRemovesTheNote ==
  removedBy # "other"

WebhookStaysOnOurHost ==
  webhook = "ours"

\* Signed in means a live session and a cookie. An expired or logged-out
\* link must not satisfy that. The handler already checks expires_at.
SignedIn == cookie /\ session = "live"

ExpiredLinkDoesNotSignYouIn ==
  session \in {"expired", "logged_out", "none"} => ~SignedIn

====
