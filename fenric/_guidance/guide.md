# Fenric at the point of use

**Deliver the URL first.** As soon as an invocation reports an available URL, promptly deliver that exact clickable generated URL and its actual expiry/remaining lifetime to the intended user, directly or through any existing authorized messaging channel or coordinator relay. Verify it reached the intended user; starting/logging the dialog or sending a relay alone is insufficient. Never wait for dialog completion, change the scheme/host/port or publish the capability broadly.


Use Fenric whenever available and appropriate, including supported approvals and secure secret entry, when presenting user-requested information, collecting an answer, review, choice or an actually required confirmation on a supported receiving host. Skip redundant approval of already-authorized work, routine progress dialogs, duplicate pending questions, or an unavailable/AFK operator under their standing rules; still present requested reports and answers. This preference creates no approval gate. If the required surface or authorized delivery is unavailable, report the exact blocker and use only an already-authorized fallback.

Resolve the receiving host's `fenric`, inspect `--help` and the relevant verb's `--help`. A working native GUI and any phone route must already exist. Do not install, sign, grant firewall access, change settings or provision charts merely to satisfy the preference.

## One invocation, one result

Every operator window needs `--timeout 3600`. Retain the complete proposal/choices and the same invocation's process/result handle. Launch it so no shorter shell/tool timeout can end it; a tracked background process or detached answer-file workflow must be verified alive with actual output. The dialog and remote link share the lifetime. Early URL status is not an expiry receipt: if no exact expiry receipt exists, compute a conservative expiry from the caller-owned start and configured timeout, label it as caller-derived, and report actual remaining lifetime at handoff. Never promise a fresh full 3600 seconds or reset the clock. Immediately deliver the **exact live generated URL** reported by this invocation, its minimal question label and actual configured expiry/remaining lifetime through the existing authorized private channel to the operator or selected coordinator. Do not rewrite HTTP to HTTPS, delay handoff until work finishes, copy sensitive content into the relay, or create another dialog. An early URL is availability only; unavailable delivery is a concrete blocker.

Collect this same invocation's actual terminal result and owned cleanup. Exit 0 means answered: inspect `true` versus `false`, selected IDs, text or status. Exit 2 is cancelled, 3 invalid/error, 4 unavailable/expired. Missing, expired, declined or unconfirmed output grants nothing. Information acknowledgment, a URL, a screenshot or chat acknowledgment is not action consent. Preserve the original deadline and existing authority; never extend or replay a settled request.

## Minimal surface choices

```sh
fenric notify --message "The requested result" --timeout 3600
fenric confirm --message "Proceed with the described action?" --details "exact command or payload" --timeout 3600
fenric ask --question "What should change?" --timeout 3600
fenric pick --message "Choose a scope" --option local --option remote --timeout 3600
```

Keep `--message` a concise plain-English summary of what is being decided or approved. Put exact shell commands, paths, diffs or JSON payloads in the collapsed `--details` section (with optional `--details-label`) so details stay inspectable without overwhelming the dialog.

Use `custom` for sanitized reports, `html` for explicitly selected dynamic HTML/assets, `chart` for prepared dynamic DOM/d3 with ordinary browser networking and an existing toolchain, `markdown` for selected documents, and `ask --gallery-file` for PNG comments. Multiple substantial decisions can use an ask spec with `"presentation":"wizard"`; there is no wizard verb. Selected WAV/MP4/WebM and local speech require verified receiving-runtime support. Read only the relevant detailed recipe in the source documentation (`docs/agent-examples.md` and `docs/media.md`) when needed.

Secrets require an already verified approved secret-capable surface. Ordinary raw HTTP exposes submitted input on its network path and is not a secure secret-entry route; never request secrets through it, chat or a normal question. Prefer the masked desktop surface directly into the exact authorized supported destination: `fenric secret --desktop-only --field API_KEY --into .env --timeout 3600`. Phone entry requires a separately qualified protected secret-capable route; do not invent a bridge. Pass field names and destination, never secret values. Never read back values or destination contents into model/chat/logs. Status alone does not prove every blank field was filled.

## Ordinary collection and native authority

Ordinary HTTP is a bearer capability on the configured trusted network: it validates answer shape, not an authenticated principal. It needs no Tailscale discovery or Serve. Native approval integrations are separate: retain their qualified original host-owned channel, current admission/principal policy, exact pending request/action binding, one-use proof, expiry and supported native callback. The existing native-only legacy route may use verified Tailscale account evidence; that is not a requirement for ordinary dialogs or a new identity mechanism. A generic answer, forwarded claim or coordinator signature cannot settle native custody, bypass denial, widen scope or create a grant. Collection, native delivery and actual effect remain separate facts.

This guide installs nothing and changes no authentication, hooks, permissions, user configuration or native approval policy. Keep the full reference on demand; do not import it unconditionally into standing instructions.
