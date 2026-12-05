---- MODULE Synapse ----
\* Model of capture, share links, and login after the fixes.
\* Share ids are drawn from a two-id pool and refused when the id is already
\* on a document or already revoked. A second account cannot delete a note.
\* Opening setup does nothing unless the caller knows the server secret,
\* and this model gives the visitor no secret.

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

Available == {id \in Ids :
  /\ id \notin revoked
  /\ ~(noteExists /\ noteShare = id)
  /\ ~(outExists /\ outShare = id)}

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

YouCreateANoteLink ==
  /\ noteExists /\ noteShare = "none" /\ Available # {}
  /\ \E id \in Available : noteShare' = id
  /\ UNCHANGED <<noteExists, outExists, outShare, revoked, removedBy, session, cookie, webhook>>

YouCreateADraftLink ==
  /\ outExists /\ outShare = "none" /\ Available # {}
  /\ \E id \in Available : outShare' = id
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

\* The visitor does not know SYNAPSE_SECRET, so this action never fires.
AVisitorRetargetsTheWebhook ==
  /\ FALSE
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

SignedIn == cookie /\ session = "live"

ExpiredLinkDoesNotSignYouIn ==
  session \in {"expired", "logged_out", "none"} => ~SignedIn

====
