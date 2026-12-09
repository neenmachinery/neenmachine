export const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

export function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}

const day = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' })
const dayOfYear = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

// "just now", "4 min ago", "3 h ago", "6 d ago", then "Dec 4" ("Dec 4, 2025" in another year): short, with no time
// zone, and the same in every engine. The full time is on hover.
export function Ago({ iso }: { iso: string }) {
  const at = new Date(iso)
  const minutes = Math.floor((Date.now() - at.getTime()) / 60_000)
  const text = minutes < 1 ? 'just now' : minutes < 60 ? `${minutes} min ago` : minutes < 24 * 60 ? `${Math.floor(minutes / 60)} h ago`
    : minutes < 7 * 24 * 60 ? `${Math.floor(minutes / (24 * 60))} d ago`
    : (at.getFullYear() === new Date().getFullYear() ? day : dayOfYear).format(at)
  return <time dateTime={iso} title={date.format(at)}>{text}</time>
}
