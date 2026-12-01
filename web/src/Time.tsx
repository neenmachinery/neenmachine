const date = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit', timeZoneName: 'short',
})

export function Time({ iso }: { iso: string }) {
  return <time dateTime={iso}>{date.format(new Date(iso))}</time>
}
