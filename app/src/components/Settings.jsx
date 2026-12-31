import { useState, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getSetupStatus, getTypes, updateBehavior } from "../lib/api.js";
import { HeaderStrip } from "./HeaderStrip.jsx";
import { Meridian } from "./Meridian.jsx";
import { Corners } from "./Corners.jsx";
import { UpdateSettings } from "./UpdateSettings.jsx";

// The save policy: automatic_saving + the ask-first type list. The current
// policy is read from GET /api/setup-status (the same effective policy the
// review gate enforces) and written back through POST /api/behavior.
//
// The query uses its own key rather than the Setup page's ["setup-status"], so
// the form is only ever hydrated from data fetched after this page opened —
// navigating straight from Setup must not reuse Setup's cached read and then
// write a stale policy back on save.
export function Settings() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: ["setup-status", "settings"],
    queryFn: getSetupStatus,
    gcTime: 0, // never cache: the form must reflect the current policy, not a stale read
  });
  const { data: types = [] } = useQuery({
    queryKey: ["types"],
    queryFn: getTypes,
    staleTime: 30_000,
  });

  const reviewForced = status?.review_forced === true;

  // Hydrated once from the server, then owned by the form so a refetch after
  // save cannot clobber the user's in-progress edits. `originalAskFirst` is
  // the list the form hydrated from: save compares the working set against it
  // to compute only the names the user added or removed, so a name the user
  // did not touch survives a concurrent change on disk.
  const [form, setForm] = useState(null);
  const [originalAskFirst, setOriginalAskFirst] = useState(null);
  useEffect(() => {
    if (status && form === null) {
      setForm({
        automatic: status.automatic_saving,
        askFirst: new Set(status.ask_first || []),
      });
      setOriginalAskFirst([...(status.ask_first || [])]);
    }
  }, [status, form]);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // Which fields the user edited since the form hydrated. Save refetches the
  // current policy and merges only these over it, so an unedited field keeps a
  // concurrent change that landed while the page was open.
  const [automaticEdited, setAutomaticEdited] = useState(false);
  const [askFirstEdited, setAskFirstEdited] = useState(false);

  const knownNames = new Set(types.map((ty) => ty.name));
  // Unknown names are read from the *current* file (status), not the form, so
  // unchecking one leaves its checkbox rendered (just unchecked) until save —
  // the working copy drops it, the file still lists it, and the checkbox
  // disappears only after the save writes the file.
  const unknownAskFirst = status
    ? (status.ask_first || []).filter((name) => !knownNames.has(name))
    : [];

  const toggleAskFirst = (name) => (e) => {
    const checked = e.target.checked;
    setAskFirstEdited(true);
    setForm((f) => {
      const next = new Set(f.askFirst);
      if (checked) next.add(name);
      else next.delete(name);
      return { ...f, askFirst: next };
    });
  };

  const save = async () => {
    if (!form || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const fresh = await getSetupStatus();
      if (!automaticEdited && !askFirstEdited) {
        setNotice(t("No changes to save."));
        return;
      }

      const known = new Set(types.map((ty) => ty.name));
      const mergedAutomatic = automaticEdited ? form.automatic : fresh.automatic_saving;
      let mergedAskFirst = Array.isArray(fresh.ask_first) ? [...fresh.ask_first] : [];
      const dropped = [];
      if (askFirstEdited) {
        // Apply only the user's deltas over the freshly-read list: a name the
        // user added is appended, one the user removed is dropped, and every
        // other name (including one another change added) survives untouched.
        const original = new Set(originalAskFirst || []);
        const added = [...form.askFirst].filter((name) => !original.has(name));
        const removed = [...original].filter((name) => !form.askFirst.has(name));
        mergedAskFirst = mergedAskFirst.filter((name) => !removed.includes(name));
        for (const name of added) {
          if (!mergedAskFirst.includes(name)) mergedAskFirst.push(name);
        }
        // Unknown names still in the result (from the file, or a re-added one)
        // are dropped rather than sent to the server, with a notice.
        for (const name of mergedAskFirst) {
          if (!known.has(name)) dropped.push(name);
        }
        mergedAskFirst = mergedAskFirst.filter((name) => known.has(name));
      }

      await updateBehavior({
        automatic_saving: mergedAutomatic,
        ...(askFirstEdited ? { ask_first: mergedAskFirst } : {}),
      });
      setForm({ automatic: mergedAutomatic, askFirst: new Set(mergedAskFirst) });
      setAutomaticEdited(false);
      setAskFirstEdited(false);
      setNotice(
        dropped.length
          ? t("Dropped unknown ask-first type(s): {list}", { list: dropped.join(", ") })
          : t("policy saved"),
      );
      queryClient.invalidateQueries({ queryKey: ["setup-status"] });
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="canvas" data-testid="settings-page"
      style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0 }}>
      <Meridian visible={false}/>
      <Corners bl={{ label: "calibratio", value: status ? (status.automatic_saving ? "on" : "off") : "…" }}/>

      <HeaderStrip
        label={t("Settings")}
        latin="calibratio"
        telemetry={<><b>{status?.ask_first?.length ?? 0}</b> {t("ask before saving")}</>}
      />

      {form === null ? (
        <div style={{ flex: 1, display: "grid", placeItems: "center" }}>
          <span className="tel">…</span>
        </div>
      ) : (
        <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px 24px 44px" }}>
          <div className="smcaps" style={{ marginBottom: 16 }}>{t("save policy")}</div>

          <div style={{ display: "flex", flexDirection: "column", gap: 14, maxWidth: 560 }}>
            {reviewForced && (
              <div data-testid="settings-review-forced" style={{
                padding: "10px 12px", border: "1px solid var(--t-rule)",
                color: "var(--t-warn)", fontSize: 12,
              }}>
                {t("The `review_before_save` setting overrides this file and asks before saving every type.")}
              </div>
            )}

            <label style={{
              display: "flex", alignItems: "center", gap: 12, cursor: "pointer",
              color: "var(--t-fg)", fontFamily: "var(--font-display)", fontSize: 16,
            }}>
              <input
                type="checkbox"
                data-testid="settings-automatic-toggle"
                checked={reviewForced ? false : form.automatic}
                disabled={reviewForced}
                onChange={(e) => {
                  setAutomaticEdited(true);
                  setForm((f) => ({ ...f, automatic: e.target.checked }));
                }}
              />
              <span>{t("Automatic saving")}</span>
            </label>

            <div className="tel" style={{ marginTop: -4 }}>
              {t("Let every type save straight through; the types below always ask first.")}
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
              <div className="smcaps">{t("Ask before saving these types")}</div>
              <div data-testid="settings-ask-first" style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                {types.map((ty) => (
                  <label key={ty.name} style={{
                    display: "flex", alignItems: "center", gap: 10, cursor: "pointer",
                    color: "var(--t-fg)", fontFamily: "var(--font-display)", fontSize: 14,
                  }}>
                    <input
                      type="checkbox"
                      data-testid="settings-ask-first-option"
                      data-type={ty.name}
                      checked={form.askFirst.has(ty.name)}
                      onChange={toggleAskFirst(ty.name)}
                    />
                    <span>{ty.name}</span>
                  </label>
                ))}
                {unknownAskFirst.map((name) => (
                  <label key={name} style={{
                    display: "flex", alignItems: "center", gap: 10, cursor: "pointer",
                    color: "var(--t-fg-mute)", fontFamily: "var(--font-display)", fontSize: 14,
                  }}>
                    <input
                      type="checkbox"
                      data-testid="settings-ask-first-option"
                      data-type={name}
                      data-unknown="true"
                      checked={form.askFirst.has(name)}
                      onChange={toggleAskFirst(name)}
                    />
                    <span>{name} <span className="tel">({t("removed type")})</span></span>
                  </label>
                ))}
              </div>
            </div>

            {error && (
              <div data-testid="settings-error" style={{ color: "var(--t-warn)", fontSize: 12 }}>
                {error}
              </div>
            )}
            {notice && (
              <div data-testid="settings-notice" style={{ color: "var(--t-bronze)", fontSize: 12 }}>
                {notice}
              </div>
            )}

            <div>
              <button
                onClick={save}
                disabled={busy}
                data-testid="settings-save"
                className="t-btn solid"
                style={{ padding: "6px 16px", fontSize: 12 }}
              >
                {t("save")}
              </button>
            </div>
          </div>

          <UpdateSettings/>
        </div>
      )}
    </div>
  );
}
