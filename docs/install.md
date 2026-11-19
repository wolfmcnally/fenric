# Install, update and remove Fenric

These are operator-run instructions, not actions performed by reading this page or by Fenric guidance setup. Choose one installation owner and retain the previously verified artifact and its hash before replacing it. Fenric requires Python 3.11+ and a native GUI; macOS is tested, native Linux/Windows behavior remains unverified. No other application is required for ordinary Fenric use. Tool-manager dependency resolution may need network access; obtain any required authorization separately.

## Install

Run the README's uv or pipx install command from the standalone root containing `pyproject.toml` in a checkout/source archive, or install its built wheel. Do not install an untrusted wheel merely because its filename matches. Verify the expected source/artifact identity through your release process. Source builds need the declared build backend; the repository's locked package builder verifies the archive inventory. Installing a command does not enable remote access or native harness approvals.

After installation, resolve the actual command, inspect its version/help, then follow [skills-first guidance setup](setup.md) on each host. Prefer complete passive skill directories and leave constitutional files untouched. `fenric guidance read --installer` explains the separate installer skill. Read-only `fenric lifecycle inventory` inspects bounded filesystem evidence without executing the selected target; `fenric lifecycle plan --scope global --target claude` emits deterministic proposed skill operations, never applies them. A missing parent, changed/unowned target or scope conflict needs review. Inventory distinguishes package version, skill declaration/content digest and unknown live loading. Native approval readiness remains separate. A symlink proves a read path, not that a running harness reloaded it.

## Update a local-source or wheel installation

Stop creating new dialogs and let pending interactions settle or cancel through their supported owner. Preserve rollback and settings. For a uv-managed tool, run the following from the newly reviewed standalone root containing `pyproject.toml`; use the new verified wheel pathname in place of the dot for a wheel install:

```bash
uv tool install --reinstall .
```

For an existing pipx installation whose original source location/options are still correct:

```bash
pipx reinstall fenric
```

pipx reinstall first uninstalls and then reinstalls using its recorded source/options; it is not an atomic rollback mechanism. If that source is missing or points to the wrong candidate, stop and explicitly choose the intended reviewed source rather than blindly reinstall. Do not assume a registry upgrade publishes or selects the local reviewed candidate; unpublished release candidates may share the release version. Verify the artifact hash, not version alone.

After replacement, resolve the command again and inspect help/version and isolated import provenance. Long-running Python hosts must be restarted through their supported lifecycle to import new code; a changed executable selection does not update already-imported modules. Retain the old environment/artifact until checks and operator acceptance pass. Staged deployments that select a venv by symlink should build a new environment and switch only that existing approved selection, preserving rollback; the tool-manager commands above are not substitutes for that managed cutover procedure.

For macOS network dialogs, run the read-only `fenric remote check` against the configured ordinary backend before unattended use. An absent or disabled configuration is exit 4 without permission inspection; malformed configuration is exit 3. Ordinary setup selects Python when `--helper` is omitted. To select an already built and separately qualified native app, use `fenric remote setup --host RECEIVING_HOST_OR_IP --helper "$HOME/Applications/FenricHelper.app/Contents/MacOS/FenricHelper"`; this writes only ordinary configuration after selected-backend readiness and never installs or signs an app. Explicit helper failure has no Python fallback, and setup without `--helper` reselects Python. The helper owns HTTP while Python retains validation, sink and result custody. Incoming permission is attributed to the selected helper executable/app, not the interpreter. Containing-app metadata is a declaration, not a verified signature. Signing, actual receiving-screen permission and peer reachability need their own authorization and qualification. When Python is selected, use the exact selected interpreter. Reuse an already-allowed versioned real interpreter path when creating a new venv; a floating interpreter alias can resolve to a different binary after an update. Compare the real executable and code identity, not only the Python version label or venv pathname. Local permission is point-in-time evidence, not a promise of future permission or off-host reachability. A new binary may require the operator to handle the macOS incoming-network decision on the receiving screen; Fenric does not change firewall policy. Preserve existing native hook interpreters and settings separately from ordinary CLI selection.

Reobserve lifecycle inventory and review a new data-only skill plan. Existing `guidance preview/check/apply` is a separate explicit shared-instruction workflow; use it only when that constitutional change is actually selected and authorized. Package replacement never silently adopts manually edited guidance, creates missing instruction paths, installs hooks or grants permissions. No automatic migration, credential access or authentication change is implied.

## Remove

For passive skills, inspect `fenric lifecycle plan --scope global --remove` (select the actual scope and target roots). It proposes only intact owned skill removal and performs nothing. An identical manual copy without ownership remains unowned; preserve local edits and use the selected harness's separately authorized manual removal procedure. Skill removal does not uninstall the application or edit constitutional files.

If you want managed guidance removed, preview and apply its [owned-block removal](setup.md#removal-and-recovery) before uninstalling the command. Unowned or modified prose needs explicit review. To disable standalone phone access while the command is still installed, the operator can run:

```bash
fenric remote off
```

That disables the standalone network surface through `standalone-remote.json`; it preserves the separate `remote.json` used by admitted native integrations, along with unrelated Tailscale mappings, grants and login. It does not revoke a response that already settled. Removing or disabling an installed native hook remains its own explicit lifecycle action. Let live interactions terminate before removing their software.

Use the manager that owns the installation:

```bash
uv tool uninstall fenric
```

or:

```bash
pipx uninstall fenric
```

For manually managed venv/symlink deployments, use the owning deployment procedure; these manager commands do not identify or safely remove arbitrary stages. Fenric has no general installer/uninstaller command. Package removal does not delete secret destinations, user instruction files, backups, remote configuration, chart caches or history. Any desired data/cache removal is a separate explicit decision; do not recursively delete directories based on these examples. Retain rollback artifacts until the operator decides they are no longer needed.

## Verification boundaries

The commands here were checked against available tool-manager help as of 2026-10-17; documentation tests do not install, upgrade or uninstall real tools. Clean-machine install/upgrade/uninstall acceptance and additional-platform GUI testing are separate release work. See [troubleshooting](troubleshooting.md) for missing commands, GUI and configuration failures.

## Optional signed-helper lifecycle

The source-only helper installer supports explicit per-user resident-agent install/status/idle-uninstall/resume for a separately signed app. It refuses unknown existing installations, never signs or grants permission, retains removal backups and does not select the ordinary backend automatically. The broker itself owns its private Unix listener and fixed retained lock; RunAtLoad/crash-only supervision does not automatically recover normal startup validation failures. An explicit identical owned stopped-job retry may kickstart once without force, sharing the original readiness deadline. See the complete [how and why, prerequisites, explicit selection, partial recovery and unsupported-upgrade procedure](helper-service.md). Native hooks and existing user configuration remain untouched.
