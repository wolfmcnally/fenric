# Optional per-user helper service

As of 2026-11-19 UTC, the source includes a signed-app installer and an optional resident per-user launchd broker. The default remains direct per-dialog operation. This source/synthetic phase does not qualify live installation, activation, login, reboot, firewall permission or peer reachability. Native approvals and their existing authentication/configuration remain separate.

## Why and what runs

The service gives an explicitly selected, stable signed app a user-session lifecycle without an idle TCP listener. A normal per-user LaunchAgent starts the broker, which itself binds one private Unix socket under the logged-in account. The broker admits a same-UID, versioned request and self-spawns its own unchanged executable with exactly one inherited control descriptor. Only the worker receives dialog bytes and owns its temporary IPv4 HTTP listener. The broker never receives HTML, answers or sink output and cannot launch a caller-selected executable, callback, port or forwarding target. Existing dynamic HTML/chart, selected resource, Session validation and result semantics remain unchanged.

The broker accepts only start, status, quiesce and resume. At most 32 unreaped workers are tracked; one serial admission/reaping boundary makes a successful quiesce exclude starts only after all prior workers are reaped. Busy/unavailable is not idle. Workers remain in the launchd job process group, retaining default launchd cleanup; there is no `AbandonProcessGroup`. The broker remains resident and reaps workers without an idle-exit timer. The agent uses `RunAtLoad: true` and `KeepAlive: {Crashed: true}`; it has no launchd `Sockets` dictionary. Crash-only supervision is limited to crash signals such as SIGILL/SIGSEGV, not every signal or a normal nonzero exit. Startup validation refuses with an ordinary nonzero exit rather than aborting/trapping, so an invalid endpoint does not create a restart loop. There is no XPC service, system daemon, root installation, pre-login service or automatic enabling command.

## Prerequisites and explicit install

Use a logged-in non-root macOS account, Python 3.11+ and a separately reviewed, signed `FenricHelper.app` built for this host. The app must declare `com.wolfmcnally.fenric.helper`, contain `Contents/MacOS/FenricHelper`, pass strict code-signature verification and match the explicit ten-character team selector. The installer reads public signature/team/designated-requirement metadata; it never signs, selects credentials, accesses private keys or grants firewall permission. An approved existing Apple Development identity may serve a private-host qualification; public distribution is separate.

From the reviewed source checkout, with the actual approved app and team supplied:

```sh
python3 native/remote-helper/install.py install --app /absolute/staging/FenricHelper.app --team ABCDEFGHIJ
python3 native/remote-helper/install.py status
```

The team above is illustrative. Installation targets only `~/Applications/FenricHelper.app`, `~/Library/LaunchAgents/com.wolfmcnally.fenric.helper.plist` and `~/.local/state/fenric-helper/`. The state/socket parent is owner-only 0700, socket and plist are 0600, and the receipt is 0600. A fixed owner-only regular `broker.lock` is opened without following symlinks, validated and flock-held for the broker lifetime, excluded from workers and retained on ordinary shutdown. Socket paths must fit the platform bound. The LaunchAgent bootstraps only into this account's `gui/UID` domain, using the exact owned plist. The service is available within that user login session, not before login; an SSH shell alone does not establish a GUI login domain. Apple's [launchd job documentation](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) describes per-user agents and login-session lifetimes (retrieved 2026-11-19 UTC). The installer never rewrites ordinary or native Fenric configuration, hooks, settings, credentials, external mappings or firewall state.

Unknown pre-existing app, plist, state, registration, symlinks or ownership conflicts refuse; an existing app without this receipt is not adopted. Identical owned bytes are idempotent. The private receipt binds exact paths, member hashes/modes, signature/team/designated requirement and plist bytes. Signature or copy failure cannot create a success receipt. A bootstrap or startup failure retains recoverable owned files with an explicit partial phase. An explicit identical install retry can issue one non-force `launchctl kickstart` for an exactly matching owned job observed stopped; it never uses `-k`, kills a job or loops restarts. The same original four-second startup deadline bounds bootstrap/start, socket-path readiness and closed status response; a registered PID alone is not readiness. An unchanged retry can complete registration only when disk ownership and this readiness are proved. Other partial copy/ownership failures require inspection rather than blind retry.

## Select the service explicitly

Installation alone does not select a dialog backend. After separate runtime/firewall/peer qualification, the operator may configure the exact app and socket:

```sh
fenric remote setup --host RECEIVING_HOST_OR_IP --helper "$HOME/Applications/FenricHelper.app/Contents/MacOS/FenricHelper" --helper-socket "$HOME/.local/state/fenric-helper/control"
```

`--helper-socket` requires `--helper`. There is no socket autodiscovery and no direct-helper or Python fallback if the selected service fails. Omit `--helper-socket` to choose direct helper spawning; omit both options to reselect Python. Setup saves only after selected-backend readiness using the original startup budget. `remote check` attributes incoming permission to the explicitly selected executable/app, not to Python or to the idle broker's socket. A private socket or signature does not convert ordinary plaintext bearer HTTP into authenticated native approval or secure phone secret entry.

## Status, idle removal and resume

```sh
python3 native/remote-helper/install.py status
python3 native/remote-helper/install.py uninstall
python3 native/remote-helper/install.py resume
```

Status distinguishes absent, partial and installed, registration presence/query failure, exact registered job identity, program and ordered arguments, disk ownership, broker responsiveness, quiescence and worker count. `launchctl print` is diagnostic text: an unrecognized shape stays unproved, never absent or matching. A file on disk, successful bootstrap exit or unavailable broker alone does not establish readiness or idle state. Lifecycle output excludes dialog content and capabilities.

Uninstall first verifies receipt-bound disk state and the actual registered job identity, program and ordered `[executable, --launchd, socket]` arguments. It asks the broker to quiesce atomically only when all workers are reaped, verifies ownership/registration again and bootouts that exact user job. A busy, unresponsive, mismatched or uncertain route refuses removal. Failed or uncertain bootout retains all owned files and attempts resume; error metadata states whether resume was proved. Use the explicit resume operation only after inspecting retained ownership/status. Do not manually remove sockets, reset unrelated jobs or treat an unavailable broker as idle.

Only proved job removal permits moving the exact owned app, plist and state into a fresh 0700 `fenric-helper-backup-*` directory beside the state directory. Nothing is deleted. Before the first move, the existing receipt records every exact backup destination; the state/receipt move is last. An interrupted move reports original/backup paths and which were observed present, and status exposes the retained receipt's recovery destinations. Preserve those copies and any new edits; recovery is explicit inspection, not a journal replay or automatic destructive restore.

Different app bytes are an unsupported in-place upgrade. Let dialogs end, perform a verified idle uninstall into its retained backup, then explicitly install the new separately reviewed signed app. Retain the backup until acceptance. The installer does not invent an identity migration or transaction framework. Existing ordinary configuration remains unchanged and may temporarily select an unavailable socket while the service is removed.

## Qualification still required

Synthetic tests execute a separately compiled loopback-only broker that creates its own disposable account-owned Unix socket; they never bootstrap launchd. They prove worker self-spawn, descriptor custody, HTTP ownership, reaping and bounded quiescence behavior. Installer tests use only disposable roots and mocked public-signature/launchctl boundaries. These proofs do not establish real launchd output compatibility, login activation, reboot cleanup, signature upgrade continuity, actual firewall acceptance or another device's access. Qualify those exact properties on the receiving host under separate authority before claiming them.

## Socket ownership and recovery boundaries

Both client and broker keep strict same-UID peer checks, with no UID0 exception. Connect-side [`getpeereid` evidence](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man3/getpeereid.3.html) reflects the listening peer at listen time, not necessarily the runtime identity of a child that inherited the listener (retrieved 2026-11-19 UTC). A user-created synthetic listener therefore did not establish the account evidence of a service-manager-created inherited listener. The resident broker now creates its own socket under the expected account; this changes ownership of the listener, not the authentication rule.

The broker locks before inspecting the endpoint. A live/conflicting endpoint refuses. Stale removal is limited to an exact same-UID 0600 socket whose nonblocking connect specifically reports ECONNREFUSED, followed by an unchanged-inode recheck; other errors or changes refuse. Orderly cleanup unlinks only the broker's own socket inode and never unlinks the lock file. Unknown owners, modes, types, symlinks, hard-linked locks or contention refuse rather than repair permissions or delete foreign paths. After a startup refusal, inspect status and the conflict before an explicitly authorized retry. Crash-only supervision does not promise recovery from ordinary validation errors.

The installed macOS `launchd.plist` manual's `Crashed` predicate and the generic [Apple launchd lifecycle documentation](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) were consulted as of/retrieved 2026-11-19 UTC. These source references do not qualify actual login, reboot or receiving-host supervision behavior.
