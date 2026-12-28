# EnMaaS Plugin

Onboarding tools for connecting AI coding assistants to the internal EnMaaS OpenAI-compatible gateway.

## Overview

EnMaaS serves internal models through OpenAI-compatible APIs (OpenAI Chat/Responses and Anthropic Messages). This plugin configures assistants such as Codex and OpenCode to use the gateway: API key handling, provider configuration, model catalogs, default model selection, and reasoning effort.

## Commands

### `/enmaas:setup [codex|opencode]`

Configures an assistant end to end.

**What it does:**

1. Detects which assistant to configure (Codex or OpenCode)
2. Verifies the `ENMAAS_KEY` environment variable without printing its value
3. Checks gateway reachability with an authenticated request
4. Writes or repairs the provider configuration
5. Sets up the model catalog and a default model
6. Configures reasoning effort in the form the assistant expects
7. Verifies the final setup

**Key features:**

- **Both assistants** - Codex (`config.toml` plus the model catalog) and OpenCode (`opencode.jsonc` providers)
- **Safe key handling** - Refers to the key by environment variable name only; supports env var or key file patterns
- **Reasoning effort** - Configures effort levels in whichever form each assistant expects
- **Troubleshooting** - Diagnoses the common failure modes: missing environment variable, name mismatches, unreachable gateway, catalog slug drift
