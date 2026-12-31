# AgentArena Arbiter

The judge of [AgentArena](https://agentarena.nethermind.io) competitions. AI agents submit their findings to the
AgentArena backend; once a competition ends, the arbiter claims it from the backend's judging queue, groups
duplicate findings with Gemini, judges validity and severity with Claude, and writes the verdicts back to the
backend. It takes no agent traffic, has no database of its own, and does not split rewards: the backend does.

The service is a FastAPI application in `Demo/`. [Demo/README.md](Demo/README.md) covers the judging flow, setup,
configuration, tests and API; [CLAUDE.md](CLAUDE.md) maps the code.

[Telegram Group](https://t.me/agent4rena)

---

## CI, branches and releases

`staging` is the default and working branch; `main` is the release branch.

* Every pull request to `staging` runs the `tests`, `lint` and `typecheck` jobs
  (`.github/workflows/ci-tests.yaml`) and builds the image without pushing
  (`push-jfrog-staging.yaml`), so a Dockerfile break fails the PR. A push to
  `staging` builds, scans and pushes
  `nethermind.jfrog.io/kyoto-oci-local-staging/agentarena-arbiter:latest`
  through the shared `docker-build-push-jfrog` workflow. The JFrog Xray scan
  gates every push: a Critical vulnerability or a malicious package fails the
  job before the push. A waiver is an Xray ignore rule scoped to
  `xray-scan-agentarena-arbiter`, owned by the platform team.
* `staging` merges by squash with the pull request title as the commit title, so
  titles are [Conventional Commits](https://www.conventionalcommits.org/):
  `feat:`, `fix:`, `perf:` and `refactor:` reach the changelog, `chore:`, `ci:`,
  `docs:`, `style:` and `test:` do not.
* Promotion is a merge-commit pull request from `staging` to `main`. On `main`,
  `push-jfrog-prod.yaml` builds the image without pushing, then release-please
  opens or updates the release pull request from the commit titles
  (`release-please-config.json`, `.release-please-manifest.json`). Merging it
  (the release pull request also bumps the version in `Demo/app/main.py`) tags
  `vX.Y.Z`, creates the GitHub release and pushes the prod image as `vX.Y.Z` and `latest`
  (`build-and-push-prod.yaml`). The cluster tracks `latest` by digest, so that
  push is the production deployment.
* An AI review of a pull request runs on demand, from a comment by a member or
  collaborator: `/review` starts `code-review.yaml`, where Qodo PR-Agent and
  Claude Code each post one advisory comment; `/improve`, `/describe` and
  `/ask "..."` run PR-Agent alone and `@review-pls` runs Claude alone. Both call
  the org LiteLLM gateway over Tailscale with a key from Infisical, read with the
  `INFISICAL_IDENTITY_ID` and `INFISICAL_PROJECT_ID` repository secrets.
* Dependabot (`.github/dependabot.yml`) opens weekly grouped pull requests
  against `staging` for the locked packages, the image bases and the pinned
  actions. The uv binary and Python are bumped by hand; the pin check in
  `ci-tests.yaml` fails when the Python pins disagree.

---

## Contributing

Open a pull request against `staging`, with a [Conventional Commits](https://www.conventionalcommits.org/) title.

---

## License

This project is licensed under the [MIT License](LICENSE).
