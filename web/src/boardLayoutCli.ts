import { composeCluster, materializeCluster, LayoutQualityError, type ComposeContext, type ComposeRequest } from './boardCompositor'

declare const Bun: { stdin: { arrayBuffer(): Promise<ArrayBuffer> } }
declare const process: { stdout: { write(value: string): void }; stderr: { write(value: string): void }; exit(code: number): never }

const MAX_INPUT = 4 * 1024 * 1024

export async function runLayoutCli<T extends object>(compose: (value: T) => Promise<unknown>): Promise<void> {
  try {
    const bytes = new Uint8Array(await Bun.stdin.arrayBuffer())
    if (bytes.length === 0 || bytes.length > MAX_INPUT) throw new Error('layout input is outside the size limit')
    const value: unknown = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes))
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('layout input must be an object')
    process.stdout.write(JSON.stringify(await compose(value as T)))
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

type Input = { request: ComposeRequest; context: ComposeContext } | { materialize: Parameters<typeof materializeCluster>[0]; context: ComposeContext }

if ((import.meta as ImportMeta & { main?: boolean }).main) await runLayoutCli((input: Input) => 'materialize' in input
  ? materializeCluster(input.materialize, input.context)
  : composeCluster(input.request, input.context))
