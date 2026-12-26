/** Marks the text of an answer that can be quoted; its value is the message id. */
export const ANSWER_ATTRIBUTE = "data-answer";

const BLOCKS = new Set(
  "ADDRESS BLOCKQUOTE DIV DL DT DD H1 H2 H3 H4 H5 H6 HR LI OL P PRE TABLE TBODY THEAD TR UL".split(" "),
);

/** The text of a range as it reads on the page: one line per block, cells apart, code as it is indented. */
export function textOfRange(range: Range): string {
  let text = "";
  const breakLine = () => {
    text = text.replace(/ +$/, "");
    if (text && !text.endsWith("\n")) text += "\n";
  };
  const walk = (node: Node, inPre: boolean) => {
    if (node.nodeType === Node.TEXT_NODE) {
      const data = node.textContent ?? "";
      if (inPre) text += data;
      else {
        const flat = data.replace(/\s+/g, " ");
        text += !text || /\s$/.test(text) ? flat.trimStart() : flat;
      }
      return;
    }
    const tag = node instanceof Element ? node.tagName : "";
    // The "Copy" button of a code block.
    if (tag === "BUTTON") return;
    if (tag === "BR") {
      text += "\n";
      return;
    }
    if ((tag === "TD" || tag === "TH") && node.previousSibling) text += " | ";
    if (BLOCKS.has(tag)) breakLine();
    node.childNodes.forEach((child) => walk(child, inPre || tag === "PRE"));
    if (BLOCKS.has(tag)) breakLine();
  };
  const around = range.commonAncestorContainer;
  const element = around instanceof Element ? around : around.parentElement;
  walk(range.cloneContents(), !!element?.closest("pre"));
  return text.replace(/^\s*\n|\s+$/g, "");
}

export interface AnswerSelection {
  messageId: string;
  text: string;
  range: Range;
}

/**
 * The part of an answer selected on the page, or null. A selection that runs
 * past its answer (a triple click on the last line does) stops where it ends.
 */
export function answerSelection(selection: Selection | null): AnswerSelection | null {
  if (!selection || selection.isCollapsed || !selection.rangeCount) return null;
  // A copy: the selection moves on when the question box takes the focus.
  const range = selection.getRangeAt(0).cloneRange();
  const start = range.startContainer;
  const answer = (start instanceof Element ? start : start.parentElement)?.closest(`[${ANSWER_ATTRIBUTE}]`);
  if (!answer) return null;
  if (!answer.contains(range.endContainer)) range.setEnd(answer, answer.childNodes.length);
  const text = textOfRange(range);
  return text ? { messageId: answer.getAttribute(ANSWER_ATTRIBUTE)!, text, range } : null;
}
