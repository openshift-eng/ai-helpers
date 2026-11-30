---
description: Deep root-cause analysis and fix attempt for one on-prem networking OCPBUGS bug, written for publication on the bug
argument-hint: "<bug-directory>"
---

## Name
opnet-bug:triage

## Synopsis
```text
/opnet-bug:triage <bug-directory>
```

## Description

Runs a deep root-cause analysis of one OCPBUGS bug owned by the on-prem networking components (kubernetes-nmstate, on-prem DNS, host networking and load balancer, runtime-cfg, MCO platform-baremetal). The bug is read from a local directory prepared by `fetch_bug.py`, so the command needs no Jira credentials and writes nothing to Jira.

It produces `analysis.md` and `result.json` in the bug directory. Publishing them as a Jira comment is a separate, scripted step (`publish.py`).

## Implementation

Load the `opnet-bug:triage-bug` skill and follow it for the bug directory given as `$1`.

To prepare a bug directory by hand (Jira credentials required in the environment):

```bash
python3 plugins/opnet-bug/skills/triage-bug/scripts/fetch_bug.py OCPBUGS-12345 --out .work/opnet-bug/OCPBUGS-12345
```

## Return Value
- **Files**: `<bug-directory>/analysis.md` and `<bug-directory>/result.json`
- **Claude agent text**: a one-line outcome (`complete` or `waiting`) without quoting bug content

## Examples

1. **Analyse a fetched bug**:
   ```text
   /opnet-bug:triage .work/opnet-bug/OCPBUGS-12345
   ```

## Arguments:
- `$1`: Directory written by `fetch_bug.py` for one bug
