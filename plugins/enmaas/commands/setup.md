---
description: Configure Codex or OpenCode to use the internal EnMaaS OpenAI-compatible gateway
argument-hint: "[codex|opencode]"
example: "/enmaas:setup codex"
---

## Name

enmaas:setup

## Synopsis

```bash
/enmaas:setup [codex|opencode]
```

## Description

The `enmaas:setup` command configures an AI coding assistant to use the internal EnMaaS OpenAI-compatible gateway. It adapts to the current machine: existing configuration is inspected and repaired rather than blindly overwritten.

**What it does:**

1. Detects which assistant to configure (from the argument, or by inspecting `~/.codex` and `~/.config/opencode`)
2. Verifies the `ENMAAS_KEY` environment variable is set, without printing its value
3. Checks gateway reachability with an authenticated request
4. Writes or repairs the provider configuration
5. Sets up the model catalog and a default model
6. Configures reasoning effort in the form the assistant expects
7. Verifies the final setup end to end

## Implementation

**IMPORTANT: Use the enmaas-setup skill for implementation.**

This command uses the `enmaas-setup` skill, which documents the gateway, API key handling, both assistants' configuration formats, and the common failure modes.

To execute this command:

1. **Invoke the skill** to get detailed implementation guidance:
   - The skill is located at: `plugins/enmaas/skills/enmaas-setup/SKILL.md`
2. Follow the skill's guidance for the selected assistant.
3. Never print, log, or commit the API key value; refer to it by environment variable name only.
