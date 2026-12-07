# LDP Releaser

A small web page that runs on your machine and drives a release from start
to finish: it builds the backend (Asah) in Jenkins, creates and moves the
Jira tickets, opens the Helm charts pull requests, waits for them to be
merged, asks you to confirm the rollout, builds and deploys the frontend
(Faro), tags the released commits in GitHub and closes the tickets.

Everything specific to a team (Jenkins, Jira, repositories, environments)
comes from settings files that are **not** part of this repository.

## Requirements

- Python 3.11 or newer (only the standard library is used)
- git 2.25 or newer
- [GitHub CLI](https://cli.github.com/) logged in with `gh auth login`, with
  push access to the charts repository and the repositories you tag
- An SSH key or credential helper that lets `git push` to the charts repository
- A local clone of the charts repository
- The gcloud CLI with your own `gcloud auth login`, if the team file lists
  gcloud configurations

## Getting started

```sh
git clone <this repository> ldp-releaser
cd ldp-releaser
git config core.hooksPath hooks   # enables the leak check before each commit
./ldp-releaser
```

The first start asks for:

1. **The team settings file** (`ldp-releaser.team.toml`). Get it from your
   team; it is shared privately (for example through 1Password). Give its
   path, or press Enter to fetch it with the 1Password CLI (`op`) if you have
   it installed.
2. **Your own settings**, each checked on the spot:
   - your Jenkins user ID and API token
   - your Atlassian account email and API token
   - the path to your clone of the charts repository
   - the port for the page (default 8766)

If the team file lists gcloud configurations, the setup also creates the
missing ones with your own gcloud login (run `gcloud auth login` first).
Configurations you already have are never changed, and your active
configuration stays active.

Then open `http://127.0.0.1:<port>`. Later starts go straight to the page.
Run `./ldp-releaser --setup` to replace the team file or change your
credentials, for example after a token rotation.

Started with nobody to answer (stdin at `/dev/null`, as the Claude Code skill
and dashboards start it), LDP Releaser never waits for an answer. While a
setting is missing, or Jenkins or Jira rejects a saved token, it serves a
setup page at the same address instead of the releaser. The page asks only
for what needs attention (the team file first), checks each answer as the
terminal setup does, saves it and restarts. Piped answers still go to the
terminal setup.

Both files are saved in `~/.config/ldp-releaser/` and are readable only by
you. They contain secrets: never share your personal file, and never commit
either of them.

### Claude Code skill

The `skill/` folder is a Claude Code skill that starts the server when it is
not running and opens the page, so you can ask Claude to "open the
releaser" (or run `/ldp-releaser`). Link it once from your checkout:

```sh
ln -s "$PWD/skill" ~/.claude/skills/ldp-releaser
```

The server it starts keeps running after the Claude session ends; its log is
`~/.local/state/ldp-releaser/server.log`. When settings are missing, the page
it opens is the setup page.

## Settings

| File | Who writes it | Contents |
|---|---|---|
| `ldp-releaser.team.toml` | the team owner, shared privately | Jenkins, Jira and Argo CD URLs, job and parameter names, repositories, values files per environment, Jira workflow, Slack webhook |
| `config.toml` | the first-run setup, one per person | Jenkins user and token, Jira email and token, charts clone path, port, the 1Password item of the team file |

See [`team.example.toml`](team.example.toml) and
[`config.example.toml`](config.example.toml) for every setting, with
placeholder values.

### Updating the team settings

Whoever owns the team file edits their local copy, then replaces the shared
one. With the 1Password CLI:

```sh
op document edit "<item>" ~/.config/ldp-releaser/ldp-releaser.team.toml --vault "<vault>"
```

LDP Releaser never checks 1Password while your copy works. When a newer
version of LDP Releaser needs a setting your copy does not have:

- Started from a terminal, it lists the missing settings and asks for an
  updated file, as the first setup does.
- Started without one (for example by the Claude Code skill), it shows the
  setup page instead of the releaser, listing the missing settings, with
  **Sync from 1Password**. That fetches the team file (from the item you
  fetched it from during setup, or one you enter), checks that it has them,
  saves it and restarts; unfinished runs resume as after any restart. You can
  also give the path to a file on this machine. If the file in 1Password
  lacks them too, nothing changes and the page says so: the owner adds them
  to the shared file first.

To get other changes to the shared file, run `./ldp-releaser --setup`, answer
yes to replacing the team settings, and fetch it again.

Personal settings can also come from environment variables, which take
precedence over the file: `LDP_JENKINS_USER`, `LDP_JENKINS_TOKEN`,
`LDP_JIRA_EMAIL`, `LDP_JIRA_TOKEN` (`JIRA_API_USER` and `JIRA_API_TOKEN` are
used as a fallback), `LDP_CHARTS_CHECKOUT`, `LDP_ASAH_CHECKOUT`, `LDP_PORT` and
`LDP_SLACK_WEBHOOK_URL`.

## What a run does

The **Release** tab runs Asah and Faro together, with one environment picker
for everything: Asah is released, the Composer DAGs are uploaded and the
Dataflow templates deployed (if ticked), and Faro is built and deployed to the same environments, one environment
after the other for Faro. The **Asah** tab only runs
the Asah part (build, tickets, charts pull requests, rollout, optional
Composer DAGs and Dataflow templates, tag), and the **Faro** tab only builds, deploys and tags
Faro. Each tab shows its own latest run; earlier runs are in **History**.

Each section of the form is optional; leave it empty to skip those steps.

A release runs as a tree, so it is not slower than its slowest branch:

- **Shared**: the Asah build first. Once it is done, the charts (Jira
  tickets, the pull requests to develop and production, their merges) and
  the Faro builds (one per build target, side by side) run at the same time.
- **One branch per environment**: its rollout is confirmed on its own (by
  Argo CD or by hand), then its Composer DAGs, its Dataflow templates and its
  Faro deploy follow, without waiting for the other environments. STG's
  rollout needs only the develop merge; INT's and PRD's need the production
  merge. A Faro deploy also waits for its build. The Composer and Dataflow
  steps switch the machine's active gcloud configuration, so they take turns
  across branches.
- **After every environment**: the GitHub tags and closing the tickets.

When a step fails, nothing new starts and the steps waiting for a person
(a rollout or a merge) stop; Jenkins builds already running finish. Runs
started before this layout keep running their steps one after the other.

A cancelled or failed release can be **resumed** (button on the run, or
`POST /api/v1/runs/{id}/resume`): the step that ended it and the steps that
never ran start again, and every step that succeeded is kept. A run cancelled
during the Faro deploy deploys the image its build already pushed, without
building again. A Jira or GitHub step that stopped part way runs again from
its start, so the page asks you to check what it already did.

The numbered steps below describe what each step does.

1. **Asah build**: runs the build job for the branch and reads the image tag
   suffix and the built commit from its log. When a successful build of the
   job already built the branch's current head (in this run, an earlier one
   or by hand), it is reused instead, so every environment gets the same
   images; **Build again even if the branch has not changed** turns that off.
2. **Jira tickets**: creates a Task and a Technical Task (or reuses open
   ones, see below) and moves them to In Progress.
3. **Charts pull request**: sets the tag suffix in each selected
   environment's values file, opens a pull request to the develop branch,
   calls the Slack workflow and waits for the merge. With `[charts.merge]`
   in the team file, the tool merges it itself once it is approved and the
   listed checks passed; a failed check stops it from merging.
4. **Production pull request** (only for environments listed in
   `charts.production.environments`): cherry-picks the merged commit onto
   the production branch, opens a pull request and waits for the merge.
5. **Rollout confirmation**: links to the Argo CD instance of each
   environment. Environments with an Argo CD token in the team file are
   checked automatically: the charts merge must be part of what Argo CD
   synced, the sync hooks (such as the database upgrade job) must have
   succeeded, every image must carry the new suffix, and the applications
   must be Synced and Healthy. A failed hook or sync fails the step; a newer
   release that replaced this one counts as done, with a warning. The other
   environments wait for **Confirm rollout**, which also works as an
   override.
6. **Composer DAGs** (optional, when the team file has the Composer setup):
   uploads the DAGs of the released Asah commit to the gcloud configurations
   of the released environments, all of an environment's configurations at
   once and each log line marked with its configuration, checking the gcloud
   login first (see below).
7. **Dataflow templates** (optional, when the team file has the Dataflow
   setup): builds the released Asah commit and deploys the ticked templates
   to the same configurations, with the release's tag suffix as the
   version (see below).
8. **Faro build and deploy**: builds the branch once per configured build
   target and deploys the image it pushed to each environment of that target
   (INT and PRD share the `prd` build). A build of the branch's current head
   for the same target is reused, as for Asah. STG keeps its own build: the
   Faro frontend has the environment built in.
9. **GitHub tags** (PRD releases only): tags the exact commits that were
   built.
10. **Closing the tickets**: automatic for PRD releases; otherwise the page
    asks whether to close them or keep them open.

If open release tickets exist when you start a run (for example from a
release that did not finish), the form asks whether to reuse them or to
create new ones and close the old ones as discarded. Tickets of the whole
team are offered, with their assignee.

A failed Jenkins build shows **Show failure**: it reads the build log and
lists the pipeline step that failed and the error lines. When an image scan
(twistcli) blocked the build, it also lists the vulnerabilities that were
not in the job's last successful build, which are usually the ones that
started failing it, even when the code did not change.

For a failed Asah build, it also plans the fixes: raise the vulnerable
library to the closest fixed version, and exclude annotation processors that
bundle a copy of it. **Apply fixes** creates a subtask under the open release
Task (or a new Task), commits each fix on its own in a temporary worktree, and
opens a pull request from your fork to `asah.main_branch` and to the
released branch. Anything it cannot fix is listed in the pull request for a
person to handle. The subtask gets the `jira.fix_security_level` security
level, and only once Jira confirms it does its title name the
vulnerabilities; the commits and pull requests never do. The button needs
`asah.dependency_file`, `asah.main_branch` and `jira.fix_security_level` in
the team file.

Runs are saved in `~/.local/share/ldp-releaser/runs/`. If the server stops,
the next start resumes unfinished runs: Jenkins builds are re-attached and
waits for merges, the rollout or a decision start again. A run that stopped
while changing Jira, git or GitHub is marked as failed instead, so nothing
is done twice; start a new run and reuse its tickets.

## Composer DAGs

If the team file has the Composer setup (`asah.composer_directory`,
`asah.composer_script` and `gcloud.environments`), the **Composer** tab
uploads the DAGs of an Asah branch, tag or commit to the Composer
environments of the chosen release environments. It is separate from
releases and only runs when you start it.

1. It checks that your gcloud login still works. If it has expired, the
   page shows **Log in to gcloud**: it starts `gcloud auth login`, which
   opens the sign-in page in your browser (or shows the link and asks for
   the verification code), and the upload continues once you are signed in.
2. It fetches that version from the team's Asah repository into a temporary
   worktree of your Asah clone, so your own branch and changes are untouched.
3. For every gcloud configuration of the chosen environments at the same
   time (PRD's ac1 to ac5 upload together), it runs the upload script with
   `LCP_PROJECT_ID`, `PROJECT_ID` and `REGION` taken from the team file, and
   that configuration as `CLOUDSDK_ACTIVE_CONFIG_NAME`, never from your
   active gcloud configuration. If the login expires during an upload, it
   waits for a new login and uploads again.

## Dataflow

If the team file has the Dataflow setup (`[dataflow]` and
`gcloud.environments`), the **Dataflow** tab deploys the Flex Templates of
an Asah branch, tag or commit to the chosen environments. Tick the templates
whose pipelines changed.

1. It checks the gcloud login and fetches the version into a temporary
   worktree, as the Composer tab does.
2. It builds the pipelines once (`dataflow.build_command`). The build may
   need credentials for private Maven repositories in your environment.
3. For each gcloud configuration of the chosen environments, it publishes
   each template with the version's tag suffix (commit date and short
   hash, as in the Asah images), so the template images match the release.
4. For the streaming template (`dataflow.streaming_template`), it then
   updates each running job of that configuration in place and waits until
   the new job runs. A job that is not running is never started.
5. Dataflow refuses an update when the pipeline changed too much. The old
   job keeps running then, and the step waits with **Drain and relaunch**:
   it drains the old job, which stops the ingestion for a few minutes, and
   launches it again from the new template. Cancel the run to keep the old
   job instead.

Batch templates need nothing more: their next run uses the new template.

The page has a setup panel that checks Jenkins, Jira, GitHub, the charts
clone, git, Python and Slack, and keeps **Run** disabled while something
required is broken.

## API

Other tools, such as a dashboard, get everything the page shows and does
under `/api/v1`: runs and their steps, what waits for a person, the setup
checks, the forms' options, and the actions (start a release, a Composer or
Dataflow run, confirm a rollout, close or keep the tickets, drain and
relaunch, explain a failure, apply fixes, log in to gcloud).
`GET /api/v1/openapi.json` describes every call.

Each call needs the token that the first start writes to
`~/.config/ldp-releaser/api-token` (readable only by you):

```sh
curl -H "Authorization: Bearer $(cat ~/.config/ldp-releaser/api-token)" \
  http://127.0.0.1:8766/api/v1/attention
```

- `GET /api/v1/status` gives counts for a dashboard tile and the latest run
  of each kind.
- `GET /api/v1/attention` lists what waits for a person (a rollout to
  confirm, tickets to close, a Dataflow job to relaunch, a gcloud login),
  each with the calls that answer it.
- `GET /api/v1/runs` lists runs without their logs; filter with `kind`,
  `status` and `limit`. `GET /api/v1/runs/<id>` has the logs, and every run
  lists its `actions`.
- While LDP Releaser waits for its settings (see Getting started), every call
  answers 503 with the reasons in `problems`, except the setup calls:
  `GET /api/v1/setup` lists the team file's problems and each personal
  setting (whether it is set, and what is wrong with it), `POST
  /api/v1/setup` with `{"values": {"jira.token": "..."}}` checks the values
  as the terminal setup does, saves them and restarts, and `POST
  /api/v1/setup/team` saves the team file from 1Password (`item`, `vault`)
  or a `path`. The token file exists before the setup page starts, so a
  dashboard can start LDP Releaser and set it up without a terminal.

The actions skip the page's confirmation dialogs, so a dashboard should ask
before calling them. The API only answers on `127.0.0.1`, like the page. A
browser page served from another origin also needs that origin in your
personal settings:

```toml
[api]
allowed_origins = ["http://localhost:5173"]
```

Delete the token file and restart to get a new token.

## Security

- The page only answers on `127.0.0.1` and rejects requests from other sites.
  The API needs its token, and only the origins you list may call it from a
  browser.
- Settings files are created with `600` permissions.
- `scripts/check_leaks.py` (run by the pre-commit hook and the tests) fails
  when a file contains a token, a Slack webhook, an internal host name or any
  value from your local settings files. This repository is public: keep it
  free of anything that identifies internal systems.

## Development

```sh
python3 -m unittest discover -s tests -t .
```

The tests run the real app against in-process fakes of Jenkins, Jira and
Slack, a fake `gh` and a throwaway charts repository, so they never touch
real systems.
