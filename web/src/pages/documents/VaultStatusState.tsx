import { Button, Facts, Note, PageHeader, StatusBadge } from '../../ui'

export type VaultBlockedReason = 'setup_required' | 'key_unavailable' | 'vault_corrupted' | 'service_unavailable'

export function VaultStatusState({
  reason,
  message,
  busy,
  onRetry,
}: {
  reason: VaultBlockedReason
  message?: string
  busy?: boolean
  onRetry?: () => void
}) {
  if (reason === 'setup_required') {
    return (
      <main className="documents mx-auto box-border flex w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
        <title>documents · neenmachine</title>
        <PageHeader
          title="Documents"
          description="Encrypted personal document vault. Intake is disabled until vault setup is complete."
          action={<StatusBadge tone="warn">setup required</StatusBadge>}
        />
        <Note tone="warn" label="setup required">
          <p className="m-0">
            Document intake is disabled. No files can be uploaded, accepted from iMessage, or processed until host-local
            vault key setup and recovery acknowledgement are complete.
          </p>
          <p className="mt-2 mb-0 text-muted">
            Vault keys are managed locally on the host and are never entered in the browser.
          </p>
        </Note>
        <section className="max-w-reading" aria-label="Host setup commands">
          <p className="m-0 mb-2 font-mono text-xs text-muted">Run from the deploy checkout on the host:</p>
          <pre className="m-0 border border-line-strong bg-stripe px-3 py-2.5 font-mono text-xs/[1.6] whitespace-pre-wrap wrap-anywhere">
            <code>{`bin/nm documents-key init\nbin/nm documents-key acknowledge-recovery\nbin/nm up documents`}</code>
          </pre>
        </section>
        <Facts
          rows={[
            ['readiness', 'setup required'],
            ['intake', 'disabled'],
            ['storage', 'encrypted SQLite vault (documents.db)'],
            ['key entry', 'host-local only; never in the browser'],
          ]}
        />
        {onRetry && (
          <div className="mt-2 flex flex-wrap gap-2">
            <Button busy={busy} onClick={onRetry}>
              {busy ? 'Checking…' : 'Check readiness'}
            </Button>
          </div>
        )}
      </main>
    )
  }

  if (reason === 'key_unavailable') {
    return (
      <main className="documents mx-auto box-border flex w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
        <title>documents · neenmachine</title>
        <PageHeader
          title="Documents"
          description="Encrypted personal document vault. The host Keychain master key is currently unavailable."
          action={<StatusBadge tone="bad">key unavailable</StatusBadge>}
        />
        <Note tone="danger" role="alert" label="key unavailable">
          <p className="m-0">
            The vault master key could not be loaded from the macOS login Keychain or did not pass its decrypt
            self-test. Intake, search, and decryption are paused until the key is available on the host.
          </p>
          <p className="mt-2 mb-0 text-muted">
            Never paste a recovery key into the browser. Check key status or restore it locally on the host.
          </p>
        </Note>
        <section className="max-w-reading" aria-label="Host recovery commands">
          <p className="m-0 mb-2 font-mono text-xs text-muted">Inspect or restore on the host:</p>
          <pre className="m-0 border border-line-strong bg-stripe px-3 py-2.5 font-mono text-xs/[1.6] whitespace-pre-wrap wrap-anywhere">
            <code>{`bin/nm documents-key status\nbin/nm documents-key restore\nbin/nm up documents`}</code>
          </pre>
        </section>
        <Facts
          rows={[
            ['readiness', 'key unavailable'],
            ['intake', 'disabled'],
            ['decryption', 'blocked until key is restored'],
            ['key entry', 'host-local only; never in the browser'],
          ]}
        />
        {onRetry && (
          <div className="mt-2 flex flex-wrap gap-2">
            <Button busy={busy} onClick={onRetry}>
              {busy ? 'Retrying…' : 'Retry'}
            </Button>
          </div>
        )}
      </main>
    )
  }

  const corrupted = reason === 'vault_corrupted'
  return (
    <main className="documents mx-auto box-border flex w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
      <title>documents · neenmachine</title>
      <PageHeader
        title="Documents"
        description="Encrypted personal document vault."
        action={<StatusBadge tone="bad">{corrupted ? 'integrity error' : 'unavailable'}</StatusBadge>}
      />
      <Note tone="danger" role="alert" label={corrupted ? 'vault integrity check failed' : 'service unavailable'}>
        <p className="m-0">
          {message ||
            (corrupted
              ? 'An encrypted record failed authentication. Restore a verified database snapshot on the host before retrying.'
              : 'Cannot reach the documents service right now. Check service health and retry.')}
        </p>
      </Note>
      {onRetry && (
        <div className="mt-2 flex flex-wrap gap-2">
          <Button busy={busy} onClick={onRetry}>
            {busy ? 'Retrying…' : 'Retry'}
          </Button>
        </div>
      )}
    </main>
  )
}
