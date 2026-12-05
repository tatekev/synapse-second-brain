# Synapse

TLC reached 1,116 states, more than the chart budget of 500, so the chart draws only the bug paths: 10 states and 7 arrows.
The chart does not draw 1 steps that stay in one chart state.

## WebhookStaysOnOurHost breaks
The shortest path has 1 step:
0. Share Nothing shared, Note Nothing saved, Session Signed out
1. a visitor opens setup: Share Nothing shared, Note Nothing saved, Session Bot sends thoughts elsewhere

## OnlyTheOwnerRemovesTheNote breaks
The shortest path has 2 steps:
0. Share Nothing shared, Note Nothing saved, Session Signed out
1. you send a thought: Share Nothing shared, Note Note saved, Session Signed out
2. someone else deletes the note: Share Nothing shared, Note Someone else deleted the note, Session Signed out

## RevokedLinkStaysDead breaks
The shortest path has 4 steps:
0. Share Nothing shared, Note Nothing saved, Session Signed out
1. you send a thought: Share Nothing shared, Note Note saved, Session Signed out
2. you create a public link: Share Note link live, Note Note saved, Session Signed out
3. you stop sharing the note: Share Link revoked, Note Note saved, Session Signed out
4. you create a public link: Share Revoked link still opens, Note Note saved, Session Signed out

## OneLinkOneDocument breaks
The shortest path has 4 steps:
0. Share Nothing shared, Note Nothing saved, Session Signed out
1. you send a thought: Share Nothing shared, Note Note saved, Session Signed out
2. you write a draft: Share Nothing shared, Note Note saved, Session Signed out
3. you create a public link: Share Note link live, Note Note saved, Session Signed out
4. you share a draft: Share One link, two documents, Note Note saved, Session Signed out

## Rules that hold
ExpiredLinkDoesNotSignYouIn
