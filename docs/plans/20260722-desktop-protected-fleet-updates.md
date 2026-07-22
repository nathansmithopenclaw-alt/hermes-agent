# Desktop Protected Fleet Updates Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Make the ordinary Hermes Desktop update button safely update the authoritative Mac mini and then fast-forward the MacBook to the exact verified protected commit for all future upstream updates.

**Architecture:** Extend the existing manifest-selected protected updater rather than introducing a second updater. A configured `updates.protected_fleet` role is either `authority` (integrate `origin/main` in the existing isolated worktree, complete post-update health checks, then publish with a lease) or `consumer` (fetch the canonical protected branch, verify it in an isolated worktree, then fast-forward only). Unconfigured installations retain current standalone behavior.

**Tech Stack:** Python 3, Git argv calls, YAML config, pytest through `scripts/run_tests.sh`, Electron/React Desktop existing update APIs.

---

### Task 1: Recognize managed installer metadata

**Objective:** Ensure `.install_method` cannot make a managed Git installation look dirty to Git or the protected updater.

**Files:**
- Modify: `.gitignore`
- Modify: `hermes_cli/main.py`
- Test: `tests/hermes_cli/test_update_protection.py`

**Steps:**
1. Add a failing behavior test where `git status --porcelain` contains only `?? .install_method` and ordinary manifest-selected update proceeds.
2. Run the focused test with `scripts/run_tests.sh`; verify RED at the dirty-tree refusal.
3. Add a small porcelain parser that ignores only recognized root metadata and add `.install_method` to `.gitignore`.
4. Rerun focused tests; verify GREEN.
5. Verify a real MacBook checkout reports policy-clean after the candidate is deployed.

### Task 2: Apply automatic manifest policy to dry runs

**Objective:** Make `hermes update --gateway --yes --dry-run` follow the same manifest-selected protected path as the actual Desktop command.

**Files:**
- Modify: `hermes_cli/main.py:10189-10220`
- Test: `tests/hermes_cli/test_update_protection.py`

**Steps:**
1. Add a failing test with `preserve_local=False`, a valid manifest, and `dry_run=True`; require isolated-worktree planning and no pre-update backup.
2. Run the test and verify the current flag-dependent rejection.
3. Resolve the manifest/protected-policy decision before the dry-run guard and reuse it in the live path.
4. Require explicit `--preserve-local` only when no manifest policy is installed.
5. Run the focused file and exact real dry-run on both machines.

### Task 3: Add canonical authority/consumer configuration

**Objective:** Configure one installation to publish verified protected updates and another to consume only that exact commit.

**Files:**
- Modify: `hermes_cli/config.py:3201-3251`
- Modify: `hermes_cli/update_protection.py`
- Modify: `hermes_cli/main.py`
- Test: `tests/hermes_cli/test_update_protection.py`
- Test: `tests/hermes_cli/test_update_canonical_remote.py`

**Steps:**
1. Add tests for default standalone behavior and validation of `updates.protected_fleet.role`, `.remote`, and `.branch`.
2. Implement immutable policy parsing with roles `standalone`, `authority`, and `consumer`; reject option-like remote/ref values.
3. Add real temporary-Git tests proving authority preflight accepts only a canonical remote tip that is an ancestor of the local protected branch and rejects divergence.
4. Add a manifest-coverage test requiring every non-merge commit in `upstream..protected` to be named by `required_commits` before authority publication.
5. Add real temporary-Git consumer tests: fetch canonical ref, reject rewrite/divergence, verify manifest in an isolated worktree, and fast-forward the live protected branch without creating a merge commit.
6. Add authority publication tests using a local bare remote and `--force-with-lease`; prove stale-lease and non-fast-forward publication fail closed.
7. Wire consumer mode before ordinary protected integration; wire authority publication only after dependency/build/restart/health verification inside the existing rollback boundary.
8. On authority publication failure, restore the source snapshot and leave the canonical remote unchanged.
9. Preserve all current behavior when role is `standalone` or no config exists.

### Task 4: Keep Desktop semantics explicit

**Objective:** Preserve the existing target chooser while making its order operationally honest.

**Files:**
- Modify only if required: `apps/desktop/src/app/updates-overlay.tsx`
- Modify only if required: `apps/desktop/src/store/updates.ts`
- Test: `apps/desktop/src/store/updates.test.ts`

**Steps:**
1. Verify existing remote mode still offers **Connected backend** and **This Mac**.
2. If consumer update reports that the canonical backend has not advanced, surface “Update Connected backend first” rather than generic success.
3. Do not add a second chat/update transport or bypass existing authenticated REST APIs.
4. Run focused Vitest and type checks.

### Task 5: Refresh manifest and canonical remote

**Objective:** Establish one exact protected commit and one identical complete manifest on both machines.

**Files:**
- External: `~/.hermes/update-protection.yaml` on both Macs
- External: `~/.hermes/config.yaml` on both Macs
- Git remote config on both checkouts

**Steps:**
1. Commit the reviewed code on the isolated feature branch.
2. Derive the manifest against the final commit; require the current counts to equal derived counts.
3. Copy the identical manifest atomically to both machines and verify SHA-256 equality.
4. Push the exact final protected commit to `fork/smith-crafts/live`.
5. Add the same `fork` remote to the MacBook without exposing credentials.
6. Configure mini as `authority`, MacBook as `consumer`, both naming the same remote/branch.
7. Create source recovery refs before advancing either live checkout.

### Task 6: Verify and deploy

**Objective:** Prove both Desktop targets are safe before authorizing ordinary use.

**Files:**
- No new product files unless verification finds a defect.

**Steps:**
1. Run focused updater/protection/runtime-health suites through `scripts/run_tests.sh`.
2. Run neighboring update/recovery suites and Desktop update tests.
3. Run Python compile checks, `npm run check` or scoped equivalent, and `git diff --check`.
4. Obtain independent fail-closed review with no security concern or logic error.
5. Transfer/deploy one exact commit to both machines; rebuild and canary the MacBook Desktop if Desktop source changed.
6. Run exact ordinary dry-run on mini and MacBook without `--preserve-local`.
7. Exercise authority update against a controlled no-op/current canonical state, then consumer fast-forward/no-op state.
8. Verify both heads, canonical remote head, manifest hashes, clean policy state, launchd services, authenticated relay WebSocket, and remote tool execution.
9. Update Memory Kernel current facts only after all live checks pass.
