# OPNET Bug Plugin

Deep AI triage of untriaged OCPBUGS bugs for the OpenShift on-prem networking components: kubernetes-nmstate, on-prem DNS, host networking and load balancer, runtime-cfg, and MCO platform-baremetal.

For each bug it produces a root-cause analysis, says where the fix belongs, attempts the fix when it is contained, and suggests an owner. Unlike `node-bug:triage`, which classifies and routes a whole queue in one pass, this plugin runs one deep analysis per bug (root cause, fix attempt, owner) and publishes it on the bug. The analysis is published as a Jira comment, public by default (`comment_visibility` in `team.json`); it can instead be restricted to a group such as Red Hat employees. The plugin never assigns, transitions or closes a bug and never opens a pull request.

## Installation

```bash
/plugin install opnet-bug@ai-helpers
```

The scripts import the Jira authentication helper from the `ci` plugin (`plugins/ci/scripts/jira_auth.py`), so they must run from a checkout of this repository.

## Command

### `/opnet-bug:triage <bug-directory>`

Analyse one bug that `fetch_bug.py` downloaded into a directory. Writes `analysis.md` and `result.json` there. Needs no Jira credentials.

## How a run fits together

The analysis reads bug text that anyone can write, so the agent is kept away from Jira. Scripts do everything that touches it:

| Step | Script | Jira access |
|---|---|---|
| List bugs to triage | `skills/triage-bug/scripts/triage_queue.py` | read |
| Download one bug | `skills/triage-bug/scripts/fetch_bug.py` | read |
| Analyse | `/opnet-bug:triage` | none |
| Post the comment, add the label | `skills/triage-bug/scripts/publish.py` | write |

```bash
S=plugins/opnet-bug/skills/triage-bug/scripts
python3 $S/triage_queue.py --out inventory.json
python3 $S/fetch_bug.py OCPBUGS-12345 --out .work/opnet-bug/OCPBUGS-12345
# /opnet-bug:triage .work/opnet-bug/OCPBUGS-12345
python3 $S/publish.py OCPBUGS-12345 --fingerprint <from inventory.json> \
  --result .work/opnet-bug/OCPBUGS-12345/result.json \
  --analysis .work/opnet-bug/OCPBUGS-12345/analysis.md
```

`publish.py` posts the comment. In restricted mode it sets the visibility to the configured group, reads the comment back, and deletes it and exits with code 3 if the restriction is not confirmed. In public mode, `fetch_bug.py` leaves restricted comments out of the bug copy, so the public analysis cannot quote them. A bug with a complete analysis gets the `opnet-ai-triaged` label. A bug whose analysis is waiting for data gets no label and is skipped by later runs until a human adds something to it.

## Configuration

`skills/triage-bug/team.json`:

| Key | Meaning |
|---|---|
| `base_jql` | The team's untriaged-bugs filter |
| `issue_types` | Issue types the bot handles (default `Bug`) |
| `components` | Components the bot may write to, each with the repositories to analyse |
| `done_label` | Label added after a complete analysis |
| `comment_visibility` | `public` (shipped default) or `restricted` |
| `visibility_group`, `visibility_group_id` | Group the comment is restricted to in `restricted` mode |
| `people` | GitHub login to `{"jira_account_id": "..."}`; only people listed here are mentioned, others are named in plain text |

## Prerequisites

- Jira credentials in the environment, as for the `ci` plugin: `JIRA_CLIENT_ID`, `JIRA_CLIENT_SECRET` and `JIRA_CLOUD_ID`, or `JIRA_USERNAME` and `JIRA_API_TOKEN`. The account needs to browse the bugs, add comments, delete its own comments (or all comments; used to remove a comment whose restriction cannot be confirmed), edit labels, and, in `restricted` mode, be a member of the visibility group.
- Python 3.9+, `git`
- No GitHub credentials are needed. `scripts/find_prs.py` searches pull requests through GitHub's public, unauthenticated search (about ten searches a minute); it uses `GH_TOKEN` if one happens to be set.
