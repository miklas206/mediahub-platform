import { expect, test } from "vitest";
import { AccountView, emptyHome } from "./home-navigation";

test("the same account can resume after expiry without retaining a session", () => {
  const view = new AccountView();
  view.enter({ id: "first", role: "administrator" });
  view.home = { query: "Movie", filter: "setup", y: 532,
    focus: { appId: "test", target: ".hub-card-settings", top: 154 } };
  expect(view.enter({ id: "first", role: "administrator" })).toBe(false);
  expect(view.home.query).toBe("Movie");
  expect(view.home.focus?.appId).toBe("test");
  expect(view.home.y).toBe(532);
});

test("logout, different role and different account discard the entire previous view", () => {
  const view = new AccountView();
  view.enter({ id: "first", role: "administrator" });
  view.home.query = "private";
  expect(view.enter({ id: "second", role: "administrator" })).toBe(true);
  expect(view.home).toEqual(emptyHome());
  view.home.filter = "running";
  expect(view.enter({ id: "second", role: "user" })).toBe(true);
  expect(view.home).toEqual(emptyHome());
  view.home.y = 90;
  view.clear();
  expect(view.home).toEqual(emptyHome());
});
