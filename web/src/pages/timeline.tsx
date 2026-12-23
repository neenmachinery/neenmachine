import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { readJson } from '../api'
import { PageHeader } from '../ui'

export async function loader({ request }: LoaderFunctionArgs): Promise<{ message: string }> {
  const response = await fetch('/timeline/api/hello', { signal: request.signal, cache: 'no-store' })
  return readJson(response, (body) => typeof body?.message === 'string')
}

export function Component() {
  const { message } = useLoaderData<typeof loader>()
  return (
    <main className="page">
      <title>timeline · neenmachine</title>
      <PageHeader title="timeline" description="Agent timeline." />
      <div className="page-body">
        <p className="lede">{message}</p>
      </div>
    </main>
  )
}
