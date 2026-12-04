import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

/** Renders RCA markdown as text only (no raw HTML is interpreted). */
export function Markdown({ children }: { children: string }) {
  return (
    <div className="prose-rca">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children }) => (
            <a href={href} target="_blank" rel="noreferrer noopener">
              {children}
            </a>
          ),
        }}
      >
        {children}
      </ReactMarkdown>
    </div>
  );
}
