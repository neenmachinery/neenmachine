import { Caps } from '../AppShell'
import { shortcuts } from '../shortcuts'
import { PageHeader } from '../ui'

// Every keyboard shortcut, by where it works. The sidebar's `?` button and the `?` key open this page.
export function Component() {
  return <main className="mx-auto box-border w-full max-w-data px-[48px] pt-6 pb-16 max-[900px]:px-5 max-[700px]:pt-3">
    <title>keyboard shortcuts · neenmachine</title>
    <PageHeader title="Keyboard shortcuts" />
    {Object.entries(shortcuts).map(([group, rows]) => <section key={group} className="mt-5" aria-labelledby={`shortcuts-${group.replace(/\W+/g, '-')}`}>
      <h2 id={`shortcuts-${group.replace(/\W+/g, '-')}`} className="m-0 mb-1.5 font-mono text-sm font-semibold">{group}</h2>
      <dl className="shortcuts m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1.5 [&_div]:contents [&_dt]:flex [&_dt]:flex-wrap [&_dt]:gap-1">
        {Object.values(rows).map(shortcut => <div key={shortcut.what}><dt><Caps shortcut={shortcut} /></dt><dd className="m-0">{shortcut.what}</dd></div>)}
      </dl>
    </section>)}
  </main>
}
