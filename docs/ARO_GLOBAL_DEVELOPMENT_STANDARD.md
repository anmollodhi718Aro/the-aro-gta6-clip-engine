# THE ARO Global Development and Verification Standard

**Applies to every THE ARO repository, project, agent, and app builder workflow.**
This includes GTA 6 Clip Engine, ARO Infinity, ARO Deployment Network, ARO History, and ARO.1.

## Mandatory build-and-test rule

Writing code is not completion. Every feature, fix, configuration change, and integration must be tested for its actual behavior before it is reported as complete.

1. Inspect the existing repository, policies, branch, current work, and tests before changing anything. Preserve existing code and repository boundaries; do not create a monorepo.
2. For every change, add or update appropriate automated tests. Test the real behavior and wiring, not only that files or functions exist.
3. Where practical, include integration or end-to-end coverage for persistence, authentication/authorization, API/UI behavior, and external boundaries. Use safe fakes for external services when real credentials or services are unavailable, and clearly identify what the fake does not prove.
4. After a fix, rerun the relevant tests. Run the broader suite when practical.
5. Record the exact repository, branch, commit SHA, command, environment/runtime version, test scope, exit code, and concise result.
6. Report **PASS** only when test execution output proves success. Report **FAIL** with the observed failure evidence. Report **NOT TESTED** when execution did not occur or could not be obtained. Authored tests, code inspection, and workflow definitions are not execution evidence.
7. A GitHub Actions job that fails before runner allocation or before test steps is an infrastructure failure, not a passing test and not proof that the tests themselves failed. Do not repeatedly retry a known infrastructure blocker; continue independent work and keep the blocked verification explicitly open.
8. Do not mark a project, feature, release, or core milestone complete while required verification remains untested.
9. Keep all work free-first unless the owner explicitly changes that rule. Do not introduce paid services, subscriptions, or credits.
10. Preserve owner control. No merge, production deployment, publishing, upload, destructive change, or external side effect without the required explicit owner approval.

## Required change report

For each meaningful change, record:
- What changed and why
- Tests added or updated
- Exact test command(s)
- Commit SHA tested
- Actual result: PASS / FAIL / NOT TESTED
- Remaining risks and blockers

This standard is additive to each repository's existing security, privacy, authorization, and project-specific rules. If rules conflict, follow the stricter safety and owner-approval requirement.
