import { afterEach, expect, it } from "vitest";

import { answerSelection, textOfRange } from "./quote-selection";

afterEach(() => document.body.replaceChildren());

function rangeOf(html: string): Range {
  document.body.innerHTML = html;
  const range = document.createRange();
  range.selectNodeContents(document.body);
  return range;
}

function select(start: Node, startOffset: number, end: Node, endOffset: number): Selection {
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(start, startOffset, end, endOffset);
  return selection;
}

it("reads blocks as lines, cells apart, and code as it is indented", () => {
  expect(textOfRange(rangeOf("<p>One\n <b>bold</b> line</p>\n<ul>\n<li>a</li>\n<li>b</li>\n</ul>"))).toBe("One bold line\na\nb");
  expect(textOfRange(rangeOf("<table><tr><th>K</th><th>V</th></tr><tr><td>1</td><td>2</td></tr></table>"))).toBe("K | V\n1 | 2");
  expect(textOfRange(rangeOf("<div><button>Copy</button></div><pre><code>if x:\n    go()\n</code></pre>"))).toBe("if x:\n    go()");
});

it("keeps the indentation of a selection made inside a code block", () => {
  document.body.innerHTML = "<pre><code>if x:\n    go()\n    stop()</code></pre>";
  const code = document.querySelector("code")!.firstChild!;
  const range = document.createRange();
  range.setStart(code, 6);
  range.setEnd(code, code.textContent!.length);
  expect(textOfRange(range)).toBe("    go()\n    stop()");
});

it("quotes only what is selected in an answer, up to its end", () => {
  document.body.innerHTML = '<p id="q">Question</p><div data-answer="m1"><p>First part.</p><p>Last part.</p></div><p id="s">Sources</p>';
  const [first, last] = [...document.querySelectorAll("[data-answer] p")].map((p) => p.firstChild!);
  const [question, sources] = ["q", "s"].map((id) => document.getElementById(id)!.firstChild!);

  expect(answerSelection(select(first, 0, first, 5))).toMatchObject({ messageId: "m1", text: "First" });
  expect(answerSelection(select(last, 0, sources, 3))?.text).toBe("Last part.");
  // Backwards, too.
  expect(answerSelection(select(last, 4, first, 6))?.text).toBe("part.\nLast");
  expect(answerSelection(select(question, 0, first, 5))).toBeNull();
  expect(answerSelection(select(first, 2, first, 2))).toBeNull();
  expect(answerSelection(null)).toBeNull();
});
