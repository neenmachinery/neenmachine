import { type ReactNode } from 'react'

// A small markdown subset for untrusted text (PR, issue and ticket bodies), built as React elements:
// paragraphs, headings, lists, quotes, fenced and inline code, bold, italic and http(s) links.
// Raw HTML stays literal text. shortcut: no tables, nested lists or reference links; they read as text.

const fence = /^\s*(```|~~~)/
const heading = /^\s*(#{1,6})\s+(.*?)\s*#*\s*$/
const quote = /^\s*>\s?/
const bullet = /^\s*([-*+]|\d{1,9}[.)])\s+/

function isBlockStart(line: string) {
  return fence.test(line) || heading.test(line) || quote.test(line) || bullet.test(line)
}

function safeUrl(url: string) {
  try {
    const parsed = new URL(url)
    if (parsed.protocol === 'https:' || parsed.protocol === 'http:') return parsed.href
  } catch { /* Not an absolute URL: the text stays plain. */ }
  return null
}

// Code, images and links, autolinks, bold, then italic; the first match from the left wins.
// The capped link label and the URL stopping at "(" keep each scan bounded, so unmatched "[" or "[a](" runs stay linear.
const inlinePattern = new RegExp([
  /`([^`\n]+)`/.source,
  /!?\[([^\]\n]{0,300})\]\(\s*([^()\s]+)(?:\s+"[^"\n]*")?\s*\)/.source,
  /(https?:\/\/[^\s<>()[\]]*[^\s<>()[\].,;:!?'"])/.source,
  /\*\*(.+?)\*\*|__(.+?)__/.source,
  /\*([^*\s](?:[^*\n]*[^*\s])?)\*|(?<![\w])_([^_\s](?:[^_\n]*[^_\s])?)_(?![\w])/.source,
].join('|'), 'g')

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = []
  let last = 0
  for (const match of text.matchAll(inlinePattern)) {
    const [whole, code, label, href, auto, bold1, bold2, em1, em2] = match
    if (match.index > last) out.push(text.slice(last, match.index))
    last = match.index + whole.length
    const key = out.length
    if (code !== undefined) out.push(<code key={key}>{code}</code>)
    else if (href !== undefined) {
      const url = safeUrl(href)
      const content = inline(label || href)
      out.push(url ? <a key={key} href={url} target="_blank" rel="noreferrer noopener">{content}</a> : whole)
    } else if (auto !== undefined) {
      const url = safeUrl(auto)
      out.push(url ? <a key={key} href={url} target="_blank" rel="noreferrer noopener">{auto}</a> : auto)
    } else if (bold1 !== undefined || bold2 !== undefined) out.push(<strong key={key}>{inline(bold1 ?? bold2)}</strong>)
    else out.push(<em key={key}>{inline(em1 ?? em2)}</em>)
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}

function blocks(lines: string[]): ReactNode[] {
  const out: ReactNode[] = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    const key = out.length
    if (!line.trim()) { i++; continue }
    const open = line.match(fence)
    if (open) {
      const body: string[] = []
      for (i++; i < lines.length && !lines[i].trim().startsWith(open[1]); i++) body.push(lines[i])
      i++ // The closing fence; an unclosed fence runs to the end.
      out.push(<pre key={key}><code>{body.join('\n')}</code></pre>)
      continue
    }
    const title = line.match(heading)
    if (title) {
      const Tag = `h${Math.min(title[1].length + 2, 6)}` as 'h3'
      out.push(<Tag key={key}>{inline(title[2])}</Tag>)
      i++
      continue
    }
    if (quote.test(line)) {
      const body: string[] = []
      for (; i < lines.length && quote.test(lines[i]); i++) body.push(lines[i].replace(quote, ''))
      out.push(<blockquote key={key}>{blocks(body)}</blockquote>)
      continue
    }
    const item = line.match(bullet)
    if (item) {
      const ordered = /\d/.test(item[1])
      const items: string[] = []
      for (; i < lines.length; i++) {
        const next = lines[i].match(bullet)
        if (next) items.push(lines[i].slice(next[0].length))
        else if (lines[i].trim() && !isBlockStart(lines[i]) && /^\s/.test(lines[i])) items[items.length - 1] += `\n${lines[i].trim()}`
        else break
      }
      const children = items.map((text, n) => <li key={n}>{inline(text)}</li>)
      out.push(ordered ? <ol key={key} start={Number.parseInt(item[1], 10)}>{children}</ol> : <ul key={key}>{children}</ul>)
      continue
    }
    const body: string[] = []
    for (; i < lines.length && lines[i].trim() && (body.length === 0 || !isBlockStart(lines[i])); i++) body.push(lines[i])
    out.push(<p key={key}>{inline(body.join('\n'))}</p>)
  }
  return out
}

export function Markdown({ text }: { text: string }) {
  return <div className="markdown">{blocks(text.replace(/\r\n?/g, '\n').split('\n'))}</div>
}
