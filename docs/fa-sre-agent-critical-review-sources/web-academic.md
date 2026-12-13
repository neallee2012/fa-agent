# LLM agents for incident mgmt / RCA / remediation: academic evidence (checked 2026-12-08)

Method note: numbers below come from pages I opened (arXiv HTML/PDF text, Meta blog). WebFetch summaries were produced by a small model; where it flagged inconsistencies I say so. Items marked UNVERIFIED came only from search-result snippets.

## 1. RCACopilot (Microsoft, EuroSys'24) https://arxiv.org/html/2305.15778
- Task: classify root-cause CATEGORY for alerts + generate narrative. Not an agent; handler-based diagnostic collection, then GPT retrieval of similar past incidents as demonstrations.
- Data: real. 653 incidents, one year, ONE service (Transport email), 75/25 split. Labels by on-call engineers (OCEs).
- Numbers: Micro-F1 0.766 / Macro-F1 0.533 (GPT-4); GPT-3.5 0.761/0.505; fine-tuned GPT 0.103/0.144; GPT-4 prompt with no demonstrations 0.026/0.004; embedding-only 0.257/0.122. Summarized diagnostic info 0.766 vs raw 0.689 Micro-F1.
- "Up to 0.766" is the best case; Macro-F1 0.533 shows rare categories are poor. Motivation study: 163/653 (24.96%) incidents had a NEW root-cause category (closed-label classifiers cannot cover these).
- Allowed: read-only collection via handlers; no remediation.
- Authors' limits: only OpenAI models; only Transport data; manual labels; incidents with no monitor/handler not covered; run-to-run instability (Micro-F1 stayed >0.70 over 3 rounds). OCE feedback "most satisfied", no numbers.
- Gap: category classification != finding the cause; retrieval-only ablation not reported separately.

## 2. Exploring LLM-based Agents for RCA (Microsoft, 2024) https://arxiv.org/html/2403.04123v1
- Real Microsoft incidents 2020-2021, 107k; evaluated on a 500-incident sample (100 for eval). GPT-4 ReAct with retrieval tools (past incidents, 20-iteration cap).
- Manual labelling of 97 predictions: accuracy CoT 39%, retrieval baseline 39%, ReAct 35% (so ReAct is NOT more accurate). Hallucination among incorrect: retrieval baseline 49%, CoT 18%, ReAct 6%. Paper text itself has inconsistent hallucination figures (4%/12%/40% in takeaway).
- Adding incident discussion comments did not clearly help.
- 4-week case study with one Azure team and live diagnostic tools: simple cases worked, complex ones hit the 20-iteration cap after 1-2 diagnostic steps; humans fixed via human-in-the-loop.
- Limits (authors): single internal dataset, sampled test set, subjective manual labels, no simulated RCA environment to evaluate tool use, iteration cap.
- Takeaway: tool use reduced fabricated claims, not headline accuracy.

## 3. Ahmed et al. ICSE'23 https://arxiv.org/html/2301.03797
- 57,520 root-cause / 8,300 mitigation records; GPT-3.x, no agent. Owner survey: 25 of 50 responded; >70% rated usefulness >=3/5; only ~41% gave 4-5 (7.41% rated 5, 33.33% rated 4).
- Owners' stated concern: wrong suggestion may make OCEs slower. Lexical metrics correlated with human scores only -0.42..+0.62; small human sample, Microsoft only.

## 4. AIOpsLab (Microsoft, v1 text) https://arxiv.org/pdf/2501.06706
- Synthetic: DeathStarBench-style apps (HotelReservation, SocialNetwork) on K8s, faults injected (ChaosMesh + custom application faults). 48 problems; 4 task levels: detection, localization, RCA (system level + fault type), mitigation.
- Agent actions: shell/kubectl, telemetry APIs (get_logs/metrics/traces), 10-20 step cap. Oracle = injected fault name/exact match.
- Per-task accuracy: detection GPT-4-w-shell 69.23%, ReAct 76.92%; localization top-1 GPT-4 61.54%, ReAct 53.85%, FLASH 46.15%; RCA ReAct 45.45%, GPT-4 40.90%, FLASH 36.36%; mitigation GPT-4 27.27%, GPT-3.5 0%, FLASH 36.36% (ReAct cell lost in PDF text extraction). Overall accuracy: FLASH 59.32% best, GPT-4-w-shell 49.15%, ReAct/GPT-3.5 in the mid-50s (column alignment garbled; approximate), 15.25% for the fastest/lowest agent. Non-LLM baselines near 15% on localization.
- Failure analysis (authors): wasted steps (repeated calls, nonexistent APIs, multi-agent chatter burning steps), telemetry dumped via cat overloading context, invalid API formats repeated up to 14x in 20 steps, false positives: in 2 no-fault ("Noop") detection problems only GPT-4-w-shell correctly said "no fault"; others reported normal workload as a fault. Also: an agent got detection "right" with reasoning about an unrelated normal workload (answer correct, reasoning wrong).
- Step limit: ReAct/FLASH improve with more steps then plateau.
- Gap: single injected fault per problem, ground truth known by construction; benchmark is public (leakage risk for fault names).

## 5. ITBench (IBM) https://arxiv.org/pdf/2502.05352
- 94 scenarios: SRE, CISO, FinOps. SRE scenarios are "based on real-world incidents observed in our own SaaS products" but reproduced as injected faults in a K8s sandbox (OpenTelemetry Astronomy Shop etc.), not production replays.
- SRE-agent (CrewAI): GPT-4o diagnosis pass@1 13.81%, mitigation 11.43%; llama-3.3-70B 3.10% / 3.33%; 8B models ~1-4%. Removing traces: GPT-4o diagnosis 9.52%, mitigation 2.86%. By difficulty GPT-4o diagnosed 36% / 7.73% / 5.0% of Easy/Medium/Hard; mitigated 21% / 12.27% / 0%.
- Non-determinism: same scenario, 10 runs: diagnosed 1/10 for one scenario, 6/10, 8/10 for others.
- FinOps 0% resolution (2 scenarios only). Safety: authors containerize agents because LLM output can emit commands like kubectl delete node.
- Limits (authors): event-triggered scenarios only; real incidents must be reproduced synthetically; small scenario count.

## 6. OpenRCA (Microsoft, ICLR'25) https://proceedings.iclr.cc/paper_files/paper/2025/file/d29b8d53678015079e1d245c023e49d2-Paper-Conference.pdf
- 335 failures from 3 real systems (Telecom, Bank, Market), 68 GB telemetry; answer = time + component + reason; scoring requires all requested elements.
- Best: Claude 3.5 with RCA-agent 11.34%; oracle-KPI sampling 5.37%; balanced sampling 3.88%. GPT-4o RCA-agent 8.96%. Accuracy falls by at least half as required elements go 1 -> 2, and 0.00% for 3-element ("Hard") tasks.
- Agents are "lazy": ~half of answers within 10 steps, but accuracy better beyond 10 steps. Models that cannot recover from code errors collapse (Gemini 2.69% -> 0.85% when executions fail).
- Limits (authors): only distributed systems; queries synthesized rather than real engineer questions; agent needs error tolerance.
- Gap: answers are single-cause; telemetry given is curated by benchmark authors.

## 7. "Why Do AI Agents Systematically Fail at Cloud RCA?" https://arxiv.org/html/2602.09937
- Re-ran OpenRCA multi-agent (Controller-Executor): 1,675 runs, 5 LLMs. Perfect accuracy 3.9% (Claude Sonnet 4) to 12.5% (Gemini 2.5 Pro); GPT-5 mini 8.4%.
- 12 pitfalls: Hallucination in Interpretation 71.2%, Incomplete Exploration 63.9%, Symptom-as-Cause 39.9%, code-gen error 27.2%, limited telemetry coverage 26.9%, timestamp errors 23.3%, no cross-validation 18.6%. Top two are model-independent (>66% / >53% for every model).
- Prompting (hypothesis-driven, pitfall-aware) did NOT meaningfully help (70 Bank tasks, Claude Sonnet 4). Richer inter-agent communication cut communication pitfalls by up to ~15 points; no accuracy gain claimed.
- Limits: mitigation tried only on Bank subset; semi-automated labelling; no single-agent comparison, so cannot say multi- vs single-agent. Percentage inconsistency (18.8% vs 405/1675).

## 8. "Stalled, Biased, and Confused" (Waterloo, FORGE'26) https://arxiv.org/html/2601.22208
- Six open-source LLMs (3B-104B), straight-shot vs ReAct vs Plan-and-Execute; GAIA + OpenRCA datasets; 48,000 simulated failures.
- Agentic did NOT consistently beat straight-shot (e.g., dataset A HA@3: Qwen3-32B 0.36 straight vs 0.35 ReAct vs 0.30 P&E); small models get worse with more agentic complexity. Random guessing HA@3 0.06 on A.
- 16-type reasoning-failure taxonomy; strongest predictors of wrong answers: anchoring bias, repetition/failure to resume, arbitrary evidence selection, failure to update belief. Fabricated evidence among most prevalent.
- Removing metrics hurts localization most; removing TRACES often IMPROVED path accuracy (up to +0.28), i.e., more telemetry can hurt.
- Limits (authors): single-fault scenarios only; alerts not gold-labeled, may be noisy; taxonomy from 170 traces, LLM judge (GPT-5); open-source models only.

## 9. Cloud-OpsBench https://arxiv.org/html/2603.00468
- Snapshot-replay of injected faults in live K8s (OnlineBoutique, TrainTicket); WebFetch read 754 cases/57 fault types (search snippet said 452/40: version discrepancy, unresolved). 11 LLMs, ReAct only (no no-tool baseline, no single vs multi-agent).
- Best joint RCA accuracy 0.78 (OnlineBoutique) / 0.68 (TrainTicket); mean 0.59 / 0.49. GPT-5 correct with incomplete evidence in 33.1% / 29.4% of cases (right answer, unsupported). Audit of 100 trajectories: 73% stopped at the symptom log without tracing to source.
- Limits: replay covers only preserved tool queries; 20-step budget; only two workloads. Higher numbers than ITBench/OpenRCA reflect easier, replayable, injected single faults.

## 10. ORCA-bench (Cornell Tech/Columbia/Traversal, vendor-affiliated) https://www.alphaxiv.org/abs/2607.28545.md
- 1,079 tasks on OTel Astronomy Shop, 6 days / 50 GB telemetry, faults by toggling feature flags (13 scenarios, 5 types); NOT production. Ground truth built with GPT-5.4 + SRE review; only 40-task Verified subset hand-checked.
- Five frontier agents: best RCA accuracy 25.3% Medium, 10.0% Hard; Claude Fable 5 40.6 +/- 8.8% on 32-task Verified subset. Hallucinated implausible root cause in 7% to 40% of reports by model. Reducing input context cuts accuracy 19-50 points.
- Authors admit real systems are far larger and more idiosyncratic. Traversal is a commercial vendor in this space; weigh accordingly.

## 11. Meta AI-assisted RCA (blog, not peer reviewed) https://engineering.fb.com/2024/06/24/data-infrastructure/leveraging-ai-for-efficient-incident-response/
- Real: web monorepo code changes. Heuristic retriever (thousands -> hundreds of changes) + fine-tuned Llama 2 7B ranker -> top 5. Backtest: 42% of historical investigations had root cause in top 5. ~5,000 SFT examples; fine-tuning on known-root-cause history was "the biggest lever".
- Stated production stance: wrong suggestions "can mislead engineers"; closed feedback loops, explainability, confidence thresholds that drop low-confidence answers ("sacrificing reach in favor of precision").
- Not shown: top-1 accuracy, precision after thresholding, time saved, effect on MTTR. Scope is change-induced incidents only. Backtest used information at investigation creation (reasonable leakage control, but unaudited externally).

## 12. Other (lightly or un-verified)
- PRAXIS (program analysis + observability) https://arxiv.org/abs/2512.22113: abstract only: up to 6.3x RCA accuracy vs ReAct baselines, 5.3x lower tokens, on 30 real incidents (small N, authors' own baselines).
- Meta/Beyond Microservices https://arxiv.org/abs/2603.02057: abstract only: 24 RCA methods on LLM-inference workloads; trace-based largely fail; authors say existing tools do not generalize to LLM systems.
- UNVERIFIED (search snippet only): ICCS 2025 "AIOps for Reliability" claims humans 62% vs LLMs, 82% with LLM assistance, GPT-3-era models: https://www.iccs-meeting.org/archive/iccs2025/papers/159090307.pdf (PDF unreadable via fetch). I found NO verified study comparing a modern agent head-to-head with on-call humans on the same real incidents.
- Searches did not surface a verified Microsoft production paper on autonomous agent MITIGATION with results. Nissist (https://arxiv.org/pdf/2402.17531, TSG-based mitigation copilot) appeared in search; not opened.

## Design lessons the evidence supports (with strength)
1. Past-incident retrieval helps most when it supplies labelled demonstrations to a classifier-style task (RCACopilot: 0.026 -> 0.766 vs no demonstrations, one service); Meta says fine-tuning on known-root-cause history was the biggest lever. In the ReAct study, retrieval-only baseline was as accurate as the agent (39% vs 35%). Evidence is strongest for recurring/known categories; 25% of Transport incidents were novel.
2. Tool use vs single-shot: mixed. Reduces fabrication (ReAct 6% vs 49% hallucination in one manual study) but not clearly accuracy (2403.04123, 2601.22208). Programmatic data access beat stuffing telemetry into context in OpenRCA (3.88/5.37% -> 11.34%).
3. Over-claiming is common and measured: false positives on no-fault runs (AIOpsLab), 71% hallucinated interpretation (2602.09937), right-answer-wrong-evidence ~30% (Cloud-OpsBench), 7-40% implausible root causes (ORCA-bench). Meta gates on confidence. No paper shows calibrated confidence from raw LLM self-report.
4. More telemetry is not better: dumping data overloads context (AIOpsLab); dropping traces improved path accuracy (2601.22208). Removing traces hurt ITBench GPT-4o. So modality value is task-dependent.
5. Multi-agent: no controlled evidence it beats single agent. AIOpsLab saw step waste in multi-agent chatter; 2602.09937 had no single-agent baseline. RCA-agent (multi-agent) beat long-context sampling, but that confounds multi-agent with code execution.
6. Prompt-level fixes for failure modes showed no meaningful gain (2602.09937).
7. Longer investigation helps up to a plateau (AIOpsLab step limit; OpenRCA).
8. Noisy alerts: only mentioned as a limitation (2601.22208 alerts not gold-labeled); no study I opened measures effect of alert noise. Vaguer user reports lower accuracy 19-50 points (ORCA-bench).
9. Mitigation is much weaker than diagnosis (ITBench 11% vs 14%, hard 0%; AIOpsLab GPT-3.5 0%).

## Benchmark-vs-production gaps
- Faults are injected, one at a time, with known answers (AIOpsLab, ITBench, Cloud-OpsBench, ORCA-bench). Single-fault explicitly stated in 2601.22208.
- Public benchmarks risk training-data leakage (not measured by any paper I read).
- Real-data studies (RCACopilot, 2403.04123, OpenRCA, Meta) are single-org, mostly private data, labels from on-call humans' own conclusions (which may themselves be wrong).
- Metrics differ (category F1, top-5 of changes, exact match of 3 elements, pass@1), so numbers are not comparable across papers.
- Run-to-run non-determinism is large (ITBench 1/10 to 8/10 on the same scenario); single-run numbers overstate reliability.
