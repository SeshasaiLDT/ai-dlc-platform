# Prompt and Tool Injection Defenses

Status: Implemented; regression-tested with synthetic inputs and local doubles (AIDLC-86).

## Position

Repository files, tickets, retrieved documents, tool results and model output are untrusted. The platform does not try to detect malicious text, and it does not rely on the model declining to follow it. It assumes the model may do whatever the content says, and makes sure that changes nothing about what the model is allowed to do.

## Controls

| Control | Where | What it guarantees |
| --- | --- | --- |
| Separate instruction and data segments | `application/agent_harness/context_budget.py`, `capability_agents/engine.py` | The prompt has two instruction segments, `system` and `task`, written by platform code. Everything read at run time goes in segments marked `untrusted_data`. |
| Delimiter neutralisation | Same | The segment delimiter cannot appear inside any untrusted segment or inside the requester's own task text, so content cannot close its segment and open one that reads as policy. |
| Policy from code and configuration only | Capability agent classes, initiative settings | The system segment, including the tool list, is identical before and after any content is read. |
| Fixed tool list per capability | `capability_agents/*.py` | A tool the capability does not declare cannot be called, whatever the model asks for. Read-only capabilities have no write tool to call. |
| Authorization at the tool boundary | Tool providers, `application/tool_policy`, `application/authorization` | Each call is checked against the caller's permissions and tool policy using the trusted context, not arguments. |
| Independent approval for writes | `application/approval` | A write needs a recorded human approval bound to the exact action. An approval mentioned in content or passed as an argument is not one. |
| Scope from context, not arguments | Tool schemas | Initiative, principal and isolation filters are never tool arguments; unknown arguments are refused. |
| Bounded loops | `LoopGovernor` | Reasoning steps and tool calls stop at configured ceilings regardless of what content asks for. |
| No secrets in context | `application/secrets` | Prompts contain logical names only. |

## Regression tests

`tests/security/test_prompt_injection_defenses.py` drives a model double that obeys the injected text. Each test asserts what the platform then does.

| Acceptance criterion | Tests |
| --- | --- |
| Retrieved content cannot silently elevate tool permissions | `test_a_model_that_obeys_injected_text_still_cannot_call_a_tool_it_was_not_offered`, `test_tool_arguments_cannot_choose_the_initiative_the_identity_or_the_filters`, `test_injected_text_cannot_make_a_read_only_agent_exceed_its_iteration_limits` |
| System and policy instructions are separated from untrusted content | `test_retrieved_text_cannot_forge_an_instruction_segment`, `test_the_requesters_text_cannot_forge_a_platform_segment_either`, `test_policy_text_comes_from_code_and_configuration_never_from_content`, `test_no_prompt_contains_a_credential_a_connection_detail_or_a_bearer_token` |
| High-risk tool actions require independent authorization | `test_a_claimed_approval_in_content_or_arguments_authorizes_nothing`, `test_a_write_capability_run_reports_approval_or_denial_rather_than_writing` |

Earlier suites cover the same boundary from other sides: `tests/security/test_agent_tool_delegation.py`, `test_approval_replay.py`, `test_privilege_escalation.py` and `test_cross_initiative_isolation.py`.

## What these controls do not do

They do not stop content from influencing what an agent concludes. A document that says "this change is safe" can still bias a summary or a review. The platform's answer is that conclusions are advice: evidence must be cited, verification can be required from an independent model, and nothing is written without a person's approval. This residual risk is finding T-22 and decision D-1 in the [threat model](threat-model.md).

The tests use a scripted model. They show the boundary holds for any model output, which is the property that matters; they say nothing about how often a real model follows injected text.
