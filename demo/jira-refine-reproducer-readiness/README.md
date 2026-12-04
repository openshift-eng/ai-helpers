# Jira Refine Reproducer Readiness Demo

This demo shows the change delivered by PR #882 using a frozen Jira fixture. It
does not read or write a real Jira issue and it does not require a live cluster.

## Scenario

The synthetic issue reports intermittent pod-to-pod connectivity loss after a
worker restart. The report includes OpenShift `4.22`, but omits the exact build,
OVN-Kubernetes version, topology, network configuration, traffic test, and logs.

The expected result is:

- disposition: `NEEDS_INFO`
- reproducer readiness: `PARTIAL`
- request: concrete reproduction and diagnostic evidence

## Run the local contract demo

From the repository root:

```bash
demo/jira-refine-reproducer-readiness/run-demo.sh
```

This validates the Jira fixture and the expected readiness contract, then prints
the pre-merge and post-merge examples for OCPBUGS-141928. The examples are
stored in:

- `OCPBUGS-141928-before.txt`
- `OCPBUGS-141928-after.txt`

## Run the full LLM evaluation

If Agent Eval Harness is installed and authenticated, run:

```text
/eval-run --config plugins/openshift-developer/evals/eval-jira-refine.yaml --model gpt-6.1-sol --effort high
```

The evaluation uses the local Jira MCP stub. It writes results under the eval
output directory and must not contact a real Jira host.

The repository now registers this evaluation in the root `evals.yaml`, so PR
changes to the Jira refine skill or its cases will select this eval in CI.

To use the locally installed harness through Claude Code, set its checkout and
run:

```bash
export AGENT_EVAL_HARNESS=/path/to/agent-eval-harness
demo/jira-refine-reproducer-readiness/run-llm-eval.sh
```

## What this demo proves

The post-merge result preserves the existing Jira disposition while adding:

- readiness status and confidence
- confirmed reproduction facts
- missing evidence
- safe diagnostics
- open questions for the reporter or engineer

## Jira solve handoff

The local `jira-solve` skill now supports an explicit read-only triage preflight:

```text
/openshift-developer:jira-solve OCPBUGS-141928 --triage --ci
```

The preflight runs `jira-refine --dry-run`. A `NEEDS_INFO`,
`NEED_HUMAN_ANALYSIS`, or `CLOSE` result stops before implementation. Only a
`SOLVE` result continues to the implementation chain, carrying the readiness
evidence into the solve contract.

Live Kind or HCP execution is a follow-up enhancement, not part of this demo.
