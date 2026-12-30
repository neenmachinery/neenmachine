import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type MouseEvent, type ReactNode, useEffect, useRef, useState } from 'react'
import { isWriteRefusal, readJson } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { Ago, Until } from '../Time'
import { setUrlParams } from '../urlParams'
import { Button, focusLanding, Note, PageHeader, StatusBadge } from '../ui'

const title = 'accounts'

type Connection = {
  id: string
  provider: string
  account: string
  identity: {
    user?: string; workspace?: string; admin?: boolean; login?: string; id?: number; email?: string
    // slack: the workspace's app and its event subscription
    team_name?: string; app_id?: string; events?: 'pending' | 'on' | 'failing'; error?: string | null
    // slack: the scopes Slack refused, left out of the app
    dropped_scopes?: string[]
  }
  status: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  clients: { client: string; last_used_at: string }[]
  webhooks: Webhooks | null
  // Google only: the Calendar push channels accounts keeps for the account.
  push?: { state: 'ok' | 'failed' | 'pending'; error: string | null; calendars: number; poll_only?: string[]; renew_at: string | null }
  // Google and Slack: the scopes the app asks for that this grant lacks (a partial consent, or scopes added later).
  missing_scopes?: string[]
}
// GitHub reports orgs, repos, and polled repos; Linear the public-teams hook and its private teams.
type Webhooks = {
  state: string; orgs?: string[]; repos?: string[]; poll?: string[]; sso_required?: string[]
  public?: boolean; teams?: string[]
  // errors: the calls the last reconcile could not make (some left no hook row behind)
  errors?: number; ok: number; failing: number; last_delivery_at: string | null
}
type Setup = { provider: string; command: string; revoke: string }
type Google = { client: boolean; redirect_uri: string | null; scopes: string[] }
type Snapshot = { key: 'ok' | 'key_unavailable'; connections: Connection[]; setup: Setup[]; google?: Google }

const statusTone: Record<string, 'good' | 'warn' | 'bad' | 'neutral'> = {
  connected: 'good', revoked: 'bad', refresh_failed: 'bad', failing: 'bad', needs_admin: 'warn', app_ready: 'warn', missing_scopes: 'warn',
}
// A connected grant that lacks scopes added since it was made still works; it needs a reconnect for the new ones.
const needsReconnect = (connection: Connection) => connection.status === 'connected' && !!connection.missing_scopes?.length
const statusLabel = (connection: Connection) =>
  needsReconnect(connection) ? 'reconnect for new scopes'
    : connection.provider === 'slack' && connection.status === 'needs_admin' ? 'needs admin approval'
    : connection.status === 'app_ready' ? 'app ready, not connected' : connection.status.replaceAll('_', ' ')
// A Slack workspace whose app exists but has no user token yet: consent on Slack connects it.
const canConnect = (connection: Connection) => connection.provider === 'slack' && !!connection.identity.app_id
// A Google row's reconnect runs the same consent as connect google; Google then updates the account that signs in.
const canReconnect = (connection: Connection) => canConnect(connection) || connection.provider === 'google'
// The one name of a connection on the page: its row, its buttons, the disconnect Dialog, and the done line.
const label = (connection: Connection) => connection.identity.team_name ?? connection.account
const valid = (body: any) => Array.isArray(body?.connections) && Array.isArray(body?.setup) && ['ok', 'key_unavailable'].includes(body?.key)

async function readAccounts(signal: AbortSignal): Promise<Snapshot> {
  return readJson(await fetch('/accounts/api/connections', { signal, cache: 'no-store' }), valid)
}

// Linear has no delivery log to read, so a Linear hook's last delivery is the last one activity verified (signed by
// any connected workspace's secret).
async function readLinearVerified(signal: AbortSignal): Promise<string | null> {
  const body = await readJson<any>(await fetch('/activity/api/webhooks', { signal, cache: 'no-store' }), (body) => typeof body?.paths === 'object')
  const at = body.paths?.['/webhooks/linear']?.last_verified_at
  return typeof at === 'string' ? at : null
}

async function connectSlack(id: string) {
  const response = await fetch(`/accounts/api/connect/slack/${encodeURIComponent(id)}`, { method: 'POST' })
  const body = await readJson<{ authorize_url: string }>(response, (body) => typeof body?.authorize_url === 'string' && body.authorize_url.startsWith('https://slack.com/'))
  window.location.assign(body.authorize_url)
}

// The authorize URL from the server; the page then navigates there at top level, never in a frame or popup.
async function connectGoogle() {
  const response = await fetch('/accounts/api/connect/google', { method: 'POST' })
  if (!response.ok) throw new Error(isWriteRefusal(response.status) ? 'refused' : 'failed')
  const body = await response.json()
  if (typeof body?.authorize_url !== 'string' || !body.authorize_url.startsWith('https://accounts.google.com/')) throw new Error('failed')
  window.location.assign(body.authorize_url)
}

const noticeTone = { ok: 'text-muted', warn: 'text-warning', bad: 'text-deleted' } as const

// Each callback error code the server sends: what happened, then the one step that fixes it.
const keyNotice = (provider: string) => `${provider} did not connect: the token store key cannot be read. unlock the login keychain, then run bin/nm up accounts from deploy.`
const originNotice = (provider: string) => `${provider} did not connect: NM_PAGES_ORIGIN is not set, so there is no redirect address. set it in the deploy .env, then run bin/nm up accounts.`
const googleNotice: Record<string, string> = {
  state: 'the Google sign-in link was used or came from another browser. press connect google again.',
  expired: 'the Google sign-in link expired. press connect google again.',
  denied: 'Google consent was cancelled. press connect google to try again.',
  missing_scopes: 'Google connected, but some boxes were left unchecked. press reconnect on its row and allow every box.',
  exchange: 'Google did not accept the sign-in. press connect google again.',
  identity: 'Google did not say which account signed in. press connect google again.',
  no_refresh_token: "Google gave no lasting access. remove this app's access in Google Account > Security > third-party connections, then press connect google.",
  no_client: 'no Google client is stored. from the deploy checkout run bin/nm accounts-import google-client.',
  no_origin: originNotice('Google'),
  key_unavailable: keyNotice('Google'),
  unavailable: 'Google could not be reached. wait a minute, then press connect google again.',
}
const slackNotice: Record<string, string> = {
  state: 'the Slack sign-in link was used or came from another browser. press connect again.',
  expired: 'the Slack sign-in link expired. press connect again.',
  access_denied: 'Slack consent was cancelled. press connect to try again.',
  denied: 'Slack consent was cancelled. press connect to try again.',
  wrong_workspace: 'Slack connected a different workspace. press connect on the row of the workspace you approved.',
  invalid_code: 'Slack did not accept the sign-in. press connect again.',
  disconnected: 'the Slack workspace was disconnected during sign-in. from the deploy checkout run bin/nm accounts-import slack-config again.',
  no_origin: originNotice('Slack'),
  key_unavailable: keyNotice('Slack'),
}
const providers = { google_: { notices: googleNotice, other: 'Google did not connect. press connect google to try again.' },
  slack_: { notices: slackNotice, other: 'Slack did not connect. press connect to try again.' } }

// What the OAuth callback put in the address: a short code, never a token. Only known codes show their own text; any
// other code gets its provider's general line, never the code itself.
// A Google consent with boxes left unchecked still connected, so it is a warning, not a failure.
const callbackNotice = (params: URLSearchParams): { tone: 'ok' | 'warn' | 'bad'; text: string } | undefined => {
  if (params.get('connected') === 'google') return { tone: 'ok', text: 'Google connected. its calendars and mail start arriving in activity within a minute.' }
  if (params.get('connected') === 'slack') return { tone: 'ok', text: 'Slack workspace connected.' }
  const error = params.get('error') ?? ''
  const prefix = (['google_', 'slack_'] as const).find((item) => error.startsWith(item))
  if (!prefix) return undefined
  const code = error.slice(prefix.length)
  const { notices, other } = providers[prefix]
  // Slack names an admin-approval refusal in several ways; the row then says needs admin approval.
  if (prefix === 'slack_' && /approval|restricted|admin/.test(code)) return { tone: 'bad', text: 'a Slack workspace admin must approve the app. press connect once they have.' }
  if (prefix === 'google_' && code === 'missing_scopes') return { tone: 'warn', text: googleNotice.missing_scopes }
  return { tone: 'bad', text: Object.hasOwn(notices, code) ? notices[code] : other }
}

// What the operator must still do after a disconnect (a Slack app Slack did not delete), or nothing.
async function disconnect(id: string): Promise<string | undefined> {
  const response = await fetch(`/accounts/api/connections/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (response.status === 404) return undefined
  const body = await readJson<{ notice: string | null }>(response, (body) => body?.notice === null || typeof body?.notice === 'string')
  return body.notice ?? undefined
}

// The table has fixed column widths, so opening a scope list moves nothing. When its container is narrower than the
// columns need (56rem; a 1280 px window with the sidebar keeps over 3rem to spare, with or without a scrollbar), each
// row becomes a title line (connection and actions) over a single column of labelled cells, so the page never scrolls
// sideways. The label is visual only: the sr-only column header already names the cell.
const cell = 'border-b border-line-soft px-3 py-3 text-left align-top first:ps-0 last:pe-0 @max-[56rem]:flex @max-[56rem]:min-w-0 @max-[56rem]:items-baseline @max-[56rem]:gap-3 @max-[56rem]:border-0 @max-[56rem]:p-0 @max-[56rem]:py-0.5 @max-[56rem]:before:w-[6.5rem] @max-[56rem]:before:flex-none @max-[56rem]:before:text-muted @max-[56rem]:before:content-[attr(data-label)_/_""]'
// A labelled line of its own in the grid.
const field = `${cell} @max-[56rem]:col-span-full`
// Values break only between words; a single word breaks only when it is longer than its whole column.
const wide = `${field} wrap-break-word`
// The grid's title line: the connection and its actions side by side, without labels.
const titleCell = `${cell} @max-[56rem]:row-start-1 @max-[56rem]:pb-1 @max-[56rem]:before:content-none`
const columns = ['connection', 'status', 'scopes', 'last used', 'actions']
const widths = ['', 'w-[13rem]', 'w-[13rem]', 'w-[12rem]', 'w-[8.5rem]']
// A Slack row with an app has two actions (connect or reconnect, and disconnect) side by side: the actions column takes
// the room from scopes and last used, so the connection column and the 56rem flip stay the same.
const pairedWidths = ['', 'w-[13rem]', 'w-[12rem]', 'w-[9.5rem]', 'w-[12.5rem]']

// An identifier (address, workspace, client) breaks only at its separators, never inside a run of letters.
const breakable = (text: string) => text.split(/(?<=[@/_-])|(?=\.)/).flatMap((part, index) => index ? [<wbr key={index} />, part] : [part])

// Only a usable or once-usable key has an expiry. Google and Slack tokens are refreshed by the broker when asked for, so
// a past expiry of a connected one is not something to act on; a refresh that fails sets its own status (Google
// `refresh_failed`, Slack `failing`).
const refreshed = (connection: Connection) => connection.provider === 'google' || connection.provider === 'slack'
function Expires({ connection }: { connection: Connection }) {
  if (!['connected', 'refresh_failed', 'expired'].includes(connection.status)) return null
  const iso = connection.expires_at
  if (!iso || (refreshed(connection) && connection.status === 'connected')) return null
  return Date.parse(iso) > Date.now() ? <div className="text-2xs text-muted">expires <Until iso={iso} /></div>
    : <div className="text-2xs text-danger">{connection.status === 'refresh_failed' && 'expired '}<Ago iso={iso} /></div>
}

// Every scope shows: short names, broken between scopes, and a name longer than its column only at its dots.
function Scopes({ scopes }: { scopes: string[] }) {
  if (!scopes.length) return <span className="text-muted">all the key allows</span>
  return <ul className="m-0 flex min-w-0 list-none flex-wrap gap-x-[1ch] p-0 text-2xs">{scopes.map((scope, index) =>
    <li key={scope} className="min-w-0 max-w-full">{breakable(scopeName(scope) ?? scope)}{index < scopes.length - 1 && ','}</li>)}</ul>
}

// Events that arrive need no line; only pending or failing ones do.
const eventsShown = (connection: Connection) => (connection.identity.events ?? 'pending') !== 'on' || !!connection.identity.error
function Events({ connection, subdued }: { connection: Connection; subdued: boolean }) {
  const state = connection.identity.events ?? 'pending'
  return <div><span className={state === 'failing' && !subdued ? 'text-danger' : state === 'on' ? '' : 'text-muted'}>events {state}</span>
    {connection.identity.error && <div className="text-2xs text-muted">{connection.identity.error.replaceAll('_', ' ')}</div>}</div>
}

// Hooks from the last reconcile: what has a hook, its health, and what the poll still covers.
// While the key cannot be read every status line is muted, like the badge: none of them is current.
function WebhookState({ hooks, lastDelivery, subdued }: { hooks: Webhooks; lastDelivery: string | null; subdued: boolean }) {
  if (hooks.state === 'no_public_url') return <span className="text-muted">polling (no public url)</span>
  if (hooks.state === 'needs_admin') return <div><span className={subdued ? 'text-muted' : 'text-warning'}>polling: needs an admin key</span>
    <div className="text-2xs text-muted">import a full-access key of a workspace admin</div></div>
  if (hooks.state === 'unauthorized' || hooks.state === 'error') return <span className={subdued ? 'text-muted' : 'text-danger'}>reconcile failed</span>
  const sso = hooks.sso_required?.length ?? 0
  const polled = hooks.poll?.length ?? 0
  // What the hooks cover, then failing hooks (only when some fail) on a line of its own, so no count reads as part of the other.
  return <div>
    <div>hooks on {covered(hooks)}</div>
    {hooks.failing > 0 && <div className={`whitespace-nowrap ${subdued ? 'text-muted' : 'text-danger'}`}>hooks: {hooks.failing} of {hooks.ok + hooks.failing} failing</div>}
    {/* A call the reconcile could not make can leave no hook row, so the failing count alone does not show it. */}
    {!!hooks.errors && <div className={subdued ? 'text-muted' : 'text-danger'}>reconcile: {plural(hooks.errors, 'call')} failed, tried again every 15&nbsp;min</div>}
    <div className="text-2xs text-muted">last delivery {lastDelivery ? <Ago iso={lastDelivery} /> : 'none yet'}
      {polled > 0 && `, ${polled} polled`}{sso > 0 && `, ${sso} need sso`}</div>
  </div>
}

// What the hooks cover: Linear names teams, GitHub orgs and repos.
function covered(hooks: Webhooks) {
  if (hooks.teams === undefined) {
    // A zero part says nothing; with neither, "0 repos" says no hook exists.
    const parts = [[hooks.orgs?.length ?? 0, 'org'], [hooks.repos?.length ?? 0, 'repo']] as const
    return parts.filter(([n]) => n > 0).map(([n, noun]) => plural(n, noun)).join(', ') || plural(0, 'repo')
  }
  const teams = hooks.teams.length
  if (!hooks.public) return plural(teams, 'private team')
  return teams ? `public + ${plural(teams, 'private team')}` : 'public teams'
}

const plural = (count: number, noun: string) => `${count} ${noun}${count === 1 ? '' : 's'}`

// Google only: the Calendar push channels, under the status badge. Every other provider updates by polling.
function Push({ push, subdued }: { push: NonNullable<Connection['push']>; subdued: boolean }) {
  if (push.state === 'pending') return <div className="text-2xs text-muted">push: setting up</div>
  const calendars = plural(push.calendars, 'calendar')
  if (push.state === 'failed') return <div className="text-2xs text-muted"><span className={subdued ? '' : 'text-danger'}>push: refused</span> ({push.error?.replaceAll('_', ' ') ?? 'error'}); {calendars} read every 60&nbsp;s</div>
  const polled = push.poll_only?.length ?? 0
  return <div className="text-2xs text-muted">push: {calendars}{polled > 0 && <>, {polled} without push read every 60&nbsp;s</>}</div>
}

// The short name of a Google scope URL: `https://www.googleapis.com/auth/calendar` -> `calendar`.
const scopeName = (scope: string) => scope === 'https://mail.google.com/' ? 'gmail' : scope.split('/').pop()

// What a disconnect does at the provider. Without the key nothing can be read, so nothing is revoked or deleted there.
function DisconnectCopy({ connection, keyOk, revoke }: { connection: Connection; keyOk: boolean; revoke?: string }) {
  const name = <strong>{connection.provider} {label(connection)}</strong>
  if (connection.provider === 'google') return keyOk
    ? <>this stops the calendar channels of <strong>{connection.account}</strong>, revokes its grant at Google, and deletes its stored tokens; callers stop getting a token at once.</>
    : <>this deletes {name} and its stored tokens; callers stop getting a token at once. the key cannot be read, so nothing is revoked at Google: remove this app's access in Google Account &gt; Security &gt; third-party connections.</>
  if (connection.provider === 'slack') return !keyOk
    ? <>this deletes {name}; callers stop getting a token at once. the key cannot be read, so nothing is revoked at Slack and the Slack app stays: delete it at api.slack.com/apps.</>
    : connection.status === 'connected'
    ? <>this revokes the token, deletes the Slack app, and deletes {name}; callers stop getting a token at once.</>
    : <>this deletes the Slack app and {name}.</>
  const settings = revoke ?? 'the provider settings'
  return keyOk
    ? <>this deletes the webhooks it made, then {name} and its stored key; callers stop getting a token at once. the key itself stays valid: revoke it in {settings}.</>
    : <>this deletes {name} and its stored key; callers stop getting a token at once. the key cannot be read, so its webhooks stay at {connection.provider}; the key itself stays valid: revoke it in {settings}.</>
}

// The status with everything about the key's health under it: expiry, missing scopes, and how updates arrive.
function Status({ connection, subdued, expired, linearVerified }: { connection: Connection; subdued: boolean; expired: boolean; linearVerified: string | null }) {
  // How updates arrive. Nothing when a working Slack app gets its events: then the whole cell is empty and, on a
  // narrow screen, its labelled line goes away.
  const updates = connection.provider === 'slack' ? eventsShown(connection) && <Events connection={connection} subdued={subdued} />
    : connection.webhooks
      ? <WebhookState hooks={connection.webhooks} subdued={subdued} lastDelivery={connection.provider === 'linear' ? linearVerified : connection.webhooks.last_delivery_at} />
    : connection.provider === 'github' ? <span className="text-muted">polling</span>
    : connection.push && <Push push={connection.push} subdued={subdued} />
  // The badge never breaks inside a word; the lines under it break a word only when it is longer than the column.
  return <div className="min-w-0 wrap-break-word [&>span]:wrap-normal">
    {/* A working connection shows no badge: only a state to act on gets one. */}
    {(expired || connection.status !== 'connected' || needsReconnect(connection)) &&
      <StatusBadge subdued={subdued} tone={expired ? 'bad' : needsReconnect(connection) ? 'warn' : statusTone[connection.status] ?? 'neutral'}>{expired ? 'expired' : statusLabel(connection)}</StatusBadge>}
    <Expires connection={connection} />
    {connection.missing_scopes?.length ? <div className="text-2xs text-muted">not granted: {connection.missing_scopes.map(scopeName).join(', ')}.
      {connection.provider === 'slack' ? ' press reconnect.' : ' press reconnect and allow every box.'}</div> : null}
    {connection.provider === 'slack' && connection.identity.dropped_scopes?.length
      ? <div className="text-2xs text-muted"><span className="text-warning">slack refused:</span> {connection.identity.dropped_scopes.join(', ')}</div> : null}
    {updates && <div className="text-2xs">{updates}</div>}
  </div>
}

// `help`: steps to fix the row's problem, on a full-width line under it (a Google grant that lacks scopes).
function Row({ connection, subdued, busy, connecting, linearVerified, help, onConnect, onDisconnect }: {
  connection: Connection; subdued: boolean; busy: boolean; connecting: boolean; linearVerified: string | null; help?: ReactNode; onConnect: () => void
  onDisconnect: (event: MouseEvent<HTMLButtonElement>) => void
}) {
  const user = connection.identity.user
  const [named, status, scopes, used, actions] = columns
  // A key that has expired is not usable, whatever the stored status says. A refreshed token's expiry is renewed on use.
  const expired = !refreshed(connection) && connection.status === 'connected' && connection.expires_at !== null && Date.parse(connection.expires_at) <= Date.now()
  // A Slack app with no user token yet connects; every other row with the action reconnects.
  const verb = connection.provider === 'slack' && connection.status !== 'connected' ? 'connect' : 'reconnect'
  const border = help ? '[&>td]:border-b-0' : '@max-[56rem]:border-b @max-[56rem]:border-line-soft'
  return <><tr className={`@max-[56rem]:grid @max-[56rem]:grid-cols-[minmax(0,1fr)_auto] @max-[56rem]:gap-x-3 @max-[56rem]:py-2 ${border}`}>
    <td className={`${titleCell} wrap-break-word`} data-label={named}><div className="min-w-0">
      <div className="font-medium">{breakable(connection.provider)}</div><div>{breakable(label(connection))}</div>
      {user && <div className="text-2xs text-muted">as {user}</div>}</div></td>
    <td className={`${field} @max-[56rem]:has-[>div:empty]:hidden`} data-label={status}><Status connection={connection} subdued={subdued} expired={expired} linearVerified={linearVerified} /></td>
    <td className={wide} data-label={scopes}><Scopes scopes={connection.scopes} /></td>
    <td className={wide} data-label={used}><div className="min-w-0">{connection.last_used_at ? <Ago iso={connection.last_used_at} /> : <span className="text-muted">not yet</span>}
      {/* Each client is one unit: the list breaks after a comma, a name only when it is longer than the column. */}
      {connection.clients.length > 0 && <div className="text-2xs text-muted">{connection.clients.map((item, index) =>
        <span key={item.client}>{index > 0 && ' '}<span className="inline-block max-w-full">{breakable(item.client)}{index < connection.clients.length - 1 && ','}</span></span>)}</div>}</div></td>
    <td className={`${titleCell} whitespace-nowrap @max-[56rem]:col-start-2`} data-label={actions}><div className="-my-2.5 flex flex-wrap justify-end gap-x-1.5 gap-y-1 @max-[56rem]:my-0 @min-[56rem]:justify-start">
      {canReconnect(connection) && <Button className="ghost" busy={connecting} disabled={subdued} onClick={onConnect}
        aria-label={`${verb} ${connection.provider} ${label(connection)}`}>
        {connecting ? `opening ${connection.provider}…` : verb}</Button>}
      <Button className="ghost" busy={busy} onClick={onDisconnect}
        aria-label={`disconnect ${connection.provider} ${label(connection)}`}>{busy ? 'disconnecting…' : 'disconnect'}</Button>
    </div></td>
  </tr>
  {help && <tr className="@max-[56rem]:block @max-[56rem]:border-b @max-[56rem]:border-line-soft">
    <td colSpan={columns.length} className="border-b border-line-soft pt-0 pb-3 @max-[56rem]:block @max-[56rem]:border-0">{help}</td></tr>}
  </>
}

export function Component() {
  const client = useQueryClient()
  const accounts = useQuery({ queryKey: ['accounts'], queryFn: ({ signal }) => readAccounts(signal), refetchInterval: 30_000, retry: 1 })
  const hasLinearHooks = accounts.data?.connections.some((connection) => connection.provider === 'linear' && connection.webhooks) ?? false
  const linearVerified = useQuery({
    queryKey: ['activity-webhooks'], queryFn: ({ signal }) => readLinearVerified(signal), enabled: hasLinearHooks, refetchInterval: 30_000, retry: 1,
  }).data ?? null
  const [confirm, setConfirm] = useState<Connection>()
  const [done, setDone] = useState<string>()
  const [notice] = useState(() => callbackNotice(new URLSearchParams(window.location.search)))
  // The notice is shown once: a reload, Back, or a bookmark does not bring it back.
  useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    if (params.has('connected') || params.has('error')) void setUrlParams({ connected: null, error: null })
  }, [])
  // The id of the Google row whose reconnect was pressed, or undefined for the connect google button.
  const googleConnect = useMutation({ mutationFn: (_row?: string) => connectGoogle() })
  const heading = useRef<HTMLDivElement>(null)
  const remove = useMutation({
    mutationFn: (connection: Connection) => disconnect(connection.id),
    onMutate: () => setDone(undefined),
    onSuccess: (notice, connection) => setDone(`disconnected ${connection.provider} ${label(connection)}.${notice ? ` ${notice}.` : ''}`),
    onSettled: () => client.invalidateQueries({ queryKey: ['accounts'] }),
  })
  const slackConnect = useMutation({ mutationFn: (connection: Connection) => connectSlack(connection.id) })
  // The retry button leaves with the error, so focus lands on the region that shows the outcome, not on the body.
  const reload = () => {
    if (heading.current) focusLanding(heading.current)
    void accounts.refetch({ cancelRefetch: false })
  }
  const data = accounts.data
  const keyState = data?.key
  const connections = data?.connections ?? []
  const missing = data?.setup.filter((item) => !connections.some((connection) => connection.provider === item.provider)) ?? []
  const revoke = data?.setup.find((item) => item.provider === confirm?.provider)?.revoke
  const line = 'mt-4 mb-0 font-mono text-sm'
  const google = data?.google
  const redirect = google?.redirect_uri
    ? <>register <code className="wrap-break-word">{breakable(google.redirect_uri)}</code> as the client's authorized redirect URI.</>
    : <>set <code>NM_PAGES_ORIGIN</code> in the deploy .env: the redirect URI comes from it.</>
  // The Cloud console steps no API can do; the scope list is the one the consent asks for.
  const cloud = google && <ol className="m-0 mt-1 ps-5 text-2xs text-muted [&_code]:[font:inherit]">
    <li>in the client's Google Cloud project, enable the Gmail API, Google Calendar API, and Google Drive API, and the MCP services <code>gmailmcp.googleapis.com</code>, <code>calendarmcp.googleapis.com</code>, and <code>drivemcp.googleapis.com</code>.</li>
    <li>in Google Auth Platform &gt; Clients, open the client and select "Use this client for an AI-powered agent".</li>
    <li>in Google Auth Platform &gt; Data Access &gt; Add or Remove Scopes, add: <span className="wrap-anywhere">{google.scopes.join(' ')}</span></li>
  </ol>
  // The Cloud steps show once, under the first Google row that lacks scopes.
  const cloudHelpRow = connections.find((connection) => connection.provider === 'google' && (needsReconnect(connection) || connection.status === 'missing_scopes'))?.id
  const googleOpening = (row?: string) => (googleConnect.isPending || googleConnect.isSuccess) && googleConnect.variables === row
  // Any number of Google accounts connect, so the button stays once one is connected; it is the page's main action.
  const connectButton = google?.client && <Button className="primary" busy={googleOpening()} disabled={keyState !== 'ok'} onClick={() => googleConnect.mutate(undefined)}>{googleOpening() ? 'opening google…' : 'connect google'}</Button>

  // Loading and error keep the loaded page's header, so nothing moves when the data arrives.
  return <main data-stable-gutter className="mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description="Connections to outside providers. Secrets stay in the broker; this page never shows or takes one." action={connectButton} />
    <div ref={heading} tabIndex={-1} className="outline-none">
      {!data ? <>
        <p role={accounts.isError ? 'alert' : 'status'} className={`${line} ${accounts.isError ? '' : 'text-muted'}`}>
          {accounts.isError ? 'cannot load accounts. check the connection and retry.' : 'loading accounts…'}</p>
        {accounts.isError && <Button className="mt-3" onClick={reload}>retry</Button>}
      </> : <>
        {keyState !== 'ok' && <Note tone="danger" role="alert" label="key unavailable">the token store key cannot be read. the login keychain is possibly locked. every caller fails closed. unlock the login keychain, then run <code className="whitespace-nowrap">bin/nm up accounts</code> from deploy.</Note>}
        {slackConnect.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">cannot open Slack. reload and try again.</p>}
        {remove.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">disconnect failed. reload and try again.</p>}
        {done && <p role="status" className="my-2 mx-0 font-mono text-2xs text-muted">{done}</p>}
        {notice && <p role={notice.tone === 'bad' ? 'alert' : 'status'} className={`my-2 mx-0 font-mono text-2xs ${noticeTone[notice.tone]}`}>{notice.text}</p>}
        {googleConnect.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">could not start Google sign-in. reload and try again.</p>}
        {connections.length > 0 ? <div className="@container mt-4">
          <table className="w-full table-fixed border-collapse font-mono text-sm tabular-nums @max-[56rem]:block [&_time]:text-[length:inherit]">
            <colgroup>{(connections.some(canReconnect) ? pairedWidths : widths).map((width, index) => <col key={columns[index]} className={width} />)}</colgroup>
            <thead className="text-2xs text-muted @max-[56rem]:sr-only">
              <tr>{columns.map((label) =>
                <th key={label} scope="col" className="whitespace-nowrap border-b border-line-soft px-3 py-2 text-left font-normal first:ps-0 last:pe-0">{label}</th>)}</tr>
            </thead>
            <tbody className="@max-[56rem]:block">{connections.map((connection) => <Row key={connection.id} connection={connection} subdued={keyState !== 'ok'} linearVerified={linearVerified}
              busy={remove.isPending && remove.variables?.id === connection.id}
              connecting={connection.provider === 'google' ? googleOpening(connection.id)
                : (slackConnect.isPending || slackConnect.isSuccess) && slackConnect.variables?.id === connection.id}
              help={connection.id === cloudHelpRow
                ? <div className="font-mono text-2xs text-muted">when the consent does not offer a scope, check the client's Cloud project:{cloud}</div> : undefined}
              onConnect={() => connection.provider === 'google' ? googleConnect.mutate(connection.id) : slackConnect.mutate(connection)}
              onDisconnect={(event) => openDialog(event, () => setConfirm(connection))} />)}</tbody>
          </table>
        </div> : !missing.length && <p className={`${line} text-muted`}>no connected accounts yet.</p>}
        {connections.some((connection) => connection.provider === 'slack') && <p className="mt-4 mb-0 font-mono text-2xs text-muted [&_code]:[font:inherit]">
          another Slack workspace: from the deploy checkout run <code className="whitespace-nowrap">bin/nm accounts-import slack-config</code> with that workspace's configuration refresh token.</p>}
        {missing.length > 0 && <section className="mt-8">
          <h2 className="mx-0 mt-0 mb-2 font-mono text-sm font-semibold">not connected</h2>
          <ul className="m-0 list-none p-0 font-mono text-sm">{missing.map((item) => <li key={item.provider} className="border-b border-line-soft py-2">
            {item.provider === 'google' && google?.client
              ? <><strong className="font-medium">google</strong>: the client is stored. {redirect} then press connect google.{cloud}</>
              : <><strong className="font-medium">{item.provider}</strong>: from the deploy checkout run <code className="whitespace-nowrap">{item.command}</code> and paste the value at the hidden prompt.
                {item.provider === 'google' && <> before that, {redirect}{cloud}</>}</>}
          </li>)}</ul>
        </section>}
      </>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title={`disconnect ${confirm?.provider ?? ''} ${confirm ? label(confirm) : ''}?`} intent="danger" initialFocus="cancel"
      finalFocus={(opener) => (opener?.isConnected ? opener : heading.current) ?? false}
      description={confirm && <DisconnectCopy connection={confirm} keyOk={keyState === 'ok'} revoke={revoke} />}>
      {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="danger" onClick={() => {
          if (confirm) complete(() => {
            if (heading.current) focusLanding(heading.current)
            remove.mutate(confirm)
          })
        }}>disconnect</Button>
      </div>}
    </Dialog>
  </main>
}
