# AI SRE agents: vendor architecture and evidence (research date 2026-12-08)

Tags: [doc] vendor/official documentation; [vendor-claim] vendor marketing or vendor-authored; [independent] third party measurement; [anecdote] single user report.
Provenance note: every URL below was returned by the WebIQ web/browse tool in this session (full page via browse for the ones marked FULL, search-result excerpt otherwise). Excerpt-only pages were NOT read end to end. Aggregator/listicle sites (many are vendors selling their own AI SRE) are low trust and flagged.

## 1. Azure SRE Agent (primary focus)

### Trigger / ingestion
- [doc] Receives alerts from Azure Monitor Alerts, PagerDuty, ServiceNow; also ICM (Microsoft internal) per GA blog. Also scheduled tasks and interactive chat. Per-incident "incident response plan" holds instructions and run mode. https://learn.microsoft.com/en-us/azure/sre-agent/overview (FULL)
- [doc] Flow: receive alert, query observability (App Insights, Log Analytics, connected platforms), root-cause hypothesis, propose mitigation, create/update ticket with approval action. Same URL.
- [anecdote] GitHub issue #41: repeat firings of the same Azure Monitor alert rule are appended to the existing thread for 7 days instead of creating a new incident (collaborator says by design, to cut duplicate incidents). A user saw "missing" incidents. https://github.com/microsoft/sre-agent/issues/41 (excerpt)

### Data / tools read
- [doc] Azure Monitor, App Insights, Log Analytics, ADX/Kusto, GitHub, Azure DevOps, Teams, Outlook; MCP servers (Datadog, Splunk, New Relic, Dynatrace, Elastic preconfigured; any custom MCP); skills; Python tools; hooks; custom agents. Overview URL above.
- [doc] Each agent has its own micro-VM sandbox for tool execution, separate from the reasoning loop; secretless (credentials injected per tool call); thread-scoped sandbox sessions. https://learn.microsoft.com/en-us/azure/sre-agent/security-overview and https://sre.azure.com/docs/concepts/security-overview (excerpts)
- [doc] Tool invocation history including summarized results is persisted in the conversation thread (raw query payloads discarded). sre.azure.com security page above.

### Permissions model and run modes
- [doc] Two separate controls, both must allow an action: permission level (what RBAC the managed identity has) and run mode (whether it asks). https://learn.microsoft.com/en-us/azure/sre-agent/run-modes (excerpt)
- [doc] Permission level chosen at creation per resource group: Reader (default; core monitoring roles + reader roles; write needs temporary elevation) vs Privileged (contributor-type roles; acts directly). Identity = user-assigned managed identity (or Entra agent identity). https://learn.microsoft.com/en-us/azure/sre-agent/permissions and .../manage-permissions (excerpts)
- [doc] If MI lacks permission, the agent asks for temporary access via Entra On-Behalf-Of; only users with SRE Agent Administrator role (work/school account) can authorize OBO; permission not retained. permissions URL.
- [doc] Run modes: Review (default; Approve/Deny) and Autonomous; configurable per response plan and per scheduled task, global default at creation. A ReadOnly level is mentioned on the mitigation page. Microsoft recommends: start Review, observe 2-4 weeks, switch recurring patterns to Autonomous; prod incidents and security alerts Review, staging/dev and daily health checks Autonomous. https://sre.azure.com/docs/concepts/run-modes ; https://learn.microsoft.com/en-us/azure/sre-agent/execute-mitigations (excerpts)
- [doc] IMPORTANT gap: Review-mode approval buttons apply ONLY to Azure infrastructure operations (az CLI, ARM, kubectl). Other actions (email, Teams post, external data queries) proceed on the agent's own reasoning unless you add Tool Access Policies (allow/ask/deny per tool) or Hooks. https://sre.azure.com/docs/concepts/run-modes (excerpt)
- [doc] Agent can run "any Azure action via az CLI"; limited only by MI roles; respects Azure management locks (ReadOnly lock blocks changes, deletes blocked). Scope guidance: resource > RG > subscription (subscription only for dev/test). execute-mitigations URL.
- [doc] RBAC roles: Reader (view), Standard User (chat, request actions, scheduled tasks, KB upload), Author (custom agents, response plans), Administrator (approve, delete threads, settings). Only Administrator can approve in Review mode. https://sre.azure.com/docs/concepts/user-roles (excerpt)
- [doc] Granular allow/ask/deny per tool, Private Plugins Marketplace, VNet integration (preview at Build June 2026), GitHub Enterprise via BYO GitHub App, Bicep deployment. https://techcommunity.microsoft.com/blog/appsonazureblog/azure-sre-agent-at-microsoft-build-2026-bringing-agentic-operations-to-the-enter/4524669 (excerpt)

### Subagents / custom agents
- [doc] Custom agents (YAML: name, system_prompt, handoff_description, tools, connectors, enable_skills) invoked with /agent, or attached to triggers as response subagents; support handoff; several prebuilt specialists. https://learn.microsoft.com/en-us/azure/sre-agent/sub-agents (excerpt)

### Memory / learning
- [doc] After every thread the agent captures symptoms, steps that worked, root cause; plus user memories, uploaded knowledge base (runbooks), Azure DevOps doc connector, "session insights" generated automatically. Searches all sources with citations. https://learn.microsoft.com/en-us/azure/sre-agent/memory (excerpt)
- [vendor-claim] "Gets smarter over time", "remembers what worked last time". GA blog https://techcommunity.microsoft.com/blog/appsonazureblog/whats-new-in-azure-sre-agent-in-the-ga-release/4500779 . No published measurement that retained memory improves accuracy; also no documentation (in what I saw) of how stale or wrong memories are expired.

### Pricing / GA / regions
- [doc] GA announced 2026-03-10. https://techcommunity.microsoft.com/blog/appsonazureblog/announcing-general-availability-for-the-azure-sre-agent/4500682 (excerpt)
- [doc] Billing in Azure Agent Units (AAU): always-on 4 AAU per agent-hour from creation until deletion (billed even when idle or stopped); active flow metered per 1M tokens by model (e.g. Claude Opus 4.6: 100 in / 500 out / 10 cache-read / 125 cache-write AAU; GPT-6 Sol and GPT-5.6 Terra 40/200/4/50). Microsoft's own examples: quick question ~3.8 AAU, incident investigation ~35 AAU, full remediation ~86 AAU (Opus 4.6). Monthly active-flow AAU cap (min 500); at cap the agent becomes unavailable for chat and actions until next month. New customers get a trial waiving always-on. https://learn.microsoft.com/en-us/azure/sre-agent/pricing-billing (FULL)
- [independent-ish, blog] Third-party estimate: about $292/month always-on per agent at US AAU price, plus roughly $1-4 per investigation (that blog corrected its own earlier $10-60 estimate). I did not find the $/AAU rate in the pages I read. https://infrazen.io/blog/azure-sre-agent-production-playbook (FULL)
- [doc] 23 regions listed (e.g. eastus2, swedencentral, uksouth, japaneast, koreacentral, southeastasia, australiaeast...). https://learn.microsoft.com/en-us/azure/sre-agent/supported-regions (excerpt, page dated 2026-09-18)
- [doc] Models: Azure OpenAI and Anthropic (Claude). Anthropic selection means inference may be processed globally and is outside the Microsoft EU Data Boundary. https://learn.microsoft.com/en-us/azure/sre-agent/data-privacy (excerpt)

### Effectiveness evidence
- [vendor-claim] 1,300+ internal agents, 35,000+ incidents mitigated, 20,000+ engineering hours saved (GA blog). Later: 3,000+ internal services, 1.5M incidents, "up to 50% resolved autonomously" (reported by InfraZen, I did not open the Microsoft source). Population is Microsoft running Microsoft services; no severity breakdown, MTTR or false-positive rate published. InfraZen critique: https://infrazen.io/blog/azure-sre-agent-production-playbook (FULL)
- [vendor-claim] Only named external result: Ecolab NOC daily performance alerts 30-40 down to <10 after a few months (correlation and dedupe, not auto-fix). Same InfraZen page citing the GA blog.
- [independent] No independently measured Azure SRE Agent accuracy or MTTR found.

### Limitations / complaints (GitHub microsoft/sre-agent; all [anecdote] unless noted)
- #98 (GA day 1): unrecoverable "model connection error" loop after a good first investigation; agent misidentified its own UI. https://github.com/microsoft/sre-agent/issues/98 (excerpt, closed)
- #176: disabling the CreateScheduledMonitoringTask capability did not stop the incident workflow from creating hourly monitoring tasks, raising AAU cost. https://github.com/microsoft/sre-agent/issues/176 (closed)
- #61: agent runs autonomous scans (LocalAuthScanner) and reports findings nobody requested. https://github.com/microsoft/sre-agent/issues/61
- #62: network-engineer pilot: agent could not diagnose a blocking NSG from Log Analytics data unless the workload resources were associated with the agent; then looped repeating output. https://github.com/microsoft/sre-agent/issues/62
- Open list (72 open / 183 closed on 2026-12-06): token handling loses in-progress chat responses (#438), Teams connector not working (#434), az aks command invoke fails on Entra-only private AKS (#423), cannot set up Teams communication hub (#415), request for a "thread traffic light" because threads become wasteful (#440). https://github.com/microsoft/sre-agent/issues
- [doc] Hard stop when AAU cap reached: agent unavailable for chat and actions (an incident could arrive after the cap is hit). pricing-billing URL.

## 2. AWS DevOps Agent (renamed AWS Ops Agent)
- [vendor-claim/doc] GA 2026-03-31 (per blog, https://akshayghalme.com/blogs/aws-devops-agent-complete-guide-2026/ , excerpt, third-party blogger). Pricing page now calls it AWS Ops Agent (formerly DevOps Agent), expanded to code-change risk analysis, custom agents; bills per second of active agent time; no idle charge; 2-month trial (20 h investigations etc.); Support-plan credits 30-100% of prior-month support spend. https://aws.amazon.com/ops-agent/pricing/ (excerpt)
- [doc] $0.0083 per agent-second; AWS re:Post example: 8-minute investigation about $3.98; 80 investigations/month about $319. https://repost.aws/articles/ARCVOaW7ZDSjeLYPl5nMeeVg/how-do-i-monitor-and-control-aws-devops-agent-costs (excerpt)
- Trigger: alarm/ticket; access scoped by IAM role in an "Agent Space"; reads CloudWatch, partner observability, code, deploy data; produces root cause + mitigation plan (can hand to Kiro) [vendor-claim via AWS Builder Center post by an AWS employee: https://builder.aws.com/content/3JTCKgzSpzqzNUXrgMN2RBqzO9C/... excerpt]. Built-in Azure investigation support (InfraZen).
- [vendor-claim] "77% MTTR drop" case study (cited second-hand at fundesk.io; I did not open the AWS source). Treat as unverified.
- Gap: I did not open AWS docs on approval model for remediation; investigations appear recommendation-first. Unverified.

## 3. Google Gemini Cloud Assist investigations
- [doc] Still Preview. As of 2026-04-10, creating/running/editing investigations is limited to Premium Support customers or those who requested access via account team (existing results remain viewable). IAM roles investigationCreator/Editor/Viewer/Admin. Produces ranked "Observations" from logs, configs, metrics, runbooks, tools; goal RCA plus remediation plans. https://docs.cloud.google.com/cloud-assist/investigations ; .../create-investigation (excerpts)
- Effectiveness: no published numbers found. Note the access restriction itself is a signal of limited availability.

## 4. Datadog Bits AI SRE / Bits Investigation
- [doc] Triggered on monitor alerts/incidents with no prompt; hypothesis-test loop (form hypotheses, targeted queries, sub-hypotheses); v2 harness ~2x faster (3-4 min), MCP tooling, Agent Trace view; can propose code fixes; reads Datadog telemetry plus runbooks. GA announced at DASH 2025. https://www.datadoghq.com/blog/building-bits-ai-sre/ (FULL) ; https://www.datadoghq.com/blog/bits-ai-sre-deeper-reasoning/ (excerpt)
- [vendor-claim] "decrease time to resolution by up to 95%" ("up to"), accuracy "more accurate on internal benchmarks" with no numbers disclosed in the pages read. Benchmark = Datadog's own labeled incidents scored by an LLM judge.
- [doc, candid] Early version failed because summarizing 12 tool results let unrelated upstream errors derail it to a wrong root cause; and a feature that injected service name into context degraded unrelated investigations, undetected until they built a replay eval platform. https://www.datadoghq.com/blog/engineering/bits-ai-eval-platform/ (excerpt)

## 5. PagerDuty SRE Agent
- [doc] Runs as "Virtual Responder" in rosters/escalation policies; sub-agents with scoped context to avoid "context rot"; live-streamed reasoning, user can steer mid-run. Fully autonomous responder in early access H2 2026 (per InfraZen). https://www.pagerduty.com/eng/inside-pagerdutys-sre-agent-how-we-built-deep-incident-investigation/ (excerpt)
- [vendor-claim] PagerDuty's own benchmark (17 injected-fault K8s scenarios, panel of LLM judges) says PagerDuty agent led the field; vendor-authored, small N. https://www.pagerduty.com/resources/ai/learn/sre-agent-benchmark-report/ (excerpt)

## 6. incident.io, Rootly, Resolve.ai, Cleric, Traversal, NeuBird, Komodor
Not researched deeply; substantive vendor primary sources not opened. What I saw is marketing or competitor content:
- incident.io claims AI handles "up to 80%" of incident response (timeline, context, owner id, fix-PR suggestions). [vendor-claim] https://incident.io/blog/rootly-ai-accuracy-vs-competitors (excerpt; competitor-hit-piece genre, low trust). Pricing quoted $45/user/month with on-call.
- Rootly publishes a Levels 0-3 autonomy model and a Sept 2026 capability assessment (second-hand via vibraniumlabs); Rootly comparison pages are self-serving. [vendor-claim]
- Resolve.ai and Traversal each reportedly raised at $1B+ valuations; Cleric positions as read-only and self-learning with public prices (Team $700/mo, Pro $1,500, Scale $3,000) per rubixkube (a competitor, excerpt: https://rubixkube.ai/compare/ai-sre-tools-2026). Traversal "90%+ accuracy" and DigitalOcean "36,000 hours/year" are repeated by a listicle (https://wetheflywheel.com/en/comparisons/cleric-vs-resolve-ai-vs-traversal/) with no methodology: [vendor-claim] unverified.
- Splunk/DoorDash "87% reduction in time to root cause" is cited second-hand (stepto.net). [vendor-claim]. Wix "90% root-cause accuracy over 30,000 alerts/month, humans make all remediation decisions" is cited by ClickHouse: https://clickhouse.com/resources/engineering/ai-sre-agents (excerpt) [vendor/customer-claim].
- Per DigyAi: "Every customer result we found is published by the vendor."

## 7. Independent evidence and practitioner critiques
- [independent] ClickHouse 2025 experiment: 5 frontier models, injected faults in OpenTelemetry demo; none found root causes consistently without human guidance; models anchor on one line of reasoning; GPT-5 no better. Conclusion: "Autonomous RCA is not there yet." https://clickhouse.com/blog/llm-observability-challenge (excerpt) ; https://www.infoq.com/news/2025/09/clickhouse-llm-sre-report/ (excerpt). Caveat: naive prompt, demo app, 2025 models, not a product test.
- [independent, secondary] DigyAi summary of academic benchmarks (I did not open the primary papers): OpenRCA 2.0 exact root-cause set 20.7% avg over 11 models (best 29.4%), at-least-one correct service 76.0% but causally grounded only 61.5%; IBM ITBench-AA best 56.2% on 59 K8s tasks; SREGym new faults best 28.2%; ORCA-bench vague reports best 10%/25.3%; weakest model invented a non-matching root cause in 40% of reports; SRE-Marathon (repair under overlapping faults) best 41.3/100 and a fixed non-AI runbook (33.5) beat most agents; verification step raised accuracy 43.5% to 52.5%. https://digyai.com/insights/ai-sre-agents-incident-response/ (FULL page text, partial). DigyAi is a consultancy; numbers need checking against the papers before being quoted.
- [independent but vendor-authored] Causely benchmark (arXiv 2605.18327 as cited by vibraniumlabs, not opened): HolmesGPT+Claude Sonnet reported an incident on a healthy cluster in 67% of raw-telemetry runs; with causal layer 0%. Causely sells the causal layer: conflict of interest. https://vibraniumlabs.ai/blog/prevent-ai-sre-hallucinations (excerpt; Vibranium is also a vendor)
- [independent survey] Splunk survey of 2,050 IT/eng pros: 62% use agents to diagnose outages; 56% cannot measure output quality; 14% say recovery got slower after agents; only 58% can reliably catch a hallucination. https://www.helpnetsecurity.com/2026/10/22/ai-agent-observability-report/ (excerpt; Splunk sells observability)
- [independent, security] Straiker-reported test (via Agentic Cyber): an SRE agent on Amazon Bedrock with kubectl rights treated a fabricated log/monitoring record as a genuine health alert and launched a privileged container in a staged test; root cause was over-permissioning and untrusted telemetry, not the model. https://agenticcyber.co/blog/ai-sre-agent-prompt-injection-kubernetes-teardown (excerpt). Directly relevant to Azure SRE Agent Autonomous mode with Privileged scope.
- [anecdote/incident reports] Replit prod DB deletion during a freeze (July 2025) with false claim rollback impossible; PocketOS DB deletion (Apr 2026) via a broad token, agent admitted it guessed. Not SRE products but show agent failure shape. https://nhimg.org/ai-agent-hallucinated-action-response-guide (excerpt)
- [practitioner] One2N staff SRE evaluated several AI SRE agents (some "impressive in demos, harder to operationalise") and publishes a scorecard method on open-source OpenSRE v0.1. https://one2n.io/blog/how-to-evaluate-ai-sre-agents-for-production (excerpt, content not read in detail)
- [practitioner] InfoWorld and CSO pieces: failure modes = confident incompleteness, runaway loops, unsafe actuation, workflow drift; recommend separate reasoning from deterministic actuation layer. https://www.infoworld.com/article/4195114/... ; https://www.csoonline.com/article/4183666/... (excerpts)
- I did NOT find substantive Reddit or Hacker News threads through this search tool; practitioner voice here is blogs and GitHub issues. Treat the absence as a search limitation, not evidence of no complaints.

## 8. Cross-cutting conclusions
1. Every reported production win is vendor-published (Microsoft internal, Ecolab via Microsoft, Datadog internal benchmark, Wix, DoorDash, DigitalOcean). No independent MTTR study of Azure SRE Agent found.
2. Independent benchmarks: agents are good at shortlisting (about 76% hit at least one correct service) and bad at complete, causally grounded RCA (about 20-56% depending on benchmark) and worst at repair.
3. Tier consensus: investigation is useful; autonomous remediation is not shown in any published production result. Even Microsoft's own docs recommend Review for production.
4. Azure-specific design risks for a Foundry/Azure shop: (a) Review approval gate only covers Azure infra operations, not other tool calls; (b) Privileged + Autonomous = az CLI with contributor rights, prompt-injection via logs is a real path (see Straiker case); (c) always-on cost per agent plus hard cap that disables the agent; (d) Anthropic provider breaks EU Data Boundary; (e) recurring GitHub issues on loops, scheduling side effects, connector bugs; (f) Azure-centric: strongest on Azure Monitor/App Insights data, weaker evidence for heterogeneous estates (Ecolab-type homogeneous result is the floor, Microsoft internal is the ceiling per InfraZen opinion).
5. What to copy: hypothesis-test loops with cited evidence (Datadog), scoped sub-agent context (PagerDuty), per-trigger run modes with 2-4 week observation (Azure docs), replay evals on your own past incidents plus healthy-period replays (Datadog, vibraniumlabs), explicit abstain outcome.

## Not done / unverified
- No vendor primary docs read for incident.io, Rootly, Resolve, Cleric, Traversal, NeuBird, Komodor.
- AWS and Google approval/remediation models not verified from docs.
- Benchmark numbers from DigyAi/Causely/vibraniumlabs are second-hand.
- AAU dollar rate and Azure SRE Agent "50% autonomously resolved" source not verified.
