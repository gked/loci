import { useState, useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getSetupStatus, updateBehavior } from "../lib/api.js";
import { HeaderStrip } from "./HeaderStrip.jsx";
import { Meridian } from "./Meridian.jsx";
import { Corners } from "./Corners.jsx";

// The save policy: automatic_saving + the ask-first type list. The current
// policy is read from GET /api/setup-status (the same effective policy the
// review gate enforces) and written back through POST /api/behavior.
export function Settings() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: ["setup-status"],
    queryFn: getSetupStatus,
    gcTime: 0, // never cache: the form must reflect the current policy, not a stale read
  });

  // Hydrated once from the server, then owned by the form so a refetch after
  // save cannot clobber the user's in-progress edits.
  const [form, setForm] = useState(null);
  useEffect(() => {
    if (status && form === null) {
      setForm({
        automatic: status.automatic_saving,
        askFirst: (status.ask_first || []).join(", "),
      });
    }
  }, [status, form]);

  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const save = async () => {
    if (!form || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const ask = form.askFirst.split(/[,\s]+/).map((s) => s.trim()).filter(Boolean);
      await updateBehavior({ automatic_saving: form.automatic, ask_first: ask });
      setNotice(t("policy saved"));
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
        telemetry={<><b>{status?.ask_first?.length ?? 0}</b> {t("Ask first").toLowerCase()}</>}
      />

      {form === null ? (
        <div style={{ flex: 1, display: "grid", placeItems: "center" }}>
          <span className="tel">…</span>
        </div>
      ) : (
        <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px 24px 44px" }}>
          <div className="smcaps" style={{ marginBottom: 16 }}>{t("save policy")}</div>

          <div style={{ display: "flex", flexDirection: "column", gap: 14, maxWidth: 560 }}>
            <label style={{
              display: "flex", alignItems: "center", gap: 12, cursor: "pointer",
              color: "var(--t-fg)", fontFamily: "var(--font-display)", fontSize: 16,
            }}>
              <input
                type="checkbox"
                data-testid="settings-automatic-toggle"
                checked={form.automatic}
                onChange={(e) => setForm((f) => ({ ...f, automatic: e.target.checked }))}
              />
              <span>{t("Automatic saving")}</span>
            </label>

            <div className="tel" style={{ marginTop: -4 }}>
              {t("Let every type save straight through; the types below always ask first.")}
            </div>

            <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8 }}>
              <div className="smcaps">{t("Ask first")}</div>
              <input
                className="t-input"
                data-testid="settings-ask-first-input"
                value={form.askFirst}
                onChange={(e) => setForm((f) => ({ ...f, askFirst: e.target.value }))}
                placeholder={t("Type names, separated by commas")}
                aria-label={t("Ask first")}
                style={{ fontSize: 15, padding: "8px 0" }}
              />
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
        </div>
      )}
    </div>
  );
}
