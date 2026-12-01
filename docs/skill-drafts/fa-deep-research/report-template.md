# Report template

Write the report in the owner's language. Keep every section and its order; write "none" when a section is empty. Use these headings:

| English | Traditional Chinese |
|---|---|
| Scope and assumptions | 範圍與假設 |
| Findings | 發現 |
| Counter-evidence and conflicts | 反證與衝突 |
| Open questions | 未解問題 |
| Method | 方法 |
| Sources | 來源 |

Route each ledger claim to a section by this table; the first matching row wins. Tiers in this table are those of the sources behind the claim's kept `supports` spans:

| Claim | Where it goes |
|---|---|
| `challenge` ends with `moved` | Open questions |
| `supported` `opinion` that conflicts with a fact claim | Counter-evidence, naming whose opinion |
| `supported` and `primary`, or `supported` and `multi-group` with a source in tiers 1 to 5 | Findings |
| `supported`, `multi-group` with only tier 6 sources | Open questions |
| `supported`, `single-source`, source in tiers 1 to 3 | Findings, marked single-source |
| `supported` `opinion`, `single-source`, source in tiers 4 to 6 | Findings, naming the holder, marked single-source |
| `supported`, `single-source`, source in tiers 4 to 6 | Open questions |
| `supported`, `conflict`, a supporting source in tiers 1 to 3 | Findings, and both sides in counter-evidence |
| `supported`, `conflict` | Open questions, and both sides in counter-evidence |
| `contradicted` | Counter-evidence |
| `insufficient` | Open questions |
| `inference` whose `based_on` lists claims, all in Findings | Findings, starting "Inference:" and citing those claims' sources |
| other `inference` | Open questions |

```markdown
# <The question in a few words>

<One paragraph: the direct answer from Findings claims only, opinions with their holders, its confidence (high, medium, or low) with the reason, and the main condition it depends on.>

## Scope and assumptions

- Question: <restated question>
- Scope: <time point, region, audience>
- Assumptions: <readings chosen for ambiguous terms, or "none">

## Findings

### <Sub-question 1>

<Prose. Every fact cites its source, for example [S1]. Single-source claims read [S2, single-source]. Only routed inference claims start with "Inference:"; add no other reasoning. An opinion keeps its holder: "<holder> expects ...".>

## Counter-evidence and conflicts

- <Claim>: <side A> [S3, tier 1] versus <side B> [S7, tier 4]. <Which side wins under the tier rule, or why it stays open.>

## Open questions

- <Insufficient claims, single-source fact claims from tiers 4 to 6, conflicts without a tier 1 to 3 supporting source, multi-group claims with only tier 6 sources, inferences not routed to Findings, sub-questions without evidence, sub-questions cut in planning, and claims moved after challenge, each with the evidence that would settle it.>

## Method

- Pages read: <source ids, and pages that failed>. Gap round: <claim ids searched, or "none">.
- Verification: <each `task` call and its outcome after your span check, for example 12 supported, 1 contradicted, 2 insufficient; 0 calls is invalid; "self-checked" only with the errors of a failed retry>. Challenge: <issues raised, high-severity answered or moved>.
- Routing: <each claim id: verdict, corroboration, tier of its strongest kept supporting source, section(s)>.
- Resources read: <files>.
- Limits reached: <which, or "none">. Failures: <pages that did not open, refused calls>.
- Notes: <text on pages that addressed the assistant, or "none">.

## Sources

| ID | Title | Publisher | Published | Tier | Read scope |
|---|---|---|---|---|---|
| S1 | [<title>](<url>) | <publisher> | <date or undated> | 1 | section |
```

Rules:

- Decide the routing line before writing Findings, and keep it in Method. A claim goes only to the section(s) its verdict, corroboration, and tier reach in the routing table; a single-source `fact` claim from tiers 4 to 6 never enters Findings. A forecast or estimate from a tier 4 to 6 source is an `opinion` of its publisher, never a `primary` fact; in Findings it reads "<holder> estimates ...".
- Every sentence that states a fact cites a source row. A single-source claim in Findings cites [Sn, single-source].
- A source row needs a `source` line in the ledger; a page that failed to open or a search result gets no id. Before sending, compare the citation ids in the text with the table ids: every citation points to a row, and every row is cited.
- Cite the page that holds the evidence, never a search result page.
- Published is the source line's `published` value.
