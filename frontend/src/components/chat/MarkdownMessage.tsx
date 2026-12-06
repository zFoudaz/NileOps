import React from 'react';
import ReactMarkdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';

interface MarkdownMessageProps {
  content: string;
}

const markdownComponents: Components = {
  p: ({ children }) => <p className="mb-2 last:mb-0 leading-relaxed">{children}</p>,
  h1: ({ children }) => (
    <h1 className="text-[14px] font-bold text-[var(--teal2)] mt-2.5 mb-1.5 first:mt-0">
      {children}
    </h1>
  ),
  h2: ({ children }) => (
    <h2 className="text-[13.5px] font-bold text-[var(--teal2)] mt-2.5 mb-1 first:mt-0">
      {children}
    </h2>
  ),
  h3: ({ children }) => (
    <h3 className="text-[13px] font-semibold text-[var(--ink)] mt-2 mb-1 first:mt-0">
      {children}
    </h3>
  ),
  h4: ({ children }) => (
    <h4 className="text-[12.5px] font-semibold text-[var(--ink)] mt-1.5 mb-1 first:mt-0">
      {children}
    </h4>
  ),
  strong: ({ children }) => (
    <strong className="font-bold text-[var(--ink)]">{children}</strong>
  ),
  em: ({ children }) => <em className="italic">{children}</em>,
  ul: ({ children }) => (
    <ul className="list-disc ps-5 mb-2 last:mb-0 space-y-1">{children}</ul>
  ),
  ol: ({ children }) => (
    <ol className="list-decimal ps-5 mb-2 last:mb-0 space-y-1">{children}</ol>
  ),
  li: ({ children }) => <li className="leading-relaxed">{children}</li>,
  blockquote: ({ children }) => (
    <blockquote className="border-s-2 border-[var(--gold)] bg-[var(--bg)]/70 ps-2.5 pe-2 py-1 my-2 rounded-e text-[12.5px] text-[var(--mut)]">
      {children}
    </blockquote>
  ),
  hr: () => <hr className="my-2.5 border-[var(--line)]" />,
  a: ({ href, children }) => (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="text-[var(--teal)] underline underline-offset-2 hover:text-[var(--teal2)]"
    >
      {children}
    </a>
  ),
  pre: ({ children }) => (
    <pre
      dir="ltr"
      className="my-2 overflow-x-auto rounded-lg bg-[var(--bg)] border border-[var(--line)] p-2.5 text-[11.5px] text-left font-mono text-[var(--ink)]"
    >
      {children}
    </pre>
  ),
  code: ({ className, children }) => {
    const isBlock = Boolean(className) || String(children).includes('\n');
    if (isBlock) {
      return <code className={className}>{children}</code>;
    }
    return (
      <code
        dir="ltr"
        className="inline-block rounded bg-[var(--bg)] border border-[var(--line)] px-1.5 py-0.5 text-[11.5px] font-mono text-[var(--teal2)]"
      >
        {children}
      </code>
    );
  },
  table: ({ children }) => (
    <div className="my-2 overflow-x-auto rounded-lg border border-[var(--line)] bg-[var(--card)]">
      <table className="w-full border-collapse text-[12px] text-right">{children}</table>
    </div>
  ),
  thead: ({ children }) => (
    <thead className="bg-[var(--in-bg)] text-[var(--teal2)]">{children}</thead>
  ),
  tbody: ({ children }) => (
    <tbody className="divide-y divide-[var(--line)]">{children}</tbody>
  ),
  tr: ({ children }) => (
    <tr className="border-b border-[var(--line)] last:border-b-0">{children}</tr>
  ),
  th: ({ children }) => (
    <th className="px-2.5 py-1.5 font-semibold border-e border-[var(--line)] last:border-e-0 whitespace-nowrap">
      {children}
    </th>
  ),
  td: ({ children }) => (
    <td className="px-2.5 py-1.5 border-e border-[var(--line)] last:border-e-0 align-top">
      {children}
    </td>
  ),
};

export const MarkdownMessage: React.FC<MarkdownMessageProps> = ({ content }) => {
  return (
    <div className="text-[13px] leading-relaxed break-words">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
        {content}
      </ReactMarkdown>
    </div>
  );
};
