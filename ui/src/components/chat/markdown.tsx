import { isValidElement, memo, useState, type ReactNode } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { PrismLight as SyntaxHighlighter } from "react-syntax-highlighter";
import bash from "react-syntax-highlighter/dist/esm/languages/prism/bash";
import css from "react-syntax-highlighter/dist/esm/languages/prism/css";
import java from "react-syntax-highlighter/dist/esm/languages/prism/java";
import javascript from "react-syntax-highlighter/dist/esm/languages/prism/javascript";
import json from "react-syntax-highlighter/dist/esm/languages/prism/json";
import markup from "react-syntax-highlighter/dist/esm/languages/prism/markup";
import python from "react-syntax-highlighter/dist/esm/languages/prism/python";
import sql from "react-syntax-highlighter/dist/esm/languages/prism/sql";
import typescript from "react-syntax-highlighter/dist/esm/languages/prism/typescript";
import yaml from "react-syntax-highlighter/dist/esm/languages/prism/yaml";
import { oneLight } from "react-syntax-highlighter/dist/esm/styles/prism";
import { Check, Copy } from "lucide-react";

import { cn } from "@/lib/utils";

const LANGUAGES: Record<string, unknown> = { bash, css, java, javascript, json, markup, python, sql, typescript, yaml };
for (const [name, grammar] of Object.entries(LANGUAGES)) SyntaxHighlighter.registerLanguage(name, grammar);

const ALIASES: Record<string, string> = {
  sh: "bash",
  shell: "bash",
  zsh: "bash",
  console: "bash",
  js: "javascript",
  jsx: "javascript",
  ts: "typescript",
  tsx: "typescript",
  py: "python",
  yml: "yaml",
  html: "markup",
  xml: "markup",
  svg: "markup",
};

/** A code block; `plain` while it is still arriving: highlighting it on every piece costs too much. */
function CodeBlock({ language, code, plain = false }: { language: string; code: string; plain?: boolean }) {
  const [copied, setCopied] = useState(false);
  const grammar = ALIASES[language] ?? language;
  const highlighted = !plain && grammar in LANGUAGES;

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard blocked (insecure origin): the code stays selectable.
    }
  };

  return (
    <div className="not-prose my-3 overflow-hidden rounded-xl border bg-[#fafafa]">
      <div className="flex items-center justify-between border-b bg-muted/60 px-3 py-1.5">
        <span className="font-mono text-[11px] lowercase text-muted-foreground">{language || "text"}</span>
        <button
          type="button"
          onClick={copy}
          className="flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-muted-foreground transition-colors hover:bg-background hover:text-foreground"
          aria-label="Copy code"
        >
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      {highlighted ? (
        <SyntaxHighlighter
          language={grammar}
          style={oneLight}
          customStyle={{ margin: 0, padding: "0.875rem 1rem", background: "transparent", fontSize: "0.8125rem" }}
          codeTagProps={{ style: { fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace" } }}
        >
          {code}
        </SyntaxHighlighter>
      ) : (
        <pre className="overflow-x-auto px-4 py-3.5 font-mono text-[0.8125rem] leading-relaxed">{code}</pre>
      )}
    </div>
  );
}

const components: Components = {
  a: ({ node: _node, ...props }) => <a {...props} target="_blank" rel="noopener noreferrer" />,
  // A fenced block is the only code inside a <pre>: render it as a block, whatever its length.
  pre: ({ node: _node, children, ...props }) => {
    if (isValidElement<{ className?: string; children?: ReactNode }>(children)) {
      const match = /language-([\w+-]+)/.exec(children.props.className ?? "");
      const code = String(children.props.children ?? "").replace(/\n$/, "");
      return <CodeBlock language={match?.[1]?.toLowerCase() ?? ""} code={code} />;
    }
    return <pre {...props}>{children}</pre>;
  },
  code: ({ node: _node, className, children, ...props }) => (
    <code className={cn("rounded-md bg-muted px-1.5 py-0.5 font-mono text-[0.85em] font-normal", className)} {...props}>
      {children}
    </code>
  ),
  // An image would load from whatever address the text names, the answer's or a
  // cited document's: it is shown as a link to open instead.
  img: ({ node: _node, src, alt }) => {
    const label = `[${alt?.trim() || "image"}]`;
    return typeof src === "string" && src ? (
      <a href={src} target="_blank" rel="noopener noreferrer">
        {label}
      </a>
    ) : (
      <span>{label}</span>
    );
  },
  table: ({ node: _node, ...props }) => (
    <div className="my-3 overflow-x-auto rounded-lg border">
      <table {...props} className="my-0 w-full" />
    </div>
  ),
};

const REMARK_PLUGINS = [remarkGfm];

function Prose({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div
      className={cn(
        "prose prose-sm max-w-none break-words text-foreground",
        "prose-p:leading-7 prose-li:my-0.5 prose-headings:font-semibold prose-headings:tracking-tight",
        "prose-a:text-primary prose-a:no-underline hover:prose-a:underline",
        "prose-code:before:content-none prose-code:after:content-none",
        "prose-th:bg-muted/60 prose-th:px-3 prose-th:py-2 prose-td:px-3 prose-td:py-2",
        className,
      )}
    >
      {children}
    </div>
  );
}

const MarkdownBody = memo(function MarkdownBody({ children }: { children: string }) {
  return (
    <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={components}>
      {children}
    </ReactMarkdown>
  );
});

/** Chat markdown: GFM, links in a new tab, highlighted code blocks with a copy button. */
export const Markdown = memo(function Markdown({ children, className }: { children: string; className?: string }) {
  return (
    <Prose className={className}>
      <MarkdownBody>{children}</MarkdownBody>
    </Prose>
  );
});

const blockParser = unified().use(remarkParse).use(remarkGfm);

interface MdNode {
  type: string;
  children?: MdNode[];
}

/** A link or footnote definition changes how the text before it reads: such text is rendered whole. */
function hasDefinition(node: MdNode): boolean {
  return node.type === "definition" || node.type === "footnoteDefinition" || !!node.children?.some(hasDefinition);
}

/** Where each top-level block of `text` starts; `whole` when it must be rendered in one piece. */
export interface BlockSplit {
  text: string;
  starts: number[];
  whole: boolean;
}

/**
 * Split Markdown into its top-level blocks, as the parser reads them. Text
 * added at the end can change only the last block (the one still open), so
 * with `previous`, the split of a prefix, only that block and what follows
 * are parsed again.
 */
export function splitBlocks(text: string, previous?: BlockSplit | null): BlockSplit {
  if (previous?.whole && text.startsWith(previous.text)) return { text, starts: [0], whole: true };
  let from = 0;
  let kept: number[] = [];
  if (previous && !previous.whole && previous.starts.length && text.startsWith(previous.text)) {
    from = previous.starts[previous.starts.length - 1];
    kept = previous.starts.slice(0, -1);
  }
  const tail = blockParser.parse(text.slice(from));
  // Everything before `from` was parsed already, and held no definition.
  if (hasDefinition(tail)) return { text, starts: [0], whole: true };
  const starts = tail.children.map((node) => {
    // A block starts on its own line: keep its indentation with it.
    const offset = from + (node.position?.start.offset ?? 0);
    return text.lastIndexOf("\n", offset - 1) + 1;
  });
  return { text, starts: [...kept, ...starts], whole: false };
}

/**
 * An answer still arriving: each block renders on its own, so a new piece
 * parses and renders only the last block again, not the whole answer. A code
 * block still open shows as plain text, and is highlighted once it closes.
 */
const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})([^\n]*)\n?/;

/** The language and text of a fenced code block not closed yet, or null. */
export function openFence(block: string): { language: string; code: string } | null {
  const open = FENCE_OPEN.exec(block);
  if (!open) return null;
  const [fence, info] = [open[1], open[2]];
  // A backtick fence's info string has no backtick: "```js`" is inline code.
  if (fence[0] === "`" && info.includes("`")) return null;
  const lines = block.slice(open[0].length).split("\n");
  const close = new RegExp(`^ {0,3}${fence[0] === "`" ? "`" : "~"}{${fence.length},}[ \\t]*$`);
  if (lines.some((line) => close.test(line))) return null;
  return { language: info.trim().split(/\s+/)[0]?.toLowerCase() ?? "", code: lines.join("\n").replace(/\n$/, "") };
}

export function StreamingMarkdown({ children, className }: { children: string; className?: string }) {
  const [split, setSplit] = useState<BlockSplit | null>(null);
  let current = split;
  if (current?.text !== children) {
    current = splitBlocks(children, split);
    setSplit(current);
  }
  const { starts, whole } = current;
  const blocks = whole ? [children] : starts.map((start, i) => children.slice(i === 0 ? 0 : start, starts[i + 1]));
  return (
    <Prose className={className}>
      {blocks.map((block, i) => {
        const fence = !whole && i === blocks.length - 1 ? openFence(block) : null;
        return fence ? (
          <CodeBlock key={i} language={fence.language} code={fence.code} plain />
        ) : (
          <MarkdownBody key={i}>{block}</MarkdownBody>
        );
      })}
    </Prose>
  );
}
