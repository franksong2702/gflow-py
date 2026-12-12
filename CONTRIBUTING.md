# Traffic and reliability

Keep request volume low by default. Justify each background request, retry and polling loop in the PR. Describe what starts it, what stops it, and how it handles account pauses and ambiguous submissions. Favor explicit user intent over speculative refreshes. Treat extra throughput as opt-in and document the risk of faster settings.

Use offline tests with isolated profiles, fake clients and controlled clocks. Never make live generation a CI prerequisite. When defaults change, update README, CHANGELOG and affected tests in the same PR.
