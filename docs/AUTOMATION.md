# Choosing an automation path

Reviewed 2026-12-12 for [#114](https://github.com/franksong2702/gflow-py/issues/114). This is a documentation review. No account entitlements or paid requests were tested.

## What needs to survive the handoff?

| Need | Flow Agent | Gemini API | gflow-py |
| --- | --- | --- | --- |
| Keep an existing Flow project | Saves generated media into the open project | No documented mapping found for Flow project IDs, media IDs or timelines | Uses the web session and its project IDs |
| Use Flow credits | Media generation consumes Flow credits. Agent queries have separate limits | Check the API project's billing tier and model price independently | Uses the signed-in Flow account. Local estimates can differ from actual charges |
| Let an external agent submit a job | Google describes an interactive assistant in Flow. No public remote submission contract was found in the reviewed documentation | Documented programmatic image and video generation | CLI and MCP with a desktop browser for guarded operations. Web behavior can change |
| Recover an interrupted plan | Check the open project for results | Keep provider-specific handles and artifacts. No verified import of existing Flow jobs | Resume the original batch key. Reconcile uncertain submissions before retrying |

Google documents [Flow Agent settings, project saves and credit use](https://support.google.com/flow/answer/17093911?hl=en). Its confirmation preference applies within Flow. It does not establish an external API contract.

The Gemini API documents [Nano Banana images](https://ai.google.dev/gemini-api/docs/image-generation) and [Omni Flash video generation and editing](https://ai.google.dev/gemini-api/docs/video). The latter says the Gemini API Veo 3.1 Preview has shut down. Do not infer changes to Flow from that notice or copy model aliases between providers. Check [project billing](https://ai.google.dev/gemini-api/docs/billing) and [model prices](https://ai.google.dev/gemini-api/docs/pricing) before selecting an API model.

## Recommendation

Keep existing Flow projects on their original account and provider. If a supported programmatic interface is the overriding requirement for a new project, evaluate a separate Gemini API adapter with explicit provider selection, its own budget and independent job storage. No such adapter is shipped here. A pause, timeout or uncertain charge must never automatically redirect work to another account or billing system.

## Measuring reliability

For [#40](https://github.com/franksong2702/gflow-py/issues/40), use ordinary authorized work. Do not generate extra samples to reach a threshold. Record the installed versions, observation window and counts alongside every rate. Use [the local report](MCP_CONNECTOR_LIMITS.md#local-usage-reports) with one profile and avoid double counting overlapping day and week windows.

| Proposed target | Evidence to report |
| --- | --- |
| At least 98% of terminal generation attempts completed | Completed divided by terminal attempts, including rejections. List unresolved attempts separately |
| At least 95% of MCP plans completed | Completed divided by observed starts. Include active, cancelled and blocked plans in the denominator. Report missing starts separately |
| At least 95% completed without intervention | Report the revision-1 proxy and independently review actual interventions. CLI returns and ordinary MCP resumes cannot establish this alone |
| Zero duplicate paid submissions and zero automatic retries after a challenge | Review submission history, checkpoints and available billing evidence. Missing records remain unknown |
| All failures classified | Compare failures with attributed reasons and explicitly count unclassified outcomes |

A manual success verifies that request only. A successful catalog read cannot validate a guarded generation. If a challenge occurs, leave the profile paused and preserve the checkpoint. Review the account and any outstanding work before an operator considers resuming. Never use a timer alone as evidence of recovery.
