export const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

export function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}

// "just now", "4 min ago", "3 h ago", then the date; the full time is on hover.
export function Ago({ iso }: { iso: string }) {
  const minutes = Math.floor((Date.now() - new Date(iso).getTime()) / 60_000)
  const text = minutes < 1 ? 'just now' : minutes < 60 ? `${minutes} min ago` : minutes < 24 * 60 ? `${Math.floor(minutes / 60)} h ago` : date.format(new Date(iso))
  return <time dateTime={iso} title={date.format(new Date(iso))}>{text}</time>
}
