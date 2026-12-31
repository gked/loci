import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useI18n } from "../lib/I18nProvider.jsx";
import { getUpdateStatus, setUpdateSettings } from "../lib/api.js";

// The two update settings, applied as soon as they are clicked: they live in
// this computer's config.yml, not in the save policy the form above writes.
export function UpdateSettings() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const { data } = useQuery({ queryKey: ["update"], queryFn: getUpdateStatus, gcTime: 0 });
  const [error, setError] = useState("");
  if (!data) return null;

  const change = async (patch) => {
    setError("");
    try {
      queryClient.setQueryData(["update"], await setUpdateSettings(patch));
      queryClient.invalidateQueries({ queryKey: ["review"] });
    } catch (e) {
      setError(e.message);
    }
  };

  const row = (key, testid, label, disabled) => (
    <label style={{
      display: "flex", alignItems: "center", gap: 12, cursor: "pointer",
      color: "var(--t-fg)", fontFamily: "var(--font-display)", fontSize: 14,
    }}>
      <input type="checkbox" data-testid={testid} checked={data[key]} disabled={disabled}
        onChange={(e) => change({ [key]: e.target.checked })}/>
      <span>{label}</span>
    </label>
  );

  return (
    <div data-testid="settings-updates" style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 28, maxWidth: 560 }}>
      <div className="smcaps">{t("Updates")}</div>
      {row("update_check", "settings-update-check", t("Check for new versions once a day"), false)}
      {row("auto_update", "settings-auto-update", t("Install new versions automatically"), !data.update_check)}
      <div className="tel">{t("Installed version: {version}", { version: data.installed })}</div>
      {error && <div style={{ color: "var(--t-warn)", fontSize: 12 }}>{error}</div>}
    </div>
  );
}
