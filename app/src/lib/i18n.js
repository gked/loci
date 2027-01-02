// UI strings. The English text is the key: `t("All loci")` returns itself in
// English and the entry below in Russian, so the English UI (and every e2e test
// that reads it) never depends on this table, and a string missing from it
// falls back to English rather than showing a hole.
//
// The Latin half of a "latin · english" label is part of the design and stays
// Latin in every language; only the working-language half is translated. Type
// names, relation names, field names, uids and data-testid values are
// identifiers, never translated.

export const LANGUAGES = ["en", "ru-RU"];
export const DEFAULT_LANGUAGE = "en";
export const LANGUAGE_LABELS = { "en": "EN", "ru-RU": "RU" };
export const STORAGE_KEY = "loci_language";

// Mirrors loci.language.normalize (src/loci/language.py); both are checked
// against tests/fixtures/language-normalize.json — change them together.
// "ru", "ru_RU", "ru-ru" -> "ru-RU"; anything unknown -> null.
export function normalizeLanguage(value) {
  if (typeof value !== "string") return null;
  const v = value.trim().replace("_", "-").toLowerCase();
  if (v === "en" || v.startsWith("en-")) return "en";
  if (v === "ru" || v === "ru-ru") return "ru-RU";
  return null;
}

// Short labels sit in the instrument rail, so they are nouns or imperatives,
// never sentences. Counted phrases put the number last ("активных: 3") because
// a placeholder cannot decline the noun that follows it.
const ru = {
  // App
  "Cannot reach API — is": "Нет связи с API — возможно,",
  " running?": " не запущен?",
  "← back": "← назад",
  "loading topology…": "загрузка топологии…",
  "Calibration": "Калибровка",
  "calibratio · vault health": "calibratio · состояние хранилища",
  "vault": "хранилище",
  "valetudo · health": "valetudo · состояние",
  "loci in vault": "loci в хранилище",

  // Rail
  "revoca · undo last change": "revoca · отменить последнее изменение",
  "undo this": "отменить это",
  "This note was deleted on another computer, but an edit kept it.": "Эта заметка удалена на другом компьютере, но правка её сохранила.",
  "delete again": "удалить снова",
  "{n} conflicted copies · merge": "копий-конфликтов: {n} · слить",
  "edits to different lines · merges on its own": "правки в разных строках · сливается само",
  "both computers changed the same lines · choose": "на обоих компьютерах изменены одни строки · выберите",
  "deleted on one computer, edited on the other · the edit is kept": "удалено на одном компьютере, изменено на другом · правка сохраняется",
  "two different notes share this name · both are kept": "две разные заметки с одним именем · остаются обе",
  "clash {n}": "расхождение {n}",
  "this file": "этот файл",
  "the copy": "копия",
  "merge": "слить",
  "cancel": "отмена",
  "undone · {message}": "отменено · {message}",
  "ok": "ок",
  "prima · primary": "prima · основное",
  "genera · types": "genera · типы",
  "instrumenta · tools": "instrumenta · инструменты",
  "All loci": "Все loci",
  "Recent": "Недавние",
  "Topology": "Топология",
  "Command": "Команда",
  "Settings": "Настройки",
  "subtypes": "подтипы",
  "yours": "ваши",
  "vault · {n} loci": "хранилище · {n} loci",
  "Language": "Язык",

  // Index
  "gradus · zoom": "gradus · масштаб",
  "of {n}": "из {n}",
  "nodes": "узлов",
  "sorted by": "сортировка:",
  "updated": "обновлено",
  "{n} archived": "{n} в архиве",
  "{n} ghost": "{n} призрачных",
  "⌘K to search": "⌘K — поиск",
  "type": "тип",
  "all": "все",
  "filter by uid or title…": "фильтр по uid или названию…",
  "Clear filter": "Сбросить фильтр",
  "ghost": "призрак",
  "archived": "архив",
  "title": "название",
  "missing node": "узел не найден",
  "vacuum · no match for \"{q}\"": "vacuum · ничего не найдено по «{q}»",
  "vacuum · no loci found": "vacuum · loci не найдены",

  // Node
  "vacuum · empty": "vacuum · пусто",
  "This note is not in the vault.": "Этой заметки нет в хранилище.",
  "Select a locus from the vault.": "Выберите locus из хранилища.",
  "traverse": "обход",
  "{n}w": "{n} сл.",
  "corpus · body": "corpus · текст",
  "res · asset": "res · ассет",
  "… truncated": "… обрезано",
  "nexus · outbound": "nexus · исходящие",
  "← nexus inbound": "← nexus входящие",

  // Palette
  "praeceptum · command": "praeceptum · команда",
  "esc to close": "esc — закрыть",
  "search vault — title, tag, uid": "поиск по хранилищу — название, тег, uid",
  "search vault": "поиск по хранилищу",
  "vacuum · no results for \"{q}\"": "vacuum · ничего не найдено по «{q}»",
  "open": "открыть",
  "{n} results": "результатов: {n}",

  // Review
  "Review": "Проверка",
  "open questions": "открытых вопросов",
  "vacuum · nothing to review": "vacuum · проверять нечего",
  "target": "цель",
  "notes": "заметки",
  "type your answer…": "введите ответ…",
  "apply": "применить",
  "choose a replacement": "выберите замену",
  "no candidates": "кандидатов нет",
  "Someone else": "Кто-то ещё",
  "more": "ещё",
  "saved — the daily run applies it": "сохранено — ежедневный прогон применит это",
  "kept — stays on the review list": "оставлено — остаётся в списке проверки",
  "no note to answer": "нечего отвечать — нет заметки",
  "What does it belong to?": "К чему это относится?",
  "Do I already have it?": "Это у меня уже есть?",
  "Do you want this task or project?": "Хотите эту задачу или проект?",
  "Do you want to keep this note?": "Хотите оставить эту заметку?",
  "Archive this completed item?": "Архивировать завершённый элемент?",
  // The closure word an archive entry's derived reason starts with, and the
  // reason template it fills. English uses the server's reason text verbatim.
  "Done": "Готово",
  "Cancelled": "Отменено",
  "Duplicate": "Дубликат",
  "Completed": "Завершено",
  "Abandoned": "Заброшено",
  "Finished": "Завершено",
  "Ended": "Завершилось",
  "{label} {date} ({days} days ago)": "{label} {date} ({days} дн. назад)",

  // Review — the kind badge and the answer labels. The English label is the key
  // and what is sent to the server; only the display is translated. "Another
  // <type>" keeps its "<type>" placeholder so the caller can fill the target's
  // type after translating.
  "relation": "связь",
  "duplicate": "дубликат",
  "task": "задача",
  "node": "заметка",
  "archive": "архив",
  "Yes": "Да",
  "Another <type>": "Другой <type>",
  "Remove the link": "Убрать связь",
  "Keep both": "Оставить оба",
  "Merge": "Объединить",
  "Yes, keep": "Да, оставить",
  "Edit": "Изменить",
  "Delete": "Удалить",
  "Yes, it is this type": "Да, это этот тип",
  "Change type": "Сменить тип",
  "Archive": "Архивировать",
  "Keep": "Оставить",

  // Graph
  "{nodes} nodes · {edges} edges": "узлов: {nodes} · связей: {edges}",
  "{n}-hop": "шаг {n}",
  "⏸ pause": "⏸ пауза",
  "▶ resume": "▶ продолжить",
  "reset": "сброс",
  "Types · Genera": "Типы · Genera",
  "Relations · Vincula": "Связи · Vincula",
  "{n} active": "активных: {n}",
  "click to isolate": "клик — изолировать",
  "Focus · Inspector": "Фокус · Inspector",
  "degree": "степень",
  "out · in": "исх. · вх.",
  "open node →": "открыть узел →",
  "Click a locus to isolate its first-degree neighbourhood. Drag to fix in place. Double-click to open.":
    "Нажмите на locus, чтобы выделить его ближайшее окружение. Перетащите, чтобы закрепить на месте. Двойной клик открывает узел.",
  "drag · pin · dblclick · open": "перетащить · закрепить · двойной клик · открыть",
  "space · pause · esc · close": "пробел · пауза · esc · закрыть",

  // Setup & Settings
  "Setup": "Настройка",
  "save policy": "политика сохранения",
  "Automatic saving": "Автосохранение",
  "Let every type save straight through; the types below always ask first.":
    "Разрешить сохранение всех типов напрямую; типы ниже всегда спрашивают.",
  "Ask before saving these types": "Спрашивать перед сохранением этих типов",
  "ask before saving": "спрашивать перед сохранением",
  "Change": "Изменить",
  "save": "сохранить",
  "saved": "сохранено",
  "policy saved": "политика сохранена",
  "Updates": "Обновления",
  "Check for new versions once a day": "Проверять новые версии раз в день",
  "Install new versions automatically": "Устанавливать новые версии автоматически",
  "Installed version: {version}": "Установленная версия: {version}",
  "Loci {version} is installed. Restart your agent to use it.": "Loci {version} установлен. Перезапустите агента, чтобы им пользоваться.",
  "Loci {latest} is available (you have {installed}).": "Доступен Loci {latest} (у вас {installed}).",
  "To update, run this and restart your agent:": "Чтобы обновить, выполните и перезапустите агента:",
  "What changed": "Что изменилось",
  "The automatic install failed: {error}": "Автоматическая установка не удалась: {error}",
  "It installs once every Loci process has closed, including this web app.": "Установится после закрытия всех процессов Loci, включая это веб-приложение.",
  "To do it now, run this and restart your agent:": "Чтобы обновить сейчас, выполните и перезапустите агента:",
  "Vault location": "Расположение хранилища",
  "Old rules": "Старые правила",
  "Agent instructions": "Инструкции агента",
  "Daily summary": "Ежедневная сводка",
  "App permission": "Разрешение приложения",
  "done": "готово",
  "to do": "сделать",
  "Set up": "Настроить",
  "Test Loci": "Проверить Loci",
  "testing…": "проверка…",
  "Test passed": "Проверка пройдена",
  "Test failed": "Проверка не пройдена",
  "setting up…": "настройка…",
  "Vault path": "Путь к хранилищу",
  "Enter a vault path.": "Укажите путь к хранилищу.",
  "Absolute path, e.g. ~/loci/vault": "Абсолютный путь, например ~/loci/vault",
  "Changing the vault location does not move existing notes.":
    "Смена расположения хранилища не перемещает существующие заметки.",
  "New vault": "Новое хранилище",
  "Already a vault": "Уже хранилище",
  "Folder exists (not a vault)": "Папка существует (не хранилище)",
  "Remove this item": "Убрать этот пункт",
  "Vault is set": "Хранилище настроено",
  "Point Loci at a vault directory with set_vault_root.":
    "Укажите каталог хранилища через set_vault_root.",
  "Automatic saving is on": "Автосохранение включено",
  "Automatic saving is off": "Автосохранение выключено",
  "The `review_before_save` setting overrides this file and asks before saving every type.":
    "Настройка `review_before_save` переопределяет этот файл и спрашивает перед сохранением каждого типа.",
  "ask-first: {list}": "спрашивать сначала: {list}",
  "No rules block automatic saving.": "Нет правил, блокирующих автоматическое сохранение.",
  "Automatic saving is configured on the Settings page.":
    "Автосохранение настраивается на странице «Настройки».",
  "Save the agent-instructions text in this app's memory.":
    "Сохраните текст инструкций агента в памяти этого приложения.",
  "Create a scheduled task that says \"Read the Loci skill loci-daily and follow it\".":
    "Создайте запланированную задачу с текстом «Прочитайте навык Loci loci-daily и следуйте ему».",
  "Allow the write_vault tool in this app's permissions.":
    "Разрешите инструмент write_vault в настройках прав этого приложения.",
  "This folder already has files.": "В этой папке уже есть файлы.",
  "Set it up as a vault anyway?": "Всё равно настроить её как хранилище?",
  "Confirm": "Подтвердить",
  "No changes to save.": "Нет изменений для сохранения.",
  "removed type": "удалённый тип",
  "Dropped unknown ask-first type(s): {list}":
    "Отброшены неизвестные типы «спрашивать сначала»: {list}",
};

export const MESSAGES = { "ru-RU": ru };

// translate("{n} active", "ru-RU", { n: 3 }) -> "активных: 3"
export function translate(text, language, vars) {
  const table = MESSAGES[language];
  let out = (table && Object.prototype.hasOwnProperty.call(table, text)) ? table[text] : text;
  if (vars) {
    out = out.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m));
  }
  return out;
}
