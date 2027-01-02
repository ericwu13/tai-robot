import { act, render } from "@testing-library/preact";
import { expect, test, vi } from "vitest";
import { App } from "../src/app/App";
import { bot, detail, fleet, serve } from "./fixtures";

vi.mock("../src/views/detail/Detail", () => {
  throw new Error("gone after an update");
});

test("a tab older than the server says how to go on", async () => {
  location.hash = "#bot=TMF00_a";
  serve({ fleet: fleet([bot()]), detail: detail() });
  render(<App />);
  await act(() => vi.dynamicImportSettled());
  await vi.waitFor(() =>
    expect(document.querySelector("main [role=alert]")!.textContent).toBe(
      "This page could not be loaded. The dashboard may have been updated. Reload",
    ),
  );
});
