import { useLoaderData } from 'react-router'

export async function loader() {
  const response = await fetch('/artifacts/api/hello', { cache: 'no-store' })
  if (!response.ok) throw new Error('artifacts request failed')
  return (await response.json()) as { message: string }
}

export function Component() {
  const { message } = useLoaderData<typeof loader>()
  return <main><title>artifacts · neenmachine</title><h1>artifacts</h1><p>{message}</p></main>
}
