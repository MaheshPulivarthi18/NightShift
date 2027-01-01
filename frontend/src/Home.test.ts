import { describe, expect, it } from "vitest";
import type { TaskSummary } from "./api";
import { ask, needsYou, quietPrs } from "./Home";

const task = (over: Partial<TaskSummary>): TaskSummary => ({
  id: 1, repo: "o/r", issue: 7, title: "t", status: "published", stage: "done", cost_usd: 0, error: null, busy: false,
  archived: false, updated_at: null, feedback: 0, ci_failing: [], fixed_open: false, asking: false, asked: false, ...over,
});

describe("needsYou", () => {
  it("lists what waits on the operator, each with its badge", () => {
    const cases: [Partial<TaskSummary>, string][] = [
      [{ stage: "gate1" }, "Approve plan"],
      [{ stage: "gate2" }, "Publish"],
      [{ stage: "stopped" }, "Stopped"],
      [{ feedback: 2 }, "Reply · 2"],
      [{ ci_failing: ["lint"] }, "CI failing"],
      [{ fixed_open: true }, "Merged · issue still open"],
      [{ stage: "gate1", asking: true }, "Ask the maintainers"],
      [{ stage: "gate1", asking: true, asked: true, feedback: 1 }, "Answered · 1"],
    ];
    for (const [over, label] of cases) {
      expect(needsYou([task(over)]), label).toHaveLength(1);
      expect(ask(task(over))[0]).toBe(label);
    }
  });

  it("leaves out what does not", () => {
    const silent = [{}, { stage: "work" }, { stage: "gate1", busy: true }, { stage: "gate2", archived: true },
      { stage: "gate1", asking: true, asked: true }, { quiet_days: 30 }] as Partial<TaskSummary>[];
    expect(needsYou(silent.map(task))).toEqual([]);
  });
});

describe("quietPrs", () => {
  it("puts the quietest first and skips archived and busy tasks", () => {
    const list = [task({ id: 1, quiet_days: 15 }), task({ id: 2, quiet_days: 60 }), task({ id: 3, quiet_days: null }),
      task({ id: 4, quiet_days: 90, archived: true }), task({ id: 5, quiet_days: 90, busy: true })];
    expect(quietPrs(list).map((t) => t.id)).toEqual([2, 1]);
  });
});
