import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { ModelMenu } from "./model-menu";

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  Element.prototype.scrollIntoView = vi.fn();
});

function open(props: Partial<Parameters<typeof ModelMenu>[0]> = {}) {
  const onChange = vi.fn();
  render(
    <ModelMenu
      endpoint="main"
      models={["large", "small", "tiny"]}
      defaultModel="large"
      value="small"
      onChange={onChange}
      detail="Compared with"
      {...props}
    />,
  );
  return onChange;
}

const pill = () => screen.getByRole("combobox", { name: "Answering model" });

it("does not pick the model already on the other side of a comparison", async () => {
  const onChange = open({ taken: "large" });
  await userEvent.click(pill());
  const taken = await screen.findByRole("option", { name: /large.*already compared/ });
  expect(taken.getAttribute("aria-disabled")).toBe("true");
  await userEvent.click(taken, { pointerEventsCheck: 0 });
  expect(onChange).not.toHaveBeenCalled();

  await userEvent.click(screen.getByRole("option", { name: "tiny" }));
  expect(onChange).toHaveBeenCalledWith("tiny");
});

it("names the endpoint beside its model, unless it is named after its own model", () => {
  open();
  expect(pill().textContent).toBe("main·small");
  cleanup();
  open({ endpoint: "large" });
  expect(pill().textContent).toBe("small");
});

it("keeps only the model when the pill beside it names the endpoint", () => {
  open({ hideEndpoint: true });
  expect(pill().textContent).toBe("small");
});
