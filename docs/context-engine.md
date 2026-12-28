# Repository context engine

`sable/context` builds a bounded, deterministic repository view before the
agent's first reasoning turn. It reports the workspace profile, languages and
frameworks, package manifests, major directories, entry points, tests, Git
state, recent files/commits, a compact repository map, Python symbols, imports,
and likely test relationships.

The scanner excludes `.git`, `.sable`, virtual environments, build/cache
directories, protected credential paths, and symlinks that escape the workspace.
Python AST parsing is best-effort: syntax-invalid files are reported as context
errors rather than crashing the task. Selection is deterministic and bounded by
character budget, with filename/symbol/Git/recent matches first and bounded
import/test expansion afterward.

The read-only tools `repo_map`, `list_symbols`, `find_symbol`,
`find_references`, `read_symbol`, `find_tests_for_file`, and `recent_changes`
are available to the agent. A cached context snapshot invalidates when relevant
file metadata, the working directory, or Git HEAD changes.

## Request intent and coverage

Selection first classifies the request deterministically
(`sable/context/intent.py`):

- `no_files` ("without reading any files", "don't read files") seeds
  nothing and instructs the model not to use file-reading tools.
  Negation wins over every other intent.
- `enumeration` ("for each of the 6 CSV files") and `broad`
  ("audit the full project", "review the whole codebase", "read every
  file") seed **every** file in a small workspace (at most 20 files),
  including data files. CSV/TSV files carry a bounded summary (header,
  data-row count, sample/last rows). In larger workspaces selection
  stays scored/bounded and the selection is flagged
  `coverage_partial`, with the prompt stating coverage is partial.
- `normal` requests keep keyword/symbol/Git scoring. Narrow targets
  ("audit the auth module") stay normal.

Data and text suffixes (`.csv`, `.tsv`, `.txt`, `.json`, `.md`, …) are
content-searchable within the existing byte caps.

After a task, the orchestrator records runtime-tracked `coverage` on
the result: seeded files, files actually read via successful read
tools, their union, unread files, and a `claim_mismatch` flag when the
reply claims full coverage the runtime cannot corroborate. Frontends
render coverage from that structured field (see `docs/ui-protocol.md`).
