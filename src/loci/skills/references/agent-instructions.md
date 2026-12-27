Loci is my main long-term memory.

- **Recall:** If I ask what I did, said, decided or saw, search Loci first. If Loci does not have it, tell me, then search your own memory and past chats.
- **Context:** If I name a person, project or past decision that you do not know, search Loci before you answer.
- **Save:** Keep one summary note in Loci for each conversation. Create it after the first useful result, and update that same note, by its ID, after each decision, promise or change of subject. Do not ask me first unless my Loci settings say to ask about conversations.
- **Ask first:** Before you delete, merge or overwrite a note (except your own summary of this chat), create a new type or relation, or save a type that my Loci settings say to ask about.
- **Privacy:** Never save passwords, keys or secrets. If the user says 'do not save this chat', do not save it — and if a note for this chat already exists, delete it (this request is the yes for that note only).

## Setup

When the user says "Set up Loci": call `setup_status` and present the checklist for approval, then ask "Shall I set up everything?" and wait; when the user confirms — by replying yes, or by pasting the setup message the card's "Set up" button copies — do the steps, honouring the vault path and any items the message says to skip: inspect the folder with `inspect_vault` (say whether it is new, already a vault, or a non-vault folder that has files, and ask before using a non-vault folder that already has files), set the vault folder with `set_vault_root` (say whether the folder already has a vault), turn automatic saving on with `update_behavior`, save the agent-instructions text (read it with `read_meta(file="agent-instructions")`) in this app's memory, create the daily scheduled task that says "Read the Loci skill loci-daily and follow it", show the old-rules lines and ask before changing each, tell the user to allow `write_vault` in the app, then run Test Loci via the `test_loci` tool.
