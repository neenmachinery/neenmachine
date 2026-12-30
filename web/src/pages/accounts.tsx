import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type MouseEvent, useRef, useState } from 'react'
import { isWriteRefusal, readJson } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { Ago, Until } from '../Time'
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
  ok: number; failing: number; last_delivery_at: string | null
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
    : connection.provider === 'slack' && connection.status === 'needs_admin' ? 'needs admin approval' : connection.status.replaceAll('_', ' ')
// A Slack workspace whose app exists but has no user token yet: consent on Slack connects it.
const canConnect = (connection: Connection) => connection.provider === 'slack' && !!connection.identity.app_id
const slackNotice: Record<string, string> = {
  state: 'the sign-in link was used or came from another browser. press connect again.',
  expired: 'the sign-in link expired. press connect again.',
  wrong_workspace: 'Slack connected a different workspace. press connect on the row of the workspace you approved.',
  access_denied: 'Slack consent was cancelled.',
}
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

// What the OAuth callback put in the address: a short code, never a token.
const callbackNotice = (params: URLSearchParams) => {
  if (params.get('connected') === 'google') return { ok: true, text: 'connected google. its calendars and mail start arriving in activity within a minute.' }
  if (params.get('connected') === 'slack') return { ok: true, text: 'slack workspace connected.' }
  const error = params.get('error')
  if (error?.startsWith('google_')) return { ok: false, text: `google did not connect (${error.slice(7).replaceAll('_', ' ')}). press connect google to try again.` }
  if (error?.startsWith('slack_')) {
    const code = error.slice(6)
    return { ok: false, text: slackNotice[code] ?? `Slack did not connect (${code.replaceAll('_', ' ')}).` }
  }
  return undefined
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

function Expires({ iso }: { iso: string | null }) {
  if (!iso) return <div className="text-2xs text-muted">never expires</div>
  return Date.parse(iso) > Date.now() ? <div className="text-2xs text-muted">expires <Until iso={iso} /></div>
    : <div className="text-2xs text-danger">expired <Ago iso={iso} /></div>
}

function Scopes({ scopes }: { scopes: string[] }) {
  if (!scopes.length) return <span className="text-muted">all the key allows</span>
  const count = `${scopes.length} ${scopes.length === 1 ? 'scope' : 'scopes'}`
  // An own marker, so both engines show the same "+ 21 scopes", read as "21 scopes"; the toggle is only as wide as its
  // text plus room for the focus ring, and a touch target grows into the cell padding, not the row. The sr-only count
  // names the row, which skips the details group.
  return <><span className="sr-only">{count}</span><details className="group min-w-0">
    <summary className="-mx-1 flex w-fit cursor-pointer list-none items-center whitespace-nowrap px-1 before:w-[2ch] before:flex-none before:content-['+'_/_''] group-open:before:content-['−'_/_''] max-[700px]:-my-[12.5px] max-[700px]:py-[12.5px] pointer-coarse:-my-[12.5px] pointer-coarse:py-[12.5px] [&::-webkit-details-marker]:hidden">
      {count}</summary>
    <ul className="m-0 mt-1 list-none p-0 text-2xs text-muted">{scopes.map((scope) => <li key={scope}>{scopeName(scope)}</li>)}</ul>
  </details></>
}

function Events({ connection }: { connection: Connection }) {
  const state = connection.identity.events ?? 'pending'
  return <div><span className={state === 'failing' ? 'text-danger' : state === 'on' ? '' : 'text-muted'}>events {state}</span>
    {connection.identity.error && <div className="text-2xs text-muted">{connection.identity.error.replaceAll('_', ' ')}</div>}</div>
}

// Hooks from the last reconcile: what has a hook, its health, and what the poll still covers.
function WebhookState({ hooks, lastDelivery }: { hooks: Webhooks; lastDelivery: string | null }) {
  if (hooks.state === 'no_public_url') return <span className="text-muted">polling (no public url)</span>
  if (hooks.state === 'needs_admin') return <div><span className="text-warning">polling: needs an admin key</span>
    <div className="text-2xs text-muted">import a full-access key of a workspace admin</div></div>
  if (hooks.state === 'unauthorized' || hooks.state === 'error') return <span className="text-danger">reconcile failed</span>
  const sso = hooks.sso_required?.length ?? 0
  const covered = hooks.teams !== undefined
    ? `${hooks.public ? 'public teams' : 'no public hook'}, ${hooks.teams.length} private`
    : `${hooks.orgs?.length ?? 0} orgs, ${hooks.repos?.length ?? 0} repos`
  const polled = hooks.poll?.length ?? 0
  return <div>
    <div>{covered}{' '}
      <span className={hooks.failing ? 'text-danger' : 'text-muted'}>{hooks.ok} ok{hooks.failing ? `, ${hooks.failing} failing` : ''}</span></div>
    <div className="text-2xs text-muted">last delivery {lastDelivery ? <Ago iso={lastDelivery} /> : 'none yet'}
      {polled > 0 && `, ${polled} polled`}{sso > 0 && `, ${sso} need sso`}</div>
  </div>
}

// Google only: the Calendar push channels, under the status badge. Every other provider updates by polling.
function Push({ push }: { push: NonNullable<Connection['push']> }) {
  if (push.state === 'pending') return <div className="text-2xs text-muted">push: setting up</div>
  const calendars = `${push.calendars} ${push.calendars === 1 ? 'calendar' : 'calendars'}`
  if (push.state === 'failed') return <div className="text-2xs text-muted"><span className="text-danger">push: refused</span> ({push.error?.replaceAll('_', ' ') ?? 'error'}); {calendars} read every 60 s</div>
  const polled = push.poll_only?.length ?? 0
  return <div className="text-2xs text-muted">push: {calendars}{polled > 0 && <>, {polled} without push read every 60 s</>}
    {push.renew_at && <>, renew <Until iso={push.renew_at} /></>}</div>
}

// The short name of a Google scope URL: `https://www.googleapis.com/auth/calendar` -> `calendar`.
const scopeName = (scope: string) => scope === 'https://mail.google.com/' ? 'gmail' : scope.split('/').pop()

// The status with everything about the key's health under it: expiry, missing scopes, and how updates arrive.
function Status({ connection, subdued, expired, linearVerified }: { connection: Connection; subdued: boolean; expired: boolean; linearVerified: string | null }) {
  // The badge never breaks inside a word; the lines under it break a word only when it is longer than the column.
  return <div className="min-w-0 wrap-break-word [&>span]:wrap-normal">
    <StatusBadge subdued={subdued} tone={expired ? 'bad' : needsReconnect(connection) ? 'warn' : statusTone[connection.status] ?? 'neutral'}>{expired ? 'expired' : statusLabel(connection)}</StatusBadge>
    <Expires iso={connection.expires_at} />
    {connection.missing_scopes?.length ? <div className="text-2xs text-muted">not granted: {connection.missing_scopes.map(scopeName).join(', ')}.
      {connection.provider === 'slack' ? ' press reconnect.' : ' press connect google again and allow every box.'}</div> : null}
    {connection.provider === 'slack' && connection.identity.dropped_scopes?.length
      ? <div className="text-2xs text-muted"><span className="text-warning">slack refused:</span> {connection.identity.dropped_scopes.join(', ')}</div> : null}
    <div className="text-2xs">{connection.provider === 'slack' ? <Events connection={connection} />
      : connection.webhooks
        ? <WebhookState hooks={connection.webhooks} lastDelivery={connection.provider === 'linear' ? linearVerified : connection.webhooks.last_delivery_at} />
      : connection.provider === 'github' ? <span className="text-muted">polling</span>
      : connection.push && <Push push={connection.push} />}</div>
  </div>
}

function Row({ connection, subdued, busy, connecting, linearVerified, onConnect, onDisconnect }: {
  connection: Connection; subdued: boolean; busy: boolean; connecting: boolean; linearVerified: string | null; onConnect: () => void
  onDisconnect: (event: MouseEvent<HTMLButtonElement>) => void
}) {
  const user = connection.identity.user
  const [named, status, scopes, used, actions] = columns
  // A connection whose key has expired is not usable, whatever the stored status says.
  const expired = connection.status === 'connected' && connection.expires_at !== null && Date.parse(connection.expires_at) <= Date.now()
  return <tr className="@max-[56rem]:grid @max-[56rem]:grid-cols-[minmax(0,1fr)_auto] @max-[56rem]:gap-x-3 @max-[56rem]:border-b @max-[56rem]:border-line-soft @max-[56rem]:py-2">
    <td className={`${titleCell} wrap-break-word`} data-label={named}><div className="min-w-0">
      <div className="font-medium">{breakable(connection.provider)}</div><div>{breakable(connection.identity.team_name ?? connection.account)}</div>
      {user && <div className="text-2xs text-muted">as {user}</div>}</div></td>
    <td className={field} data-label={status}><Status connection={connection} subdued={subdued} expired={expired} linearVerified={linearVerified} /></td>
    <td className={wide} data-label={scopes}><Scopes scopes={connection.scopes} /></td>
    <td className={wide} data-label={used}><div className="min-w-0">{connection.last_used_at ? <Ago iso={connection.last_used_at} /> : <span className="text-muted">not yet</span>}
      {/* Each client is one unit: the list breaks after a comma, a name only when it is longer than the column. */}
      {connection.clients.length > 0 && <div className="text-2xs text-muted">{connection.clients.map((item, index) =>
        <span key={item.client}>{index > 0 && ' '}<span className="inline-block max-w-full">{breakable(item.client)}{index < connection.clients.length - 1 && ','}</span></span>)}</div>}</div></td>
    <td className={`${titleCell} whitespace-nowrap @max-[56rem]:col-start-2`} data-label={actions}><div className="-my-2.5 flex flex-wrap justify-end gap-x-1.5 gap-y-1 @max-[56rem]:my-0 @min-[56rem]:justify-start">
      {canConnect(connection) && <Button className="ghost" busy={connecting} onClick={onConnect}
        aria-label={`${connection.status === 'connected' ? 'reconnect' : 'connect'} slack ${connection.identity.team_name ?? connection.account}`}>
        {connecting ? 'opening slack…' : connection.status === 'connected' ? 'reconnect' : 'connect'}</Button>}
      <Button className="ghost" busy={busy} onClick={onDisconnect}
        aria-label={`disconnect ${connection.provider} ${connection.account}`}>{busy ? 'disconnecting…' : 'disconnect'}</Button>
    </div></td>
  </tr>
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
  const googleConnect = useMutation({ mutationFn: connectGoogle })
  const heading = useRef<HTMLDivElement>(null)
  const remove = useMutation({
    mutationFn: (connection: Connection) => disconnect(connection.id),
    onMutate: () => setDone(undefined),
    onSuccess: (notice, connection) => setDone(`disconnected ${connection.provider} ${connection.account}.${notice ? ` ${notice}.` : ''}`),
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
    : <>set <code>NM_PAGES_ORIGIN</code> in the deploy .env first: the redirect URI comes from it.</>
  // The Cloud console steps no API can do; the scope list is the one the consent asks for.
  const cloud = google && <ol className="m-0 mt-1 ps-5 text-2xs text-muted">
    <li>in the client's Google Cloud project, enable the Gmail API, Google Calendar API, and Google Drive API, and the MCP services <code>gmailmcp.googleapis.com</code>, <code>calendarmcp.googleapis.com</code>, and <code>drivemcp.googleapis.com</code>.</li>
    <li>in Google Auth Platform &gt; Clients, open the client and select "Use this client for an AI-powered agent".</li>
    <li>in Google Auth Platform &gt; Data Access &gt; Add or Remove Scopes, add: <span className="wrap-anywhere">{google.scopes.join(' ')}</span></li>
  </ol>
  const connectButton = <Button className="mt-2" busy={googleConnect.isPending} onClick={() => googleConnect.mutate()}>{googleConnect.isPending ? 'opening google…' : 'connect google'}</Button>

  // Loading and error keep the loaded page's header, so nothing moves when the data arrives.
  return <main data-stable-gutter className="mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description="Connections to outside providers. Secrets stay in the broker; this page never shows or takes one." />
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
        {notice && <p role={notice.ok ? 'status' : 'alert'} className={`my-2 mx-0 font-mono text-2xs ${notice.ok ? 'text-muted' : 'text-deleted'}`}>{notice.text}</p>}
        {googleConnect.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">could not start google sign-in. reload and try again.</p>}
        {connections.length > 0 ? <div className="@container mt-4">
          <table className="w-full table-fixed border-collapse font-mono text-sm tabular-nums @max-[56rem]:block [&_time]:text-[length:inherit]">
            <colgroup>{(connections.some(canConnect) ? pairedWidths : widths).map((width, index) => <col key={columns[index]} className={width} />)}</colgroup>
            <thead className="text-2xs text-muted @max-[56rem]:sr-only">
              <tr>{columns.map((label) =>
                <th key={label} scope="col" className="whitespace-nowrap border-b border-line-soft px-3 py-2 text-left font-normal first:ps-0 last:pe-0">{label}</th>)}</tr>
            </thead>
            <tbody className="@max-[56rem]:block">{connections.map((connection) => <Row key={connection.id} connection={connection} subdued={keyState !== 'ok'} linearVerified={linearVerified}
              busy={remove.isPending && remove.variables?.id === connection.id}
              connecting={(slackConnect.isPending || slackConnect.isSuccess) && slackConnect.variables?.id === connection.id}
              onConnect={() => slackConnect.mutate(connection)}
              onDisconnect={(event) => openDialog(event, () => setConfirm(connection))} />)}</tbody>
          </table>
          <p className="mx-0 mt-2 mb-0 font-mono text-2xs text-muted">{connections.some((connection) => connection.push) ? 'google calendars update by push where the status says so; everything else by polling.' : 'every provider updates by polling.'}</p>
        </div> : <p className={`${line} text-muted`}>no connected accounts yet.</p>}
        {connections.some((connection) => connection.provider === 'slack') && <p className={`${line} text-2xs text-muted`}>
          another Slack workspace: from the deploy checkout run <code className="whitespace-nowrap">bin/nm accounts-import slack-config</code> with that workspace's configuration refresh token.</p>}
        {missing.length > 0 && <section className="mt-8">
          <h2 className="mx-0 mt-0 mb-2 font-mono text-sm font-semibold">not connected</h2>
          <ul className="m-0 list-none p-0 font-mono text-sm">{missing.map((item) => <li key={item.provider} className="border-b border-line-soft py-2">
            {item.provider === 'google' && google?.client
              ? <><strong className="font-medium">google</strong>: the client is stored. {redirect}{cloud}<div>{connectButton}</div></>
              : <><strong className="font-medium">{item.provider}</strong>: from the deploy checkout run <code className="whitespace-nowrap">{item.command}</code> and paste the value at the hidden prompt.
                {item.provider === 'google' && <> before that, {redirect}{cloud}</>}</>}
          </li>)}</ul>
        </section>}
        {google?.client && connections.some((connection) => connection.provider === 'google') && <section className="mt-8 font-mono text-sm">
          <h2 className="mx-0 mt-0 mb-2 text-sm font-semibold">google</h2>
          <p className="m-0">connect another Google account, or reconnect one. {redirect}</p>
          {cloud}
          {connectButton}
        </section>}
      </>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title={`disconnect ${confirm?.provider ?? ''} ${confirm?.account ?? ''}?`} intent="danger" initialFocus="cancel"
      finalFocus={(opener) => (opener?.isConnected ? opener : heading.current) ?? false}
      description={confirm?.provider === 'google'
        ? <>this stops the calendar channels of <strong>{confirm.account}</strong>, revokes its grant at Google, and deletes its stored tokens; callers stop getting a token at once.</>
        : <>this deletes <strong>{confirm?.provider} {confirm?.account}</strong> and its stored key; callers stop getting a token at once.
          the key itself stays valid: revoke it in {revoke ?? 'the provider settings'}.</>}>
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
