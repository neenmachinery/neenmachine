export const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

export function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}

const day = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short' })
const dayOfYear = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

const shortDate = (at: Date, now: number) => (at.getFullYear() === new Date(now).getFullYear() ? day : dayOfYear).format(at)

// "just now", "4 min ago", "3 h ago", "6 d ago", then "Dec 4" ("Dec 4, 2025" in another year): short, with no time
// zone, and the same in every engine. A time in the future also reads "just now" (clock skew).
export function agoText(at: Date, now = Date.now()) {
  const minutes = Math.floor((now - at.getTime()) / 60_000)
  return minutes < 1 ? 'just now' : minutes < 60 ? `${minutes} min ago` : minutes < 24 * 60 ? `${Math.floor(minutes / 60)} h ago`
    : minutes < 7 * 24 * 60 ? `${Math.floor(minutes / (24 * 60))} d ago` : shortDate(at, now)
}

// The future counterpart: "in 52 min", "in 11 h", "in 3 d", then "on Dec 4". A time already past reads "now".
export function untilText(at: Date, now = Date.now()) {
  const minutes = Math.ceil((at.getTime() - now) / 60_000)
  return minutes < 1 ? 'now' : minutes < 60 ? `in ${minutes} min` : minutes < 24 * 60 ? `in ${Math.floor(minutes / 60)} h`
    : minutes < 7 * 24 * 60 ? `in ${Math.floor(minutes / (24 * 60))} d` : `on ${shortDate(at, now)}`
}

// The full time is on hover.
export function Ago({ iso }: { iso: string }) {
  const at = new Date(iso)
  return <time dateTime={iso} title={date.format(at)}>{agoText(at)}</time>
}

export function Until({ iso }: { iso: string }) {
  const at = new Date(iso)
  return <time dateTime={iso} title={date.format(at)}>{untilText(at)}</time>
}
