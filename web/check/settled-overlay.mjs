// #362: a role locator can stop matching before the actual node detaches.
export const paint = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))

export async function settledOpen(page, node) {
  await page.waitForFunction(node => node.isConnected && !node.hasAttribute('data-starting-style') &&
    node.getAnimations().every(animation => animation.playState !== 'running'), node)
  await paint(page)
}

export async function settledExit(page, node, keptMounted = false) {
  await page.waitForFunction(({ node, keptMounted }) => !node.isConnected || keptMounted &&
    node.hasAttribute('data-closed') && !node.hasAttribute('data-ending-style') &&
    node.getAnimations().every(animation => animation.playState !== 'running'), { node, keptMounted })
  await paint(page)
}
