import { Facts, Note, PageHeader, StatusBadge } from '../ui'

export function Component() {
  return (
    <main className="mx-auto box-border flex w-full max-w-data flex-col px-12 pt-6 pb-12 max-[900px]:px-5 max-[700px]:pt-3">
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
      <Facts
        rows={[
          ['readiness', 'setup required'],
          ['intake', 'disabled'],
          ['storage', 'encrypted SQLite vault (documents.db)'],
          ['key entry', 'host-local only; never in the browser'],
        ]}
      />
    </main>
  )
}
