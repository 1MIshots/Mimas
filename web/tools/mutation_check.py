#!/usr/bin/env python3
"""Weaken the UI's protections in a disposable copy of web/; each weakened
copy must fail its check (ADR-0022: every dependency check is confirmed by a
mutation; the CSRF handling of the UI too). Run: python3 web/tools/mutation_check.py
Needs web/node_modules (npm ci) for the vitest cases."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
DEPS, SCRIPTS, VITEST = "deps", "scripts", "vitest"
CHECKS = {
    DEPS: ["python3", "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py"],
    SCRIPTS: ["bash", "tools/scripts_off.sh"],
    VITEST: ["npx", "vitest", "run"],
}
C = "tools/check_deps.py"

# (name, file, anchor, replacement, check)
CASES = [
    # Scenario 1: only approved direct dependencies, with exact versions.
    ("an unapproved package is refused", C, "if name not in approved_names:", "if False:", DEPS),
    ("exact versions only", C, "if not EXACT.match(version):", "if False:", DEPS),
    # Scenario 4: an approved name cites an accepted ADR that names it.
    ("the ADR must exist", C, "if len(docs) != 1:", "if len(docs) > 1:", DEPS),
    ("the ADR must be accepted", C, 'if not status or status.group(1) != "accepted":', "if not status:", DEPS),
    ("the ADR must name the package", C, 'if f"`{name}`" not in text:', "if False:", DEPS),
    # Scenario 2: the lockfile matches package.json and the registry table.
    ("the lockfile matches package.json", C, "if locked != direct_names:", "if False:", DEPS),
    ("direct packages are locked", C, "if (name, version) not in lock_rows:", "if False:", DEPS),
    ("every locked package has a row", C, "if key not in old:", "if False:", DEPS),
    ("no row without a locked package", C, "if key not in lock_rows:", "if False:", DEPS),
    ("licences match", C, "if old[key][0] != lock_rows[key][0]:", "if False:", DEPS),
    ("packages come from the registry", C, 'if not resolved.startswith(REGISTRY) or not integrity.startswith("sha512-"):',
     'if not integrity.startswith("sha512-"):', DEPS),
    ("packages carry an integrity hash", C, 'if not resolved.startswith(REGISTRY) or not integrity.startswith("sha512-"):',
     "if not resolved.startswith(REGISTRY):", DEPS),
    # Scenario 3: install scripts stay off.
    (".npmrc must turn scripts off (static)", C, 'if "ignore-scripts=true" not in [line.strip() for line in npmrc]:',
     "if False:", DEPS),
    (".npmrc turns scripts off (real install)", ".npmrc", "ignore-scripts=true", "ignore-scripts=false", SCRIPTS),
    # The UI's session handling (ADR-0023 п. 15).
    ("reads carry no CSRF token", "src/api.ts", 'if (method !== "GET" && method !== "HEAD" && csrf !== null) {',
     "if (csrf !== null) {", VITEST),
    ("changes carry the CSRF token", "src/api.ts", '    headers["X-Mimas-CSRF"] = csrf;\n', "", VITEST),
    ("a new session's CSRF token is used", "src/api.ts", "  if (reply.csrf_token) {\n    setCsrf", "  if (false) {\n    setCsrf",
     VITEST),
    ("a reloaded page signs in again", "src/App.tsx", 'notice: hasCsrf() ? null : "reloaded"', "notice: null", VITEST),
    ("the browser login asks for a cookie session", "src/api.ts", "{ username, password, web: true }",
     "{ username, password }", VITEST),
    ("the panel's text is shown in the chosen language", "src/ui.tsx", "lines.push(error.text[lang]);",
     'lines.push(error.text.ru);', VITEST),
    ("the wait of a 429 is shown", "src/ui.tsx", "if (error.retryAfter) {", "if (false) {", VITEST),
    ("a recovery code is sent as one", "src/screens.tsx", "{ recovery_code: code.trim() }", "{ code: code.trim() }", VITEST),
    # Dashboard and Nodes (step 6б): roles, honest states, real data only.
    ("only Administrators and Operators get node actions", "src/ui.tsx",
     'writeNodes: (role: Role) => role === "administrator" || role === "operator",', "writeNodes: (_role: Role) => true,", VITEST),
    ("only Administrators mark alerts as seen", "src/ui.tsx",
     'acknowledgeAlerts: (role: Role) => role === "administrator",', "acknowledgeAlerts: (_role: Role) => true,", VITEST),
    ("the card offers the token only to node writers", "src/nodes.tsx",
     "{can.writeNodes(role) && <Enrollment nodeId={node.id} />}", "<Enrollment nodeId={node.id} />", VITEST),
    ("a failure is not shown as empty data", "src/ui.tsx",
     'if (state.kind === "failed") {\n    return <ErrorNote error={state.error} />;', 'if (state.kind === "failed") {\n    return null;', VITEST),
    ("an alert is marked with the occurrences seen", "src/dashboard.tsx",
     "api.acknowledgeAlert(alert.id, alert.occurrences)", "api.acknowledgeAlert(alert.id, 1)", VITEST),
    ("the Dashboard counts every page of nodes", "src/dashboard.tsx", "if (!page.next_after) {", "if (true) {", VITEST),
    ("no decorative zeros", "src/dashboard.tsx", "nodeStates.filter((s) => counts.has(s)).map(", "nodeStates.map(", VITEST),
    ("a node without a certificate is never online", "src/nodeState.ts", "if (!n.certificate) {", "if (false) {", VITEST),
    ("offline is not online", "src/nodeState.ts", 'return n.online ? "online" : "offline";', 'return "online";', VITEST),
    ("a node that never reported is not offline", "src/nodeState.ts", "if (!n.last_seen_at) {", "if (false) {", VITEST),
    ("the node list reads the next page", "src/nodes.tsx", "await api.nodes(LIST_PAGE, next)", "await api.nodes(LIST_PAGE, null)",
     VITEST),
    ("'Add a node' leads to the name field", "src/nodes.tsx", "if (focus) {\n      input", "if (false) {\n      input", VITEST),
    # Users and the audit log (step 6в): read only, honest usage, export.
    ("only Administrators export the audit log", "src/ui.tsx",
     'exportAudit: (role: Role) => role === "administrator",', "exportAudit: (_role: Role) => true,", VITEST),
    ("a request for confirmation asks for the code", "src/confirm.tsx",
     'if (err instanceof ApiError && err.code === "confirmation_required") {', "if (false) {", VITEST),
    ("the session is confirmed with the code", "src/confirm.tsx", "await api.confirm(code.trim());", "", VITEST),
    ("a failed confirmation does not retry", "src/confirm.tsx", "      setBusy(false);\n      return;\n", "      setBusy(false);\n", VITEST),
    ("the export keeps the first page's boundary", "src/settings.tsx", "through ??= page.through;", "through = null;", VITEST),
    ("the export reads every page", "src/settings.tsx", "if (!page.nextAfter) {", "if (true) {", VITEST),
    ("no usage number before any report", "src/users.tsx", '{usage.state !== "no_reports" && (', "{(", VITEST),
    ("a confirmed zero is shown as a number", "src/users.tsx", '{usage.state !== "no_reports" && (', '{usage.state === "stale" && (',
     VITEST),
    ("the audit filter reaches the panel", "src/settings.tsx", "setFilter({ action: action.trim(), target_id: target.trim() });",
     "setFilter(noFilter);", VITEST),
    # Own account, accounts and roles (step 6г-1, ADR-0023).
    ("only Administrators manage accounts", "src/ui.tsx",
     'manageAccounts: (role: Role) => role === "administrator",', "manageAccounts: (_role: Role) => true,", VITEST),
    ("the new passwords must match", "src/account.tsx", "if (next !== again) {", "if (false) {", VITEST),
    ("the page's own error is shown", "src/ui.tsx", "lines.push(error.message);", 'lines.push(t("error.unexpected"));', VITEST),
    ("the password fields are cleared", "src/account.tsx", '      setNext("");\n', "", VITEST),
    ("few recovery codes warn", "src/account.tsx", "s.recovery_codes_left <= FEW_CODES", "s.recovery_codes_left < 0", VITEST),
    ("the new app is confirmed with the trimmed code", "src/account.tsx", "api.confirmEnrollment(code.trim())",
     "api.confirmEnrollment(code)", VITEST),
    ("cancelling the binding forgets the key", "src/account.tsx", "onCancel={() => setEnrollment(null)}", "onCancel={() => {}}",
     VITEST),
    ("the chosen role is sent", "src/account.tsx", "api.updateAdmin(admin.id, { role })", "api.updateAdmin(admin.id, { role: admin.role })",
     VITEST),
    ("a disabled account is enabled", "src/account.tsx", "{ disabled: !disabled }", "{ disabled: true }", VITEST),
    ("one's own account is marked before a change", "src/account.tsx", "{self && <p", "{false && <p", VITEST),
    ("a change of one's own account signs out", "src/account.tsx", "if (self) {\n      onEnded();", "if (false) {\n      onEnded();",
     VITEST),
    ("the sign-out says why", "src/App.tsx", 'onEnded={() => logout("ended")}', "onEnded={() => logout()}", VITEST),
    ("a new account starts with the least role", "src/account.tsx", 'useState<Role>("read_only")', 'useState<Role>("operator")', VITEST),
    ("the new account's password is forgotten", "src/account.tsx", '      setPassword("");\n      onCreated(name);',
     "      onCreated(name);", VITEST),
    ("the focus moves to a new screen's heading", "src/ui.tsx", "    ref.current?.focus();\n  }, []);\n  return (\n    <h1",
     "  }, []);\n  return (\n    <h1", VITEST),
    # API tokens (step 6г-2, ADR-0017, ADR-0018).
    ("only Administrators manage tokens", "src/ui.tsx",
     'manageTokens: (role: Role) => role === "administrator",', "manageTokens: (_role: Role) => true,", VITEST),
    ("the token list reads the next page", "src/tokens.tsx", "api.tokens(TOKENS_PAGE, after)", "api.tokens(TOKENS_PAGE, null)", VITEST),
    ("a revoked token is not offered for revoking", "src/tokens.tsx", "const live = (k: ApiToken) => !k.revoked_at &&",
     "const live = (k: ApiToken) =>", VITEST),
    ("an expired token says so", "src/tokens.tsx", "new Date(k.expires_at).getTime() <= Date.now() ? t(\"tokens.expired\")",
     "false ? t(\"tokens.expired\")", VITEST),
    ("a token needs a scope", "src/tokens.tsx", "if (wanted.length === 0) {", "if (false) {", VITEST),
    ("rights scopes need an integration", "src/tokens.tsx", 'if (wanted.some(rightsScope) && bot === "") {', "if (false) {", VITEST),
    ("no integration is sent without one", "src/tokens.tsx", "...(bot ? { integration: bot } : {})", "integration: bot", VITEST),
    ("the token name is trimmed", "src/tokens.tsx", "const label = name.trim();", "const label = name;", VITEST),
    ("revoking asks first", "src/tokens.tsx", "onClick={() => setAsking(k)}", "onClick={() => confirmRevoke(k)}", VITEST),
    ("cancelling the question revokes nothing", "src/tokens.tsx", "onClick={() => setAsking(null)}", "onClick={() => confirmRevoke(asking)}",
     VITEST),
    ("the shown token is dropped when saved", "src/tokens.tsx", "onClick={() => setIssued(null)}", "onClick={() => {}}", VITEST),
    ("the token is copied", "src/tokens.tsx", "await navigator.clipboard.writeText(issued.token);", "", VITEST),
    ("a block that appears away from its button takes the focus", "src/ui.tsx",
     "  useEffect(() => {\n    ref.current?.focus();\n  }, []);\n  return (\n    <h3", "  return (\n    <h3", VITEST),
    ("the list is read again after revoking", "src/tokens.tsx", "      list.reload();\n    });", "    });", VITEST),
    # The recovery mode banner (ADR-0024 п. 3, step 8в).
    ("every page carries the recovery banner", "src/shell.tsx", "      <RecoveryBanner role={me.role} recovery={recovery} />\n", "", VITEST),
    ("the recovery mark is shown", "src/recovery.tsx", "if (state.data.recovery_mode === null) return message;",
     "return message;", VITEST),
    ("a failed recovery check is shown", "src/recovery.tsx", 'if (state.kind === "failed") {', "if (false) {", VITEST),
    ("the phase of the recovery is named", "src/recovery.tsx", "mark.phase === 2 ?", "false ?", VITEST),
    # What the nodes reported after the restore (A2 step 9в-2).
    ("the banner shows the collected evidence", "src/recovery.tsx",
     "      {evidence && <Collected report={evidence} phase={mark.phase} />}\n", "", VITEST),
    ("the silent nodes are named", "src/recovery.tsx", "silent.length > 0 &&", "false &&", VITEST),
    ("silent nodes beyond ten are counted", "src/recovery.tsx", "silent.length > SILENT_SHOWN\n", "false\n", VITEST),
    ("a reported node is not called silent", "src/recovery.tsx", "n.evidence === null", "true", VITEST),
    ("a node card shows its evidence", "src/nodes.tsx", "      <NodeEvidence nodeId={node.id} role={role} recovery={recovery} />\n", "", VITEST),
    ("the card finds its own node", "src/recovery.tsx", "(n) => n.node_id === nodeId", "(n) => n.node_id !== nodeId", VITEST),
    ("a silent node is told from an unlisted one", "src/recovery.tsx", "      {!entry ? (", "      {false ? (", VITEST),
    ("no evidence section outside recovery mode", "src/recovery.tsx",
     'state.kind !== "ready" || !state.data.recovery_mode || !state.data.evidence', 'state.kind !== "ready"', VITEST),
    ("an unconfirmed version is not shown as a number", "src/recovery.tsx", "a.version > 0 ? a.version", "true ? a.version", VITEST),
    # Rights confirmed by hand (A2 step 9е-3).
    ("the banner opens the rights to reconcile", "src/recovery.tsx", "      <RightsToggle role={role} />\n", "", VITEST),
    ("only an Administrator confirms rights", "src/ui.tsx", 'confirmRights: (role: Role) => role === "administrator",',
     "confirmRights: (role: Role) => true,", VITEST),
    ("nothing left is said so", "src/recovery.tsx", "page.unreconciled === 0 ? (", "false ? (", VITEST),
    ("a reason is required", "src/recovery.tsx", '      if (why === "") {\n', "      if (false) {\n", VITEST),
    ("a long reason is refused", "src/recovery.tsx", "      if ([...why].length > MAX_REASON) {\n", "      if (false) {\n", VITEST),
    ("the version shown is sent", "src/recovery.tsx", "api.confirmRight(right.id, right.version, why)",
     "api.confirmRight(right.id, 1, why)", VITEST),
    ("the list is read again after a confirmation", "src/recovery.tsx", "setChosen(null); list.reload(); }}",
     "setChosen(null); }}", VITEST),
    ("a confirmed right is said so", "src/recovery.tsx", "{done && <Notice>", "{false && <Notice>", VITEST),
    ("the next page of rights is offered", "src/recovery.tsx", "<More shown={list.hasMore}", "<More shown={false}", VITEST),
    # The upload of the EpochAdvance (A2 step 9г-2).
    ("the upload is for an Administrator in phase 1", "src/recovery.tsx",
     "evidence && mark.phase === 1 && can.advanceEpoch(role) &&", "evidence &&", VITEST),
    ("only an Administrator uploads", "src/ui.tsx", 'advanceEpoch: (role: Role) => role === "administrator",',
     "advanceEpoch: (role: Role) => true,", VITEST),
    ("the command signs above the highest epoch", "src/recovery.tsx", "`-to-epoch ${report.max_epoch + 1}`",
     "`-to-epoch ${report.max_epoch}`", VITEST),
    ("the command names this panel", "src/recovery.tsx", "`-panel-id ${state.data.ca_fingerprint}`", "`-panel-id`", VITEST),
    ("the upload asks for a confirmation", "src/recovery.tsx", "    void attempt(async () => {\n      if (!file) {",
     "    void (async () => {\n      if (!file) {", VITEST),
    ("the file is sent as it is", "src/recovery.tsx", "await api.advanceEpoch(await file.text());",
     "await api.advanceEpoch((await file.text()).trim());", VITEST),
    ("the banner is read again after the upload", "src/recovery.tsx", "      onAccepted();\n", "", VITEST),
    ("a file is required", "src/recovery.tsx", "      if (!file) {\n        throw", "      if (false) {\n        throw", VITEST),
    ("a large file is refused before sending", "src/recovery.tsx", "if (file.size > MAX_ADVANCE_BYTES) {", "if (false) {", VITEST),
    ("phase 2 names the new epoch", "src/recovery.tsx", "        {phase === 2\n", "        {false\n", VITEST),
    # Declaring a silent node unreachable (A2 step 9ж-2).
    ("only Administrators declare a node unreachable", "src/ui.tsx",
     'declareUnreachable: (role: Role) => role === "administrator",', "declareUnreachable: () => true,", VITEST),
    ("only in phase two", "src/unreachable.tsx", "mark.phase !== 2 || ", "", VITEST),
    ("a reporting node is not offered", "src/unreachable.tsx", "entry.evidence !== null || ", "", VITEST),
    ("an older panel cannot declare", "src/unreachable.tsx", "entry.unreachable !== null", "false", VITEST),
    ("a declaration needs a reason", "src/unreachable.tsx", "if (!why)", "if (false)", VITEST),
    ("the declaration limit counts characters", "src/unreachable.tsx", "[...why].length", "why.length", VITEST),
    ("a returned node stops the retry", "src/unreachable.tsx", "node?.evidence !== null || ", "", VITEST),
    ("a different restore stops the retry", "src/unreachable.tsx",
     "current.recovery_mode?.restore_id !== restoreId || current.recovery_mode.phase !== 2 ||\n          current.evidence?.restore_id !== restoreId || ",
     "current.recovery_mode?.phase !== 2 || ", VITEST),
    ("the trimmed reason is sent", "src/unreachable.tsx", "api.declareUnreachable(entry.node_id, why)",
     "api.declareUnreachable(entry.node_id, reason)", VITEST),
    ("the declaration belongs to this node", "src/unreachable.tsx", "reply.node_id !== entry.node_id || ", "", VITEST),
    ("the deadline is the lease term", "src/unreachable.tsx", "formatTime(lang, record.leases_until)",
     "formatTime(lang, record.declared_at)", VITEST),
    ("the original declaration is shown on repeat", "src/unreachable.tsx", "result.already ?", "false ?", VITEST),
    ("TOTP fields are distinct across actions", "src/confirm.tsx", "const id = useId();", 'const id = "shared";', VITEST),
    # Finishing recovery (A2 step 9з-2).
    ("finish: review takes keyboard focus", "src/finishRecovery.tsx", "if (review) consequences.current?.focus();",
     "if (review) {}", VITEST),
    ("finish: cancelling restores keyboard focus", "src/finishRecovery.tsx", "else if (wasReviewing.current) opener.current?.focus();",
     "else if (wasReviewing.current) {}", VITEST),
    ("finish: a failed request restores only lost submission focus", "src/finishRecovery.tsx",
     "if (error !== null && !box && returnFocus.current && document.activeElement === document.body)", "if (false)", VITEST),
    ("finish: deliberate focus navigation is remembered", "src/finishRecovery.tsx",
     "if (event.target !== confirm.current) returnFocus.current = false;", "if (false) returnFocus.current = false;", VITEST),
    ("finish: refresh is not a failed submission", "src/finishRecovery.tsx",
     "error !== null && !box && returnFocus.current", "!box && returnFocus.current", VITEST),
    ("finish: a second submit is blocked before a render", "src/finishRecovery.tsx",
     "submitting.current || locked ||", "locked ||", VITEST),
    ("finish: admin only", "src/ui.tsx", 'finishRecovery: (role: Role) => role === "administrator",',
     "finishRecovery: () => true,", VITEST),
    ("finish: phase two only", "src/finishRecovery.tsx", "mark.phase === 2 && ", "", VITEST),
    ("finish: matched evidence", "src/finishRecovery.tsx", "report?.restore_id !== id ||", "", VITEST),
    ("finish: accepted epoch", "src/finishRecovery.tsx", "&& c.epoch_ready;", ";", VITEST),
    ("finish: all nodes", "src/finishRecovery.tsx", " && c.pending_nodes === 0", "", VITEST),
    ("finish: all rights", "src/finishRecovery.tsx", " && c.pending_rights === 0", "", VITEST),
    ("finish: integration completion", "src/finishRecovery.tsx", " && c.pending_integrations === 0", "", VITEST),
    ("finish: recheck on TOTP retry", "src/finishRecovery.tsx", "!checksFor(await api.recoveryMode(), id)?.ready",
     "false", VITEST),
    ("finish: original restore id", "src/api.ts", '"/api/v1/recovery-mode/finish", { restore_id: restoreId }',
     '"/api/v1/recovery-mode/finish", {}', VITEST),
    ("finish: receipt id", "src/finishRecovery.tsx", " && reply.restore_id === id", "", VITEST),
    ("finish: positive receipt", "src/finishRecovery.tsx", "reply.finished === true && ", "", VITEST),
    ("finish: verify mode cleared", "src/recovery.tsx",
     " && state.data.recovery_mode === null && state.data.evidence === null", "", VITEST),
    ("finish: refresh dashboard", "src/dashboard.tsx", " key={alertRevision}", "", VITEST),
]


def main() -> int:
    caught, failed = 0, []
    for name, rel, anchor, replacement, check in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "web"
            shutil.copytree(WEB, copy, ignore=shutil.ignore_patterns("node_modules", "__pycache__"), symlinks=True)
            if (WEB / "node_modules").exists():
                (copy / "node_modules").symlink_to(WEB / "node_modules")
            target = copy / rel
            text = target.read_text(encoding="utf-8")
            if text.count(anchor) != 1:
                failed.append(f"{name}: anchor found {text.count(anchor)} times")
                continue
            target.write_text(text.replace(anchor, replacement, 1), encoding="utf-8")
            result = subprocess.run(CHECKS[check], cwd=copy, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                failed.append(f"{name}: SURVIVED")
                print(f"SURVIVED {name}")
            else:
                caught += 1
                print(f"CAUGHT {name}")
    print(f"{caught}/{len(CASES)} UI mutations caught")
    for f in failed:
        print(f, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
