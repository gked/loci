import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getSetupStatus, setVaultRoot, updateBehavior, testLoci, inspectVault } from "../lib/api.js";
import { HeaderStrip } from "./HeaderStrip.jsx";
import { Meridian } from "./Meridian.jsx";
import { Corners } from "./Corners.jsx";

// The setup checklist. Six items: three Loci can determine (vault location,
// automatic saving, old rules) and three only the user or agent can do (agent
// instructions, daily summary, app permission), which carry `done: null` and a
// `detail` naming what to do. Those render as instructions; the determinable
// three render their current value.
//
// "Set up" does what Loci can do here on its own: point itself at a vault and
// turn automatic saving back on when it is off. Every item can be removed
// before "Set up" so a step the user means to handle elsewhere (or skip) is not
// attempted; the three instruction items are never sent to the server either way.
export function Setup() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { data: status } = useQuery({
    queryKey: ["setup-status"],
    queryFn: getSetupStatus,
    gcTime: 0, // status must be current, not a value cached by the last visit
  });

  const [skipped, setSkipped] = useState(() => new Set());
  const [vaultPath, setVaultPath] = useState("");
  const [editingVault, setEditingVault] = useState(false);
  const [busy, setBusy] = useState(false);
  const [vaultResult, setVaultResult] = useState(null); // {vault_root, created, had_vault}
  const [pendingVault, setPendingVault] = useState(false); // awaiting confirm: non-vault, non-empty folder
  const [setupError, setSetupError] = useState("");
  const [testState, setTestState] = useState("idle");    // idle | running | done | error
  const [testMessage, setTestMessage] = useState("");

  const items = status?.items || [];
  const visibleItems = items.filter((item) => !skipped.has(item.id));
  const toDoCount = visibleItems.filter((i) => i.done !== true).length;
  const automatic = status?.automatic_saving;
  const askFirst = status?.ask_first || [];
  const reviewForced = status?.review_forced === true;

  const removeItem = (id) => {
    setSkipped((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
  };

  const startEditingVault = (currentPath) => {
    setVaultPath(currentPath || "");
    setEditingVault(true);
  };

  // A localized, value-carrying detail for the items that carry a computed
  // value; the rest render `item.detail`.
  function detailFor(item) {
    if (item.id === "vault") {
      return item.done ? item.detail : t("Point Loci at a vault directory with set_vault_root.");
    }
    if (item.id === "automatic-saving") {
      if (reviewForced) {
        return (
          <span data-testid="setup-review-forced">
            {t("The `review_before_save` setting overrides this file and asks before saving every type.")}
          </span>
        );
      }
      const on = t(automatic ? "Automatic saving is on" : "Automatic saving is off");
      return askFirst.length ? `${on} · ${t("ask-first: {list}", { list: askFirst.join(", ") })}` : on;
    }
    return t(item.detail);
  }

  const needsVaultWrite = () => {
    const vaultItem = items.find((i) => i.id === "vault");
    return vaultItem && (vaultItem.done !== true || editingVault) && !skipped.has("vault");
  };

  // Set the vault (when needed) and turn automatic saving back on (when it is
  // off). Turning automatic saving on sends no `ask_first`: after a folder
  // change the stale list captured at page load belongs to the *old* vault, and
  // omitting it makes the new vault keep its own list.
  const applySetup = async () => {
    if (needsVaultWrite()) {
      setVaultResult(await setVaultRoot(vaultPath));
      setEditingVault(false);
    }
    if (status?.automatic_saving === false && !skipped.has("automatic-saving")) {
      await updateBehavior({ automatic_saving: true });
    }
  };

  const runSetup = async () => {
    if (busy) return;
    setBusy(true);
    setSetupError("");
    setVaultResult(null);
    setPendingVault(false);
    try {
      if (needsVaultWrite()) {
        if (!vaultPath.trim()) {
          setSetupError(t("Enter a vault path."));
          return;
        }
        // Inspect before writing so the app can say what the folder is, and
        // refuse to write into a non-vault, non-empty folder without a confirm.
        const inspect = await inspectVault(vaultPath);
        if (inspect.exists && !inspect.had_vault && !inspect.empty) {
          setPendingVault(true);
          return;
        }
      }
      await applySetup();
      queryClient.invalidateQueries();
    } catch (e) {
      setSetupError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const confirmVault = async () => {
    if (busy) return;
    setBusy(true);
    setSetupError("");
    try {
      setPendingVault(false);
      await applySetup();
      queryClient.invalidateQueries();
    } catch (e) {
      setSetupError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const cancelVault = () => {
    setPendingVault(false);
  };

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
        telemetry={<><b data-testid="setup-count">{toDoCount}</b> {t("to do")}</>}
      />

      <div style={{ flex: 1, minHeight: 0, overflowY: "auto", padding: "24px 24px 44px" }}>
        <div style={{ maxWidth: 640, display: "flex", flexDirection: "column", gap: 2 }}>
          {visibleItems.map((item) => {
            const done = item.done;
            const showInput = item.id === "vault" && (done !== true || editingVault);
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
                <div style={{ display: "flex", flexDirection: "column", gap: 3, minWidth: 0, flex: 1 }}>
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
                    {showInput ? (
                      <>
                        <input
                          data-testid="setup-vault-input"
                          className="t-input"
                          value={vaultPath}
                          onChange={(e) => {
                            setVaultPath(e.target.value);
                            setPendingVault(false);
                          }}
                          placeholder={t("Absolute path, e.g. ~/loci/vault")}
                          aria-label={t("Vault path")}
                          style={{ fontSize: 14, padding: "6px 8px", marginTop: 4, width: "100%" }}
                        />
                        <div data-testid="setup-vault-note" style={{ marginTop: 6 }}>
                          {t("Changing the vault location does not move existing notes.")}
                        </div>
                        {pendingVault && (
                          <div data-testid="setup-vault-confirm" style={{
                            marginTop: 10, padding: "10px 12px",
                            border: "1px solid var(--t-rule)", maxWidth: 640,
                            display: "flex", flexDirection: "column", gap: 6,
                          }}>
                            <div data-testid="setup-vault-inspect" data-state="folder" className="tel">
                              {t("Folder exists (not a vault)")}
                            </div>
                            <div className="tel">{t("This folder already has files.")}</div>
                            <div className="tel">{t("Set it up as a vault anyway?")}</div>
                            <div style={{ display: "flex", gap: 10, marginTop: 4 }}>
                              <button
                                data-testid="setup-vault-confirm-yes"
                                onClick={confirmVault}
                                disabled={busy}
                                className="t-btn solid"
                                style={{ padding: "6px 14px", fontSize: 12 }}
                              >
                                {t("Confirm")}
                              </button>
                              <button
                                data-testid="setup-vault-confirm-no"
                                onClick={cancelVault}
                                disabled={busy}
                                className="t-btn"
                                style={{ padding: "6px 14px", fontSize: 12 }}
                              >
                                {t("cancel")}
                              </button>
                            </div>
                          </div>
                        )}
                      </>
                    ) : (
                      <>
                        {detailFor(item)}
                        {item.id === "vault" && (
                          <>
                            <button
                              data-testid="setup-vault-change"
                              onClick={() => startEditingVault(item.detail)}
                              className="t-btn"
                              style={{ marginTop: 6, padding: "2px 10px", fontSize: 11, alignSelf: "flex-start" }}
                            >
                              {t("Change")}
                            </button>
                            <div data-testid="setup-vault-note" style={{ marginTop: 6 }}>
                              {t("Changing the vault location does not move existing notes.")}
                            </div>
                          </>
                        )}
                      </>
                    )}
                  </div>
                </div>
                <button
                  data-testid="setup-item-remove"
                  data-id={item.id}
                  aria-label={t("Remove this item")}
                  title={t("Remove this item")}
                  onClick={() => removeItem(item.id)}
                  className="t-btn"
                  style={{
                    padding: "0 8px", fontSize: 14, lineHeight: "20px", flexShrink: 0,
                    alignSelf: "flex-start",
                  }}
                >
                  ×
                </button>
              </div>
            );
          })}
        </div>

        <div style={{ display: "flex", gap: 10, marginTop: 24, flexWrap: "wrap" }}>
          <button
            onClick={runSetup}
            disabled={busy}
            data-testid="setup-action"
            className="t-btn"
            style={{ padding: "6px 16px", fontSize: 12 }}
          >
            {busy ? t("setting up…") : t("Set up")}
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

        {vaultResult && (
          <div data-testid="setup-result" style={{
            marginTop: 16, padding: "14px 16px", border: "1px solid var(--t-rule)",
            maxWidth: 640, display: "flex", flexDirection: "column", gap: 6,
          }}>
            <div data-testid="setup-vault-result" className="tel">
              <b>{t("Vault is set")}</b> · {vaultResult.vault_root}
            </div>
            <div data-testid="setup-vault-kind"
              data-state={vaultResult.created ? "new" : vaultResult.had_vault ? "vault" : "folder"}
              className="tel">
              {vaultResult.created
                ? t("New vault")
                : vaultResult.had_vault
                  ? t("Already a vault")
                  : t("Folder exists (not a vault)")}
            </div>
          </div>
        )}

        {setupError && (
          <div data-testid="setup-error" style={{
            marginTop: 12, fontSize: 12, color: "var(--t-warn)", maxWidth: 640,
          }}>
            {setupError}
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
