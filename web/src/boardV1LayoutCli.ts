// Slice 4 deletes this adapter with the last v1 browser path.
import { type ComposeContext } from './boardCompositor'
import { runLayoutCli } from './boardLayoutCli'
import { layoutBoard, type SemanticDocument } from './boardLayout'

await runLayoutCli(({ document, context, boardId }: { document: SemanticDocument; context: ComposeContext; boardId: string }) => {
  if (document.format !== 'board/v1' || !Array.isArray(document.items)) throw new Error('layout document is invalid')
  return layoutBoard(document, context, boardId)
})
