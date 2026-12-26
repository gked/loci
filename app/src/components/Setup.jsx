import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getSetupStatus, testLoci } from "../lib/api.js";
import { HeaderStrip } from "./HeaderStrip.jsx";
import { Meridian } from "./Meridian.jsx";
import { Corners } from "./Corners.jsx";

// The setup checklist. Six items: three Loci can determine (vault location,
// automatic saving, old rules) and three only the user or agent can do (agent
// instructions, daily summary, app permission), which carry `done: null` and a
// `detail` naming what to do. Those render as instructions; the determinable
// three render their current value.
export function Setup() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: ["setup-status"],
    queryFn: getSetupStatus,
  });

  const [setupResult, setSetupResult] = useState(false); // revealed by "Set up"
  const [testState, setTestState] = useState("idle");    // idle | running | done | error
  const [testMessage, setTestMessage] = useState("");

  const automatic = status?.automatic_saving;
  const askFirst = status?.ask_first || [];

  // A localized, value-carrying detail for the two items that carry a computed
  // value (vault location, automatic saving); the rest render `item.detail`.
  function detailFor(item) {
    if (item.id === "vault") {
      return item.done ? item.detail : t("Point Loci at a vault directory with set_vault_root.");
    }
    if (item.id === "automatic-saving") {
      const on = t(automatic ? "Automatic saving is on" : "Automatic saving is off");
      return askFirst.length ? `${on} · ${t("ask-first: {list}", { list: askFirst.join(", ") })}` : on;
    }
    return t(item.detail);
  }

  const runTest = async () => {
    if (testState === "running") return;
    setTestState("running");
    setTestMessage("");
    try {
      await testLoci();
      setTestState("done");
      setTestMessage(t("Test passed"));
      queryClient.invalidateQueries();
    } catch (e) {
      setTestState("error");
      setTestMessage(e.message);
    }
  };

  return (
    <div className="canvas" data-testid="setup-page"
      style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0 }}>
      <Meridian visible={false}/>
      <Corners bl={{ label: "apparatus", value: status?.version || "…" }}/>

      <HeaderStrip
        label={t("Setup")}
        latin="apparatus"
        telemetry={<><b>{status?.items?.length ?? 0}</b> {t("to do")}</>}
      />

      <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px 24px 44px" }}>
        <div style={{ maxWidth: 640, display: "flex", flexDirection: "column", gap: 2 }}>
          {(status?.items || []).map((item) => {
            const done = item.done;
            return (
              <div
                key={item.id}
                data-testid="setup-item"
                data-id={item.id}
                data-done={done === null ? "instruction" : done ? "done" : "todo"}
                style={{
                  display: "flex", alignItems: "baseline", gap: 12, padding: "12px 0",
                  borderBottom: "1px solid var(--t-rule-soft)",
                }}
              >
                <span style={{
                  width: 10, textAlign: "center", color: done === null ? "var(--t-bronze-d)"
                    : done ? "var(--t-bronze)" : "var(--t-warn)",
                  fontFamily: "var(--font-display)", fontSize: 14, flexShrink: 0,
                }}>
                  {done === null ? "○" : done ? "✓" : "!"}
                </span>
                <div style={{ display: "flex", flexDirection: "column", gap: 3, minWidth: 0 }}>
                  <div style={{ display: "flex", alignItems: "baseline", gap: 10 }}>
                    <span data-testid="setup-item-label"
                      style={{ fontFamily: "var(--font-display)", fontWeight: 500, fontSize: 15, color: "var(--t-fg)" }}>
                      {t(item.label)}
                    </span>
                    <span className="tel">
                      {done === null ? t("to do") : done ? t("done") : t("to do")}
                    </span>
                  </div>
                  <div data-testid="setup-item-detail" className="tel" style={{
                    color: done === null ? "var(--t-fg-mute)" : "var(--t-fg-faint)",
                    whiteSpace: "pre-wrap", overflowWrap: "anywhere",
                  }}>
                    {detailFor(item)}
                  </div>
                </div>
              </div>
            );
          })}
        </div>

        <div style={{ display: "flex", gap: 10, marginTop: 24, flexWrap: "wrap" }}>
          <button
            onClick={() => setSetupResult((v) => !v)}
            data-testid="setup-action"
            className="t-btn"
            style={{ padding: "6px 16px", fontSize: 12 }}
          >
            {t("Set up")}
          </button>
          <button
            onClick={runTest}
            disabled={testState === "running"}
            data-testid="test-loci"
            className="t-btn"
            style={{ padding: "6px 16px", fontSize: 12 }}
          >
            {testState === "running" ? t("testing…") : t("Test Loci")}
          </button>
        </div>

        {setupResult && (
          <div data-testid="setup-result" style={{
            marginTop: 16, padding: "14px 16px", border: "1px solid var(--t-rule)",
            maxWidth: 640, display: "flex", flexDirection: "column", gap: 6,
          }}>
            <div data-testid="setup-vault-result" className="tel">
              {status?.vault?.set
                ? <><b>{t("Vault is set")}</b> · {status.vault.path}</>
                : t("Point Loci at a vault directory with set_vault_root.")}
            </div>
            <div className="tel">{t("Automatic saving is configured on the Settings page.")}</div>
          </div>
        )}

        {testState !== "idle" && (
          <div data-testid="test-loci-result" data-state={testState}
            style={{ marginTop: 12, fontSize: 12, color: testState === "error" ? "var(--t-warn)" : "var(--t-bronze)" }}>
            {testMessage}
          </div>
        )}
      </div>
    </div>
  );
}
