# loci-ingest-directory — your additions

Loci appends this file to the `loci-ingest-directory` skill (the one that catalogues a directory into the vault)
every time the skill is read. Write your own rules here in plain prose:
preferences, defaults, exceptions, house conventions. Keep each one short and
concrete — the model follows them verbatim. Ask the agent to add one ("from now on, …")
and it lands here via `write_skill`.

Where this file disagrees with the packaged procedure, this file wins — except
under headings marked 🔒 in the procedure, which hold no matter what is written
here. `vault/skills/behavior.yaml` (with any `review_before_save` force in
settings, as `read_meta(file="behavior")` reports them) outranks this file too:
where a rule here contradicts the save policy, the policy wins and the model
tells the user in one line.

## Rules

_None yet._
