// Run with: npm test   (node --test; Node >= 23 strips TypeScript types natively)
import assert from "node:assert/strict";
import { test } from "node:test";
import { PLAN_STATUS, isGenerated, planActions, planStatusInfo, shortError } from "../src/lib/planStatus.ts";

test("every status has a label, and the requested states are covered", () => {
  assert.deepEqual(
    Object.fromEntries(Object.entries(PLAN_STATUS).map(([k, v]) => [k, v.label])),
    { generating: "Generating", draft: "Draft", approved: "Approved", executed: "Executed",
      failed: "Failed", cancelled: "Cancelled" },
  );
  assert.equal(planStatusInfo("something-new").label, "something-new");
});

test("generating: only Cancel is offered", () => {
  const a = planActions("generating");
  assert.equal(a.cancel, true);
  assert.equal(a.delete, false);
  assert.match(a.deleteHint, /Cancel the generation/);
  assert.equal(a.approve, false);
  assert.equal(a.execute, false);
});

test("completed generations can be deleted but never cancelled", () => {
  for (const s of ["draft", "approved", "executed"]) {
    const a = planActions(s);
    assert.equal(a.cancel, false, s);
    assert.equal(a.delete, true, s);
    assert.equal(isGenerated(s), true, s);
  }
  assert.equal(planActions("draft").approve, true);
  assert.equal(planActions("approved").execute, true);
  assert.equal(planActions("approved").approve, false);
});

test("failed and cancelled plans can only be deleted", () => {
  for (const s of ["failed", "cancelled"]) {
    const a = planActions(s);
    assert.deepEqual([a.cancel, a.delete, a.approve, a.execute], [false, true, false, false], s);
    assert.equal(isGenerated(s), false, s);
  }
});

test("conflicting operations disable actions", () => {
  assert.equal(planActions("generating", { busy: true }).cancel, false);
  const busy = planActions("draft", { busy: true });
  assert.deepEqual([busy.delete, busy.approve], [false, false]);
  const running = planActions("executed", { executing: true });
  assert.deepEqual([running.delete, running.execute], [false, false]);
  assert.match(running.deleteHint, /execution/);
});

test("shortError keeps the first line and caps its length", () => {
  assert.equal(shortError(null), null);
  assert.equal(shortError("OpenAIError: Missing credentials\nTraceback..."), "OpenAIError: Missing credentials");
  const long = shortError("x".repeat(200), 20)!;
  assert.equal(long.length, 20);
  assert.ok(long.endsWith("…"));
});
