# Multi-LLM provider integration

This branch introduces a provider-neutral text-generation layer for Gemini, Claude, Grok, Ollama and DeepSeek.

## Scope of this first integration step

- One `complete(provider, messages, ...)` interface for all five providers.
- Provider-specific request/response adapters.
- Environment-based credentials; no keys are persisted.
- HTTPS required for remote providers. Ollama HTTP is accepted only on loopback.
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
| Gemini | `GEMINI_API_KEY` | `gemini-2.5-flash` |
| Claude | `ANTHROPIC_API_KEY` | `claude-sonnet-4-20250514` |
| Grok | `XAI_API_KEY` | `grok-3-mini` |
| Ollama | none | `qwen2.5:3b-8k` |
| DeepSeek | `DEEPSEEK_API_KEY` | `deepseek-chat` |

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

For cloud providers, set the matching environment variable before calling `complete`.

## Important security and integration boundary

This module currently provides text-completion adapters, not a full tool-calling agent runtime. It does **not** replace the existing Claude Code responder or grant any provider direct repository access. In particular, the current read-only responder's filesystem guard and tool restrictions must not be weakened to add a provider.

The next integration stage should add provider capability negotiation, structured tool-call support where available, a common read-only tool executor that reuses the existing path guard, and provider-specific security tests before enabling cross-machine autonomous answers. The current encrypted relay and pairing protocol remain unchanged.
