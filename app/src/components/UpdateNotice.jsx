import { useI18n } from "../lib/I18nProvider.jsx";

// A new version, shown above the review questions.
export function UpdateNotice({ update }) {
  const { t } = useI18n();
  if (!update) return null;
  return (
    <div data-testid="review-update" style={{
      margin: "8px 0 16px", padding: "10px 12px", border: "1px solid var(--t-rule)",
      color: "var(--t-fg)", fontSize: 13,
    }}>
      <div>
        {update.restart_needed
          ? t("Loci {version} is installed. Restart your agent to use it.", { version: update.installed })
          : t("Loci {latest} is available (you have {installed}).", { latest: update.latest, installed: update.installed })}
      </div>
      {!update.restart_needed && update.install_error && (
        <div style={{ color: "var(--t-warn)" }}>{t("The automatic install failed: {error}", { error: update.install_error })}</div>
      )}
      {!update.restart_needed && update.installs_itself && !update.install_error && (
        <div className="tel">{t("It installs once every Loci process has closed, including this web app.")}</div>
      )}
      {!update.restart_needed && (
        <div className="tel">{t(update.installs_itself && !update.install_error ? "To do it now, run this and restart your agent:" : "To update, run this and restart your agent:")} <code>{update.command}</code></div>
      )}
      <a href={update.notes_url} target="_blank" rel="noreferrer">{t("What changed")}</a>
    </div>
  );
}
