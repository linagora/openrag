import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Markdown, StreamingMarkdown, openFence, splitBlocks, type BlockSplit } from "./markdown";

const SAMPLE = [
  "# Title",
  "Intro paragraph\nwith a lazy line.",
  "3. third\n4. fourth\n\n5. fifth, now loose",
  "- a\n- b\n\n  still b",
  "| a | b |\n|---|---|\n| 1 | 2 |",
  "Setext heading\n---",
  "```python\nprint(1)\n\n\nprint(2)\n```",
  "    indented code",
  "> quote\ncontinued",
  "Last paragraph.",
].join("\n\n");

describe("Markdown", () => {
  it("renders an unlabelled one-line fence as a code block", () => {
    render(<Markdown>{"Run:\n\n```\necho hello\n```"}</Markdown>);
    expect(screen.getByRole("button", { name: "Copy code" })).toBeTruthy();
    expect(screen.getByText("echo hello").closest("pre")).not.toBeNull();
  });

  it("keeps inline code inline", () => {
    render(<Markdown>{"Call `run()` first."}</Markdown>);
    expect(screen.queryByRole("button", { name: "Copy code" })).toBeNull();
    expect(screen.getByText("run()").tagName).toBe("CODE");
  });

  it("shows images as links, never loading them", () => {
    const { container } = render(
      <Markdown>{"See ![the chart](https://example.invalid/chart.png) and ![](/static/1)."}</Markdown>,
    );
    expect(container.querySelector("img")).toBeNull();
    expect(screen.getByRole("link", { name: "[the chart]" }).getAttribute("href")).toBe(
      "https://example.invalid/chart.png",
    );
    expect(screen.getByRole("link", { name: "[image]" }).getAttribute("href")).toBe("/static/1");
  });
});

describe("splitBlocks", () => {
  it("splits as a fresh parse would, at every point of a stream", () => {
    let previous: BlockSplit | null = null;
    for (let end = 1; end <= SAMPLE.length; end += 3) {
      const text = SAMPLE.slice(0, end);
      const split = splitBlocks(text, previous);
      expect(split.starts, text).toEqual(splitBlocks(text).starts);
      previous = split;
    }
  });

  it("renders a text with a definition whole", () => {
    expect(splitBlocks("See [it][1].\n\n[1]: https://example.invalid").whole).toBe(true);
    expect(splitBlocks("Note[^1].\n\n[^1]: A footnote.").whole).toBe(true);
    // A definition arriving later in the stream turns the split whole too.
    const before = splitBlocks("Intro.\n\nMore");
    expect(splitBlocks("Intro.\n\nMore.\n\n[1]: https://example.invalid", before).whole).toBe(true);
  });

  it("splits a text whose lines only look like definitions", () => {
    const split = splitBlocks("[Source 1]: le rapport annuel.\n\nSuite.");
    expect(split.whole).toBe(false);
    expect(split.starts).toHaveLength(2);
  });
});

describe("openFence", () => {
  it("finds a fenced block still open, and only that", () => {
    expect(openFence("```Python extra\nprint(1)\n")).toEqual({ language: "python", code: "print(1)" });
    expect(openFence("~~~~\na\n~~~\nb")).toEqual({ language: "", code: "a\n~~~\nb" });
    expect(openFence("```js\nx\n```\n")).toBeNull();
    expect(openFence("~~~\nx\n~~~~  \n\n")).toBeNull();
    expect(openFence("```js` inline")).toBeNull();
    expect(openFence("Text")).toBeNull();
  });
});

describe("StreamingMarkdown", () => {
  it("renders what Markdown renders, but for the line breaks between blocks", () => {
    const html = (container: HTMLElement) => container.innerHTML.replace(/>\s+</g, "><");
    const whole = html(render(<Markdown>{SAMPLE}</Markdown>).container);
    const streamed = html(render(<StreamingMarkdown>{SAMPLE}</StreamingMarkdown>).container);
    expect(streamed).toBe(whole);
    expect(whole).toContain('<ol start="3">');
  });

  it("shows a code block still arriving as plain text, then highlights it", () => {
    const { container, rerender } = render(<StreamingMarkdown>{"Code:\n\n```python\nprint(1)"}</StreamingMarkdown>);
    expect(container.querySelector("pre")?.textContent).toBe("print(1)");
    expect(container.querySelector(".token")).toBeNull();
    rerender(<StreamingMarkdown>{"Code:\n\n```python\nprint(1)\n```\n"}</StreamingMarkdown>);
    expect(container.querySelector(".token")).not.toBeNull();
  });

  it("follows a growing text", () => {
    const { container, rerender } = render(<StreamingMarkdown>{"1. one"}</StreamingMarkdown>);
    rerender(<StreamingMarkdown>{"1. one\n2. two\n\nAfter."}</StreamingMarkdown>);
    expect(container.querySelectorAll("li")).toHaveLength(2);
    expect(container.querySelector("p:last-child")?.textContent).toBe("After.");
  });
});
