---
name: enmaas-setup
description: Use this skill when setting up or troubleshooting access to the internal EnMaaS OpenAI-compatible gateway for AI coding assistants such as Codex and OpenCode. Covers API key handling, provider configuration, model catalogs, default model selection, reasoning effort, and common failure modes.
---

# EnMaaS Gateway Setup

This skill configures AI coding assistants to use the internal EnMaaS gateway, an OpenAI-compatible API that serves internal models at `https://api.enmaas.devshift.net/v1`. The endpoint is only reachable from the corporate network or VPN.

## Background

EnMaaS exposes models through OpenAI-compatible APIs:

- **OpenAI Chat Completions and Responses** - used by Codex (`wire_api = "responses"`) and OpenCode's OpenAI-compatible provider
- **Anthropic Messages** - the same gateway also serves `claude-*` models

Model IDs use the gateway's catalog slugs, such as `rits/zai-org/glm-5-3`, `rits/deepseek-ai/DeepSeek-V4.1-Flash-1017`, or `rits/Amazon-FMR/Ergo`. The catalog changes over time; list it with an authenticated request (see Verification).

## API key handling

Authentication uses a bearer token from a personal API key stored in the `ENMAAS_KEY` environment variable.

- Request a key through the internal EnMaaS portal. Keys are personal; never share them.
- Never print, log, or commit the key value. Refer to it by variable name only.
- Export it from the shell profile (`~/.zshrc`), or store it in a permission-restricted file and export from there:

```zsh
# One-time: create the key file with a silent prompt (nothing echoed or saved to history)
mkdir -p "$HOME/.config/enmaas"
IFS= read -rs "key?EnMaaS API key: " && (umask 077; printf '%s' "$key" > "$HOME/.config/enmaas/key") && unset key && echo
chmod 600 "$HOME/.config/enmaas/key"

# Shell profile: load the key from the file
export ENMAAS_KEY="$(<"$HOME/.config/enmaas/key")"
```

After rotating the key, refresh each environment: new terminals pick it up automatically, existing terminals need `source ~/.zshrc`, and running assistants must be restarted. OpenCode runs one shared background service per user account that keeps the environment it started with; restart it with `opencode service restart` after exporting the key for the first time and after rotating it, so new sessions pick up the current value.

### Safe checks

Verify the variable is set without revealing its value:

```bash
echo "${ENMAAS_KEY:+set}"     # prints "set" when defined, nothing otherwise
```

GUI applications on macOS do not inherit shell profile exports. If the assistant runs as a desktop app, either launch it from a terminal or set the variable for the GUI session from the key file:

```bash
launchctl setenv ENMAAS_KEY "$(cat "$HOME/.config/enmaas/key")"   # resets on reboot
```

Caveats: the value passes through `launchctl`'s arguments and is briefly visible in the process list, so prefer launching from a terminal on shared machines. After rotating the key, refresh the GUI session explicitly - launchd keeps the previous value until `launchctl unsetenv ENMAAS_KEY` or a reboot, then set it again.

## Codex configuration

Codex resolves the provider API key from the environment variable named by `env_key`. Configure the provider in `~/.codex/config.toml`:

```toml
[model_providers.enmaas]
name = "EnMaaS"
base_url = "https://api.enmaas.devshift.net/v1"
env_key = "ENMAAS_KEY"
wire_api = "responses"
```

- The value of `env_key` must name an environment variable that exists in the process environment. A mismatch between `env_key` and the exported variable name produces a `missing <VAR>` error at startup. Watch for spelling drift such as `EMAAS_KEY` versus `ENMAAS_KEY`.
- Provider keys must live in user-level `~/.codex/config.toml`; Codex ignores `model_provider` and `model_providers` in project-local `.codex/config.toml` files.

### Model catalog

Codex reads model metadata from a JSON catalog referenced by `model_catalog_json`. Each entry declares the slugs the picker shows, including reasoning effort levels.

Place these three keys at the top of `~/.codex/config.toml`, before any `[table]` header. Keys appended after `[model_providers.enmaas]` become part of that table, and Codex does not apply them as root settings:

```toml
model_provider = "enmaas"
model = "rits/zai-org/glm-5-3"
# Absolute path for this machine's home directory:
# macOS: /Users/<name>/.codex/models.json - Linux: /home/<name>/.codex/models.json
model_catalog_json = "/Users/<name>/.codex/models.json"
```

Codex deserializes each catalog entry strictly; omitting required fields such as `supported_in_api` prevents startup. A complete entry:

```json
{
  "models": [
    {
      "slug": "rits/zai-org/glm-5-3",
      "display_name": "GLM 5.3 (EnMaaS)",
      "description": "GLM 5.3 via the EnMaaS gateway.",
      "base_instructions": "You are Codex, a coding agent. You and the user share one workspace. Use the available tools to complete the task.",
      "supported_reasoning_levels": [
        {"effort": "low", "description": "Fast responses"},
        {"effort": "medium", "description": "Balanced"},
        {"effort": "high", "description": "Deeper reasoning"}
      ],
      "shell_type": "unified_exec",
      "visibility": "list",
      "supported_in_api": true,
      "support_verbosity": true,
      "truncation_policy": {"mode": "tokens", "limit": 10000},
      "experimental_supported_tools": [],
      "tool_mode": "direct",
      "use_responses_lite": false,
      "input_modalities": ["text"],
      "priority": 1,
      "context_window": 1048576,
      "max_context_window": 1048576
    }
  ]
}
```

- The catalog path is per-user; each machine needs its own absolute path. Construct it from the actual home directory of that machine, not a copied `/home/...` value.
- `model_catalog_json` replaces Codex's bundled catalog: the model picker shows only the entries in your file. Include every model you want selectable, not just the first one.
- Select the provider in one of three ways: set `model_provider` top-level for a permanent default, pass `-c model_provider=enmaas` for a single run, or put the provider and model in a profile file (`$CODEX_HOME/<profile>.config.toml`) selected with `--profile <name>`. For single runs, keep the base config untouched and pass everything inline instead, for example `codex -c model_provider=enmaas -c model_catalog_json=/Users/<name>/.codex/models.json`.

## OpenCode configuration

OpenCode reads provider credentials from the environment variables listed in the provider's `env` array. This configuration targets OpenCode V2; the `$schema` key provides editor validation, not a version pin. V1 uses a different config shape (`provider` with `npm` and `api` fields); the migration guide is at https://opencode.ai/docs/migrate-v1. Configure the provider in `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "enmaas/rits/zai-org/glm-5-3",
  "providers": {
    "enmaas": {
      "name": "EnMaaS",
      "env": ["ENMAAS_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "https://api.enmaas.devshift.net/v1"
      },
      "models": {
        "rits/zai-org/glm-5-3": {
          "name": "GLM 5.3",
          "limit": { "context": 1048576, "output": 131072 }
        }
      }
    }
  }
}
```

- Model references combine the provider ID and catalog slug: `enmaas/rits/zai-org/glm-5-3`.
- Reasoning effort is expressed as model variants: `enmaas/rits/zai-org/glm-5-3#high`. The offered variants come from catalog metadata; declare them explicitly with `capabilities.reasoning`:

```jsonc
"rits/zai-org/glm-5-3": {
  "name": "GLM 5.3",
  "capabilities": {
    "reasoning": {
      "supported": true,
      "effort": ["low", "medium", "high"]
    }
  },
  "limit": { "context": 1048576, "output": 131072 }
}
```

- Configuration reloads automatically on save; a running session keeps the settings it started with.

## Verification

Check the key and the gateway without exposing the secret:

```bash
echo "${ENMAAS_KEY:+set}"
# Feed the header via stdin so the token never appears in the process list
printf 'Authorization: Bearer %s\n' "$ENMAAS_KEY" | \
  curl -s -o /dev/null -w '%{http_code}\n' -H @- https://api.enmaas.devshift.net/v1/models

# List the catalog (full response body) to discover slugs and verify a model exists
printf 'Authorization: Bearer %s\n' "$ENMAAS_KEY" | \
  curl -s -H @- https://api.enmaas.devshift.net/v1/models
```

- `200` - key valid, gateway reachable
- `401`/`403` - key rejected; re-copy it from the portal
- connection error - corporate network or VPN missing

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `missing ENMAAS_KEY` at startup | Variable named by `env_key` is not in the process environment | Export it in the shell profile and restart the terminal; check for spelling drift between `env_key` and the export |
| `401`/`403` from the gateway | Invalid or revoked key | Request a new key and update the export or key file |
| Connection error or timeout | Endpoint unreachable | Connect to the corporate network or VPN |
| Model not found | Catalog slug mismatch | Verify the slug against the authenticated `/v1/models` listing and the catalog file |
| Catalog fails to load at startup | Catalog entry missing required fields (`supported_in_api`, and the rest of the `ModelInfo` shape) | Complete the entry to match the full field set above |
| Root keys have no effect | Keys appended after a `[table]` header in `config.toml` belong to that table | Move `model_provider`, `model`, and `model_catalog_json` above all table headers |
| Effort menu missing levels | Catalog metadata limits the offered levels | Codex: extend `supported_reasoning_levels`; OpenCode: set `capabilities.reasoning.effort` |
| Desktop app cannot see the key | GUI apps do not inherit shell profile exports | Launch from a terminal or use `launchctl setenv` |
| Terminals keep using a revoked key after rotation | Existing processes keep the environment they started with | Open a new terminal or `source ~/.zshrc`; restart running assistants |
| Desktop app uses a stale key after rotation | launchd keeps the previous `launchctl setenv` value until unset or reboot | `launchctl unsetenv ENMAAS_KEY`, set it again, and relaunch the app |
