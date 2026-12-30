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
    user?: string; workspace?: string; admin?: boolean; login?: string; id?: number
    // slack: the workspace's app and its event subscription
    team_name?: string; app_id?: string; events?: 'pending' | 'on' | 'failing'; error?: string | null
  }
  status: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  clients: { client: string; last_used_at: string }[]
}
type Setup = { provider: string; command: string; revoke: string }
type Snapshot = { key: 'ok' | 'key_unavailable'; connections: Connection[]; setup: Setup[] }

const statusTone: Record<string, 'good' | 'warn' | 'bad' | 'neutral'> = {
  connected: 'good', revoked: 'bad', refresh_failed: 'bad', failing: 'bad', needs_admin: 'warn', app_ready: 'warn',
}
const statusLabel = (connection: Connection) =>
  connection.provider === 'slack' && connection.status === 'needs_admin' ? 'needs admin approval' : connection.status.replaceAll('_', ' ')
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

async function connectSlack(id: string) {
  const response = await fetch(`/accounts/api/connect/slack/${encodeURIComponent(id)}`, { method: 'POST' })
  const body = await readJson<{ authorize_url: string }>(response, (body) => typeof body?.authorize_url === 'string' && body.authorize_url.startsWith('https://slack.com/'))
  window.location.assign(body.authorize_url)
}

async function disconnect(id: string) {
  const response = await fetch(`/accounts/api/connections/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!response.ok && response.status !== 404) throw new Error(isWriteRefusal(response.status) ? 'refused' : 'failed')
}

// Under 700px each row stacks into labelled lines, so the page never scrolls sideways. The label is visual only:
// the sr-only column header already names the cell.
const cell = 'border-b border-line-soft px-3 py-2 text-left align-top first:ps-0 last:pe-0 max-[700px]:flex max-[700px]:gap-3 max-[700px]:border-0 max-[700px]:p-0 max-[700px]:py-0.5 max-[700px]:before:w-[6.5rem] max-[700px]:before:flex-none max-[700px]:before:text-muted max-[700px]:before:content-[attr(data-label)_/_""]'
// Short values stay on one line; only the account and the scope list may wrap.
const short = `${cell} whitespace-nowrap`
const wide = `${cell} wrap-anywhere`
const columns = ['provider', 'account', 'status', 'scopes', 'expires', 'last used', 'webhooks', 'actions']

function Expires({ iso }: { iso: string | null }) {
  if (!iso) return <span className="text-muted">never</span>
  return Date.parse(iso) > Date.now() ? <Until iso={iso} /> : <span className="text-danger">expired <Ago iso={iso} /></span>
}

function Scopes({ scopes }: { scopes: string[] }) {
  if (!scopes.length) return <span className="text-muted">all the key allows</span>
  return <details className="min-w-0 [&_summary]:cursor-pointer [&_summary]:whitespace-nowrap">
    <summary>{scopes.length} {scopes.length === 1 ? 'scope' : 'scopes'}</summary>
    <ul className="m-0 mt-1 list-none p-0 text-2xs text-muted">{scopes.map((scope) => <li key={scope}>{scope}</li>)}</ul>
  </details>
}

function Events({ connection }: { connection: Connection }) {
  if (connection.provider !== 'slack') return <span className="text-muted">polling</span>
  const state = connection.identity.events ?? 'pending'
  return <div><span className={state === 'failing' ? 'text-danger' : state === 'on' ? '' : 'text-muted'}>events {state}</span>
    {connection.identity.error && <div className="text-2xs text-muted">{connection.identity.error.replaceAll('_', ' ')}</div>}</div>
}

function Row({ connection, subdued, busy, connecting, onConnect, onDisconnect }: {
  connection: Connection; subdued: boolean; busy: boolean; connecting: boolean; onConnect: () => void
  onDisconnect: (event: MouseEvent<HTMLButtonElement>) => void
}) {
  const user = connection.identity.user
  const [provider, account, status, scopes, expires, used, webhooks, actions] = columns
  return <tr className="max-[700px]:block max-[700px]:border-b max-[700px]:border-line-soft max-[700px]:py-2">
    <td className={short} data-label={provider}>{connection.provider}</td>
    <td className={wide} data-label={account}><div className="min-w-0"><div>{connection.identity.team_name ?? connection.account}</div>{user && <div className="text-2xs text-muted">as {user}</div>}</div></td>
    <td className={short} data-label={status}><StatusBadge subdued={subdued} tone={statusTone[connection.status] ?? 'neutral'}>{statusLabel(connection)}</StatusBadge></td>
    <td className={wide} data-label={scopes}><Scopes scopes={connection.scopes} /></td>
    <td className={short} data-label={expires}><Expires iso={connection.expires_at} /></td>
    <td className={short} data-label={used}><div>{connection.last_used_at ? <Ago iso={connection.last_used_at} /> : <span className="text-muted">not yet</span>}
      {connection.clients.length > 0 && <div className="text-2xs text-muted">{connection.clients.map((item) => item.client).join(', ')}</div>}</div></td>
    <td className={short} data-label={webhooks}><Events connection={connection} /></td>
    <td className={short} data-label={actions}>
      {canConnect(connection) && <Button className="ghost -my-2 max-[700px]:my-0" busy={connecting} onClick={onConnect}
        aria-label={`${connection.status === 'connected' ? 'reconnect' : 'connect'} slack ${connection.identity.team_name ?? connection.account}`}>
        {connecting ? 'opening slack…' : connection.status === 'connected' ? 'reconnect' : 'connect'}</Button>}
      <Button className="ghost -my-2 max-[700px]:my-0" busy={busy} onClick={onDisconnect}
        aria-label={`disconnect ${connection.provider} ${connection.account}`}>{busy ? 'disconnecting…' : 'disconnect'}</Button>
    </td>
  </tr>
}

export function Component() {
  const client = useQueryClient()
  const accounts = useQuery({ queryKey: ['accounts'], queryFn: ({ signal }) => readAccounts(signal), refetchInterval: 30_000 })
  const [confirm, setConfirm] = useState<Connection>()
  const [done, setDone] = useState<string>()
  const heading = useRef<HTMLDivElement>(null)
  const remove = useMutation({
    mutationFn: (connection: Connection) => disconnect(connection.id),
    onMutate: () => setDone(undefined),
    onSuccess: (_, connection) => setDone(`disconnected ${connection.provider} ${connection.account}.`),
    onSettled: () => client.invalidateQueries({ queryKey: ['accounts'] }),
  })
  const connect = useMutation({ mutationFn: (connection: Connection) => connectSlack(connection.id) })
  // The OAuth callback lands here with the outcome; read once, never a token.
  const [returned] = useState(() => {
    const params = new URLSearchParams(window.location.search)
    const error = params.get('error')
    if (error?.startsWith('slack_')) {
      const code = error.slice('slack_'.length)
      return { tone: 'danger' as const, text: slackNotice[code] ?? `Slack did not connect (${code.replaceAll('_', ' ')}).` }
    }
    return params.get('connected') === 'slack' ? { tone: 'muted' as const, text: 'slack workspace connected.' } : undefined
  })
  const reload = () => { void accounts.refetch({ cancelRefetch: false }) }
  const data = accounts.data
  const keyState = data?.key
  const connections = data?.connections ?? []
  const missing = data?.setup.filter((item) => !connections.some((connection) => connection.provider === item.provider)) ?? []
  const revoke = data?.setup.find((item) => item.provider === confirm?.provider)?.revoke
  const line = 'mt-4 mb-0 font-mono text-sm'

  // Loading and error keep the loaded page's header, so nothing moves when the data arrives.
  return <main className="mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description="Connections to outside providers. Secrets stay in the broker; this page never shows or takes one." />
    <div ref={heading} tabIndex={-1} className="outline-none">
      {!data ? <>
        <p role={accounts.isError ? 'alert' : 'status'} className={`${line} ${accounts.isError ? '' : 'text-muted'}`}>
          {accounts.isError ? 'cannot load accounts. check the connection and retry.' : 'loading accounts…'}</p>
        {accounts.isError && <Button className="mt-3" onClick={reload}>retry</Button>}
      </> : <>
        {keyState !== 'ok' && <Note tone="danger" role="alert" label="key unavailable">the token store key cannot be read. the login keychain is possibly locked. every caller fails closed. unlock the login keychain, then run <code>bin/nm up accounts</code> from deploy.</Note>}
        {returned && <p role={returned.tone === 'danger' ? 'alert' : 'status'} className={`my-2 mx-0 font-mono text-2xs ${returned.tone === 'danger' ? 'text-deleted' : 'text-muted'}`}>{returned.text}</p>}
        {connect.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">cannot open Slack. reload and try again.</p>}
        {remove.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">disconnect failed. reload and try again.</p>}
        {done && <p role="status" className="my-2 mx-0 font-mono text-2xs text-muted">{done}</p>}
        {connections.length > 0 ? <div className="mt-4">
          <table className="w-full border-collapse font-mono text-sm tabular-nums max-[700px]:block [&_time]:text-[length:inherit]">
            <thead className="text-2xs text-muted max-[700px]:sr-only">
              <tr>{columns.map((label) =>
                <th key={label} scope="col" className="whitespace-nowrap border-b border-line-soft px-3 py-2 text-left font-normal first:ps-0 last:pe-0">{label}</th>)}</tr>
            </thead>
            <tbody className="max-[700px]:block">{connections.map((connection) => <Row key={connection.id} connection={connection} subdued={keyState !== 'ok'}
              busy={remove.isPending && remove.variables?.id === connection.id}
              connecting={(connect.isPending || connect.isSuccess) && connect.variables?.id === connection.id}
              onConnect={() => connect.mutate(connection)}
              onDisconnect={(event) => openDialog(event, () => setConfirm(connection))} />)}</tbody>
          </table>
        </div> : <p className={`${line} text-muted`}>no connected accounts yet.</p>}
        {connections.some((connection) => connection.provider === 'slack') && <p className={`${line} text-2xs text-muted`}>
          another Slack workspace: from the deploy checkout run <code>bin/nm accounts-import slack-config</code> with that workspace's configuration refresh token.</p>}
        {missing.length > 0 && <section className="mt-8">
          <h2 className="mx-0 mt-0 mb-2 font-mono text-sm font-semibold">not connected</h2>
          <ul className="m-0 list-none p-0 font-mono text-sm">{missing.map((item) => <li key={item.provider} className="border-b border-line-soft py-2">
            <strong className="font-medium">{item.provider}</strong>: from the deploy checkout run <code>{item.command}</code> and paste the value at the hidden prompt.
          </li>)}</ul>
        </section>}
      </>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title="disconnect account?" intent="danger" initialFocus="cancel"
      finalFocus={(opener) => (opener?.isConnected ? opener : heading.current) ?? false}
      description={<>this deletes <strong>{confirm?.provider} {confirm?.account}</strong> and its stored key; callers stop getting a token at once.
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
