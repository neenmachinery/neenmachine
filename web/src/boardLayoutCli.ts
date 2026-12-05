import { LayoutQualityError, type ComposeContext } from './boardCompositor'
import { layoutBoard, type SemanticDocument } from './boardLayout'

declare const Bun: { stdin: { arrayBuffer(): Promise<ArrayBuffer> } }
declare const process: { stdout: { write(value: string): void }; stderr: { write(value: string): void }; exit(code: number): never }

const MAX_INPUT = 4 * 1024 * 1024

async function main(): Promise<void> {
  try {
    const bytes = new Uint8Array(await Bun.stdin.arrayBuffer())
    if (bytes.length === 0 || bytes.length > MAX_INPUT) throw new Error('layout input is outside the size limit')
    const value: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('layout input must be an object')
    const { document, context, boardId } = value as {document: SemanticDocument; context: ComposeContext; boardId: string}
    if (document.format !== 'board/v1' || !Array.isArray(document.items)) throw new Error('layout document is invalid')
    process.stdout.write(JSON.stringify(await layoutBoard(document, context, boardId)))
    process.exit(0)
  } catch (error) {
    if (error instanceof LayoutQualityError) {
      process.stdout.write(JSON.stringify({ quality: { metrics: error.metrics, fix: error.fix } }))
      process.exit(0)
    }
    process.stderr.write(error instanceof Error ? error.message : 'layout failed')
    process.exit(1)
  }
}

if ((import.meta as ImportMeta & { main?: boolean }).main) await main()
