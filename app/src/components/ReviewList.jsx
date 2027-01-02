import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getReview, applyReviewAnswer } from "../lib/api.js";
import { HeaderStrip } from "./HeaderStrip.jsx";
import { Meridian } from "./Meridian.jsx";
import { Corners } from "./Corners.jsx";
import { UpdateNotice } from "./UpdateNotice.jsx";

const PAGE_SIZE = 5;

// Same kind palette as the chat card (src/loci/mcp_apps/review_list.html).
const KIND_COLOR = {
  relation: "#e63946",
  duplicate: "#c062b8",
  task: "#ff8a00",
  node: "#1fa050",
  archive: "#5c6f8a",
};
const colorOf = (kind) => KIND_COLOR[kind] || "#bab0ac";

// Fill the relation answer's "<type>" placeholder with the target's subtype
// when it has one (an "Another person" button), else its type — the same
// substitution the chat card makes before showing the label.
function fillType(entry, answer) {
  if (!answer.includes("<type>")) return answer;
  const type = String(entry.target?.subtype || entry.target?.type || "").trim() || "node";
  return answer.replace("<type>", type);
}

// Answers that need more than one click: "Edit" / "Change type" / "Someone else"
// take free-form text; a relation's "Another <type>" opens the candidate picker
// instead (with a "Someone else" fallback for a brand-new entity).
function isAnother(answer) {
  return answer === "Another <type>";
}
function isSomeoneElse(answer) {
  return answer === "Someone else";
}
function needsText(answer) {
  return answer === "Edit" || answer === "Change type" || isSomeoneElse(answer);
}

// "person · entity": the subtype leads when a node has one, so a person entity
// shows "person · entity" rather than just "entity".
function typeLabel(node) {
  const subtype = String(node?.subtype || "").trim();
  const type = String(node?.type || "").trim();
  if (subtype && type) return `${subtype} · ${type}`;
  return subtype || type;
}

function targetName(target) {
  if (!target || !target.uid) return "";
  const name = String(target.title || target.uid || "").trim();
  const label = typeLabel(target);
  return label ? `${name} (${label})` : name;
}

function notesText(notes) {
  if (!notes || !notes.length) return "—";
  return notes.map((n) => {
    const name = String(n.title || n.uid || "").trim();
    const label = typeLabel(n);
    return label ? `${name} (${label})` : name;
  }).join(", ");
}

// "Someone else" is picker-only: it appears in the candidate box after "Another
// <type>", never as a plain answer button. Every other answer is offered directly.

// Apply one answer to every note the entry lists, in one POST (the backend
// contract: `note_uids` is the entry's full uid list, one undoable commit).
async function applyToNotes(entry, answer, extra = null) {
  return applyReviewAnswer({
    kind: entry.kind,
    target_uid: entry.target?.uid ?? null,
    answer,
    note_uids: entry.notes.map((n) => n.uid),
    reason: entry.reason,
    extra,
  });
}

function ReviewEntry({ entry, onResolved }) {
  const { t } = useI18n();
  const [pending, setPending] = useState(null);       // the raw answer awaiting text or a pick
  const [candidates, setCandidates] = useState(null); // relation "Another <type>" picker
  const [value, setValue] = useState("");             // free-form text
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const targetUid = entry.target?.uid ?? null;

  const submit = async (answer, extra = null) => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await applyToNotes(entry, answer, extra);
      if (result?.stored_edit) {
        // "Edit" / "Change type" stores the text; the daily run applies it.
        setNotice(t("saved — the daily run applies it"));
        setPending(null);
        setValue("");
        return;
      }
      if (result?.kept) {
        // "Keep" wrote nothing: the entry stays on the review list.
        setNotice(t("kept — stays on the review list"));
        return;
      }
      // Resolved, removed, unlinked, relinked or deleted: the entry is gone.
      onResolved();
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const chooseAnswer = (raw) => {
    if (busy) return;
    setError("");
    setNotice("");
    setCandidates(null);
    if (isAnother(raw)) {
      // Fetch candidates without writing: the backend locates the question by
      // kind + target + reason on the entry's notes and returns the candidate
      // list. `note_uids` carries the full list (the new contract).
      if (!entry.notes.length) { setError(t("no note to answer")); return; }
      setPending(raw);
      setBusy(true);
      applyReviewAnswer({
        kind: entry.kind,
        target_uid: targetUid,
        answer: raw,
        note_uids: entry.notes.map((n) => n.uid),
        reason: entry.reason,
        extra: null,
      })
        .then((result) => setCandidates(result.candidates || []))
        .catch((e) => setError(e.message))
        .finally(() => setBusy(false));
      return;
    }
    if (needsText(raw)) {
      setPending(raw);
      setValue("");
      return;
    }
    setPending(null);
    submit(raw, null);
  };

  const someoneElse = () => {
    // "Another <type>" with no matching candidate: open the free-form box for a
    // brand-new entity name. Submitting stores the name as an edit (stored_edit).
    if (busy) return;
    setError("");
    setNotice("");
    setCandidates(null);
    setPending("Someone else");
    setValue("");
  };

  const submitText = () => {
    if (!pending) return;
    submit(pending, value.trim());
  };

  const pickCandidate = (candidateUid) => {
    // Re-point the relation to the chosen node, resolving the item.
    submit("Yes", candidateUid);
  };

  return (
    <div className="review-entry" data-testid="review-entry" data-kind={entry.kind}
      style={{ padding: "16px 0", borderBottom: "1px solid var(--t-rule-soft)" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 6 }}>
        <span style={{
          width: 8, height: 8, borderRadius: "50%", background: colorOf(entry.kind), flexShrink: 0,
        }}/>
        <span data-testid="review-kind" className="t-chip" style={{ fontSize: 10 }}>
          {t(entry.kind)}
        </span>
      </div>

      <div data-testid="review-question" style={{
        fontFamily: "var(--font-display)", fontWeight: 600, fontSize: 15, lineHeight: 1.3,
        color: "var(--t-bronze)", marginBottom: 4, overflowWrap: "anywhere",
      }}>
        {t(entry.question)}
      </div>

      <div data-testid="review-reason" style={{
        fontFamily: "var(--font-display)", fontWeight: 500, fontSize: 17, lineHeight: 1.3,
        color: "var(--t-fg)", marginBottom: 8, overflowWrap: "anywhere",
      }}>
        {entry.kind === "archive" && entry.archive
          ? t("{label} {date} ({days} days ago)", {
              label: t(entry.archive.label),
              date: entry.archive.date,
              days: entry.archive.days,
            })
          : entry.reason}
      </div>

      <div className="tel" style={{ display: "flex", flexWrap: "wrap", gap: "4px 14px", marginBottom: 12 }}>
        {targetUid && (entry.kind === "relation" || entry.kind === "duplicate") && (
          <span data-testid="review-target" data-uid={targetUid} title={targetUid}>
            <span style={{ color: "var(--t-bronze)" }}>{t("target")}</span> {targetName(entry.target)}
          </span>
        )}
        <span data-testid="review-notes" title={entry.notes.map((n) => n.uid).join(", ")}>
          <span style={{ color: "var(--t-bronze)" }}>{t("notes")}</span> {notesText(entry.notes)}
        </span>
      </div>

      <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
        {entry.answers
          .filter((raw) => !isSomeoneElse(raw))
          .map((raw) => {
            const active = pending === raw;
            return (
              <button
                key={raw}
                onClick={() => chooseAnswer(raw)}
                disabled={busy}
                data-testid="review-answer"
                data-answer={raw}
                data-active={active ? "true" : "false"}
                aria-pressed={active}
                className="t-btn"
                style={{ padding: "4px 12px", fontSize: 11 }}
              >
                {fillType(entry, t(raw))}
              </button>
            );
          })}
      </div>

      {pending && needsText(pending) && (
        <div style={{ display: "flex", gap: 8, marginTop: 10, alignItems: "center", flexWrap: "wrap" }}>
          <input
            value={value}
            onChange={(e) => setValue(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter") submitText(); }}
            placeholder={t("type your answer…")}
            aria-label={t("type your answer…")}
            data-testid="review-freeform-input"
            className="t-input"
            style={{ fontSize: 13, padding: "6px 8px", flex: 1, minWidth: 180 }}
            autoFocus
          />
          <button onClick={submitText} disabled={busy || !value.trim()} data-testid="review-freeform-apply"
            className="t-btn solid" style={{ padding: "4px 12px", fontSize: 11 }}>
            {t("apply")}
          </button>
          <button onClick={() => { setPending(null); setValue(""); }} disabled={busy}
            data-testid="review-freeform-cancel" className="t-btn" style={{ padding: "4px 12px", fontSize: 11 }}>
            {t("cancel")}
          </button>
        </div>
      )}

      {candidates && (
        <div data-testid="review-candidates" style={{ marginTop: 10 }}>
          <div className="smcaps" style={{ marginBottom: 6 }}>{t("choose a replacement")}</div>
          {candidates.length === 0 && (
            <div className="tel" data-testid="review-no-candidates">{t("no candidates")}</div>
          )}
          {candidates.map((c) => (
            <button key={c.uid} onClick={() => pickCandidate(c.uid)} disabled={busy}
              data-testid="review-candidate" data-uid={c.uid} className="t-btn"
              style={{ padding: "3px 10px", fontSize: 11, margin: "0 6px 4px 0" }}>
              {c.title} <span className="key">{c.uid}</span>
            </button>
          ))}
          <button onClick={someoneElse} disabled={busy}
            data-testid="review-someone-else" className="t-btn"
            style={{ padding: "3px 10px", fontSize: 11, margin: "0 6px 4px 0" }}>
            {t("Someone else")}
          </button>
        </div>
      )}

      {error && (
        <div data-testid="review-entry-error" style={{ color: "var(--t-warn)", marginTop: 8, fontSize: 12 }}>
          {error}
        </div>
      )}
      {notice && (
        <div data-testid="review-notice" style={{ color: "var(--t-fg-mute)", marginTop: 8, fontSize: 12 }}>
          {notice}
        </div>
      )}
    </div>
  );
}

export function ReviewList() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);

  const { data, isError, error } = useQuery({
    queryKey: ["review", offset],
    queryFn: () => getReview({ offset, limit: PAGE_SIZE }),
  });

  const entries = data?.entries || [];
  const total = data?.total ?? 0;
  const nextOffset = data?.next_offset ?? null;

  const refresh = () => {
    setOffset(0);
    // Invalidate everything, as Undo does: a "Delete" answer removes a note, so
    // the node list, the rail count and any cached node data must all drop it.
    queryClient.invalidateQueries();
  };

  return (
    <div className="canvas" data-testid="review-list"
      style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0 }}>
      <Meridian visible={false}/>
      <Corners bl={{ label: "recensio", value: String(total) }}/>

      <HeaderStrip
        label={t("Review")}
        latin="recensio"
        telemetry={<><b>{total}</b> {t("open questions")}</>}
      />

      {isError && (
        <div data-testid="review-error" style={{
          padding: "12px 24px", color: "var(--t-warn)", fontSize: 13, flexShrink: 0,
        }}>
          {error?.message}
        </div>
      )}

      <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "8px 24px 44px" }}>
        <UpdateNotice update={data?.update}/>
        {entries.length === 0 && data && !isError && (
          <div data-testid="review-empty" style={{
            padding: "48px 24px", textAlign: "center",
            fontFamily: "var(--font-display)", fontStyle: "italic",
            color: "var(--t-fg-faint)", fontSize: 14,
          }}>
            {t("vacuum · nothing to review")}
          </div>
        )}
        {entries.map((entry) => (
          <ReviewEntry
            key={`${entry.kind}\u0000${entry.target?.uid ?? ""}\u0000${entry.reason}\u0000${entry.notes.map((n) => n.uid).join(",")}`}
            entry={entry}
            onResolved={refresh}
          />
        ))}
        {nextOffset != null && (
          <div style={{ marginTop: 16 }}>
            <button onClick={() => setOffset(nextOffset)} data-testid="review-more"
              className="t-btn" style={{ padding: "4px 12px", fontSize: 11 }}>
              {t("more")}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
