import { type LoaderFunctionArgs, useLoaderData } from 'react-router'
import { readJson } from '../api'
import { PageHeader } from '../AppShell'
import { Time } from '../Time'

export async function loader({ request }: LoaderFunctionArgs): Promise<{ server_time: string; last_run: string | null }> {
  const response = await fetch('/hello/api/status', { signal: request.signal, cache: 'no-store' })
  return readJson(response, (body) => typeof body?.server_time === 'string')
}

export function Component() {
  const { server_time, last_run } = useLoaderData<typeof loader>()
  return (
    <main className="page">
      <title>hello · neenmachine</title>
      <PageHeader title="hello" />
      <div className="page-body">
        <p className="lede">hello from neenmachine.</p>
        <dl className="facts">
          <div><dt>server time</dt><dd><Time iso={server_time} /></dd></div>
          <div><dt>last successful scheduled run</dt><dd>{last_run ? <Time iso={last_run} /> : 'not yet run'}</dd></div>
        </dl>
      </div>
    </main>
  )
}
