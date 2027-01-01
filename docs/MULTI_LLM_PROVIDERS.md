# Multi-LLM provider integration

`server/providers.py` is a provider-neutral text-generation layer for Gemini, Claude, Grok, Ollama and DeepSeek.

## Scope of this first integration step

- One `complete(provider, messages, ...)` interface for all five providers.
- Provider-specific request/response adapters.
- Environment-based credentials; no keys are persisted.
- HTTPS required for remote providers. Ollama HTTP is accepted only on loopback.
- Redirects are refused, so a key is never sent to another host.
- Bounded request timeout and response size.
- Error messages avoid echoing credentials or provider response bodies.
- A provider inventory reports configuration status without exposing key values.

## Install and configure

No additional Python packages are required (stdlib only).

PowerShell examples:

```powershell
$env:GEMINI_API_KEY = "..."
$env:ANTHROPIC_API_KEY = "..."
$env:XAI_API_KEY = "..."
$env:DEEPSEEK_API_KEY = "..."
```

Ollama must be running locally; for example:

```powershell
ollama serve
ollama pull qwen2.5:3b
```

Defaults:

| Provider | Environment variable | Default model |
|---|---|---|
| Gemini | `GEMINI_API_KEY` | `gemini-3.5-flash-lite` |
| Claude | `ANTHROPIC_API_KEY` | `claude-sonnet-5-6` |
| Grok | `XAI_API_KEY` | `grok-4.7` |
| Ollama | none | `qwen2.5:3b` |
| DeepSeek | `DEEPSEEK_API_KEY` | `deepseek-flash` |

## Python usage

```python
from server.providers import available_providers, complete

print(available_providers())
answer = complete(
    "ollama",
    [{"role": "user", "content": "Summarize this supplied context."}],
)
print(answer)
```

Run this from a clone of the repository. Providers retire models over time; pass `model="..."` to use another one.

For cloud providers, set the matching environment variable before calling `complete`.

## Important security and integration boundary

This module currently provides text-completion adapters, not a full tool-calling agent runtime. It does **not** replace the existing Claude Code responder or grant any provider direct repository access. In particular, the current read-only responder's filesystem guard and tool restrictions must not be weakened to add a provider.

The next integration stage should add provider capability negotiation, structured tool-call support where available, a common read-only tool executor that reuses the existing path guard, and provider-specific security tests before enabling cross-machine autonomous answers. The current encrypted relay and pairing protocol remain unchanged.
