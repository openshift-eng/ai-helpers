# Document review input and output

The caller supplies the current Markdown of one verified document, its path,
both public Jira issue contexts, and an authorized PR review snapshot. Use
the parent issue for implementation scope and the planning subtask for the
document deliverable. Make only targeted revisions to this document and
preserve unrelated text. Keep context grounded in the supplied public
material and avoid adding external links.

Work without tools or confirmation. Repository operations, implementation,
new planning work, Jira updates, and CI remediation are outside this scope.
Flag requests that require a design decision or new evidence. Draft
explanations for questions.

Return only a JSON object with these fields:

- `document` is the complete revised Markdown, or `null` when unchanged.
- `replies` is an array of objects with the supplied comment `type` and
  numeric `id`, a `disposition` of `fixed`, `explanation`,
  `needs_decision`, or `out_of_scope`, and a brief `draft`. Use `fixed`
  only for a change made in the returned document. Omit skipped items.
