# Milestone 3

Read /spec/README.md first. Treat /spec as read-only and write your own app in /app.

## Contract map

Use `python3 /spec/contract_map.py` to inventory your generated Python routes and browser controls against `/spec/contracts.txt`. Run it once after writing the first core routes, again once the browser is wired, and once after fixing a gap. Its compact output groups missing items. Add `--all` to list every missing name. Start with a gap that unlocks several features. Confirm it against the staff contract and the running app before repairing it. A probable or missing declaration can be a handwritten dispatcher the scanner could not follow. A selector in source can still belong to a control that never works.

Use the inventory to keep the whole app in scope. For example, finish the message path from HTTP POST to durable cross-node read, WebSocket delivery, and the browser message row before assuming it is complete. Auditing the list of configured routes or counting HTML selectors alone cannot demonstrate the behavior.
