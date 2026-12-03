import postcss from 'postcss'
import selectorParser from 'postcss-selector-parser'

export const migratedInteractionSelectors = Object.freeze({
  'src/AppShell.tsx': { classes: ['brand', 'palette-input', 'option'], sidebarNavLink: true },
  'src/ui.tsx': { classes: ['menu-row'], dataUi: true },
})

const migrated = Object.values(migratedInteractionSelectors)
const migratedClasses = new Set(migrated.flatMap(({ classes }) => classes))

const sized = new Set(['height', 'min-height', 'width', 'min-width'])
const forbidden = ({ prop, value }) => {
  const property = prop.toLowerCase()
  if (sized.has(property) || property === 'padding' || property.startsWith('padding-') || property === 'outline' || property.startsWith('outline-')) return true
  return (property === 'overflow' || property === 'overflow-x' || property === 'overflow-y') && value.trim().toLowerCase() !== 'visible'
}

const ownsMigratedInteraction = (text) => selectorParser().astSync(text).nodes.some((selector) => {
  const nodes = selector.nodes
  const lastCombinator = nodes.findLastIndex((node) => node.type === 'combinator')
  const subject = nodes.slice(lastCombinator + 1)
  const classes = new Set(subject.filter((node) => node.type === 'class').map((node) => node.value))
  const dataUi = migrated.some(({ dataUi }) => dataUi) && subject.some((node) => node.type === 'attribute' && node.attribute === 'data-ui')
  const sidebarLink = migrated.some(({ sidebarNavLink }) => sidebarNavLink) && subject.some((node) => node.type === 'tag' && node.value === 'a') && /\.sidebar\s+nav\s+/.test(selector.toString())
  return dataUi || sidebarLink || [...migratedClasses].some((name) => classes.has(name))
})

export function interactionGeometryViolations(css, from = '<css>') {
  if (from.endsWith('primitives.css')) return []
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
