export const title = "Capture, share links, and login";

const serves = (v, id) => {
  if (v.noteExists && v.noteShare === id) return "note";
  if (v.outExists && v.outShare === id) return "output";
  return "miss";
};

const revokedStillOpens = (v) => (v.revoked || []).some((id) => serves(v, id) !== "miss");

const sameLinkTwoDocs = (v) =>
  v.noteExists && v.outExists && v.noteShare !== "none" && v.noteShare === v.outShare;

function shareLabel(v) {
  if (revokedStillOpens(v)) return "Revoked link still opens";
  if (sameLinkTwoDocs(v)) return "One link, two documents";
  const noteLive = v.noteExists && v.noteShare !== "none";
  const draftLive = v.outExists && v.outShare !== "none";
  if (noteLive && draftLive) return "Note and draft both shared";
  if (noteLive) return "Note link live";
  if (draftLive) return "Draft link live";
  if ((v.revoked || []).length) return "Link revoked";
  return "Nothing shared";
}

function sessionLabel(v) {
  if (v.webhook === "foreign") return "Bot sends thoughts elsewhere";
  if (v.session === "live" && v.cookie) return "Signed in";
  if (v.session === "live") return "Login link waiting";
  if (v.session === "expired") return "Login link expired";
  if (v.session === "logged_out") return "Logged out";
  return "Signed out";
}

function noteLabel(v) {
  if (v.removedBy === "other") return "Someone else deleted the note";
  if (v.noteExists) return "Note saved";
  if (v.removedBy === "owner") return "You deleted the note";
  return "Nothing saved";
}

export const state = (v) => ({
  Share: shareLabel(v),
  Note: noteLabel(v),
  Session: sessionLabel(v),
});

const LABELS = {
  YouSendAThought: "you send a thought",
  YouMakeADraft: "you write a draft",
  YouCreateANoteLink: "you create a public link",
  YouCreateADraftLink: "you share a draft",
  YouStopSharingTheNote: "you stop sharing the note",
  YouStopSharingTheDraft: "you stop sharing the draft",
  YouDeleteTheNote: "you delete the note",
  SomeoneElseDeletesTheNote: "someone else deletes the note",
  BotSendsALoginLink: "the bot sends a login link",
  YouOpenTheLoginLink: "you open the login link",
  YouLogOut: "you log out",
  TheLinkExpires: "the login link expires",
  YouOpenAnExpiredLink: "you open a dead login link",
  AVisitorRetargetsTheWebhook: "a visitor opens setup",
};

export const step = (action) => LABELS[action] ?? null;

export const group = (v) => {
  if (revokedStillOpens(v) || sameLinkTwoDocs(v) || v.removedBy === "other" || v.webhook === "foreign")
    return "Breaks a rule";
  if (v.cookie && v.session === "live") return "Signed in";
  return "Private";
};

export const colors = {
  "Breaks a rule": "pink",
  "Signed in": "blue",
  Private: "teal",
};
