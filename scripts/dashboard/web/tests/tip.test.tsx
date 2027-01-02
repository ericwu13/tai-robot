import { fireEvent, render, screen } from "@testing-library/preact";
import { expect, test, vi } from "vitest";
import { Tip } from "../src/app/Tip";

function page(hover: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({ matches: query === "(hover: none)" && !hover }));
  const app = document.createElement("div");
  app.id = "app";
  document.body.append(app);
  render(
    <>
      <p title="after fees">
        net <b>+302</b>
      </p>
      <p title="">nothing to add</p>
      <p title="a bot">
        <a href="#x">alpha</a>
      </p>
      <label title="adds the market">
        <input type="checkbox" /> overlay
      </label>
      <label title="no real trades yet">
        <input type="radio" disabled /> real
      </label>
      <Tip />
    </>,
    { container: app },
  );
  return (text: string) => {
    fireEvent.click(screen.getByText(text, { exact: false }));
    return app.querySelector(".tip")?.textContent;
  };
}

test("a tap on explained text shows it, a tap elsewhere puts it away", () => {
  const tap = page(false);
  expect(tap("+302")).toBe("after fees");
  expect(tap("nothing to add")).toBeUndefined();
});

test("a tap that has its own work is left alone; a choice that is off says why", () => {
  const tap = page(false);
  expect(tap("alpha")).toBeUndefined();
  expect(tap("overlay")).toBeUndefined();
  expect(tap("real")).toBe("no real trades yet");
});

test("a mouse keeps its tooltips", () => {
  expect(page(true)("+302")).toBeUndefined();
});
