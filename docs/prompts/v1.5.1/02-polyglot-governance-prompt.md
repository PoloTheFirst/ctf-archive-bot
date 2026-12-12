### Layer 3 — Auto-Formatters Own Layout (Never Lint Whitespace)
- Keep formatting rules out of ESLint and Clippy. Delegate layout strictly to native formatters (`rustfmt`, `prettier` if present, `ruff format`, `taplo`, `shfmt`) verified in check-only mode in CI.
