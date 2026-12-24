# 0.3.1 Review Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix the eight problems found in the 2026-12-24 review of 0.3.0 and prepare version 0.3.1.

**Architecture:** Small fixes inside the existing files; no new modules and no protocol change. Tasks 1-3 touch separate files and can run at the same time. Task 4 (docs, version) follows them, then one independent review.

**Tech Stack:** Python standard library, `unittest`, SQLite.

**Spec:** No separate spec. The findings table below is the authority.

| # | Finding | Task |
|---|---|---|
| 1 | `redact()` misses `password: x`, `"api_key": "x"`, URL passwords, bearer tokens, `github_pat_` and Google keys | 1 |
| 2 | An unanswered question blocks its asker for the whole session, and is still answered hours later | 2 |
| 3 | The relay limits by the last `X-Forwarded-For` entry, which on Render is probably Cloudflare's address | 2, 5 |
| 4 | The relay never times out a stalled connection | 2 |
| 5 | Local sharing exposes `.npmrc`, `.netrc`, `prod.env`, `*.tfvars`, `*.p12`, `.claude-bridge` | 3 |
| 6 | B's `bridge_status` says `paired: true` after the relay lost the session | 3 |
| 7 | An invalid `BRIDGE_RELAY_URL` plus a relay key breaks `bridge_invite` with a good explicit URL | 3 |
| 8 | The keepalive workflow runs hours apart and often fails | 4 |

## Global Constraints

- Must run on Python 3.9 and 3.14. Standard library only.
- Zero cost: the relay stays on Render's free plan.
- 0.3.1 must keep talking to 0.3.0 and 0.2.0. No change to tokens, sealing, endpoints or status codes.
- Work on local branch `fix/0.3.1`. No push, merge or deploy without the owner's approval.
- `agy` implements and does the final review, at most 3 runs at once, each in its own worktree. Its sandbox can block loopback, so the controller runs the socket tests itself.
- Smallest working change. Do not refactor nearby code.

## Review Focus

- A type hint such as `password: str` in an answer must stay readable (Task 1).
- One very long line in an answer must not hang the responder (Task 1).
- An answer that arrives just after the question expired must not cause an error or a retry (Task 2).
- A client that sends its own `X-Forwarded-For` must not escape the rate limit (Task 2).
- With the relay unreachable, B's status must still return quickly and stay paired (Task 3).

---

### Task 1: Hide secrets in config-style text

**Files:**
- Modify: `server/responder.py` (`redact`, line 110)
- Test: `tests/test_responder.py`

**Interfaces:**
- Produces: `redact(text: str) -> str`, signature unchanged.

- [ ] **Step 1: Write the failing tests** beside `test_redact_masks_each_pattern`

```python
def test_redact_masks_config_style_secrets(self):
    cases = [
        ("password: hunter2", "hunter2"),
        ('  db_password: "hunter2"', "hunter2"),
        ('{"api_key": "abcd1234efgh", "x": 1}', "abcd1234efgh"),
        ("'client-secret': 'abc'", "'abc'"),
        ("The file has `password: changeme`.", "changeme"),
        ("postgres://app:hunter2@db/x", "hunter2"),
        ("redis://:hunter2@h:6379", "hunter2"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc", "eyJzdWIi"),
        ("github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnop", "11ABCDEFG"),
        ("AIza" + "SyA1234567890abcdefghijklmnopqrstuv", "SyA123"),
    ]
    for text, secret in cases:
        with self.subTest(text=text):
            self.assertNotIn(secret, redact(text))
            self.assertIn("[REDACTED]", redact(text))

def test_redact_keeps_ordinary_code_and_prose(self):
    for text in [
        "def login(user: str, password: str) -> str:",
        "interface A { token: string; password?: string }",
        "password: ${DB_PASSWORD}", "token: <your token>", "token: null",
        '"token": {"type": "x"}', "max_tokens: 4096", "key: value",
        "uses Bearer authentication for the API",
        "see http://localhost:8080/a and https://x.com:443/b",
        "git@github.com:a/b.git", "server/auth.py:42",
    ]:
        with self.subTest(text=text):
            self.assertEqual(redact(text), text)

def test_redact_is_fast_on_long_lines(self):
    start = time.monotonic()
    for text in ("token-" * 16000, "a.b-" * 25000, "password:" * 11000):
        redact(text)
    self.assertLess(time.monotonic() - start, 5)
```

- [ ] **Step 2: Run** `python3 -m unittest tests.test_responder -k redact`. Expected: `config_style` fails; the other two pass.
- [ ] **Step 3: Implement.** Compile these at module level and apply them in this order before rule 6 (`KEY=`). They were checked on both Python versions; the lookbehinds keep them fast, so do not replace them with `\b`.

```python
_NAME = (r"(?<![\w-])[\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key"
         r"|private[_-]?key|secret[_-]?key)")
_TYPES = (r"str|string|bytes|int|bool|boolean|number|any|none|null|undefined|true|false"
          r"|optional|secretstr|required")
_CONFIG_RULES = [
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), "[REDACTED]"),
    (re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s/@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(bearer\s+)(?=[\w.~+/=-]*\d)[\w.~+/=-]{16,}"), r"\1[REDACTED]"),
    (re.compile(r"""(?i)(["']?""" + _NAME + r"""["']?\s*:\s*)(["'])(?!\$\{)(.+?)\2"""), r"\1\2[REDACTED]\2"),
    (re.compile(r"""(?i)(["']?""" + _NAME + r"""["']?\s*:[ \t]+)(?!(?:""" + _TYPES
                + r""")\b)(?![\[<({$"'])([^\s,;`"')}\]]{6,})"""), r"\1[REDACTED]"),
]
```

Unquoted values shorter than 6 characters are left alone on purpose, to keep prose readable. Update the `redact` docstring.

- [ ] **Step 4: Run** `python3 -m unittest tests.test_responder` on 3.14 and `/usr/bin/python3`. Expected: OK.
- [ ] **Step 5: Commit.** `fix: redact secrets in yaml, json, urls and bearer headers`

### Task 2: Relay: expire questions, count the right client, drop stalled connections

**Files:**
- Modify: `relay/relay.py`, `render.yaml`
- Test: `tests/test_relay_queue.py`, `tests/test_relay_open.py`

**Interfaces:**
- Produces: `QUESTION_TTL_SECONDS = 130.0`; `RelayServer.trust_proxy: int` (0 = ignore the header, N = client is the Nth entry from the right); `RelayHandler.timeout = 30`.

- [ ] **Step 1: Write the failing tests**
  - `test_relay_queue.py::test_unanswered_question_expires`: A asks (200). At +129 s a second ask gives 409 and B's `/poll` gives 200. At +131 s B's `/poll` gives 204 and A's ask gives 200 with a new `qid`.
  - `test_relay_queue.py::test_late_answer_is_accepted`: A asks, B polls, clock moves +140 s, B's `/answer` gives 200 and A's `/result/<qid>` gives 200.
  - `test_relay_open.py::test_proxy_hops_pick_client`, with `self.server.trust_proxy = 2` and `invites_per_ip_hour = 1`:

```python
self.assertEqual(self.invite({"X-Forwarded-For": "1.1.1.1, 104.22.0.1"})[0], 200)
self.assertEqual(self.invite({"X-Forwarded-For": "2.2.2.2, 104.22.0.1"})[0], 200)  # other user, same proxy
self.assertEqual(self.invite({"X-Forwarded-For": "1.1.1.1, 104.22.0.2"})[0], 429)  # same user, other proxy
self.assertEqual(self.invite({"X-Forwarded-For": "9.9.9.9, 1.1.1.1, 104.22.0.1"})[0], 429)  # spoofed
self.assertEqual(self.invite({"X-Forwarded-For": "3.3.3.3"})[0], 200)  # fewer entries than hops
```

  - `test_relay_open.py::test_stalled_request_is_dropped`: patch `RelayHandler.timeout` to `0.3`, send `POST /invite` headers with `Content-Length: 50` and no body, and assert that `recv` returns `b""` within 5 s.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_relay_queue tests.test_relay_open`. Expected: `expires`, `hops` and `stalled` fail.
- [ ] **Step 3: Expire questions.** Add `AND created_at >= ?` with `now - QUESTION_TTL_SECONDS` to the in-flight count in `handle_ask` and to the question select in `handle_poll`. Leave `handle_answer`, `handle_result` and the 20-an-hour count alone. 130 s matches how long `bridge_ask` waits, so asking again after a timeout always works.
- [ ] **Step 4: Count the right client.** Set `self.trust_proxy = max(0, _env_int("RELAY_TRUST_PROXY", 0))`. In `client_ip` return `parts[-min(self.server.trust_proxy, len(parts))]`. `1` keeps today's behaviour. The first time `client_ip` runs, print one line with counts only, never addresses: `Client IP: RELAY_TRUST_PROXY=2, X-Forwarded-For entries=2`, with `flush=True`. In `render.yaml` set `RELAY_TRUST_PROXY` to `"2"`.
- [ ] **Step 5: Drop stalled connections.** Add the class attribute `timeout = 30` to `RelayHandler`. The standard library applies it to each socket read and closes the connection; 25 s long polls are not affected because they do not read while waiting.
- [ ] **Step 6: Run** the Step 2 command on both Python versions, plus `tests.test_e2e` and `tests.test_bidir_e2e`. Expected: OK, including the existing `test_proxy_header_rightmost_only_when_trusted`.
- [ ] **Step 7: Commit.** `fix: expire unanswered questions, count real clients, time out stalled requests`

### Task 3: Client: deny list, B's status, bad relay setting

**Files:**
- Modify: `server/bridge.py` (`DENY`, `t_bridge_invite`, `t_bridge_ask`, `t_bridge_status`)
- Test: `tests/test_local.py`, `tests/test_bridge_net.py`, `tests/test_deploy.py`

**Interfaces:**
- Consumes: `GET /poll?wait=0` with a session. It gives 200 or 204 when the session is alive and 401 when it is gone, on old and new relays, and does not consume a question.

- [ ] **Step 1: Write the failing tests**
  - `test_local.py::test_denied_secret_files`: `bridge.denied(n)` is true for `.npmrc`, `.netrc`, `.pypirc`, `prod.env`, `prod.env.local`, `prod.tfvars`, `terraform.tfstate`, `terraform.tfstate.backup`, `cert.p12`, `cert.pfx`, `store.jks`, `.claude-bridge`; false for `environment.py`, `env.py`, `setup.cfg`, `README.md`.
  - `test_bridge_net.py::test_status_b_checks_relay`: write a role-B `net.json` and patch `bridge.relay_urlopen`. A 401 `HTTPError` raises `BridgeError` with `SESSION_REJECTED_MSG`; a 204 gives `paired` true; a `URLError` gives `paired` true. Assert that the call uses `backoffs=()`.
  - `test_deploy.py`, new case in `test_invite_relay_key_scoping`: with `BRIDGE_RELAY_URL="http://bad.example"` and a key set, `bridge_invite("https://r2.example")` succeeds and sends no key. The same setting with no argument still raises `BridgeError`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_local tests.test_bridge_net tests.test_deploy`. Expected: the new cases fail.
- [ ] **Step 3: Extend `DENY`** with `.npmrc`, `.netrc`, `.pypirc`, `*.env`, `*.env.*`, `*.tfvars`, `*.tfstate*`, `*.p12`, `*.pfx`, `*.jks`, `.claude-bridge`.
- [ ] **Step 4: Check B's session in `t_bridge_status`.** For role B with a session, send `GET /poll?wait=0` through `relay_urlopen(req, timeout=20, backoffs=())`. On 401 raise `BridgeError(SESSION_REJECTED_MSG)`, as role A already does. On any other error keep `paired` true.
- [ ] **Step 5: Ignore a bad `BRIDGE_RELAY_URL` when a URL is given.** In `t_bridge_invite`, wrap only the `check_relay_url(env_relay)` comparison: on `BridgeError`, send no key.
- [ ] **Step 6: Clearer 409 in `t_bridge_ask`:** `"Another question is still waiting for an answer. Try again in about 2 minutes."`
- [ ] **Step 7: Run** the Step 2 command on both Python versions. Expected: OK.
- [ ] **Step 8: Commit.** `fix: block more secret files, detect lost sessions on B, tolerate a bad relay setting`

### Task 4: Docs, version, keepalive

**Files:**
- Delete: `.github/workflows/keepalive.yml`
- Modify: `.claude-plugin/plugin.json`, `server/bridge.py` (`serverInfo`), `README.md`, `docs/TWO-MACHINE-TEST.md`

- [ ] **Step 1: Bump** both version strings to `0.3.1`.
- [ ] **Step 2: Delete the keepalive workflow.** A running responder already polls the relay often enough to keep it awake.
- [ ] **Step 3: Update both docs**
  - Compatibility: `0.3.1`, `0.3.0` and `0.2.0` can talk to each other; updating from `0.3.0` needs no new pairing.
  - `RELAY_TRUST_PROXY`: the number of proxies in front of the relay; `2` on Render, `1` behind a single nginx, unset otherwise.
  - In-flight limit: an unanswered question expires after 130 seconds.
  - Redaction list: add `name: value` settings, URL passwords, bearer tokens, `github_pat_` and Google keys. Keep the warning that redaction is a safety net only.
- [ ] **Step 4: Check.** `git grep -n keepalive -- . ':!docs/superpowers'` prints nothing, `claude plugin validate .` passes, and the full suite passes on Python 3.14 and 3.9.
- [ ] **Step 5: Commit.** `chore: 0.3.1 docs and version, drop keepalive workflow`

**Then:** one `agy` security and correctness review of `main..fix/0.3.1`. Fix what it finds, re-run both suites, and do one real run with a local relay, two folders and live Claude answers, including a question about a fake `password:` in a YAML file.

### Task 5: Release (needs the owner's approval)

- [ ] **Step 1: Owner approves,** then merge to `main` and push. If Render redeploys on push, current pairings are lost and must be made again.
- [ ] **Step 2: Owner sets `RELAY_TRUST_PROXY=2`** in Render's Environment tab. The live service's address does not match the name in `render.yaml`, so it was probably created by hand and will not read that file.
- [ ] **Step 3: Confirm the proxy count.** Create one invite, then read the `Client IP:` line in Render's logs. If the entry count is not 2, set `RELAY_TRUST_PROXY` to that count. Until this is done, finding 3 is not confirmed fixed.
- [ ] **Step 4: Update both machines** with `claude plugin marketplace update agent-bridge` and `claude plugin update agent-bridge@agent-bridge`, restart Claude, and pair again.

## Not included

- `.claude` folders stay readable and writable through local grants. Blocking them would also stop sharing skills and commands.
- Pairings are still lost when the free relay sleeps or restarts. Avoiding that needs paid storage.

## Changes after the final review

- The redaction patterns in Task 1 were refined; `server/responder.py` is the current version. An empty quoted value no longer exposes the next secret, and more names and values are covered.
- `redact()` never hid `-----BEGIN PRIVATE KEY-----` blocks, and two older patterns could hang on very long input. Both are fixed.
- The relay now reads every `X-Forwarded-For` line, not only the first.
- `*.tfvars*` is blocked, not only `*.tfvars`.
- The `Client IP:` line goes to stderr.
