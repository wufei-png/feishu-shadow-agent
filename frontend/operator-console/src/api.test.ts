import { afterEach, expect, it, vi } from "vitest";
import { getFeedbackOverview } from "./api";

afterEach(() => vi.unstubAllGlobals());

it("requests every feedback execution mode when the operator selects all", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({}));
  vi.stubGlobal("fetch", fetch);

  await getFeedbackOverview("test-token", "all", 7);

  const url = new URL(fetch.mock.calls[0][0], "http://localhost");
  expect(url.pathname).toBe("/api/feedback/overview");
  expect(url.searchParams.get("execution_mode")).toBe("all");
  expect(url.searchParams.get("recent_days")).toBe("7");
});
