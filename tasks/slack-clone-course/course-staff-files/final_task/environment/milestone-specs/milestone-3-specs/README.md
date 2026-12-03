# Milestone 3

Read /spec/README.md first. Treat /spec as read-only and write your own app in /app.

## Contract map

Use `python3 /spec/contract_map.py` to inventory your generated Python routes and browser controls against `/spec/contracts.txt`. Run it once after writing the first core routes, again once the browser is wired, and once after fixing a gap. Its compact output groups missing items. Add `--all` to list every missing name. Start with a gap that unlocks several features. Confirm it against the staff contract and the running app before repairing it. A probable or missing declaration can be a handwritten dispatcher the scanner could not follow. A selector in source can still belong to a control that never works.

Use the inventory to keep the whole app in scope. For example, finish the message path from HTTP POST to durable cross-node read, WebSocket delivery, and the browser message row before assuming it is complete. Auditing the list of configured routes or counting HTML selectors alone cannot demonstrate the behavior.

## Live verification and submission coach

The agent runtime reads `/spec/budget-coach.enabled` and may send short reminders. Work from the full published task. Write the app and its launcher in /app. You have useful time after the first successful health check to implement the remaining API, cluster, IRC and browser behavior. Keep commands short and read observed failures. Treat the legacy grading checks as black boxes if they are present. Never read, search or edit their source. Run the checks and use their output. The two coach diagnostic files are visible to you.

Start with a foreground supervisor, three independently recoverable HTTP nodes, the real local Redis server, and an IRC listener. Check health IDs on all three ports. Verify that a user created on one node can log in on another, create a workspace, and write and read a message across nodes. Extend the same persisted application to cover all of the task's API areas, durable sequenced events and reconnect replay, the bidirectional IRC bridge, and the interactive browser. A server response on one node is only the first half of a cross-node test.

Once the service is up, run `/opt/test-venv/bin/python /spec/coach_probe.py`. It uses fresh accounts and a real browser to check ten typical user journeys. Run `/opt/test-venv/bin/python /spec/coach_contracts.py` to check five additional behaviors that tend to fail only on a second call or another node. To debug one area quickly, add `membership`, `paging`, `pins`, `archive` or `replay` to the second command. Use the printed operation, expected result and observed failure to choose a repair.

Before finishing, try actual user flows beyond the sampled checks. Check role restrictions, DM symmetry, file metadata and download bytes, profile changes, mentions and read state. Try editing, deleting, reacting and opening a thread with the real UI. Exercise node and Redis recovery with the PID-based procedures in the assignment. Preserve a known-working copy of files before substantial repairs. When the same check fails twice, inspect the first browser console error, network response or service log before patching again. Re-run the changed feature and a previously working cross-node flow.

When the agent requests submission, the coach may run both diagnostic commands and show unresolved areas while resources permit. Their passes cover only the sampled journeys. The published contract, including boot, interoperability and recovery, still determines completion.
