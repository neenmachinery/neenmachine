import postcss from 'postcss'
import selectorParser from 'postcss-selector-parser'

export const migratedInteractionSelectors = Object.freeze([
  '.brand',
  '.palette-input',
  '.sidebar nav a',
  '[data-ui]',
])

const migratedClasses = new Set(migratedInteractionSelectors.filter((selector) => /^\.[\w-]+$/.test(selector)).map((selector) => selector.slice(1)))

const sized = new Set(['height', 'min-height', 'width', 'min-width'])
const forbidden = ({ prop, value }) => {
  const property = prop.toLowerCase()
  if (sized.has(property) || property === 'padding' || property.startsWith('padding-') || property === 'outline' || property.startsWith('outline-')) return true
  return (property === 'overflow' || property === 'overflow-x' || property === 'overflow-y') && value.trim().toLowerCase() !== 'visible'
}

const functionalSubjects = new Set([':is', ':where'])
const subject = (selector) => selector.nodes.slice(selector.nodes.findLastIndex((node) => node.type === 'combinator') + 1)
const contains = (nodes, match) => nodes.some((node) => match(node) ||
  node.type === 'pseudo' && functionalSubjects.has(node.value.toLowerCase()) && node.nodes?.some((selector) => contains(subject(selector), match)))

function ownsSelector(selector) {
  const nodes = subject(selector)
  // Raw routes may use the old data-ui hints, but cannot match a public primitive.
  if (nodes.some(node => node.toString() === ':not(:where([data-primitive]))')) return false
  const direct = contains(nodes, (node) =>
    node.type === 'class' && migratedClasses.has(node.value) ||
    node.type === 'attribute' && node.attribute === 'data-ui',
  )
  if (direct) return true
  const text = selector.toString()
  return text.includes('.sidebar') && /\bnav\b/.test(text) && contains(nodes, (node) => node.type === 'tag' && node.value === 'a')
}

const ownsMigratedInteraction = (text) => selectorParser().astSync(text).nodes.some(ownsSelector)

export function interactionGeometryViolations(css, from = '<css>') {
  const root = postcss.parse(css, { from })
  const violations = []
  root.walkRules((rule) => {
    if (!ownsMigratedInteraction(rule.selector)) return
    rule.walkDecls((declaration) => {
      if (forbidden(declaration)) violations.push(`${from}:${declaration.source?.start?.line ?? 0} ${rule.selector} owns ${declaration.prop}: ${declaration.value}`)
    })
  })
  return violations
}
