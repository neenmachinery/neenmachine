import { expect, test } from 'bun:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { Button } from '../src/ui'

const renderButton = (element: React.ReactElement) => renderToStaticMarkup(element)

test('Button sets aria-busy="true" and aria-disabled="true" when busy while remaining focusable', () => {
  const busyHtml = renderButton(<Button busy>save</Button>)
  expect(busyHtml).toContain('aria-disabled="true"')
  expect(busyHtml).toContain('aria-busy="true"')
  expect(busyHtml).not.toMatch(/\sdisabled(?:=|\s|>|\/)/)

  const idleHtml = renderButton(<Button>save</Button>)
  expect(idleHtml).not.toContain('aria-busy=')
  expect(idleHtml).not.toContain('aria-disabled=')

  const falseBusyHtml = renderButton(<Button busy={false}>save</Button>)
  expect(falseBusyHtml).not.toContain('aria-busy=')
  expect(falseBusyHtml).not.toContain('aria-disabled=')
})

test('Button preserves explicit caller ARIA values when idle and compatible values when busy', () => {
  expect(renderButton(<Button aria-busy="true">save</Button>)).toContain('aria-busy="true"')
  expect(renderButton(<Button aria-busy="false">save</Button>)).toContain('aria-busy="false"')
  expect(renderButton(<Button busy aria-busy="true">save</Button>)).toContain('aria-busy="true"')
  expect(renderButton(<Button busy aria-busy="false">save</Button>)).toContain('aria-busy="true"')
  expect(renderButton(<Button aria-disabled="true">save</Button>)).toContain('aria-disabled="true"')
  expect(renderButton(<Button busy aria-disabled="true">save</Button>)).toContain('aria-disabled="true"')
})

test('Button blocks duplicate presses while busy and invokes onClick when idle', () => {
  let clicks = 0
  let prevented = false
  const renderClick = (busy: boolean) => {
    const props = (Button as unknown as { render: (p: Record<string, unknown>, ref: null) => React.ReactElement<{ onClick?: (event: { preventDefault: () => void }) => void }> })
      .render({ busy, onClick: () => { clicks++ }, children: 'save' }, null).props
    props.onClick?.({ preventDefault() { prevented = true } })
  }

  renderClick(true)
  expect(clicks).toBe(0)
  expect(prevented).toBe(true)

  prevented = false
  renderClick(false)
  expect(clicks).toBe(1)
  expect(prevented).toBe(false)
})

test('Button compact prop stays intact without dropping aria-busy', () => {
  const html = renderButton(<Button compact busy>retry</Button>)
  expect(html).toContain('aria-busy="true"')
  expect(html).toContain('aria-disabled="true"')
  expect(html).toContain('h-control')
  expect(html).not.toContain('data-ui="button"')
})
