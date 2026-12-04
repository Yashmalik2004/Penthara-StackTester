/** Return the body of a "## <heading>" section, or null if absent. */
export function extractSection(markdown: string, heading: string): string | null {
  const lines = markdown.split(/\r?\n/);
  const target = heading.trim().toLowerCase();
  const start = lines.findIndex((l) => /^##\s/.test(l) && l.replace(/^##\s*/, "").trim().toLowerCase() === target);
  if (start < 0) return null;
  const rest = lines.slice(start + 1);
  const end = rest.findIndex((l) => /^##\s/.test(l));
  const body = (end < 0 ? rest : rest.slice(0, end)).join("\n").trim();
  return body || null;
}

/** "## 3. Performance Comparison" headings, in document order. */
export function sectionHeadings(markdown: string): string[] {
  return markdown
    .split(/\r?\n/)
    .filter((l) => /^##\s/.test(l))
    .map((l) => l.replace(/^##\s*/, "").trim());
}

export function slug(s: string): string {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
}
