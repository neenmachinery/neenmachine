import { composeCluster, enclosing, type ComposeContext, type ComposeRequest } from '../src/boardCompositor'

type VisualFixture = { request: ComposeRequest; human: ComposeContext['neighbors']; intent: string; companion?: ComposeRequest }

export async function loadBoardVisualFixture(name: string) {
  const { request, human, intent, companion }: VisualFixture = await Bun.file(new URL(`../../services/board/tests/fixtures/visual/${name}.json`, import.meta.url)).json()
  const primary = await composeCluster(request, { neighbors: human })
  if (companion) {
    if (!primary.bounds) throw new Error(`${name}: companion requires primary fixture bounds`)
    const extra = await composeCluster(companion, { neighbors: [{ ...primary.bounds, id: request.id }] })
    primary.elements.push(...extra.elements)
    if (extra.bounds) primary.bounds = enclosing([primary.bounds, extra.bounds])
  }
  return { human, intent, ...primary }
}
