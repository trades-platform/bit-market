// Minimal, dependency-free Markdown renderer for assistant replies.
// Input is escaped first, so the produced HTML only ever contains the tags we
// emit here — safe to use with `v-html` for trusted LLM output.

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
}

function renderInline(text: string): string {
  let out = escapeHtml(text)
  // Inline code first so its content is not further formatted.
  const codes: string[] = []
  out = out.replace(/`([^`]+)`/g, (_m, code: string) => {
    codes.push(`<code>${code}</code>`)
    return `\u0000${codes.length - 1}\u0000`
  })
  // Links [text](url) — only allow http(s) and relative targets.
  out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_m, label: string, href: string) => {
    if (!/^(https?:\/\/|\/)/.test(href)) return `${label} (${href})`
    return `<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`
  })
  out = out.replace(/\*\*\*([^*]+)\*\*\*/g, "<strong><em>$1</em></strong>")
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
  out = out.replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>")
  // Restore inline code placeholders.
  out = out.replace(/\u0000(\d+)\u0000/g, (_m, i: string) => codes[Number(i)])
  return out
}

export function renderMarkdown(source: string): string {
  const lines = source.replace(/\r\n/g, "\n").split("\n")
  const html: string[] = []
  let i = 0
  let listType: "ul" | "ol" | null = null

  const closeList = () => {
    if (listType) {
      html.push(`</${listType}>`)
      listType = null
    }
  }

  while (i < lines.length) {
    const line = lines[i]

    // Fenced code block.
    const fence = line.match(/^```(\w*)\s*$/)
    if (fence) {
      closeList()
      const body: string[] = []
      i++
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        body.push(lines[i])
        i++
      }
      i++ // skip closing fence
      html.push(`<pre><code>${escapeHtml(body.join("\n"))}</code></pre>`)
      continue
    }

    // Headings.
    const heading = line.match(/^(#{1,6})\s+(.*)$/)
    if (heading) {
      closeList()
      const level = heading[1].length
      html.push(`<h${level}>${renderInline(heading[2])}</h${level}>`)
      i++
      continue
    }

    // Unordered list item.
    const ul = line.match(/^\s*[-*]\s+(.*)$/)
    if (ul) {
      if (listType !== "ul") {
        closeList()
        html.push("<ul>")
        listType = "ul"
      }
      html.push(`<li>${renderInline(ul[1])}</li>`)
      i++
      continue
    }

    // Ordered list item.
    const ol = line.match(/^\s*\d+\.\s+(.*)$/)
    if (ol) {
      if (listType !== "ol") {
        closeList()
        html.push("<ol>")
        listType = "ol"
      }
      html.push(`<li>${renderInline(ol[1])}</li>`)
      i++
      continue
    }

    // Blank line.
    if (line.trim() === "") {
      closeList()
      i++
      continue
    }

    // Paragraph: gather consecutive non-empty, non-block lines.
    closeList()
    const para: string[] = [line]
    i++
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !/^```/.test(lines[i]) &&
      !/^#{1,6}\s/.test(lines[i]) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i])
    ) {
      para.push(lines[i])
      i++
    }
    html.push(`<p>${renderInline(para.join("\n")).replace(/\n/g, "<br />")}</p>`)
  }

  closeList()
  return html.join("")
}
