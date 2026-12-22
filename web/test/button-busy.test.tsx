import { expect, test } from 'bun:test'
import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { renderToStaticMarkup } from 'react-dom/server'
import { Button } from '../src/ui'
import { replaceGlobals } from './globals'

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

test('Button busy toggles aria-busy cleanly in mounted DOM without throwing', async () => {
  const attributes = new Map<string, string>()
  const listen = { addEventListener() {}, removeEventListener() {} }
  const doc: Record<string, unknown> = {
    nodeType: 9,
    ...listen,
    createElement: (tag: string) => ({
      nodeType: 1,
      nodeName: tag.toUpperCase(),
      tagName: tag.toUpperCase(),
      ownerDocument: doc,
      style: {},
      children: [],
      childNodes: [],
      setAttribute: (name: string, value: unknown) => { attributes.set(name, String(value)) },
      removeAttribute: (name: string) => { attributes.delete(name) },
      getAttribute: (name: string) => attributes.get(name) ?? null,
      appendChild: () => {},
      removeChild: () => {},
      ...listen,
    }),
    createTextNode: (text: string) => ({ nodeType: 3, data: text, ownerDocument: doc }),
  }
  const container = {
    nodeType: 1,
    nodeName: 'DIV',
    tagName: 'DIV',
    ownerDocument: doc,
    childNodes: [],
    appendChild: () => {},
    removeChild: () => {},
    ...listen,
  }
  doc.documentElement = container
  const win = { event: undefined, document: doc, HTMLIFrameElement: class {}, ...listen }
  doc.defaultView = win

  const restore = replaceGlobals({ window: win, document: doc, IS_REACT_ACT_ENVIRONMENT: true })
  const root = createRoot(container as unknown as Element)
  try {
    await act(async () => root.render(<Button busy>save</Button>))
    expect(attributes.get('aria-busy')).toBe('true')
    expect(attributes.get('aria-disabled')).toBe('true')

    await act(async () => root.render(<Button busy={false}>save</Button>))
    expect(attributes.has('aria-busy')).toBe(false)
    expect(attributes.has('aria-disabled')).toBe(false)
  } finally {
    await act(async () => root.unmount())
    restore()
  }
})
