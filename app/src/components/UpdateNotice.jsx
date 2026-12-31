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
      {!update.restart_needed && (
        <div className="tel">{t("To update, run this and restart your agent:")} <code>{update.command}</code></div>
      )}
      <a href={update.notes_url} target="_blank" rel="noreferrer">{t("What changed")}</a>
    </div>
  );
}
