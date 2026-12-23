import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { readJson } from '../api'
import { PageHeader } from '../ui'

export async function loader({ request }: LoaderFunctionArgs): Promise<{ status: 'ok' }> {
  const response = await fetch('/timeline/healthz', { signal: request.signal, cache: 'no-store' })
  return readJson(response, (body) => body?.status === 'ok')
}

export function Component() {
  const { status } = useLoaderData<typeof loader>()
  return (
    <main className="page">
      <title>timeline · neenmachine</title>
      <PageHeader title="timeline" description="Agent timeline." />
      <div className="page-body">
        <p className="lede">timeline service {status}.</p>
      </div>
    </main>
  )
}
