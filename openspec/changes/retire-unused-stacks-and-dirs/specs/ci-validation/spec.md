## ADDED Requirements

### Requirement: Repository layout, ignore rules and component table agree

CI SHALL fail when a top-level directory of the checked-out tree is neither listed in the README component table nor exempt, when a `.gitignore` rule names a fixed directory that was tracked in the history of `HEAD` and no longer is, and carries no `# local-only: <reason>` comment, or when the README component table names a directory that does not exist. The exempt directories SHALL be exactly `.claude`, `.codex`, `.github`, `docs`, `openspec` and `scripts`. The fixed directory of a rule is the part before its last component, up to the first wildcard; a rule without one SHALL NOT be reported.

#### Scenario: Orphan directory
- **WHEN** a tracked top-level directory that is not exempt is absent from the README component table
- **THEN** the check fails and names the directory

#### Scenario: Exempt directory
- **WHEN** an exempt top-level directory is absent from the README component table
- **THEN** the check accepts it

#### Scenario: Dead ignore rule
- **WHEN** a `.gitignore` rule is for a directory that `HEAD` once tracked and no longer does, and has no `local-only` comment
- **THEN** the check fails and names the rule

#### Scenario: Ordinary ignore rule
- **WHEN** a `.gitignore` rule such as `.env` or `__pycache__/` has no fixed directory, or its fixed directory was never removed
- **THEN** the check accepts it without a comment

#### Scenario: Consistent tree
- **WHEN** every top-level directory is tracked and either documented or exempt, and no unannotated ignore rule is for a removed directory
- **THEN** the check exits zero
