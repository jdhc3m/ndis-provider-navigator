# Research: the fixed workflow versus the model-driven agent

Generated 2026-12-16 by `scripts/research_compare.py` against `gemini-3.5-flash-lite` over 10 golden providers. Both modes read the same register, website pages, business register and catalogue, and both dossiers are composed by the same pure `compose_dossier` function. The fixed workflow runs the ticket 21 graph; the agent runs the two-node tool-calling loop of ticket 24.

## Headline

| Mode | Service recall | Register facts correct | Model calls | Tool calls | Rejected tool calls | Tokens (in/out) | Cost at list price | Median seconds | Runs hit a limit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| fixed | 95.7% | 10/10 | 43 | 0 | 0 | 85824/8150 | $0.0461 | 23.8 | 0 |
| agent | 94.7% | 10/10 | 89 | 84 | 0 | 135543/6078 | $0.0559 | 44.1 | 5 |

## Where the modes differ

| Provider | Fixed services | Agent services | Fixed model calls | Agent model calls | Why |
| --- | --- | --- | --- | --- | --- |
| Adapt Housing | specialist_disability_accommodation | specialist_disability_accommodation | 4 | 7 | same evidence, different cost |
| Advance Care Solutions | behaviour_support | behaviour_support | 3 | 11 | same evidence, different cost |
| Plan Partners - Queensland | plan_management | plan_management | 3 | 7 | same evidence, different cost |
| Sunnysights Independent Living | community_access, personal_care, supported_independent_living | community_access, personal_care, supported_independent_living | 6 | 10 | same services; agent hit max_agent_steps |
| Nexus Care Services | behaviour_support, community_access, employment, personal_care, supported_independent_living, transport | behaviour_support, community_access, employment, personal_care, supported_independent_living, transport | 6 | 8 | same evidence, different cost |
| Sisters in the City | community_access, employment, nursing, personal_care, support_coordination, transport | community_access, employment, nursing, personal_care, support_coordination, transport | 2 | 10 | same services; agent hit max_agent_steps |
| Aspire Early Intervention Brisbane | behaviour_support, early_childhood, occupational_therapy, psychology, speech_pathology | behaviour_support, early_childhood, occupational_therapy, psychology, speech_pathology | 6 | 8 | same evidence, different cost |
| Diverse Disability Services | community_access, nursing, personal_care, specialist_disability_accommodation, supported_independent_living | community_access, nursing, personal_care, specialist_disability_accommodation, supported_independent_living | 5 | 9 | same services; agent hit max_agent_steps |
| VISION & GOALS PTY LTD (NDIS & MENTAL HEALTH SERVICES | behaviour_support, community_access, employment, nursing, occupational_therapy, personal_care, speech_pathology, support_coordination, transport | behaviour_support, community_access, employment, nursing, occupational_therapy, personal_care, support_coordination, transport | 6 | 9 | agent missed speech_pathology; hit max_agent_steps |
| KS Life Care (QLD) | community_access, personal_care, transport | community_access, personal_care, transport | 2 | 10 | same services; agent hit max_agent_steps |

## Recommendation

The agent found fewer of the labelled services (94.7% vs 95.7%), at 1.2× the fixed cost, and made 89 model calls versus 43. Keep the fixed workflow as the default: the agent spent more and found less. The measurement is the point — the agent is not automatically the better design.
