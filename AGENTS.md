# Development

- Fetch `origin/main` at the start of each task and create a branch from it.
- Run `python3.12 ci/check.py` before pushing. Open a pull request targeting
  `main` and include the check results in its description.
- Use GitHub pull requests for review and discussion. Run additional agent
  reviews only when the user requests them.
- Do not push directly to `main` or merge pull requests as an agent. After
  pushing, confirm that the `Python 3.12` check has started for the latest
  pull request commit and share the run link.
- Write project documentation, configuration comments, and pull request titles
  and descriptions in English.
- The server deploys the current `main` commit only when `ci-verified` points
  to it. Install changes to the deployment units and updater separately using
  the instructions in [OPERATIONS.md](OPERATIONS.md).
