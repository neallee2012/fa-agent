# Source tiers

Assign every source one tier. Prefer the highest tier that covers the sub-question.

1. **Primary.** Official documentation, release notes, regulatory filings, laws and regulations, government statistics, standards bodies (ISO, IEEE, W3C, IETF), source code, RFCs, patents, court records, and a company's own disclosures about itself.
2. **Peer-reviewed.** Journal articles and conference papers that passed peer review.
3. **Reputable news.** Established news organizations with named editors and a corrections policy, such as Reuters, AP, BBC, and FT.
4. **Industry.** Analyst reports, vendor white papers, conference talks, and engineering blogs of major organizations.
5. **Expert.** Signed posts by known practitioners and established newsletters.
6. **Community.** Forums, issue trackers, Q&A sites, and social media. Use them for user reports and edge cases, never as the only support for a material claim.

Adjustments:

- A preprint (for example arXiv) is tier 4 until peer-reviewed. Label it "preprint" in the report.
- A retracted or withdrawn paper is excluded. Mention the retraction when others cite it.
- A vendor's statement about its own product is tier 1 for what the product does and tier 4 for comparisons with competitors.
- A page read in `full` or `section` scope that shows no date drops one tier (tier 6 stays 6). Every page without a date is marked "undated".

## Independence groups

An independence group is one original publisher of a piece of information. Sources that share a group count once:

- Different URLs, sections, or language editions of the same publisher.
- Reposts, syndications, and rewrites of the same press release or wire story. The group is the original issuer.
- Articles whose only support for the claim is a citation of the same upstream source. The group is that upstream source.

When you cannot tell whether two sources share an origin, treat them as one group.

## Low-quality patterns

Rate a page tier 6, and never let it be a claim's only support, when it shows any of these:

- No named author and no date, combined with content compiled from other sites.
- A text that matches another page almost word for word without naming it.
- A list or comparison page built around affiliate or referral links.
- Machine-generated filler: generic headings, repeated phrasing, claims with no sources.
A page on a Team blocklist domain is not used at all.

## Team blocklist

When this list is not empty, pass it in `excludeSites`, or as `-site:` query terms. The Team owner maintains it; a change is a new skill version that needs approval.

(empty)

## Domain rules

Apply the matching section when a sub-question falls in that domain. These raise the bar. They never lower it.

### Health and medicine

- For effects of treatments: systematic reviews and meta-analyses, then randomized trials, then cohort studies, then expert opinion.
- Cite PMID or DOI, study type, sample size, and follow-up length.
- Record the regulatory status (approved, in trial, withdrawn) per jurisdiction, such as TFDA, FDA, and EMA, separately.
- Results from cell or animal studies are reported as such, never as effects in humans.

### Finance and companies

- Company figures: exchange filings (for Taiwan, the TWSE Market Observation Post System; elsewhere SEC EDGAR, EDINET, and similar), then the company's investor relations pages, then news coverage.
- Every figure carries unit, currency, accounting basis (IFRS, GAAP, or non-standard), and reporting period.
- Forecasts and price targets are opinion. Conflicts between analyst views and company filings go to counter-evidence.

### Law and compliance

- Cite jurisdiction, the version or amendment date, and the article number. For Taiwan law, use the Laws and Regulations Database of the Ministry of Justice.
- Cite cases by case number and judgment date. Mark pending cases with their stage.
- Different rules in different jurisdictions are both correct. Report each with its scope.
- The report states that it is not legal advice.

### Market and competitors

- Market-size figures name the estimating firm, the definition (TAM, SAM, or SOM), the base year, and the CAGR period. Figures with different definitions never share one conclusion.
- Prices and plans come from the vendor's pricing page; the report states the date you read it next to the price; it goes in neither the claim text nor `published`.
- Separate verifiable complaints from summaries of sentiment. A sentiment summary is inference.

## Notices

This skill adapts two works under the MIT License: the source tiers and single-source marking from deep-research-skill by Ramit Mitra, and the workflow, evidence ledger, verification and challenge roles, independence groups, and domain rules from deep-research-skill by Chengge.

Copyright (c) 2026 Ramit Mitra
Copyright (c) 2026 Chengge

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
