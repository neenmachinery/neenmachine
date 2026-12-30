import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { type MouseEvent, useRef, useState } from 'react'
import { isWriteRefusal, readJson } from '../api'
import { Dialog, openDialog } from '../Dialog'
import { Ago } from '../Time'
import { Button, focusLanding, Note, PageHeader, PageState, StateMessage, StatusBadge } from '../ui'

const title = 'accounts'

type Connection = {
  id: string
  provider: string
  account: string
  identity: { user?: string; workspace?: string; admin?: boolean }
  status: string
  scopes: string[]
  expires_at: string | null
  last_used_at: string | null
  clients: { client: string; last_used_at: string }[]
}
type Setup = { provider: string; command: string; revoke: string }
type Snapshot = { key: 'ok' | 'key_unavailable'; connections: Connection[]; setup: Setup[] }

const statusTone: Record<string, 'good' | 'warn' | 'bad' | 'neutral'> = { connected: 'good', revoked: 'bad', refresh_failed: 'bad', needs_admin: 'warn' }
const valid = (body: any) => Array.isArray(body?.connections) && Array.isArray(body?.setup) && typeof body?.key === 'string'

async function readAccounts(signal: AbortSignal): Promise<Snapshot> {
  return readJson(await fetch('/accounts/api/connections', { signal, cache: 'no-store' }), valid)
}

async function disconnect(id: string) {
  const response = await fetch(`/accounts/api/connections/${encodeURIComponent(id)}`, { method: 'DELETE' })
  if (!response.ok && response.status !== 404) throw new Error(isWriteRefusal(response.status) ? 'refused' : 'failed')
}

const cell = 'border-b border-line-soft px-3 py-2 text-left align-top first:ps-0 last:pe-0'

function Row({ connection, onDisconnect }: { connection: Connection; onDisconnect: (event: MouseEvent<HTMLButtonElement>) => void }) {
  const user = connection.identity.user
  return <tr>
    <td className={cell}>{connection.provider}</td>
    <td className={cell}>{connection.account}{user && <div className="text-2xs text-muted">as {user}</div>}</td>
    <td className={cell}><StatusBadge tone={statusTone[connection.status] ?? 'neutral'}>{connection.status.replaceAll('_', ' ')}</StatusBadge></td>
    <td className={cell}>{connection.scopes.length ? connection.scopes.join(', ') : <span className="text-muted">all the key allows</span>}</td>
    <td className={cell}>{connection.expires_at ? <Ago iso={connection.expires_at} /> : 'never'}</td>
    <td className={cell}>{connection.last_used_at ? <Ago iso={connection.last_used_at} /> : <span className="text-muted">not yet</span>}
      {connection.clients.length > 0 && <div className="text-2xs text-muted">{connection.clients.map((item) => item.client).join(', ')}</div>}</td>
    <td className={cell}><span className="text-muted">polling</span></td>
    <td className={cell}><Button className="ghost -ms-[10px]" onClick={onDisconnect}>disconnect</Button></td>
  </tr>
}

export function Component() {
  const client = useQueryClient()
  const accounts = useQuery({ queryKey: ['accounts'], queryFn: ({ signal }) => readAccounts(signal), refetchInterval: 30_000 })
  const [confirm, setConfirm] = useState<Connection>()
  const heading = useRef<HTMLDivElement>(null)
  const remove = useMutation({
    mutationFn: (connection: Connection) => disconnect(connection.id),
    onSettled: () => client.invalidateQueries({ queryKey: ['accounts'] }),
  })
  const reload = () => { void accounts.refetch({ cancelRefetch: false }) }
  if (!accounts.data) return <PageState title={title} role={accounts.isError ? 'alert' : undefined}
    message={accounts.isError ? 'cannot load accounts. check the connection and retry.' : 'loading accounts…'}
    action={accounts.isError && <Button onClick={reload}>retry</Button>} />

  const { key, connections, setup } = accounts.data
  const missing = setup.filter((item) => !connections.some((connection) => connection.provider === item.provider))
  const revoke = setup.find((item) => item.provider === confirm?.provider)?.revoke

  return <main className="mx-auto box-border w-full max-w-data px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3 max-[700px]:[&_button]:min-h-target-coarse">
    <title>{`${title} · neenmachine`}</title>
    <PageHeader title={title} description="Connections to outside providers. Secrets stay in the broker; this page never shows or takes one." />
    <div ref={heading} tabIndex={-1} className="outline-none">
      {key !== 'ok' && <Note tone="danger" role="alert" label="key unavailable">the token store key cannot be read (Keychain locked?). every caller fails closed. unlock the login keychain, then run <code>bin/nm up accounts</code> from deploy.</Note>}
      {remove.isError && <p role="alert" className="my-2 mx-0 font-mono text-2xs text-deleted">disconnect failed. reload and try again.</p>}
      {connections.length > 0 ? <div className="mt-4 overflow-x-auto">
        <table className="w-full border-collapse font-mono text-sm tabular-nums">
          <thead className="text-2xs text-muted">
            <tr>{['provider', 'account', 'status', 'scopes', 'expires', 'last used', 'webhooks', 'actions'].map((label) =>
              <th key={label} scope="col" className={`${cell} font-normal`}>{label}</th>)}</tr>
          </thead>
          <tbody>{connections.map((connection) => <Row key={connection.id} connection={connection}
            onDisconnect={(event) => openDialog(event, () => setConfirm(connection))} />)}</tbody>
        </table>
      </div> : <StateMessage message="no connected accounts yet." />}
      {missing.length > 0 && <section className="mt-8">
        <h2 className="mx-0 mt-0 mb-2 font-mono text-sm font-semibold">not connected</h2>
        <ul className="m-0 list-none p-0 font-mono text-sm">{missing.map((item) => <li key={item.provider} className="border-b border-line-soft py-2">
          <strong className="font-medium">{item.provider}</strong>: from the deploy checkout run <code>{item.command}</code> and paste the key at the hidden prompt.
        </li>)}</ul>
      </section>}
    </div>
    <Dialog open={!!confirm} onOpenChange={(open) => { if (!open) setConfirm(undefined) }} title="disconnect account?" intent="danger" initialFocus="cancel"
      finalFocus={(opener) => (opener?.isConnected ? opener : heading.current) ?? false}
      description={<>this deletes <strong>{confirm?.provider} {confirm?.account}</strong> and its stored key; callers stop getting a token at once.
        the key itself stays valid: revoke it in {revoke ?? 'the provider settings'}.</>}>
      {(cancel, complete) => <div className="actions flex flex-wrap items-center gap-1.5 dialog-actions mt-2.5">{cancel}
        <Button className="primary" onClick={() => {
          if (confirm) complete(() => {
            if (heading.current) focusLanding(heading.current)
            remove.mutate(confirm)
          })
        }}>disconnect</Button>
      </div>}
    </Dialog>
  </main>
}
