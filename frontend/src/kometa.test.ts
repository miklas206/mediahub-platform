import { expect, it } from "vitest";
import { initialSettings, invalid } from "./kometa";

it("starts with eight optional collections, no schedule and no poster writes", () => {
  const plan = initialSettings("1");
  expect(invalid(plan)).toBe("");
  expect(plan.daily || plan.posters).toBe(false);
  expect(plan.collections).toHaveLength(8);
  expect(plan.collections[0].ids).toEqual([
    1858, 8373, 38356, 91314, 335988, 424783, 667538,
  ]);
});

it("rejects duplicate names and malformed custom series", () => {
  const plan = initialSettings("1");
  plan.collections.push({
    rule: "custom",
    name: "Mine film",
    home: false,
    ids: [],
  });
  expect(invalid(plan)).toContain("TMDB");
  plan.collections[8].ids = [1, 1];
  expect(invalid(plan)).toContain("TMDB");
  plan.collections[8].ids = [1, 2];
  expect(invalid(plan)).toBe("");
  plan.collections[8].name = "transformers";
  expect(invalid(plan)).toContain("navne");
});
