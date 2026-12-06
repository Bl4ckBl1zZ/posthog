# RestoreCord PostHog fork

This fork tracks [PostHog/posthog](https://github.com/PostHog/posthog) and adds a small set
of changes for running PostHog self-hosted.

## What this fork changes

- **Opt-in multi-organization mode.** Setting `MULTI_ORG_ENABLED=true` lets a self-hosted
  instance create and manage multiple organizations without consulting the instance
  license. The organization switcher trusts the preflight permission and opens the
  creation dialog directly.
- **Multiple projects for every self-hosted organization.** Admins and owners can create projects without a billing entitlement. See [self-hosted projects](docs/self-hosted-projects.md).
- **Replay Vision on self-hosted.** An Anthropic scanner provider, and feature flags
  evaluated locally instead of against PostHog Cloud. Upstream refuses Replay Vision on
  self-hosted installs because its Gemini path needs the AI gateway. Setting
  `REPLAY_VISION_PROVIDER=anthropic` (with `ANTHROPIC_API_KEY`) opens the API and the UI again,
  and scans read frames sampled from the rendered video instead. Without a billing service,
  every organization has zero scan credits until `REPLAY_VISION_MONTHLY_CREDIT_QUOTA` sets a
  monthly allowance.
- **Retention settings on self-hosted.** Team and project retention overrides stay
  editable when the instance is not running on Cloud.
- **A low-memory ClickHouse profile** for small self-hosted deployments.
- **Container images** published to `ghcr.io/bl4ckbl1zz/posthog`. CI builds only the
  `Dockerfile.multi-org` image. `Dockerfile.replay-overlay` and
  `Dockerfile.recording-rasterizer` images are built by hand.
  The multi-org image builds on every push to `master`, upstream syncs included, and is
  tagged `multi-org-<commit sha>` and `multi-org-latest`. Its base is the
  `posthog/posthog:<sha>` image of the newest upstream commit that this fork contains.
  After a master build passes its boot check, the workflow calls the Dokploy deploy webhook
  stored in the `DOKPLOY_DEPLOY_WEBHOOK` secret. The Dokploy compose pulls `multi-org-latest`
  with `pull_policy: always`, so every master build is deployed. To hold a deploy, pin those
  services to a `multi-org-<sha>` tag in Dokploy.
  ClickHouse loads its user-defined functions from files on the host, so the image also
  carries `docker/clickhouse/user_defined_function.xml` next to `posthog/user_scripts`. A
  one-shot `posthog-files-sync` service in the compose copies both onto the host before
  `web` runs migrations. The workflow then waits for `/_health` (the `POSTHOG_HEALTH_URL`
  secret) and fails if PostHog is not healthy within 50 minutes.

Only the MIT-licensed core organization permission, preflight, and organization creation
UI paths are changed. The separate license in `ee/LICENSE` still governs any enterprise
code included in or used by the upstream base image, including production use.

## Staying current with upstream

Syncing is manual. An automated sync would need a personal access token stored as a repository
secret: every upstream merge changes files under `.github/workflows/`, and GitHub refuses to
let the built-in `GITHUB_TOKEN` push those.

To sync, from a clone with an `upstream` remote pointing at `PostHog/posthog`:

```bash
git fetch upstream master
git checkout -b sync/upstream origin/master
git merge --no-ff --no-commit upstream/master
python3 bin/fork-sync-resolve.py   # resolves conflicts in the paths the policy owns
python3 bin/fork-ci-normalize.py   # re-applies the CI policy below
git add -A && git commit -m "chore(sync): merge upstream PostHog through <sha>"
python3 bin/fork-ci-normalize.py --check
```

Then push the branch, open a PR against `master`, and merge it with a merge commit. Pushing
needs a GitHub login with `workflow` scope.

The merge must be a real merge commit, not a squash. Squashing would drop the link to the
upstream parent, so every later sync would try to replay thousands of commits it already
has.

If `fork-sync-resolve.py` reports conflicts outside the paths the policy owns, resolve them
by hand before committing.

## CI policy

Upstream's CI targets Depot and a self-hosted runner pool this fork does not have, and it
keeps adding jobs that reference them. So the fork's CI overrides are generated rather than
hand-maintained:

- `.github/fork-ci-policy.yml` declares the runner mapping, the action replacements, which
  workflows keep their upstream triggers, and which fork changes must never disappear.
- `bin/fork-ci-normalize.py` applies that policy to `.github/workflows/` and
  `.github/actions/`.
- `bin/fork-sync-resolve.py` resolves the merge conflicts the policy covers. Under
  `.github/` upstream always wins, because the normalizer re-applies the fork's overrides
  straight afterwards.

Everything runs on GitHub-hosted standard runners, which are free and unlimited on a public
repository.

PostHog's full CI is around 190 jobs sized for a paid fleet. Running all of it on free
runners would queue for hours and never go green, which would block the sync from merging.
So only two workflows run on their own: `build-multi-org-image.yml`, which publishes the
image the deployment pulls, and `fork-ci-guard.yml`. Every other workflow keeps only
`workflow_dispatch` and can still be run by hand from the Actions tab.

To bring a workflow back into the automatic set, add its filename to `enabled_workflows` in
`.github/fork-ci-policy.yml` and run:

```bash
bin/fork-ci-normalize.py
```

`.github/workflows/fork-ci-guard.yml` runs `bin/fork-ci-normalize.py --check` on every PR,
so a change that reintroduces an unavailable runner or drops a tracked fork change fails
before it lands.
